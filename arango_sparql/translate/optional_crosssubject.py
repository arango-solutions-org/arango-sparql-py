"""RPT-native cross-subject ``OPTIONAL`` (ADR-0002 Problem 1, Option A).

A *cross-subject* OPTIONAL is one whose subject is bound by the required
side only as a **value** — the object of a prior triple — never as a
document the translator opened a ``FOR`` over (so it has a
``var_to_expr`` entry but no ``var_to_doc_alias`` entry):

    ?s a :Person ; :knows ?o .
    OPTIONAL { ?o ?p2 ?o2 }          # ?o is the *object* of :knows

Per ADR-0002 the difficulty of this construct is **storage-model
dependent**, and it is *trivial and spec-correct* only on RPT: the
triples table already holds every ``(subject, predicate, object)`` row,
so the OPTIONAL is a plain left-join scan of that table filtered on
``subject == <o>``. The variable predicate ``?p2`` is just the predicate
column — no ``ATTRIBUTES`` fan-out, no ``_uri → collection`` ambiguity.

This module implements **only** that RPT path; PG / LPG / default-
``Document`` cross-subject OPTIONALs still raise the structured
``UnsupportedSparqlError`` in ``visit_LeftJoin`` (ADR-0002 Options B/C,
deferred). Detection therefore gates on knowing the one triples table
the subject's triple is in: some subject in a single triple store resolved
to an RPT class, or, in a mapping that also has documents, the subject's
store routes to one table (:mod:`.mixed_store`, #191). A subject that may
be a document is the OPTIONAL sub-query's, which reads every store.

Emitted shape (the ADR's Option A idiom)::

    LET <opt> = (
      FOR <t> IN @@<triples>
      FILTER <t>.<subject_col> == <o_expr>
      [FILTER <t>.<predicate_col> == @<pred>]   -- fixed-predicate only
      RETURN { f0: <t>.<predicate_col>, f1: NOT_NULL(<obj_uri>, <obj_val>) }
    )
    FOR <row> IN (LENGTH(<opt>) > 0 ? <opt> : [null])
      -- ?p2 = <row>.f0, ?o2 = <row>.f1  (both null when no triple matched)

The ``LENGTH(...) > 0 ? ... : [null]`` pad is what makes this a LEFT
join rather than an INNER join: with zero matches the FOR still yields
exactly one row whose fields are ``null`` (SPARQL "unbound"), preserving
the outer solution. Multiple matches fan out to multiple rows, which is
the correct multiset OPTIONAL semantics.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from rdflib import URIRef, Variable

from ..errors import UnsupportedSparqlError
from .builder import attribute_ref, indent_aql, triple_object_ref
from .mixed_store import route_subject
from .resolver import ResolvedClass
from .terms import (
    TAG_URI,
    DynamicTerm,
    StaticTerm,
    StoredRptObjectTerm,
    StoredUntypedTerm,
    TermSpec,
    coalesce_term_spec,
    is_dynamic_term,
    rpt_object_term_spec,
    same_term_filter,
    term_tag_aql,
)

if TYPE_CHECKING:
    from .visitor import AlgebraVisitor


def is_rpt_cross_subject_optional(visitor: AlgebraVisitor, p2: Any, node: Any) -> bool:
    """``True`` iff *node* is an RPT-backed cross-subject OPTIONAL this
    module can emit.

    Gates (all required — anything else falls through to
    ``visit_LeftJoin``'s existing same-subject handling or its
    structured rejection):

    * RPT mode — in a mapping that is one triple store, some subject in
      scope is a triples row (``state.var_to_rpt_class``), so the table and
      its column overrides are known; in a mapping with several stores, the
      subject's triple can only be in one triples table
      (:func:`.mixed_store.route_subject`, #191).
    * The OPTIONAL body is a single BGP triple (multi-triple / filtered
      cross-subject OPTIONAL is deferred — it needs an inner join inside
      the subquery).
    * No inner ``FILTER`` on the LeftJoin.
    * The triple's subject is a variable bound as a *value*
      (in ``var_to_expr``) but never opened as a document
      (not in ``var_to_doc_alias``) — the defining trait of
      cross-subject.
    """
    triples = getattr(p2, "triples", []) or []
    if len(triples) != 1:
        return False
    expr = getattr(node, "expr", None)
    if expr is not None and getattr(expr, "name", "") != "TrueFilter":
        return False
    subject, predicate = triples[0][0], triples[0][1]
    if not isinstance(subject, Variable):
        return False
    name = str(subject)
    if name not in visitor.state.var_to_expr or name in visitor.state.var_to_doc_alias:
        return False
    if visitor.resolver.triple_store_class() is not None:
        return bool(visitor.state.var_to_rpt_class)
    # A mapping with several stores: only a subject whose triple can be in
    # one triples table alone is this emitter's. One that can be a document
    # too is read from every store by the OPTIONAL sub-query (#191: this
    # emitter scanned the table whenever any table class was in scope, and
    # answered ``OPTIONAL { ?c :cname ?n }`` on a document with nothing).
    return _table_for(visitor, subject, predicate) is not None


def _table_for(visitor: AlgebraVisitor, subject: Variable, predicate: Any) -> ResolvedClass | None:
    """The one triples table that holds *subject*'s *predicate* triples."""
    if str(subject) in visitor.state.var_to_rpt_class:
        return visitor.state.var_to_rpt_class[str(subject)]
    route = route_subject(visitor, subject, predicate)
    return route.one_table if route is not None else None


def emit_rpt_cross_subject_optional(visitor: AlgebraVisitor, triple: tuple[Any, Any, Any], node: Any) -> None:
    """Emit the RPT left-join scan for a cross-subject OPTIONAL triple.

    See the module docstring for the emitted AQL shape. ``node`` is
    accepted for signature symmetry with the other OPTIONAL emitters and
    to assert the no-inner-FILTER precondition the detector guarantees.
    """
    subject, predicate, obj = triple
    if not isinstance(obj, Variable):
        # ``OPTIONAL { ?o :p <const> }`` is an existence test, not a
        # binding; AQL can express it but the semantics differ enough to
        # warrant its own slice. Refuse rather than guess.
        raise UnsupportedSparqlError("cross-subject OPTIONAL with a non-variable object is not yet supported")

    # Any RPT class gives us the triples collection + column overrides;
    # a pure-RPT dataset keeps every triple in one collection, so the
    # subject's class (or any in scope) names the right table.
    routed = (
        _table_for(visitor, subject, predicate) if visitor.resolver.triple_store_class() is None else None
    )
    rpt_class = routed or next(iter(visitor.state.var_to_rpt_class.values()))
    subject_value_expr = visitor.state.var_to_expr[str(subject)]

    child = visitor.builder.create_child()
    # ``doc``-prefixed alias keeps the triples scan consistent with every
    # other collection FOR the visitor emits (the RPT property-triple
    # path opens ``doc<N>`` too), so EXPLAIN output and the cross-
    # validation interpreter both read it uniformly.
    triples_alias = child.fresh_alias(prefix="doc")
    # A tenant-scoped class on this table makes any read of it unscopable
    # (RPT rows have no tenant column; #118), as ``_open_collection`` refuses.
    visitor._refuse_tenant_scoped_triples(rpt_class.collection)
    child.for_(triples_alias, rpt_class.collection)
    # Join the OPTIONAL subject to the outer-bound value. The outer
    # alias referenced by ``subject_value_expr`` is in lexical scope
    # inside this subquery (same as the MINUS/EXISTS probe).
    subject_column = attribute_ref(triples_alias, rpt_class.subject_column)
    # An earlier OPTIONAL can leave the subject unbound, and an unbound
    # variable is compatible with any value (SPARQL 1.1 §18.3): the row then
    # joins every triple and the subject takes the triple's (#190), as a
    # VALUES join does (``_bind_outer_scope``, 4184932).
    subject_open = str(subject) in visitor.state.maybe_unbound
    subj_spec = StaticTerm(TAG_URI, stored=True)
    if subject_open:
        subj_match = visitor._term_aware_match(  # noqa: SLF001
            child,
            str(subject),
            subject_value_expr,
            subject_column,
            subj_spec,
            lambda row: f"{attribute_ref(row, rpt_class.subject_column)} == {subject_value_expr}",
            scalar_val=subject_value_expr,
        )
        visitor._emit_unbound_join(
            subject_value_expr,
            subj_match,
            alias=triples_alias,
            builder=child,
        )
    else:
        child.filter_raw(
            same_term_filter(
                child,
                subject_column,
                subj_spec,
                subject_value_expr,
                visitor.state.var_to_term.get(str(subject)),
            )
        )
    # Inside a GRAPH scope only that graph's triples match, as for every
    # other read of the table (``_open_collection``); this scan read every
    # graph's, so an OPTIONAL under ``GRAPH ?g`` bound values stored in the
    # default graph (#195). A ``GRAPH ?g`` no pattern has bound yet would
    # need this scan to bind it per triple; refuse rather than leave it unbound.
    graph_scope = visitor.state.graph_scope
    if (
        graph_scope
        and isinstance(graph_scope[-1], Variable)
        and str(graph_scope[-1]) not in visitor.state.var_to_expr
    ):
        raise UnsupportedSparqlError(
            f"OPTIONAL over a triples table inside GRAPH ?{graph_scope[-1]} before any pattern binds "
            f"?{graph_scope[-1]} is not supported; put a pattern inside the GRAPH before the OPTIONAL"
        )
    scope = visitor._graph_scope_test(triples_alias)
    if scope is not None:
        child.filter_raw(scope)

    # One projection field per *new* variable (predicate if it's a
    # variable, plus the object). Fields are positional (``f0``, ``f1``)
    # so the downstream binding doesn't depend on SPARQL var names.
    new_bindings: list[tuple[str, str]] = []  # (sparql_var, source_expr)
    binding_specs: dict[str, TermSpec] = {}
    if isinstance(predicate, Variable):
        new_bindings.append((str(predicate), attribute_ref(triples_alias, rpt_class.predicate_column)))
        binding_specs[str(predicate)] = StaticTerm(TAG_URI, stored=True)
    elif isinstance(predicate, URIRef):
        visitor._refuse_generated_iri_on_triples(predicate, rpt_class.collection, role="predicate")
        pred_bind = child.bind(str(predicate), hint="pred")
        child.filter_eq(attribute_ref(triples_alias, rpt_class.predicate_column), pred_bind)
    else:
        raise UnsupportedSparqlError("cross-subject OPTIONAL predicate must be a variable or an IRI")
    object_expr = triple_object_ref(triples_alias, rpt_class)
    obj_spec = rpt_object_term_spec(predicate, triples_alias, rpt_class, visitor.resolver.ontology, child)
    new_bindings.append((str(obj), object_expr))
    binding_specs[str(obj)] = obj_spec
    # A variable an earlier OPTIONAL can leave unbound joins any value here
    # too (§18.3, #193), and keeps its own where it is bound.
    open_bindings: dict[str, str] = {}
    for var_name, source in new_bindings:
        if var_name in visitor.state.maybe_unbound and var_name != str(subject):
            existing = visitor.state.var_to_expr[var_name]
            eq_cond = same_term_filter(
                child, source, binding_specs.get(var_name), existing, visitor.state.var_to_term.get(var_name)
            )
            visitor._emit_unbound_join(existing, eq_cond, builder=child)
            open_bindings[var_name] = existing
            continue
        if var_name in visitor.state.var_to_expr:
            # The emitter installs each variable as a fresh binding; one the
            # required side (or, in a MINUS probe, the outer query) already
            # binds would be overwritten, not compared, and the answer would
            # be silently wrong (review of #189). Refuse, as the inline
            # emitter refuses a re-bind (ADR-0002 Problem 2).
            raise UnsupportedSparqlError(
                f"OPTIONAL over a triples table re-binds variable ?{var_name} that is already bound"
            )

    # The subject is projected too when it can be unbound, so the solution
    # takes the triple's subject where the outer one is missing.
    projected = [*new_bindings, (str(subject), subject_column)] if subject_open else new_bindings
    field_names = [f"f{i}" for i in range(len(projected))]
    proj_parts = [
        f"{field}: {source}" for field, (_, source) in zip(field_names, projected, strict=False)
    ]
    dynamic_tag_fields: dict[str, str] = {}
    for i, (var_name, source) in enumerate(projected):
        spec = subj_spec if var_name == str(subject) else binding_specs.get(var_name)
        if is_dynamic_term(spec):
            tfield = f"ft{i}"
            proj_parts.append(f"{tfield}: {term_tag_aql(child, source, spec, null_guard=True)}")
            dynamic_tag_fields[var_name] = tfield
    projection = ", ".join(proj_parts)
    child.return_scalar("{" + projection + "}")

    inner_aql = visitor.builder.absorb_child(child)
    indented = indent_aql(inner_aql)
    opt_alias = visitor.builder.fresh_alias(prefix="optsub")
    visitor.builder.let(opt_alias, f"(\n{indented}\n)")

    row_alias = visitor.builder.fresh_alias(prefix="optrow")
    # ``[null]`` pad ⇒ LEFT join: zero matches still yield one row whose
    # field reads are ``null`` (SPARQL unbound), so the outer solution
    # survives. Multiple matches fan out — correct multiset OPTIONAL.
    visitor.builder.for_inline(row_alias, f"(LENGTH({opt_alias}) > 0 ? {opt_alias} : [null])")
    for field, (var_name, _source) in zip(field_names, projected, strict=False):
        raw_spec = subj_spec if var_name == str(subject) else binding_specs.get(var_name)
        row_spec: TermSpec | None = (
            DynamicTerm(f"{row_alias}.{dynamic_tag_fields[var_name]}")
            if var_name in dynamic_tag_fields
            else (StoredUntypedTerm(allow_iri=True) if isinstance(raw_spec, StoredRptObjectTerm) else raw_spec)
        )
        if var_name == str(subject):
            # Bound outside: unchanged (the FILTER held it equal). Unbound:
            # the matched triple's subject, or still unbound on the pad row.
            prev_spec = visitor.state.var_to_term.get(var_name)
            visitor.state.var_to_expr[var_name] = f"NOT_NULL({subject_value_expr}, {row_alias}.{field})"
            visitor._set_var_term(  # noqa: SLF001
                var_name,
                coalesce_term_spec(
                    visitor.builder, subject_value_expr, prev_spec, f"{row_alias}.{field}", row_spec
                ),
            )
            continue
        if var_name in open_bindings:
            # Its own value where bound; the triple's where not; still
            # unbound on the pad row only if it was unbound before.
            prev_expr = open_bindings[var_name]
            prev_spec = visitor.state.var_to_term.get(var_name)
            visitor.state.var_to_expr[var_name] = f"NOT_NULL({prev_expr}, {row_alias}.{field})"
            visitor._set_var_term(  # noqa: SLF001
                var_name,
                coalesce_term_spec(
                    visitor.builder, prev_expr, prev_spec, f"{row_alias}.{field}", row_spec
                ),
            )
            continue
        visitor.state.var_to_expr[var_name] = f"{row_alias}.{field}"
        visitor._set_var_term(var_name, row_spec)  # noqa: SLF001
        visitor.state.maybe_unbound.add(var_name)
