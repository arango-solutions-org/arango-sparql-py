"""SPARQL 1.1 sub-SELECT + VALUES emission (`ToMultiSet` algebra node).

The visitor's main dispatcher hands every ``ToMultiSet`` node to
:func:`emit_to_multiset` below, which routes to one of two branches
based on the inner pattern:

* **Sub-SELECT** (``ToMultiSet → Project → ...``) — the inner
  query is translated as a self-contained AQL sub-query via a
  *child builder* spawned through
  :meth:`AqlQueryBuilder.create_child`; the outer scope then
  iterates the sub-query's rows with ``FOR <row> IN (<inner AQL>)``.
  Slice / Distinct / OrderBy wrappers around the inner Project are
  preserved in the child visitor's walk so the inner sub-query
  carries its own LIMIT / SORT / DISTINCT.

* **VALUES** (``ToMultiSet → values``) — inline binding data
  (SPARQL 1.1 §10.2). Each row is converted to a Python dict,
  bound as a single AQL list-of-objects value, and iterated with
  ``FOR <row> IN @<bind>``. UNDEF in any row becomes JSON ``null``.
  Distinct, fully bound rows on variables the pattern already binds
  (a federation seed) are a semi-join instead: an ``IN`` test against
  the rows, with no row loop.

Both branches use the same outer-scope plumbing: each
projected/declared variable becomes ``<row>.<var>`` in
``var_to_expr``; shared variables (already bound by an outer
pattern) get an equality FILTER to enforce the SPARQL join.

Lives next to :mod:`arango_sparql.translate.paths` and
:mod:`arango_sparql.translate.variable_predicates` for the same
reason those exist: keeping ``visitor.py`` under the 1500-line
cap from ``.cursor/rules/modularity-and-structure.mdc``. Helpers
take the visitor instance as their first argument and reach into
its public-ish surface (``builder``, ``state``, ``resolver``,
``tenant_id``) — same convention.

Legacy reference: ``references/arango-sparql/src/lib/
pgt-translator.js`` has no honest sub-SELECT path; its
``visit_GroupGraphPattern`` flattens nested groups into the
parent BGP, which conflates inner- and outer-scope variables.
VALUES is handled inline in the BGP emitter as a binding-set
injection rather than a separate algebra node. We emit both as
honest scoped sub-queries here — the rdflib algebra distinguishes
them via the ``ToMultiSet`` wrapper and we honour that.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from rdflib import BNode, Literal, URIRef, Variable

from ..errors import UnsupportedSparqlError
from ..iri_shape import looks_like_iri
from .builder import attribute_ref
from .terms import (
    TAG_BOOLEAN,
    TAG_INTEGER,
    TAG_STRING,
    TAG_URI,
    DynamicTerm,
    StaticTerm,
    StoredRptObjectTerm,
    StoredUntypedTerm,
    TermSpec,
    coalesce_term_spec,
    is_dynamic_term,
    nested_term_field,
    rdflib_term_tag,
    same_term_filter,
    specs_disjoint,
    static_term_for_constant,
    term_tag_aql,
)

if TYPE_CHECKING:
    from .visitor import AlgebraVisitor


def emit_to_multiset(visitor: AlgebraVisitor, node: Any) -> None:
    """Top-level dispatcher for ``ToMultiSet`` algebra nodes.

    ``ToMultiSet`` is the wrapper rdflib uses around both
    inline-data (``values``) and sub-SELECTs (``Project`` —
    possibly wrapped in Slice / Distinct / OrderBy). Both
    branches produce a row-stream the outer scope joins against.
    """
    inner = node.p
    inner_name = getattr(inner, "name", None)
    # A join after a COLLECT (a trailing VALUES, #116) can reject every
    # group, as HAVING can: the grouped empty-input fallback would then turn
    # "no group matches" into one spurious empty row. Disable it, as
    # ``visit_Filter`` does for HAVING.
    if visitor.builder._empty_result_fallback:  # noqa: SLF001 - the visitor's own builder
        visitor.builder.clear_empty_result_fallback()

    if inner_name == "values":
        _emit_values(visitor, inner)
        return

    _emit_subselect(visitor, node, inner)


def _emit_subselect(
    visitor: AlgebraVisitor,
    multiset_node: Any,
    inner: Any,
) -> None:
    """Translate a sub-SELECT (``ToMultiSet → [Slice/Distinct/OrderBy*] → Project``).

    Variable scoping follows SPARQL semantics:

    * The inner pattern has its own ``_BindingState`` — inner
      variables that *aren't* in the projection list don't
      escape. A nested ``?p`` inside the sub-SELECT can't be
      referenced from the outer query, exactly as SPARQL §18.2.2
      mandates. We get this for free by spawning a fresh
      :class:`AlgebraVisitor` whose ``state`` is a default
      ``_BindingState``.
    * The inner projection variables (``inner.PV``) become bound
      to ``<row>.<var>`` in the OUTER ``var_to_expr``. If the
      outer scope already binds any of those variables (a shared
      variable forces the SPARQL join), we emit an equality
      FILTER — the same recipe ``_emit_triple`` / ``_bind_subject``
      use for BGP-level shared vars.

    Carry-overs to the child visitor:

    * ``resolver`` — same instance.
    * ``tenant_id`` — the inner sub-query participates in the
      same tenant scope as the outer (PRD §6.5.1); refusing to
      propagate would silently drop tenant FILTERs from
      sub-queries.
    * ``explicit_projection`` — set from ``inner.PV`` so the
      inner ``_emit_projection`` knows which keys to put in its
      ``RETURN { ... }`` and in which order. We use ``inner.PV``
      directly even though it's a set under the hood, because
      the W3C corpus's sub-SELECT tests don't depend on inner-
      projection order (the outer query references them by name
      through ``<row>.<var>``, not by positional access).
    """
    # The Project node holds the projection list (PV), but
    # sub-SELECTs that use LIMIT / OFFSET / ORDER BY / DISTINCT
    # wrap Project in a chain of Slice / OrderBy / Distinct
    # nodes that rdflib hangs OUTSIDE the Project (so the
    # algebra reads ``ToMultiSet → Slice → Project → BGP``,
    # not ``ToMultiSet → Project → Slice → BGP``). We unwrap
    # those single-child operators to find the Project for PV
    # extraction — the child visitor still walks the FULL
    # ``inner`` subtree so the wrappers' own AQL (LIMIT, SORT,
    # DISTINCT) lands in the inner sub-query block.
    project = inner
    while project is not None and getattr(project, "name", None) in ("Slice", "OrderBy", "Distinct"):
        project = getattr(project, "p", None)
    if project is None or getattr(project, "name", None) != "Project":
        inner_name = getattr(inner, "name", None)
        raise UnsupportedSparqlError(
            f"ToMultiSet inner pattern resolves to "
            f"{getattr(project, 'name', None)!r} under "
            f"{inner_name!r}; expected Project (sub-SELECT must "
            f"carry an explicit projection list)"
        )

    inner_pv = list(project.PV)
    if not inner_pv:
        # ``SELECT * WHERE { … }`` inside a sub-query would be
        # legal SPARQL but produces no exposed variables — we'd
        # have no way to join the inner result back to the
        # outer scope. The W3C corpus doesn't exercise this
        # shape; defer rather than ship empty-row semantics.
        raise UnsupportedSparqlError("sub-SELECT with empty projection list is not supported")

    # Local import to avoid circular dependency at module import
    # time — :mod:`visitor` already imports this module.
    from .visitor import AlgebraVisitor

    child_builder = visitor.builder.create_child()
    child_visitor = AlgebraVisitor(
        builder=child_builder,
        resolver=visitor.resolver,
        tenant_id=visitor.tenant_id,
        base_iri=visitor.base_iri,
        explicit_projection=list(inner_pv),
        # Whether a union in the sub-select may keep one row per IRI (#148).
        query_triples=visitor.query_triples,
        describe_resources=visitor.describe_resources,
        _nested_term_fields=True,
    )
    # Per-query state: sigil counters and the tenant commitment (#211); the
    # sub-select's own scope stays its own.
    visitor.state.share_query_state(child_visitor.state)
    graph_column = _inherit_graph_scope(visitor, child_visitor, inner)
    child_visitor.visit(inner)

    inner_aql = visitor.builder.absorb_child(child_builder)

    row_alias = visitor.builder.fresh_alias(prefix="row")
    visitor.builder.for_subquery(row_alias, inner_aql)

    pv_names = [str(v) for v in inner_pv]
    child_terms: dict[str, TermSpec | None] = {}
    for var_name in pv_names:
        spec = child_visitor.state.var_to_term.get(var_name)
        if is_dynamic_term(spec):
            child_terms[var_name] = DynamicTerm(attribute_ref(row_alias, nested_term_field(var_name)))
        elif isinstance(spec, StoredRptObjectTerm):
            child_terms[var_name] = StoredUntypedTerm(allow_iri=True)
        else:
            child_terms[var_name] = spec

    # A column the sub-select can leave unbound (an OPTIONAL inside it, or a
    # MIN / MAX / SUM … that can be unbound) stays so outside (#59).
    _bind_outer_scope(
        visitor,
        row_alias,
        pv_names,
        unbound={str(v) for v in inner_pv if str(v) in child_visitor.state.maybe_unbound},
        term_specs=child_terms,
    )
    if graph_column is not None:
        # The graph each row came from is the GRAPH variable's value (#195).
        graph_var = str(visitor.state.graph_scope[-1])
        if (
            graph_column not in child_visitor.state.var_to_expr
            or graph_column in child_visitor.state.maybe_unbound
        ):
            raise UnsupportedSparqlError(
                f"a sub-SELECT inside GRAPH ?{graph_var} needs a pattern outside OPTIONAL that reads the "
                f"graph's documents"
            )
        _bind_outer_scope(
            visitor,
            row_alias,
            [graph_var],
            unbound=set(),
            fields={graph_var: graph_column},
            term_specs={graph_var: StaticTerm(TAG_URI, stored=True)},
        )


def _inherit_graph_scope(visitor: AlgebraVisitor, child_visitor: AlgebraVisitor, inner: Any) -> str | None:
    """Match a sub-SELECT inside ``GRAPH`` in that graph (#195).

    A sub-SELECT under ``GRAPH <g>`` / ``GRAPH ?g`` is evaluated with the
    scope's graph as its active graph (SPARQL 1.1 §18.6); it read every
    graph's documents, the default graph's among them. Under ``GRAPH <g>``
    the child takes the scope as is.

    Under ``GRAPH ?g`` the child's scope is a fresh internal variable
    (``_graph_<n>``), so a ``?g`` of the sub-select's own (W3C
    ``subquery/sq02``, ``sq03``) stays its own:

    * ``?g`` bound by an earlier pattern of the group (and never unbound
      there): the sub-query sits after that pattern's FOR, so it is
      correlated with the outer expression, and its LIMIT or GROUP BY run
      per graph as SPARQL evaluates them.
    * Otherwise the child binds the graph from the documents it reads and
      projects it as one more column, which the caller joins with ``?g``
      (:func:`_bind_outer_scope`). A DISTINCT then keeps one row per graph,
      as the per-graph evaluation does; a LIMIT / OFFSET or an aggregate
      would run over every graph at once instead of per graph, so those are
      refused.

    Returns the projected column's name in the second case, else ``None``.
    """
    scope = visitor.state.graph_scope
    if not scope:
        return None
    term = scope[-1]
    if not isinstance(term, Variable):
        child_visitor.state.graph_scope = list(scope)
        return None
    name = str(term)
    # Its own sigil, not ``_path_``: a UNION arm carries a variable it binds
    # out to the row, and it skips ``_path_`` intermediates (W3C-style
    # ``{ SELECT … WHERE { { … } UNION { … } } }`` lost the column).
    visitor.state.counters.path += 1
    column = f"_graph_{visitor.state.counters.path}"
    child_visitor.state.graph_scope = [*scope[:-1], Variable(column)]
    expr = visitor.state.var_to_expr.get(name)
    if expr is not None and name not in visitor.state.maybe_unbound:
        child_visitor.state.var_to_expr[column] = expr
        child_visitor._set_var_term(column, visitor.state.var_to_term.get(name) or StaticTerm(TAG_URI, stored=True))  # noqa: SLF001
        return None
    if expr is not None and name in visitor.state.graph_vars_unbound_on_entry:
        # An OPTIONAL of this GRAPH group bound ?g first (review of #198).
        visitor._refuse_graph_var_without_documents(name)  # noqa: SLF001 - the parent visitor's own check
    if _has_whole_result_modifier(inner):
        raise UnsupportedSparqlError(
            f"a sub-SELECT with LIMIT, OFFSET or an aggregate inside GRAPH ?{name}, before a pattern of "
            f"the GRAPH group binds ?{name}, is not supported (it is evaluated once per named graph); "
            f"put a triple pattern before the sub-SELECT"
        )
    child_visitor.state.graph_vars_unbound_on_entry = {
        *child_visitor.state.graph_vars_unbound_on_entry,
        column,
    }
    child_visitor.explicit_projection = [*(child_visitor.explicit_projection or []), Variable(column)]
    return column


def _has_whole_result_modifier(node: Any) -> bool:
    """Whether the sub-select applies LIMIT / OFFSET or an aggregate to its
    whole result (its own nested sub-selects decide for themselves)."""
    if getattr(node, "name", None) in ("Slice", "AggregateJoin", "Group"):
        return True
    if getattr(node, "name", None) == "ToMultiSet":
        return False
    children = node.values() if isinstance(node, dict) else ()
    return any(_has_whole_result_modifier(c) for c in children if hasattr(c, "name"))


def _emit_values(visitor: AlgebraVisitor, values_node: Any) -> None:
    """SPARQL VALUES (§10.2) — inline binding data emission.

    ``rdflib.plugins.sparql.algebra.values`` carries a ``res``
    attribute (list of ``{Variable → Term}`` dicts). Each dict is
    one VALUES row; an UNDEF in any cell is represented by rdflib
    as the literal Python string ``'UNDEF'`` (NOT a missing key
    and NOT ``None``) — that's the rdflib internal contract,
    which we convert to JSON ``null`` so AQL evaluates equality
    joins correctly per the W3C spec ("UNDEF binds to no value").

    AQL shape::

        FOR <row> IN @<values_bind>
        -- @<values_bind> binds to a Python list of dicts:
        -- [{"x": "...", "y": 1}, {"x": "...", "y": null}, ...]

    Why bind-as-list rather than inline ``FOR row IN [...]``:

    * **Plan stability** — a bind variable keeps the AQL string
      length constant regardless of how many VALUES rows the
      query carries, which means the ArangoDB query cache keys
      off the same plan instead of one plan per row count.
    * **Bind-safety** — every URI / literal in the VALUES rows
      goes through the bind dict; the AQL string never contains
      a user-supplied value, matching the rest of the visitor's
      parameter-only-AQL rule.

    Variable iteration order: sorted by name. The W3C corpus's
    VALUES tests don't depend on output column order, but the
    sort gives us deterministic AQL across PYTHONHASHSEED runs —
    the same property ``visit_Project`` defends through
    ``explicit_projection``.
    """
    res = getattr(values_node, "res", None) or []

    var_names = sorted({str(v) for row in res for v in row.keys()})
    if not var_names:
        # ``VALUES ?x { }`` — declared variables but zero rows.
        # rdflib carries the declared-var list separately; if
        # ``res`` is empty AND no vars surface we have nothing
        # to bind. The W3C spec treats this as the empty
        # binding-set ⇒ outer query yields no rows. Emit an
        # AQL FOR over an empty list so the join collapses
        # correctly.
        empty_bind = visitor.builder.bind([], hint="values")
        row_alias = visitor.builder.fresh_alias(prefix="row")
        visitor.builder.for_values(row_alias, empty_bind)
        return

    # Local import to break the visitor ↔ subselect cycle at
    # module-import time.
    from .visitor import _term_to_python

    rows_python: list[dict[str, Any]] = []
    rows_tags: list[dict[str, str | None]] = []
    for row in res:
        # rdflib's row dict keys are ``Variable`` objects; we
        # index by string name for stable JSON output.
        term_by_name = {str(k): v for k, v in row.items()}
        val_row: dict[str, Any] = {}
        tag_row: dict[str, str | None] = {}
        for name in var_names:
            term = term_by_name.get(name)
            if isinstance(term, BNode):
                val_row[name] = f"_:{term}"
                tag_row[name] = rdflib_term_tag(term)
            elif isinstance(term, (URIRef, Literal)):
                val_row[name] = _term_to_python(term)
                tag_row[name] = rdflib_term_tag(term)
            else:
                val_row[name] = None
                tag_row[name] = None
        rows_python.append(val_row)
        rows_tags.append(tag_row)

    # A variable with UNDEF in some row is unbound in that solution.
    unbound = {name for name in var_names if any(row[name] is None for row in rows_python)}
    if _is_semi_join(visitor, var_names, rows_python, rows_tags, unbound):
        _emit_semi_join(visitor, var_names, rows_python, rows_tags)
        return

    # Determine per-column term spec: homogeneous columns stay StaticTerm
    # (no extra key in the bound row dicts); heterogeneous columns carry a
    # flat ``$t_<var>`` metadata field per row.
    dynamic_cols: set[str] = set()
    static_col_specs: dict[str, StaticTerm] = {}
    for name in var_names:
        non_null_tags = {t[name] for t in rows_tags if t[name] is not None}
        if len(non_null_tags) == 1:
            only_tag = next(iter(non_null_tags))
            assert only_tag is not None  # filtered above
            if only_tag == TAG_URI:
                vals = [r[name] for r, t in zip(rows_python, rows_tags, strict=True) if t[name] is not None]
                all_iri = all(isinstance(v, str) and looks_like_iri(v) for v in vals)
                none_iri = all(not (isinstance(v, str) and looks_like_iri(v)) for v in vals)
                static_col_specs[name] = StaticTerm(
                    TAG_URI,
                    iri_shaped=True if all_iri else (False if none_iri else None),
                    ident_shaped=True,
                )
            elif only_tag == TAG_STRING:
                vals = [r[name] for r, t in zip(rows_python, rows_tags, strict=True) if t[name] is not None]
                all_iri = all(isinstance(v, str) and looks_like_iri(v) for v in vals)
                none_iri = all(not (isinstance(v, str) and looks_like_iri(v)) for v in vals)
                any_ident = any(isinstance(v, str) and (":" in v or "/" in v) for v in vals)
                static_col_specs[name] = StaticTerm(
                    TAG_STRING,
                    iri_shaped=True if all_iri else (False if none_iri else None),
                    ident_shaped=any_ident,
                )
            else:
                static_col_specs[name] = StaticTerm(only_tag)
        elif len(non_null_tags) > 1:
            dynamic_cols.add(name)
            field = nested_term_field(name)
            for val_row, tag_row in zip(rows_python, rows_tags, strict=True):
                val_row[field] = tag_row[name]

    values_bind = visitor.builder.bind(rows_python, hint="values")
    row_alias = visitor.builder.fresh_alias(prefix="row")
    visitor.builder.for_values(row_alias, values_bind)

    col_specs: dict[str, TermSpec | None] = {}
    for name in var_names:
        if name in dynamic_cols:
            col_specs[name] = DynamicTerm(attribute_ref(row_alias, nested_term_field(name)))
        elif name in static_col_specs:
            col_specs[name] = static_col_specs[name]
        else:
            col_specs[name] = None

    _bind_outer_scope(visitor, row_alias, var_names, unbound=unbound, term_specs=col_specs)


def _is_semi_join(
    visitor: AlgebraVisitor,
    var_names: list[str],
    rows: list[dict[str, Any]],
    rows_tags: list[dict[str, str | None]],
    unbound: set[str],
) -> bool:
    """Whether a VALUES block only keeps the solutions it matches.

    It does when the pattern already binds every one of its variables,
    none of them can be unbound on either side, and no two rows are the
    same: each solution then joins with at most one row and takes nothing
    from it. That is the shape of a federation seed (a trailing VALUES on
    the leg's join keys). A repeated row multiplies its solutions (bag
    semantics), and uniqueness is checked on ``(value, term_tag)`` pairs
    so distinct RDF terms sharing a JSON number (``30`` vs ``30.0``) do
    not collapse.
    """
    if unbound or not visitor.builder.has_for_clause():
        return False
    for name in var_names:
        if name not in visitor.state.var_to_expr or name in visitor.state.maybe_unbound:
            return False
    keys = {
        tuple((type(row[name]) is bool, row[name], tags[name]) for name in var_names)
        for row, tags in zip(rows, rows_tags, strict=True)
    }
    return len(keys) == len(rows)


def _semi_join_col_needs_runtime_tag(
    existing_spec: TermSpec | None,
    surviving_cells: list[tuple[Any, str | None]],
) -> bool:
    """Whether *existing_spec* needs a runtime tag in a semi-join ``IN`` tuple."""
    if existing_spec is None or isinstance(existing_spec, StaticTerm):
        return False
    if is_dynamic_term(existing_spec):
        return True
    if isinstance(existing_spec, StoredRptObjectTerm):
        for val, tag in surviving_cells:
            if tag in (None, TAG_INTEGER, TAG_BOOLEAN):
                continue
            if tag == TAG_STRING and isinstance(val, str) and ":" not in val and "/" not in val:
                continue
            return True
        return False
    if not isinstance(existing_spec, StoredUntypedTerm):
        return True
    # StoredUntypedTerm: string/integer/boolean without IRI ambiguity never
    # collide with other JSON types in AQL ``IN``.
    for val, tag in surviving_cells:
        if tag is None:
            continue
        if tag in (TAG_INTEGER, TAG_BOOLEAN):
            continue
        if tag == TAG_STRING and (
            not existing_spec.allow_iri or not (isinstance(val, str) and looks_like_iri(val))
        ):
            continue
        if tag == TAG_URI and existing_spec.allow_iri and isinstance(val, str) and looks_like_iri(val):
            continue
        return True
    return False


def _emit_semi_join(
    visitor: AlgebraVisitor,
    var_names: list[str],
    rows: list[dict[str, Any]],
    rows_tags: list[dict[str, str | None]],
) -> None:
    """A VALUES semi-join (:func:`_is_semi_join`) as an ``IN`` test.

    AQL shape::

        LET <values> = NOOPT(@<values_bind>)   -- before every FOR
        ...
        FILTER <bound expr> IN <values>              -- one variable
        FILTER [<expr 1>, <expr 2>] IN <values>      -- several

    Rows whose RDF term tag is statically disjoint from the outer variable's
    :data:`TermSpec` are pruned at compile time (keeping the fast scalar
    ``IN`` path whenever the outer term is static); columns whose outer
    term is dynamic or untyped-ambiguous carry ``[val, tag]`` pairs inside
    the same ``NOOPT`` ``IN`` list so ArangoDB's ``sort-in-values`` binary
    search still applies.
    """
    # Prune rows statically incompatible with outer term specs.
    kept_pairs: list[tuple[dict[str, Any], dict[str, str | None]]] = []
    for row, tags in zip(rows, rows_tags, strict=True):
        compatible = True
        for name in var_names:
            row_tag = tags[name]
            existing_spec = visitor.state.var_to_term.get(name)
            if row_tag is not None:
                val = row[name]
                # Rebuild the rdflib constant so static_term_for_constant
                # owns the URI/string shape hints (one path for VALUES).
                if row_tag == TAG_URI and isinstance(val, str):
                    cell_spec = static_term_for_constant(URIRef(val)) or StaticTerm(TAG_URI)
                elif row_tag == TAG_STRING and isinstance(val, str):
                    cell_spec = static_term_for_constant(Literal(val)) or StaticTerm(TAG_STRING)
                else:
                    cell_spec = StaticTerm(row_tag)
                if specs_disjoint(cell_spec, existing_spec):
                    compatible = False
                    break
        if compatible:
            kept_pairs.append((row, tags))

    if not kept_pairs:
        visitor.builder.filter_raw("false")
        return

    tag_cols = {
        name
        for name in var_names
        if _semi_join_col_needs_runtime_tag(
            visitor.state.var_to_term.get(name),
            [(row[name], tags[name]) for row, tags in kept_pairs],
        )
    }

    if len(var_names) == 1 and not tag_cols:
        (name,) = var_names
        bound: list[Any] = [row[name] for row, _ in kept_pairs]
        tested = visitor.state.var_to_expr[name]
    else:
        tested_parts: list[str] = []
        for name in var_names:
            expr = visitor.state.var_to_expr[name]
            tested_parts.append(expr)
            if name in tag_cols:
                tested_parts.append(
                    term_tag_aql(visitor.builder, expr, visitor.state.var_to_term.get(name))
                )
        bound = []
        for row, tags in kept_pairs:
            entry: list[Any] = []
            for name in var_names:
                entry.append(row[name])
                if name in tag_cols:
                    entry.append(tags[name])
            bound.append(entry)
        tested = "[" + ", ".join(tested_parts) + "]"
    values_bind = visitor.builder.bind(bound, hint="values")
    values_alias = visitor.builder.fresh_alias(prefix="values")
    visitor.builder.let_first(values_alias, f"NOOPT({values_bind})")
    visitor.builder.filter_raw(f"{tested} IN {values_alias}")


def _bind_outer_scope(
    visitor: AlgebraVisitor,
    row_alias: str,
    var_names: list[str],
    *,
    unbound: set[str],
    fields: dict[str, str] | None = None,
    term_specs: Mapping[str, TermSpec | None] | None = None,
) -> None:
    """Bind ``<row>.<var>`` into the outer ``var_to_expr`` for each var.

    Shared variables (already bound by a prior outer pattern)
    receive a term-aware equality FILTER instead of being rebound — that's
    the SPARQL join recipe used uniformly across the visitor (see
    ``_emit_triple``'s right-side Variable branch). Two callers
    share this helper because sub-SELECT and VALUES need the same
    behaviour: both contribute a binding-set the outer query joins
    against.

    ``unbound`` names the row's variables that can be unbound in some
    row (a VALUES ``UNDEF``, a sub-select column that can be unbound).
    Solutions are compatible when a shared variable is unbound on
    either side (SPARQL §18.3), so a side that can be unbound is
    tested for null before the equality, and the variable then takes
    whichever side is bound: W3C ``bindings/values4``, ``values5``,
    ``values7`` and ``values8``.

    ``fields`` names the row field a variable is read from when it is not
    the variable's own name (a sub-select's graph column, #195).
    """
    for var_name in var_names:
        new_expr = attribute_ref(row_alias, (fields or {}).get(var_name, var_name))
        row_spec = (term_specs or {}).get(var_name)
        existing = visitor.state.var_to_expr.get(var_name)
        if existing is None:
            visitor.state.var_to_expr[var_name] = new_expr
            visitor._set_var_term(var_name, row_spec)  # noqa: SLF001
            if var_name in unbound:
                visitor.state.maybe_unbound.add(var_name)
            continue
        if existing == new_expr:
            continue
        existing_spec = visitor.state.var_to_term.get(var_name)
        existing_open = var_name in visitor.state.maybe_unbound
        new_open = var_name in unbound
        eq_cond = same_term_filter(visitor.builder, new_expr, row_spec, existing, existing_spec)
        tests = [f"{existing} == null"] if existing_open else []
        if new_open:
            tests.append(f"{new_expr} == null")
        if eq_cond != "false" or not tests:
            tests.append(eq_cond)
        visitor.builder.filter_raw(tests[0] if len(tests) == 1 else "(" + " || ".join(tests) + ")")
        if existing_open:
            visitor.state.var_to_expr[var_name] = f"NOT_NULL({existing}, {new_expr})"
            merged_spec = coalesce_term_spec(visitor.builder, existing, existing_spec, new_expr, row_spec)
            visitor._set_var_term(var_name, merged_spec)  # noqa: SLF001
            if not new_open:
                visitor.state.maybe_unbound.discard(var_name)
        elif isinstance(row_spec, StaticTerm) and not new_open and not isinstance(existing_spec, StaticTerm):
            visitor._set_var_term(var_name, row_spec)  # noqa: SLF001
