"""Algebra visitor — one ``visit_<NodeType>`` method per rdflib Algebra
node. Unknown nodes raise :class:`UnsupportedSparqlError`.

See ``.cursor/skills/sparql-to-aql/SKILL.md`` for the porting recipe;
each method here corresponds to a function in the legacy
``references/arango-sparql/src/lib/*-translator.js`` files.

This module owns the per-query *binding state* (SPARQL variable →
AQL expression, SPARQL variable → physical document alias). The AQL
builder stays SPARQL-agnostic; everything SPARQL-specific lives here.
"""

from __future__ import annotations

import functools
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from rdflib import RDF, XSD, BNode, Literal, URIRef, Variable
from rdflib.paths import Path

from ..errors import (
    AqlEmitError,
    UnsupportedSparqlError,
)
from . import three_valued
from .aggregates import emit_aggregate_join
from .bgp_order import (
    expression_variable_names,
    is_empty_bgp,
    iter_bgp_order,
    order_bgp,
    peel_solution_wrappers,
)
from .bind_values import term_to_python
from .binding_state import BindingState
from .builder import (
    AqlQueryBuilder,
    attribute_path_ref,
    is_aql_identifier,
    subject_matches,
    subject_matches_value,
    subject_ref,
    type_predicate,
)
from .copies import drop_repeated_copies, emit_attribute_across_copies
from .date_arithmetic import compare_instants, date_shift, instant, is_date_shift, is_duration_literal
from .edges import (
    attribute_source,
    class_walk,
    emit_edge_exit,
    emit_edge_triple,
    walk_back_into_class,
)
from .expression_errors import can_be_null, can_error, certainly_error, operands, unbound_variables
from .filter_builtins import translate_builtin, translate_function
from .geo_functions import filter_conditions, order_key, record_bind
from .minus_exists import emit_minus
from .mixed_store import emit_routed_triple, route_subject
from .optional_inline import emit_optional_side
from .optional_subquery import (
    group_filter_scope,
    group_scoped_variables,
)
from .paths import emit_path_triple
from .predicates import PredicateCall, extract_predicate_calls
from .query_forms import emit_construct, emit_describe
from .resolver import SchemaResolver
from .rpt_triples import (
    emit_rpt_property_triple,
    emit_rpt_type_pattern,
    refuse_generated_iri_on_triples,
    routes_to_triples,
)
from .scan_scope import (
    finish_predicate_loop,
    open_collection,
    open_predicate_loop,
    refuse_graph_var_without_documents,
)
from .stored_geometry import read_property, stored_exists, stored_point
from .subjects import (
    bind_subject,
    ensure_subject_alias,
    open_classes,
    subject_homes,
)
from .subselect import emit_to_multiset
from .tenant_scope import (
    enforce_tenant_scope,
)
from .term_boxes import BOX_TAG, unbox
from .term_filters import emit_comparison
from .unbound_join import (
    fan_out_source,
    join_maybe_unbound,
    record_var_expr,
    value_match_expr,
)
from .union_paths import emit_union
from .variable_predicates import emit_variable_predicate_triple

logger = logging.getLogger(__name__)


@dataclass
class AlgebraVisitor:
    """Walk an rdflib SPARQL Algebra tree and emit AQL via the builder."""

    builder: AqlQueryBuilder
    resolver: SchemaResolver
    explicit_projection: list[Variable] | None = None
    """Projection variables in their declared order, or ``None`` when the
    query used ``SELECT *``. Captured upstream by
    :func:`arango_sparql.translate.parser.parse_sparql` because the
    rdflib Algebra's ``Project.PV`` collapses into a non-deterministic
    set-iteration order. When ``None``, ``_emit_projection`` falls back
    to the visitor's own deterministic variable-binding order."""

    describe_resources: list[Any] | None = None
    """The DESCRIBE resource list in declared source order, or ``None``
    for non-DESCRIBE queries. Captured upstream by
    :func:`arango_sparql.translate.parser.parse_sparql` for the same
    PYTHONHASHSEED reason the projection list is captured: rdflib's
    Algebra ``DescribeQuery.PV`` is built from a set iteration. The
    visitor reads this in preference to ``node.PV`` so the AQL output
    is byte-for-byte stable across Python runs."""

    base_iri: str | None = None
    """Absolute IRI from the query's ``BASE`` directive (or ``None``).
    Threaded into ``IRI()`` / ``URI()`` so relative string arguments
    resolve per SPARQL §17.4.2.8."""

    tenant_id: str | None = None
    """Per-request tenant identifier sourced from the session's
    ``X-Tenant-Id`` header (or ``ARANGO_SPARQL_DEFAULT_TENANT`` env
    fallback). Visited entities whose :class:`ResolvedClass` carries
    a ``tenant_field`` get gated with
    ``FILTER doc.<tenant_field> == @tenant``. ``None`` means the
    caller has no tenant context — entities that *require* a tenant
    (those with ``tenant_field`` set) raise
    :class:`~arango_sparql.errors.CrossTenantJoinError` to refuse
    silently leaking data across tenants. Single-tenant deployments
    (no class declares ``tenant_field``) ignore this field entirely.
    See PRD §6.5.1."""

    extra_projection: list[str] | None = None
    """Variable names the caller needs in the RETURN object even when
    the partition's own SELECT list omits them — the federation entry
    point (:func:`arango_sparql.partition.translate_partition`) uses
    this to project canonical-key variables so the M5 engine can join
    legs without the planner rewriting the partition's projection.
    Appended after (and deduplicated against) the query's own
    projection; each var must be bound by the pattern or
    ``AqlEmitError`` is raised, exactly like a projected var. Post-
    COLLECT scoping caveat: a var that is neither a GROUP BY key nor
    an aggregate result is out of scope after a COLLECT, same as it
    would be if the user projected it themselves."""

    query_triples: list[tuple[Any, Any, Any]] | None = None
    """Every triple pattern of the whole query (:func:`.bgp_order.collect_bgp_triples`),
    set by the top-level :func:`arango_sparql.api.translate` and passed to
    child visitors: whether a union of a class's member collections may keep
    one row per IRI (:func:`.copies.copies_interchangeable`, #124). ``None``
    keeps every copy."""
    unbox_results: bool = False
    """Whether this visitor's RETURN is the query's result, so a boxed
    ``VALUES`` constant (:mod:`.term_boxes`, #233) is returned as its AQL value.
    Set by the top-level :func:`arango_sparql.api.translate` and
    :func:`arango_sparql.partition.translate_partition`; a child visitor's
    RETURN feeds a join in its parent, which compares the boxes."""
    state: BindingState = field(default_factory=BindingState)
    _named_operands: dict[int, str] = field(default_factory=dict, repr=False)
    """While a strict builtin is emitted (:meth:`_strict_call`): the AQL name
    given to each of its arguments that can be null, by ``id`` of the node."""

    # ------------------------------------------------------------------
    # Nested scopes
    # ------------------------------------------------------------------
    def new_child(self, *, explicit_projection: list[Variable] | None = None) -> AlgebraVisitor:
        """A visitor for a scope nested in this one, on a child builder.

        The one place a child is made: UNION arms, OPTIONAL bodies and
        mixed-store arms (``union_paths._spawn_child``), the MINUS / EXISTS
        probes and the sub-select. It passes what holds in any scope: the
        query's own state (:meth:`BindingState.share_query_state`), and
        where each constant subject a type pattern placed is stored, since an
        IRI is the same resource everywhere (#338: only the probes passed
        that, so an arm read ``<x>`` from the default collection). What
        depends on the scope, the variables above all, is the caller's.

        ``tests/translate/test_child_scope_state.py`` lists what a child does
        with each :class:`.binding_state.BindingState` field, and fails on one it does not
        know.
        """
        child = AlgebraVisitor(
            builder=self.builder.create_child(),
            resolver=self.resolver,
            tenant_id=self.tenant_id,
            base_iri=self.base_iri,
            explicit_projection=explicit_projection,
            # Whether a union in the child may keep one row per IRI (#147, #148).
            query_triples=self.query_triples,
            describe_resources=self.describe_resources,
        )
        self.state.share_query_state(child.state)
        child.state.const_subject_rpt_class = dict(self.state.const_subject_rpt_class)
        # Homes are keyed by variable name or IRI. A variable name has no
        # colon and an absolute IRI has one; a relative IRI is left out.
        child.state.outer_subject_homes = {
            subject: home for subject, home in subject_homes(self).items() if ":" in subject
        }
        return child

    # ------------------------------------------------------------------
    # Dispatch
    # ------------------------------------------------------------------
    def visit(self, node: Any) -> Any:
        name = getattr(node, "name", None)
        if name is None:
            raise UnsupportedSparqlError(f"node has no .name attribute: {type(node).__name__}")
        method = getattr(self, f"visit_{name}", None)
        if method is None:
            return self.visit_unknown(node)
        return method(node)

    def visit_unknown(self, node: Any) -> Any:
        raise UnsupportedSparqlError(
            f"SPARQL Algebra node {node.name!r} is not implemented yet (see .cursor/skills/sparql-to-aql/SKILL.md)"
        )

    # ------------------------------------------------------------------
    # Top-level query nodes
    # ------------------------------------------------------------------
    def visit_SelectQuery(self, node: Any) -> Any:
        # rdflib wraps the body in Project (and possibly Distinct/Slice/etc.).
        # We just delegate; the inner visitors set ``state.projection_vars``
        # and emit the RETURN.
        self.visit(node.p)

    # ------------------------------------------------------------------
    # ASK — SELECT LIMIT 1 wrapped in LENGTH(...) > 0
    # ------------------------------------------------------------------
    def visit_AskQuery(self, node: Any) -> Any:
        # rdflib wraps the BGP in Project even for ASK (the projection
        # is just discarded). We deliberately bypass the Project so we
        # don't emit a stray RETURN { ... }, and instead drive the inner
        # pattern (BGP / FILTER / OPTIONAL / …) directly. The builder's
        # ASK mode then wraps the whole body in ``RETURN LENGTH(<inner>)
        # > 0`` at finalize() time — same recipe as the legacy
        # ``aql-translator.js#translateQuery`` ASK branch (``ASK is
        # essentially SELECT LIMIT 1``).
        inner, slices = peel_solution_wrappers(node.p)
        self.visit(inner)
        for s in slices:
            self._apply_slice(s)
        # LIMIT 1 short-circuits the cursor — we only need to know
        # whether *any* row matches, not how many.
        if self.builder._limit_clause is None:  # noqa: SLF001 - own builder
            self.builder.limit(1)
        self.builder.return_scalar("1")
        self.builder.set_ask_mode()

    # ------------------------------------------------------------------
    # CONSTRUCT — template-driven RDF output
    # ------------------------------------------------------------------
    def visit_ConstructQuery(self, node: Any) -> Any:
        """Translate ``CONSTRUCT { …template… } WHERE { …pattern… }``."""
        return emit_construct(self, node)

    # ------------------------------------------------------------------
    # DESCRIBE — return all triples about a resource
    # ------------------------------------------------------------------
    def visit_DescribeQuery(self, node: Any) -> Any:
        """Translate ``DESCRIBE`` queries."""
        return emit_describe(self, node)

    def visit_Project(self, node: Any) -> Any:
        # Prefer the explicit declaration order captured upstream from
        # the parsed query. When the query was ``SELECT *``,
        # ``explicit_projection`` is ``None`` and we deliberately leave
        # ``projection_vars`` empty so ``_emit_projection`` falls into
        # the deterministic insertion-order branch — ``Project.PV`` for
        # ``SELECT *`` is a set-iteration order that varies across
        # Python runs (PYTHONHASHSEED randomization).
        if self.explicit_projection is not None:
            self.state.projection_vars = list(self.explicit_projection)
        self.visit(node.p)
        self._emit_projection()

    def visit_Distinct(self, node: Any) -> Any:
        self.state.distinct = True
        self.visit(node.p)

    def visit_Slice(self, node: Any) -> Any:
        # Visit the inner pattern first so FOR/FILTER/SORT come before LIMIT.
        # The Project wrapper (when present) will emit RETURN after we return.
        self.visit(node.p)
        self._apply_slice(node)

    def _apply_slice(self, node: Any) -> None:
        start = int(getattr(node, "start", 0) or 0)
        length = getattr(node, "length", None)
        if length is None:
            # SPARQL 1.1 LIMIT/OFFSET is grammar-required to set both;
            # an offset-only query (no LIMIT) is rare but legal — punt
            # until we hit a real corpus example.
            raise UnsupportedSparqlError("SPARQL OFFSET without LIMIT is not yet supported")
        self.builder.limit(int(length), offset=start)

    # ------------------------------------------------------------------
    # FILTER — wraps an inner pattern with a boolean expression
    # ------------------------------------------------------------------
    def visit_Filter(self, node: Any) -> Any:
        # Visit the inner pattern first so all FORs are open and
        # ``var_to_expr`` is populated; rdflib places Filter ABOVE BGP
        # so this naturally emits FILTER after the FOR clauses, which
        # is the correct AQL evaluation order for cross-FOR filters.
        self.visit(node.p)
        # A Filter encountered after AggregateJoin is HAVING. The grouped
        # empty-input fallback belongs before HAVING; finalization cannot
        # safely move it across the filter yet, so disable it rather than
        # turn "all groups rejected" into one spurious empty binding.
        if self.builder._empty_result_fallback:  # noqa: SLF001 - own builder
            self.builder.clear_empty_result_fallback()
        with group_filter_scope(self, node.p):
            conditions = filter_conditions(self, node.expr)
        for condition in conditions:
            self.builder.filter_raw(condition)

    # ------------------------------------------------------------------
    # OPTIONAL — LeftJoin(p1=required, p2=optional, expr=<inner FILTER>)
    # ------------------------------------------------------------------
    def visit_LeftJoin(self, node: Any) -> Any:
        scope_before = set(self.state.var_to_expr)
        # A variable this OPTIONAL's group binds on its own (#194) is not in
        # scope of the group's required side either, so a BIND there onto it
        # is no re-bind (#145); ``emit_optional_side`` joins it with the
        # outer value or refuses. Not inside a MINUS probe, where the inline
        # conditional add decides only once ``p1`` is visited.
        outer_own_group = self.state.own_group_scoped
        if self.state.optional_rebind_sink is None:
            self.state.own_group_scoped = outer_own_group | group_scoped_variables(self, scope_before, node)
        # Visit the required side first so every alias / variable that
        # the optional side references is in scope.
        try:
            self.visit(node.p1)
        finally:
            self.state.own_group_scoped = outer_own_group
        # A GRAPH variable that could be unbound when its group began (an
        # OPTIONAL or VALUES UNDEF outside the GRAPH), and that no required
        # pattern of the group has bound yet: on a row where it is unbound
        # the group is evaluated once per named graph, so this OPTIONAL would
        # have to be matched in each graph and the rest of the group in the
        # same one. Reading it against "any graph" instead mixed graphs
        # (recheck of #198); refuse.
        for name in sorted(self.state.graph_vars_open_on_entry):
            if name in self.state.maybe_unbound:
                refuse_graph_var_without_documents(name)
        emit_optional_side(self, node, scope_before)

    # ------------------------------------------------------------------
    # BIND / agg-result rename — Extend(p=inner, var=?v, expr=<sparql expr>)
    # ------------------------------------------------------------------
    def visit_Extend(self, node: Any) -> Any:
        # Visit the inner pattern first so every variable referenced by
        # the BIND expression is already in ``var_to_expr``. rdflib
        # always nests BIND beneath any pattern that produced its inputs
        # (the SPARQL grammar enforces this), so this ordering matches
        # the legal scope.
        self.visit(node.p)
        var = getattr(node, "var", None)
        if var is None:
            raise UnsupportedSparqlError("BIND node is missing its target variable")
        var_name = str(var)
        expr = node.expr

        # Pure rename short-circuit: ``Extend(expr=?other, var=?new)``.
        # rdflib emits this shape after every ``AggregateJoin`` to map
        # synthetic ``__agg_N__`` results onto the user's projection
        # aliases (e.g. ``__agg_1__`` → ``?c``), and SPARQL also allows
        # ``BIND(?other AS ?new)`` for plain aliasing. Re-pointing
        # ``var_to_expr`` is enough — emitting a LET would just shadow
        # the existing binding with no semantic change.
        #
        # rdflib's post-aggregation rename of a group key ``?d`` (from its
        # Sample) finds ``?d`` already re-pointed at the COLLECT key alias by
        # ``visit_AggregateJoin``, so it changes nothing. Any other rename
        # onto a variable in scope re-binds it, which SPARQL forbids
        # (§18.2.1): ``(COUNT(*) AS ?c)`` over a trailing ``VALUES ?c`` used
        # to drop the VALUES silently (#145). A variable an EXISTS probe
        # substituted from the outer row is not in scope of its pattern, nor
        # is one an enclosing OPTIONAL's group binds on its own
        # (``own_group_scoped``), so a rename onto either is valid and is
        # re-pointed as before.
        if isinstance(expr, Variable) and str(expr) in self.state.var_to_expr:
            source = self.state.var_to_expr[str(expr)]
            if (
                var_name not in self.state.substituted
                and var_name not in self.state.own_group_scoped
                and self.state.var_to_expr.get(var_name, source) != source
            ):
                raise UnsupportedSparqlError(
                    f"BIND target ?{var_name} is already bound by the surrounding pattern"
                )
            self.state.var_to_expr[var_name] = source
            if str(expr) in self.state.maybe_unbound:
                self.state.maybe_unbound.add(var_name)
            if str(expr) in self.state.date_shift_vars:
                self.state.date_shift_vars.add(var_name)
            return

        if var_name in self.state.var_to_expr:
            # SPARQL forbids re-binding a variable already in scope —
            # rdflib should have raised, but defend in case the algebra
            # was hand-built (e.g. via the algebra module directly).
            raise UnsupportedSparqlError(
                f"BIND target ?{var_name} is already bound by the surrounding pattern"
            )
        aql_expr = self._translate_expr(expr)
        # Mint a fresh AQL identifier rather than reusing the SPARQL
        # name verbatim — ``?type`` and similar AQL-reserved words would
        # otherwise blow up at execution. The ``bv_`` (bind variable)
        # prefix keeps it visually distinct from FOR-loop aliases
        # (``doc1``, ``doc2``…) in the rendered query.
        alias = self.builder.fresh_alias(prefix="bv")
        self.builder.let(alias, aql_expr)
        self.state.var_to_expr[var_name] = alias
        record_bind(self, var_name, alias, expr)
        if expression_variable_names(expr) & self.state.maybe_unbound:
            self.state.maybe_unbound.add(var_name)
        elif can_error(expr) or unbound_variables(expr, lambda name: name in self.state.var_to_expr):
            # Unbound where an input is, where the expression is an error the
            # AQL shows as null, or everywhere when it reads a variable nothing
            # in scope binds (§18.5): a later join on it must be compatible,
            # not by value. ``IF(?k = :c, ?k, 1/0)`` and ``BIND(?zz AS ?x)``
            # joined as bound found no match where unbound (#226).
            self.state.maybe_unbound.add(var_name)
            self.state.rarely_unbound.add(var_name)
        if self._is_date_valued(expr):
            self.state.date_shift_vars.add(var_name)

    def visit_AggregateJoin(self, node: Any) -> Any:
        return emit_aggregate_join(self, node)

    # ------------------------------------------------------------------
    # ORDER BY — list of OrderConditions, each with expr + direction
    # ------------------------------------------------------------------
    def visit_OrderBy(self, node: Any) -> Any:
        # Visit the inner pattern first so every variable referenced by
        # the order conditions is already bound in ``var_to_expr``. The
        # builder buffers SORT clauses separately from body clauses and
        # finalize() always renders them in the canonical body→SORT
        # →LIMIT→RETURN order, so we don't need to think about whether
        # rdflib placed OrderBy below Project (above LIMIT) or above
        # Project (below LIMIT).
        self.visit(node.p)
        conditions = list(getattr(node, "expr", []) or [])
        if not conditions:
            return
        for cond in conditions:
            inner = getattr(cond, "expr", None)
            if inner is None:
                raise UnsupportedSparqlError("ORDER BY condition is missing its expression")
            aql_expr = order_key(self, inner) or self._translate_expr(inner)
            if self._is_date_valued(inner):
                # A shifted date keeps its input's zone: sort by instant (#123).
                aql_expr = instant(self.builder, aql_expr)
            order = (getattr(cond, "order", None) or "ASC").upper()
            if order not in ("ASC", "DESC"):
                raise UnsupportedSparqlError(
                    f"ORDER BY direction {order!r} is not supported (expected ASC or DESC)"
                )
            self.builder.sort(aql_expr, descending=(order == "DESC"))

    # ------------------------------------------------------------------
    # JOIN — Join(p1, p2). Visit both sides; the BGP emitter's
    # already-bound-variable detection (in ``_emit_triple`` /
    # ``bind_subject``) turns shared variables into AQL equality
    # FILTERs, so the AQL plan ends up with one FOR per FOR-eligible
    # pattern and the cross-product gets pruned to the SPARQL join.
    # ------------------------------------------------------------------
    def visit_Join(self, node: Any) -> Any:
        # rdflib's algebra often pairs a Builtin_EXISTS / probe
        # subquery's inner pattern as ``Join(BGP[], BGP[triples])``
        # where the empty-BGP appears as p1. Per SPARQL 1.1 §18.5
        # the empty BGP is join's identity, but our ``visit_BGP``
        # has to manufacture a degenerate ``FOR _ IN [1]`` opener
        # when no other FOR has been emitted yet (otherwise an
        # empty WHERE / BIND-only query has nowhere to attach its
        # LETs and projection). Walking p2 first when p1 is the
        # empty BGP lets the non-empty side open its FOR first;
        # the empty BGP's visit then becomes a true no-op
        # (``has_for_clause()`` is true) and we keep the same
        # AQL shape as if the Join hadn't been there.
        p1, p2 = node.p1, node.p2
        if is_empty_bgp(p1) and not is_empty_bgp(p2):
            p1, p2 = p2, p1
        self.visit(p1)
        self.visit(p2)

    # ------------------------------------------------------------------
    # MINUS — Minus(p1, p2). Outer rows whose shared variables are
    # incompatible with every inner row are kept; matched ones drop.
    # Delegated to ``arango_sparql.translate.minus_exists`` for the
    # shared probe-and-FILTER recipe with EXISTS / NOT EXISTS.
    # PRD §6.6 Minus row.
    # ------------------------------------------------------------------
    def visit_Minus(self, node: Any) -> Any:
        emit_minus(self, node)

    # ------------------------------------------------------------------
    # UNION — Union(p1, p2). Bag-union of two pattern's binding sets.
    # Delegated to ``arango_sparql.translate.union_paths`` which
    # shares its two-phase emitter with AlternativePath. PRD §6.6.
    # ------------------------------------------------------------------
    def visit_Union(self, node: Any) -> Any:
        emit_union(self, node)

    # ------------------------------------------------------------------
    # GRAPH <iri> { … } / GRAPH ?g { … } — SPARQL 1.1 §8.3.
    # Push the named-graph term onto the binding state's
    # ``graph_scope`` stack, visit the inner pattern (which may open
    # any number of FORs), then pop. Each FOR opened while the stack
    # is non-empty consults :func:`.scan_scope.apply_graph_scope` to attach the
    # right filter or variable binding against the document's
    # ``<resolver.graph_field>`` attribute.
    # See ADR-0001 for the storage-model rationale.
    # ------------------------------------------------------------------
    def visit_Graph(self, node: Any) -> Any:
        term = node.term
        if not isinstance(term, URIRef | Variable):
            # SPARQL grammar permits constant IRIs and variables in
            # the GRAPH slot. rdflib will never hand us anything else
            # (literal / BNode in that slot is a parse error), but
            # guard explicitly so a future rdflib refactor surfaces
            # as a typed error rather than a silent miscompile.
            raise UnsupportedSparqlError(
                f"GRAPH term must be a URIRef or Variable, got "
                f"{type(term).__name__}; check the SPARQL grammar"
            )
        self.state.graph_scope.append(term)
        # A document read outside this scope is not reused inside it, nor one
        # read inside it outside (#119). One IRI is a document per graph
        # (ADR-0001): ``:s :name ?n . GRAPH :g { :s :name ?m }`` read ``?m``
        # from the default graph's copy, and a UNION arm under the GRAPH read
        # the outer copy. Hidden here, a subject keeps its value and is joined
        # on its IRI under this scope's filter; UNION arms, OPTIONAL bodies and
        # probes spawned inside copy what is visible.
        outer_docs, outer_consts = self.state.var_to_doc_alias, self.state.const_subject_alias
        outer_homes = self.state.outer_subject_homes
        self.state.outer_subject_homes = subject_homes(self)
        self.state.var_to_doc_alias, self.state.const_subject_alias = {}, {}
        graph_var = str(term) if isinstance(term, Variable) else None
        bound_before = graph_var is not None and graph_var in self.state.var_to_expr
        outer_unbound_on_entry = self.state.graph_vars_unbound_on_entry
        if graph_var is not None and not bound_before:
            self.state.graph_vars_unbound_on_entry = outer_unbound_on_entry | {graph_var}
        outer_open_on_entry = self.state.graph_vars_open_on_entry
        if graph_var is not None and bound_before and graph_var in self.state.maybe_unbound:
            self.state.graph_vars_open_on_entry = outer_open_on_entry | {graph_var}
        try:
            self.visit(node.p)
            if (
                graph_var is not None
                and not bound_before
                and (graph_var not in self.state.var_to_expr or graph_var in self.state.maybe_unbound)
            ):
                # The group is evaluated once per named graph (SPARQL 1.1
                # §18.6): a graph where an OPTIONAL body has no match still
                # gives a row, with ?g bound to it. ?g comes from the
                # documents a required pattern reads, and the translation
                # has no list of the named graphs to bind it from otherwise,
                # so it answered with ?g unbound or with the wrong rows (#195).
                refuse_graph_var_without_documents(graph_var)
        finally:
            # Pop in finally so an exception in the inner pattern
            # doesn't leave the scope stack corrupted for any
            # try/except higher up the call chain.
            self.state.graph_scope.pop()
            self.state.var_to_doc_alias, self.state.const_subject_alias = outer_docs, outer_consts
            self.state.outer_subject_homes = outer_homes
            self.state.graph_vars_unbound_on_entry = outer_unbound_on_entry
            self.state.graph_vars_open_on_entry = outer_open_on_entry

    # ------------------------------------------------------------------
    # ToMultiSet — SPARQL sub-SELECT and VALUES. Delegated to
    # ``arango_sparql.translate.subselect`` so this file stays under
    # the 1500-line cap from
    # ``.cursor/rules/modularity-and-structure.mdc``. See
    # :func:`emit_to_multiset` for the per-branch AQL shape.
    # PRD §6.6 ToMultiSet row.
    # ------------------------------------------------------------------
    def visit_ToMultiSet(self, node: Any) -> Any:
        emit_to_multiset(self, node)

    # ------------------------------------------------------------------
    # BGP — the heart of every SELECT
    # ------------------------------------------------------------------
    def visit_BGP(self, node: Any) -> Any:
        triples = list(getattr(node, "triples", []) or [])
        # A registered predicate, list cells included, is taken out before
        # blank nodes become variables; its entity's type pattern then opens
        # the loop the handler shapes (:mod:`.predicates`).
        calls: list[PredicateCall] = []
        if self.resolver.predicates:
            triples, calls = extract_predicate_calls(triples, self.resolver.predicates)
        for call in calls:
            name = str(call.entity)
            if name in self.state.var_to_expr or name in self.state.pending_calls:
                raise call.refuse(
                    f"?{name} must be opened by a type pattern in this group, not bound before it, "
                    "and take one registered predicate"
                )
            self.state.pending_calls[name] = call
        try:
            self._emit_bgp(triples, first={str(c.entity) for c in calls})
            for call in calls:
                if str(call.entity) in self.state.pending_calls:
                    raise call.refuse(
                        f"needs ?{call.entity}'s class in the same group: add `?{call.entity} a <Class>` "
                        "for a class stored in its own collection (not inside OPTIONAL, EXISTS or MINUS)"
                    )
        finally:
            for call in calls:
                self.state.pending_calls.pop(str(call.entity), None)

    def _emit_bgp(self, triples: list[Any], *, first: frozenset[str] | set[str] = frozenset()) -> None:

        # SPARQL §17.4.1.10 / §18.5: a blank node in a query
        # pattern is an *existential variable scoped to the BGP*.
        # rdflib does not auto-substitute these — they survive
        # into the algebra as ``BNode`` terms in the subject /
        # object slot. Treat each unique BNode label within this
        # BGP as a freshly-minted internal Variable so the
        # downstream emitters see the standard variable
        # machinery (anchor a FOR, bind into ``var_to_expr``,
        # equality-join when the same label appears twice).
        #
        # Scope is per-BGP: if the same ``_:b0`` label appears
        # in a sibling BGP (e.g. another arm of UNION), each BGP
        # gets its own substitution — that's what
        # ``_bn_<bgp_counter>_<label>`` encodes. The
        # underscore-sigil naming follows the same convention as
        # property-path intermediate variables (``_path_<n>``),
        # so user-supplied SPARQL variable names can't collide.
        if triples:
            triples = self._substitute_bnode_existentials(triples)

        if not triples:
            # SPARQL 1.1 §18.5: the empty BGP is the *identity* for
            # join — it produces a single solution mapping with no
            # bindings. AQL has no native concept of an "empty
            # iteration"; every FILTER / LET / RETURN must attach to
            # at least one FOR.
            #
            # Two cases to honour the empty-BGP semantic correctly:
            #
            # * If no FOR has been emitted yet, this empty BGP is
            #   the *whole pattern* (or at least the only
            #   binding-producing side seen so far). Open a
            #   degenerate FOR over ``[1]`` so downstream Extend /
            #   Filter / Project clauses have somewhere to attach.
            # * Otherwise a sibling pattern (Join's other arm,
            #   the outer pattern when this BGP is under MINUS /
            #   EXISTS, etc.) has already opened a FOR. The empty
            #   BGP is join's identity in that case — emit
            #   nothing, since adding a degenerate ``FOR x IN [1]``
            #   would Cartesian-product against the existing FORs
            #   and inflate the AQL plan (correct results, but
            #   wasted work and visible regressions in the pinned
            #   AQL of MINUS / EXISTS / Union goldens).
            #
            # Concretely, this unblocks ``BIND(<expr> AS ?x)``-only
            # and ``SELECT (<expr> AS ?x) WHERE { }`` shapes where
            # the projection consists entirely of constant or
            # BIND-derived expressions with no triple matching, while
            # staying a no-op when an empty BGP appears under a Join,
            # MINUS, EXISTS, or Union arm with a non-empty sibling.
            if not self.builder.has_for_clause():
                empty_alias = self.builder.fresh_alias(prefix="empty")
                self.builder.for_inline(empty_alias, "[1]")
            return

        # Order matters twice over. Routing: a type pattern (``?s a
        # :Person``) carries the strongest hint about which physical
        # collection ``?s`` lives in, so it must come before the property
        # triples of an otherwise-unbound ``?s``. Cost: each triple becomes
        # a nested FOR, so a triple whose subject is already known (a
        # constant, an outer binding, an earlier triple's object) should
        # come before one that scans a whole predicate — LDBC IS1 went from
        # a 327 k-row scan to an index lookup per step. ``_order_bgp`` does
        # both; a BGP is a conjunction, so the order never changes answers.
        bound = set(self.state.var_to_expr) | set(self.state.var_to_doc_alias)
        # A relationship node (D8) is bound by its entry triple
        # (``?p :knows ?k``); its exit and attribute triples wait for it.
        entries: dict[str, set[str]] = {}
        for _s, p, o in triples:
            if isinstance(o, Variable) and isinstance(p, URIRef) and self.resolver.is_reified_entry(p):
                entries.setdefault(str(o), set()).add(str(p))
        exits = {str(p) for _s, p, _o in triples if isinstance(p, URIRef) and self.resolver.is_edge_exit(p)}
        outer_entries, self.state.bgp_entries = self.state.bgp_entries, entries
        outer_checks, self.state.pending_copy_checks = self.state.pending_copy_checks, []
        # A subject's type patterns, for a walk into its class (rank 2).
        types: dict[str, list[tuple[Any, Any, Any]]] = {}
        for t in triples:
            if isinstance(t[0], Variable) and t[1] == RDF.type and isinstance(t[2], URIRef):
                types.setdefault(str(t[0]), []).append(t)
        absorbed: list[tuple[Any, Any, Any]] = []
        try:
            # A registered predicate's entity opens first: its loop may carry
            # a SORT / LIMIT that must count the entity's own matches. Its
            # type patterns are emitted before the rest, so the entity is
            # bound by then and no walk into its class takes them.
            leading = order_bgp(
                [t for t in triples if t[1] == RDF.type and str(t[0]) in first], bound, set(entries), exits
            )
            for triple in leading:
                self._emit_triple(triple)
            bound |= {str(term) for t in leading for term in t if isinstance(term, Variable)}
            for triple in iter_bgp_order(
                [t for t in triples if t not in leading],
                bound,
                set(entries),
                exits,
                lambda t: class_walk(self, t, types, absorbed) is not None,
            ):
                if triple in absorbed:
                    absorbed.remove(triple)  # its walk applied it
                    continue
                type_triple = class_walk(self, triple, types, absorbed)
                if type_triple is not None:
                    walk_back_into_class(self, triple, type_triple)
                    absorbed.append(type_triple)
                    continue
                self._emit_triple(triple)
            drop_repeated_copies(self)
        finally:
            self.state.bgp_entries = outer_entries
            self.state.pending_copy_checks = outer_checks

    # ------------------------------------------------------------------
    # Internal: property-path intermediate-variable minting
    # ------------------------------------------------------------------
    def _substitute_bnode_existentials(
        self, triples: list[tuple[Any, Any, Any]]
    ) -> list[tuple[Any, Any, Any]]:
        """Replace every ``BNode`` term in *triples* with a freshly-
        minted internal ``Variable`` per the SPARQL §17.4.1.10 /
        §18.5 rule that blank nodes in query patterns are
        existentially-quantified variables scoped to the BGP.

        Scope is THIS BGP only — each call gets its own
        ``label → Variable`` mapping. The same ``_:b0`` label
        appearing across two triples of the same BGP maps to the
        ONE fresh variable (so the implicit join fires); the same
        label appearing in a sibling BGP gets a different fresh
        variable (so cross-BGP joins do NOT fire).

        The sigil ``_bn_<bgp_id>_<label>`` is private by
        construction — user SPARQL variable names can't legally
        start with ``_bn_`` and the BGP counter advances per
        call so a label that appears in two BGPs gets two
        distinct internal names.

        Predicate-position BNodes are deliberately left alone:
        they're invalid SPARQL syntactically (rdflib's parser
        rejects them) and we'd rather surface that as a
        downstream "predicate type unsupported" error than
        silently rewrite to a variable predicate.
        """
        self.state.counters.bgp += 1
        bgp_id = self.state.counters.bgp
        label_to_var: dict[str, Variable] = {}

        def _convert(term: Any) -> Any:
            if not isinstance(term, BNode):
                return term
            label = str(term)
            if label not in label_to_var:
                label_to_var[label] = Variable(f"_bn_{bgp_id}_{label}")
            return label_to_var[label]

        out: list[tuple[Any, Any, Any]] = []
        for s, p, o in triples:
            # Only subject + object slots get the substitution;
            # predicate-position BNodes fall through to the
            # downstream "unsupported predicate" error path.
            new_s = _convert(s)
            new_o = _convert(o)
            out.append((new_s, p, new_o))
        return out

    def _fresh_path_var(self) -> Variable:
        """Mint a fresh ``Variable`` for property-path intermediate joins.

        Called from :func:`arango_sparql.translate.paths._emit_sequence_path`
        when desugaring ``?s :p1/:p2/.../:pN ?o`` — every inner join
        point gets one of these (N-1 per sequence). The sigil prefix
        ``_path_`` is private by construction: the existing visitor
        never minted underscore-prefixed variables before property
        paths landed, and user SPARQL variables in the projection are
        captured from the pre-translation parsed query (so an
        ``?_path_3`` typed by a user would still be visible there and
        never collide with what we generate here).
        """

        self.state.counters.path += 1
        return Variable(f"_path_{self.state.counters.path}")

    # ------------------------------------------------------------------
    # Internal: triple-pattern emission
    # ------------------------------------------------------------------
    def _emit_triple(self, triple: tuple[Any, Any, Any]) -> None:
        s, p, o = triple

        # Case 0 — property paths (SequencePath / InvPath / ...). Dispatch
        # to the dedicated path expander module, which recursively desugars
        # the path and re-enters this method for each sub-fragment. Done
        # BEFORE Case 1 (rdf:type) because rdflib's ``Path`` instances are
        # NOT URIRef subclasses (verified at module-import time), so a
        # path predicate cleanly skips Case 1 — but doing the check first
        # makes the dispatch order explicit and immune to a future rdflib
        # refactor that might change the type relationship.
        if isinstance(p, Path):
            emit_path_triple(self, s, p, o)
            return

        # Case 1 — type pattern: ``?s a :Person`` (or ``<uri> a :Person``).
        # Mirrors PGTTranslator.isTypePattern in pgt-translator.js: open a
        # FOR over the class's physical collection and bind ?s to <alias>._uri.
        # RPT-style classes branch into the triple-store reader (PRD §6.6).
        if isinstance(p, URIRef) and p == RDF.type and isinstance(o, URIRef):
            resolved = self.resolver.resolve_class(o)
            if resolved.style == "RPT":
                refuse_generated_iri_on_triples(o, resolved.collection, role="class")
                emit_rpt_type_pattern(self, s, o, resolved)
                return
            if resolved.style == "UNION":
                # A supertype (arango-query-core's UNION style): every member
                # class, read from each member collection (plan D9).
                members = list(self.resolver.supertype_members(o))
                if any(m.style == "RPT" for m in members):
                    raise UnsupportedSparqlError(
                        f"supertype {str(o)!r} has members stored as RDF triples (RPT); "
                        f"reading a supertype from the triples table is not supported"
                    )
                open_classes(self, s, members, f"supertype {str(o)!r}")
                return
            call = self.state.pending_calls.pop(str(s), None) if isinstance(s, Variable) else None
            if call is not None:
                alias, plan = open_predicate_loop(self, call, resolved)
            else:
                alias, plan = open_collection(self, resolved.collection, resolved=resolved), None
            if resolved.type_field and resolved.type_value:
                # Hybrid (multi-class) collection: the mapper emits a
                # discriminator field; gate the FOR with it so we don't
                # bleed unrelated documents into the result set.
                bind = self.builder.bind(
                    resolved.type_value,
                    hint=resolved.type_field if is_aql_identifier(resolved.type_field) else None,
                )
                self.builder.filter_raw(
                    type_predicate(alias, resolved.type_field, bind, is_array=resolved.type_field_is_array)
                )
            enforce_tenant_scope(self, alias, resolved)
            if isinstance(s, URIRef):
                # A constant subject is one document, not the whole class:
                # without this FILTER ``<x> a :C`` matched every member of
                # :C (one row each) instead of x alone.
                previous = self.state.const_subject_alias.get(str(s))
                if previous is not None:
                    self.builder.filter_raw(subject_matches_value(alias, subject_ref(previous)))
                else:
                    uri_bind = self.builder.bind(str(s), hint="uri")
                    self.builder.filter_raw(subject_matches(alias, uri_bind))
                    self.state.const_subject_alias[str(s)] = alias
                return
            bind_subject(self, s, alias)
            if call is not None and plan is not None:
                finish_predicate_loop(self, call, plan)
            return

        # Case 2 — predicate is a fixed IRI (the common ``?s :name ?n`` shape).
        if isinstance(p, URIRef):
            # RPT subjects route through the triple-store reader. We
            # check ``var_to_rpt_class`` BEFORE resolving the property
            # because RPT property triples don't open a per-property
            # FOR — every read is from the same triples table — and
            # we don't want to materialise an UNMAPPED-IRI warning
            # for predicates that exist only as triple-store
            # ``predicate`` column values.
            if routes_to_triples(self, s):
                emit_rpt_property_triple(self, s, p, o, triple)
                return
            # A subject the query never placed, in a mapping with several
            # stores, is read where its triples can be (#191): one triples
            # table through the reader above, anything else (documents, or
            # several stores) through the routed reader. A route always
            # returns here; ``None`` leaves the triple to the readers below.
            route = route_subject(self, s, p)
            if route is not None:
                if route.one_table is not None:
                    emit_rpt_property_triple(self, s, p, o, triple, rpt_class=route.one_table)
                else:
                    emit_routed_triple(self, route, s, p, o, triple)
                return
            prop = self.resolver.resolve_property(p)
            if prop.edge_target_of:
                emit_edge_exit(self, s, prop, o)
                return
            if prop.is_object_property:
                emit_edge_triple(self, s, prop, o, triple)
                return
            alias = ensure_subject_alias(self, s, prop)
            if emit_attribute_across_copies(self, alias, prop, o, triple):
                return
            if alias not in self.state.copy_members:
                # A union row reading its own document has a row per copy
                # that can hold the attribute (:func:`.copies.read_from_own_copy`):
                # reading another copy here too would repeat its value.
                alias = attribute_source(self, alias, prop)
            attr_path = read_property(self, alias, prop)
            if isinstance(o, Variable):
                # Predicate-existence filter (SPARQL 1.1 §18.5): a
                # required BGP triple ``?s :p ?o`` only matches when
                # the triple ``(s, p, o)`` actually exists in the
                # graph. In our flattened doc model that means the
                # attribute ``alias.<prop.attribute>`` must be present
                # on the document — otherwise the subject contributes
                # zero solutions and must be excluded from the result.
                # ``HAS(alias, "attr")`` distinguishes "missing" from
                # "explicit JSON null" cleanly, mirroring the legacy
                # ``pgt-translator.js#L598`` HAS()-guarded property
                # access. OPTIONAL doesn't enter here — ``visit_LeftJoin``
                # has its own emission path that bypasses ``_emit_triple``
                # so optional bindings still get the SPARQL-spec "leave
                # unbound when missing" semantics. A nested value (issue
                # #72) checks the same path the read above uses, level by
                # level; a non-identifier name travels as a bind variable.
                self.builder.filter_raw(stored_exists(self.builder, alias, prop))
                existing = self.state.var_to_expr.get(str(o))
                fan_out = self.resolver.fans_out(prop)
                if existing is None:
                    if fan_out:
                        # RDF multi-valued semantics: a list-valued
                        # attribute is N triples, so ``?o`` must bind
                        # once per element. Scalars wrap into a
                        # one-element list so the loop is uniform
                        # (see SchemaResolver.fan_out_list_values, and
                        # ResolvedProperty.multi_valued for one attribute).
                        value_alias = self.builder.fresh_alias(prefix="lv")
                        self.builder.for_inline(value_alias, fan_out_source(self, attr_path))
                        record_var_expr(self, o, value_alias)
                    else:
                        record_var_expr(self, o, attr_path)
                elif existing != attr_path and str(o) in self.state.maybe_unbound:
                    # An earlier OPTIONAL can leave the variable unbound, and
                    # an unbound variable matches any value (§18.3, #193):
                    # every value read joins where it is null, the equal one
                    # where it is bound, and the variable takes the value read
                    # (one per element of a multi-valued attribute).
                    read = attr_path
                    if fan_out:
                        read = self.builder.fresh_alias(prefix="lv")
                        self.builder.for_inline(read, fan_out_source(self, attr_path))
                        join_maybe_unbound(self, str(o), existing, read, f"{read} == {existing}")
                    elif str(o) not in self.state.rarely_unbound or stored_point(alias, prop) is not None:
                        join_maybe_unbound(self, str(o), existing, read, f"{read} == {existing}")
                    else:
                        # A computed value, null only where it errors: split
                        # the document scan, as for a subject, so the bound
                        # value keeps an attribute index (``?t :age ?b`` with
                        # ``?b`` from ``?a + 1`` went from 0.19 s to 2.8 s with
                        # the FILTER; review of #236). Not for an OPTIONAL or
                        # VALUES value: often null, its split cost 9-170x.
                        field_path = prop.field_path
                        join_maybe_unbound(
                            self,
                            str(o),
                            existing,
                            read,
                            lambda doc: f"{attribute_path_ref(doc, field_path)} == {existing}",
                            alias=alias,
                            attribute=True,
                        )
                elif existing != attr_path:
                    # The variable is already bound by an earlier
                    # triple to a different AQL expression — turn the
                    # implicit SPARQL join into an explicit AQL
                    # equality FILTER so the cross-product gets pruned.
                    # This is what makes multi-subject BGPs and ``Join``
                    # nodes correct: without the FILTER the engine
                    # would happily return the full Cartesian product.
                    # Under fan-out semantics the join is a membership
                    # test: the bound value must be ONE OF the
                    # attribute's values.
                    self.builder.filter_raw(value_match_expr(self, attr_path, existing, fan_out=fan_out))
                # else: the same expression is already bound — the
                # triple just re-states what we already knew, no-op.
            elif isinstance(o, (Literal, URIRef)):
                bind = self.builder.bind(
                    term_to_python(o),
                    # The hint only decorates the placeholder name; skip it
                    # for a name that is not an identifier (it used to raise).
                    hint=prop.field_name if is_aql_identifier(prop.field_name) else None,
                )
                if self.resolver.fans_out(prop):
                    self.builder.filter_raw(value_match_expr(self, attr_path, bind, fan_out=True))
                else:
                    self.builder.filter_eq(attr_path, bind)
            else:
                raise UnsupportedSparqlError(
                    f"object term type {type(o).__name__!r} is not supported in triple {triple!r}"
                )
            return

        # Case 3 — variable predicate (``?s ?p ?o``). Delegated to
        # ``arango_sparql.translate.variable_predicates`` so this
        # file stays under the 1500-line cap from
        # ``.cursor/rules/modularity-and-structure.mdc``. The emitter
        # dispatches on the SUBJECT's binding state (RPT vs PG / LPG
        # / default-collection); see :func:`emit_variable_predicate_triple`
        # for the per-branch AQL shape + the W3C-spec carve-out.
        # Legacy reference: ``references/arango-sparql/src/lib/
        # pgt-translator.js`` lines 244-261, which hard-coded a
        # four-collection UNION rather than driving the fan-out off
        # the resolver. See PRD §6.6 Variable-predicates row.
        if isinstance(p, Variable):
            emit_variable_predicate_triple(self, s, p, o, triple)
            return

        raise UnsupportedSparqlError(
            f"unsupported triple shape: subject={type(s).__name__}, "
            f"predicate={type(p).__name__}, object={type(o).__name__}"
        )

    # ------------------------------------------------------------------
    # FILTER expression translation
    # ------------------------------------------------------------------
    # SPARQL → AQL operator map for RelationalExpression. SPARQL uses
    # ``=`` / ``!=`` for equality; AQL needs ``==`` / ``!=``.
    _RELATIONAL_OP_MAP = {
        "=": "==",
        "!=": "!=",
        "<": "<",
        "<=": "<=",
        ">": ">",
        ">=": ">=",
    }

    def _value_of(self, name: str, expr: str) -> str:
        """*expr*, the AQL bound to ``?name``, read as a value: unboxed where
        a boxed ``VALUES`` constant can be in it (:mod:`.term_boxes`, #233).
        A join compares ``var_to_expr`` itself, so a box still keeps its term
        apart there."""
        if name not in self.state.term_plan.boxed_vars:
            return expr
        return unbox(expr, self._box_tag)

    def _box_tag(self) -> str:
        """This scope's bind placeholder for :data:`.term_boxes.BOX_TAG`."""
        if self.state.box_tag_placeholder is None:
            self.state.box_tag_placeholder = self.builder.bind(BOX_TAG, hint="term_box")
        return self.state.box_tag_placeholder

    def _translate_expr(self, expr: Any) -> str:
        """Translate a SPARQL Algebra expression node to an AQL expression
        string.

        Returns a parenthesized expression suitable for use in a
        ``FILTER`` clause. Every literal goes through
        :meth:`AqlQueryBuilder.bind` so AQL never sees inlined values.
        Mirrors the legacy ``filter-translator.js``'s
        ``translateFilterExpression`` / ``translateFilterTerm`` /
        ``translateFilterFunction`` switch.
        """
        named = self._named_operands.get(id(expr))
        if named is not None:
            # An argument a strict builtin already named (:meth:`_strict_call`).
            return named
        in_scope = self.state.var_to_expr.__contains__
        if not isinstance(expr, Variable) and certainly_error(expr, in_scope):
            # Needs the value of a variable nothing binds: an error in every
            # solution, which ``null`` stands for as a whole (#125).
            for unbound in unbound_variables(expr, in_scope):
                self._warn_unbound_variable(unbound)
            return "null"
        # ----- Leaf terms -------------------------------------------------
        if isinstance(expr, Variable):
            mapped = self.state.var_to_expr.get(str(expr))
            if mapped is None:
                # SPARQL §17.2.1: a variable referenced in an expression
                # but not bound by the surrounding pattern evaluates to
                # the spec's "error" value, and the SURROUNDING OPERATOR
                # decides what to do with the error:
                #
                #   * ``FILTER(expr)`` — row is excluded (§18.5).
                #   * ``BIND(expr AS ?v)`` — row is kept, ``?v`` is left
                #     unbound on this row (§18.6).
                #   * ``NOT_NULL(a, b, …)`` — skip to the next argument
                #     (§17.4.1.3).
                #   * Most other builtins (DATATYPE, arithmetic, …) —
                #     propagate the error so the enclosing assignment
                #     leaves its target unbound.
                #
                # AQL's ``null`` does NOT propagate as SPARQL's error does
                # (``null != X`` is true, ``null + 1`` is 1, ``CONCAT(null,
                # "x")`` is ``"x"``), so an expression that needs this
                # variable's value is emitted as ``null`` as a whole before
                # it gets here (:mod:`expression_errors`, #125). What
                # reaches this point is read by an error-tolerant operator:
                # ``NOT_NULL(null, x)`` → ``x``, ``BOUND``, ``FILTER null``.
                #
                # A SPARQL typo (``?nove`` vs ``?nova``) presents
                # identically to a deliberate use of an OPTIONAL-bound
                # variable, so we surface a ``W_UNBOUND_VARIABLE_IN_EXPR``
                # warning on the builder. The translation harness and
                # ops UI both render warnings, giving operators the
                # disambiguation a silent ``null`` would deny them.
                # The translation itself does NOT raise — that would
                # block W3C-conformant queries like
                # ``NOT_NULL(?z, -3)`` from translating.
                self._warn_unbound_variable(str(expr))
                return "null"
            return self._value_of(str(expr), mapped)
        if isinstance(expr, URIRef):
            return self.builder.bind(str(expr), hint="uri")
        if isinstance(expr, Literal):
            return self.builder.bind(term_to_python(expr))

        name = getattr(expr, "name", None)
        if name is None:
            raise UnsupportedSparqlError(f"FILTER expression has no .name attribute: {type(expr).__name__}")

        # ----- Boolean composition ---------------------------------------
        if name in ("ConditionalAndExpression", "ConditionalOrExpression"):
            is_and = name == "ConditionalAndExpression"
            operands = [expr.expr, *expr.other]
            # An operand that is certainly an error (it needs an unbound
            # variable's value) decides nothing by itself: ``error && X`` is
            # false when X is, else an error; ``error || X`` is true when X
            # is, else an error (SPARQL 1.1 §17.2). Its AQL ``null`` would
            # make ``null && false`` null (review of #140).
            errors = [o for o in operands if certainly_error(o, in_scope)]
            kept = [o for o in operands if not any(o is e for e in errors)]
            parts = [self._translate_expr(o) for o in kept]
            nullable = [self._can_be_null(o) for o in kept]
            if any(nullable):
                # An operand null in some rows: SPARQL's rules, with each
                # certain error as a null operand (#238).
                parts += ["null"] * len(errors)
                nullable += [True] * len(errors)
                return three_valued.connective(self.builder, parts, nullable, is_and)
            joined = "(" + (" && " if is_and else " || ").join(parts) + ")"
            if not errors:
                return joined
            return f"({joined} ? null : false)" if is_and else f"({joined} ? true : null)"

        # ----- Unary -----------------------------------------------------
        if name == "UnaryNot":
            return three_valued.negate(
                self.builder, self._translate_expr(expr.expr), self._can_be_null(expr.expr)
            )
        if name == "UnaryMinus":
            inner = self._translate_expr(expr.expr)
            alias = self.builder.fresh_alias(prefix="num")
            # ArangoDB 3.12 rejects ``-@value`` with ERR 1552. The
            # one-row subquery also enforces SPARQL's numeric operand
            # contract instead of allowing AQL to coerce strings.
            return f"(FOR {alias} IN [{inner}] RETURN IS_NUMBER({alias}) ? (0 - {alias}) : null)[0]"
        if name == "UnaryPlus":
            inner = self._translate_expr(expr.expr)
            alias = self.builder.fresh_alias(prefix="num")
            return f"(FOR {alias} IN [{inner}] RETURN IS_NUMBER({alias}) ? {alias} : null)[0]"

        # ----- Relational ------------------------------------------------
        if name == "RelationalExpression":
            # Decided on the terms its operands can be, where it can be (#233, phase 3).
            decided = emit_comparison(self, expr)
            if decided is not None:
                return decided
            op = expr.op
            if op in self._RELATIONAL_OP_MAP:
                left = self._translate_expr(expr.expr)
                right = self._translate_expr(expr.other)
                shifted = (self._is_date_valued(expr.expr), self._is_date_valued(expr.other))
                if any(shifted):
                    # ``date ± duration`` is a date in its operand's form: compare
                    # instants, not strings (#123).
                    return compare_instants(
                        self.builder,
                        left,
                        right,
                        self._RELATIONAL_OP_MAP[op],
                        shifted=shifted,
                        not_a_date=(_is_non_date_literal(expr.expr), _is_non_date_literal(expr.other)),
                    )
                return three_valued.compare(
                    self.builder,
                    left,
                    self._RELATIONAL_OP_MAP[op],
                    right,
                    (self._can_be_null(expr.expr), self._can_be_null(expr.other)),
                )
            if op in ("IN", "NOT IN"):
                left = self._translate_expr(expr.expr)
                # ``other`` for IN/NOT IN is normally a Python list of
                # expressions to test against. BUT rdflib represents an
                # EMPTY list (``?x IN ()`` / ``?x NOT IN ()``) as the
                # ``rdf:nil`` URIRef rather than ``[]`` — and since
                # ``URIRef`` is a ``str`` subclass, naively iterating it
                # would walk the IRI's characters and crash downstream
                # with "FILTER expression has no .name attribute: str"
                # (W3C ``functions/notin01``). Normalise nil → empty
                # list so the membership test degenerates correctly:
                # ``x IN []`` is always false, ``x NOT IN []`` always
                # true — exactly SPARQL 1.1 §17.4.1.9's contract for the
                # empty-set case.
                raw_items = expr.other
                if isinstance(raw_items, URIRef) and raw_items == RDF.nil:
                    raw_items = []
                items = [self._translate_expr(item) for item in raw_items]
                return three_valued.membership(
                    self.builder,
                    left,
                    items,
                    op == "NOT IN",
                    (self._can_be_null(expr.expr), [self._can_be_null(item) for item in raw_items]),
                )
            raise UnsupportedSparqlError(f"unsupported relational operator in FILTER: {op!r}")

        # ----- Arithmetic ------------------------------------------------
        if name == "AdditiveExpression":
            return self._chain_binary(expr.expr, expr.op, expr.other)
        if name == "MultiplicativeExpression":
            return self._chain_binary(expr.expr, expr.op, expr.other)

        # ----- SPARQL builtins -------------------------------------------
        # The full Builtin_* dispatch table lives in
        # :mod:`arango_sparql.translate.filter_builtins` so this module
        # stays under the 1500-line modularity cap. Non-builtin
        # expression nodes (relational / arithmetic / unary / boolean
        # composition above) recurse back here.
        if name.startswith("Builtin_"):
            return self._strict_call(expr, translate_builtin)

        # ----- Function call (XSD constructor casts, etc.) ---------------
        # rdflib emits a ``Function`` node for IRI-named function calls
        # such as the XSD constructor casts ``xsd:double(?x)`` /
        # ``xsd:integer(?x)`` (SPARQL 1.1 §17.5). Delegated to
        # :mod:`filter_builtins` so this over-cap module doesn't grow.
        if name == "Function":
            return self._strict_call(expr, translate_function)

        raise UnsupportedSparqlError(
            f"FILTER expression node {name!r} is not yet supported (see "
            f"references/arango-sparql/src/lib/filter-translator.js for the "
            f"legacy implementation)"
        )

    def _strict_call(self, expr: Any, emit: Callable[[AlgebraVisitor, Any], str]) -> str:
        """A builtin or cast that is null when an argument that can be null is (#255).

        SPARQL's builtins (all but BOUND, COALESCE, IF and EXISTS) and XSD
        casts are an error when an argument is, where AQL's functions read
        ``null`` as a value: ``LOWER(null)`` is ``""``, ``TO_NUMBER(null)`` 0.
        """
        if expr.name in three_valued.NOT_STRICT:
            return emit(self, expr)
        nodes = [o for o in operands(expr) if self._can_be_null(o)]
        if not nodes:
            return emit(self, expr)
        nullable = [self._translate_expr(o) for o in nodes]

        def emit_named(named: dict[int, str]) -> str:
            saved = self._named_operands
            self._named_operands = {**saved, **named}
            try:
                return emit(self, expr)
            finally:
                self._named_operands = saved

        return three_valued.strict_call(self.builder, nullable, emit_named, nodes)

    def _can_be_null(self, expr: Any) -> bool:
        """Whether *expr*'s AQL can be ``null`` in some row (#238): it reads a
        variable unbound in some rows, or one nothing binds (emitted as null)."""
        state = self.state
        return can_be_null(expr, lambda name: name in state.maybe_unbound or name not in state.var_to_expr)

    def _chain_binary(self, head: Any, ops: list[str], tail: list[Any]) -> str:
        """Render an AdditiveExpression or MultiplicativeExpression.

        rdflib stores these with ``.expr`` (head), ``.op`` (a list of
        operator strings parallel to ``.other``), and ``.other`` (a list
        of subsequent operands). E.g. ``?a + 1 - 2`` becomes
        ``head=?a, ops=['+', '-'], tail=[1, 2]``.
        """
        pairs = list(zip(ops, tail, strict=True))
        if pairs and pairs[0][0] == "+" and is_duration_literal(head):
            # ``duration + date`` is ``date + duration`` (addition commutes).
            result = self._date_shift("+", self._translate_expr(pairs[0][1]), head)
            pairs = pairs[1:]
        else:
            result = self._translate_expr(head)
        for op, operand in pairs:
            if op in ("+", "-") and is_duration_literal(operand):
                result = self._date_shift(op, result, operand)
                continue
            right = self._translate_expr(operand)
            left_alias = self.builder.fresh_alias(prefix="num")
            right_alias = self.builder.fresh_alias(prefix="num")
            result = (
                f"(FOR {left_alias} IN [{result}] "
                f"FOR {right_alias} IN [{right}] "
                f"RETURN IS_NUMBER({left_alias}) && IS_NUMBER({right_alias}) "
                f"? ({left_alias} {op} {right_alias}) : null)[0]"
            )
        return result

    def _warn_unbound_variable(self, name: str) -> None:
        """``W_UNBOUND_VARIABLE_IN_EXPR``: *name* is read but never bound."""
        self.builder.warn(
            code="W_UNBOUND_VARIABLE_IN_EXPR",
            message=(
                f"variable ?{name} is referenced in an expression "
                f"but never bound by the surrounding pattern; per "
                f"SPARQL §17.2.1 this evaluates to an 'error' value "
                f"(emitted as AQL ``null``, which the surrounding "
                f"FILTER / BIND / COALESCE / arithmetic handles "
                f"per its own null-propagation rules)"
            ),
            variable=name,
        )

    def _is_date_valued(self, node: Any) -> bool:
        """Whether *node* is ``date ± duration``, or a variable bound to one."""
        if isinstance(node, Variable):
            return str(node) in self.state.date_shift_vars
        return is_date_shift(node)

    def _date_shift(self, op: str, date_expr: str, duration: Literal) -> str:
        """``date ± duration``, as XPath adds them (:func:`date_shift`)."""
        return date_shift(self.builder, op, date_expr, duration)

    # ------------------------------------------------------------------
    # Internal: projection / RETURN
    # ------------------------------------------------------------------
    def _emit_projection(self) -> None:
        if not self.state.projection_vars:
            # ``SELECT *`` lands here with an empty PV — fall back to
            # every *user-visible* variable we bound during BGP traversal
            # so the query still produces a useful result. Order is
            # insertion order of var_to_expr to keep the output stable.
            #
            # Internal sigils must stay out of the star-projection:
            # ``_path_<n>`` (property-path SequencePath join points) and
            # ``_bn_<bgp>_<label>`` (BGP-scoped blank-node existentials)
            # are machinery the user cannot reference. Emitting them
            # would make ``SELECT *`` diverge from SPARQL 1.1 §18.2.4
            # (project only in-scope variables) — see ``paths.py`` and
            # the matching strip in ``union_paths.py``.
            keys = [
                name
                for name in self.state.var_to_expr
                if not name.startswith("_path_") and not name.startswith("_bn_")
            ]
        else:
            keys = [str(v) for v in self.state.projection_vars]
        # Caller-requested extras (canonical-key vars from the
        # federation entry point) append after the query's own list so
        # the partition's declared column order is preserved.
        for extra in self.extra_projection or ():
            name = extra.lstrip("?")
            if name not in keys:
                keys.append(name)
        mapping: list[tuple[str, str]] = []
        for key in keys:
            expr = self.state.var_to_expr.get(key)
            if expr is None:
                raise AqlEmitError(
                    f"projection variable ?{key} was never bound by the BGP; "
                    f"the SPARQL query selects a variable that doesn't appear "
                    f"in WHERE."
                )
            mapping.append((key, expr))
        # The query's own result is unboxed (#233); a child's rows keep their
        # boxes for the joins its parent makes on them.
        unwrap: dict[str, Callable[[str], str]] = {}
        if self.unbox_results:
            unwrap = {
                key: functools.partial(self._value_of, key)
                for key, _ in mapping
                if key in self.state.term_plan.boxed_vars
            }
        self.builder.return_object(mapping, distinct=self.state.distinct, unwrap=unwrap)


_DATE_TYPES = frozenset({str(XSD.date), str(XSD.dateTime)})


def _is_non_date_literal(term: Any) -> bool:
    """A literal the query writes with a type other than xsd:date /
    xsd:dateTime (a plain string, a number): never a date's equal."""
    return isinstance(term, Literal) and str(term.datatype or XSD.string) not in _DATE_TYPES
