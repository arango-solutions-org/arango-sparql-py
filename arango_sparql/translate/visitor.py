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

import datetime
import decimal
import functools
import logging
from collections.abc import Callable, Collection, Iterator
from dataclasses import dataclass, field
from typing import Any

from rdflib import RDF, XSD, BNode, Literal, URIRef, Variable
from rdflib.paths import Path

from ..errors import (
    AqlEmitError,
    CrossTenantJoinError,
    SchemaResolutionError,
    UnsupportedSparqlError,
)
from . import three_valued
from .builder import (
    AqlQueryBuilder,
    attribute_path_ref,
    attribute_ref,
    indent_aql,
    is_aql_identifier,
    subject_in,
    subject_matches,
    subject_matches_value,
    subject_ref,
    triple_object_is_iri,
    triple_object_ref,
    type_predicate,
)
from .copies import CopyRow, copies_interchangeable, drop_repeated_copies, emit_attribute_across_copies
from .date_arithmetic import compare_instants, date_shift, instant, is_date_shift, is_duration_literal
from .expression_errors import can_be_null, can_error, certainly_error, operands, unbound_variables
from .filter_builtins import translate_builtin, translate_function
from .geo_functions import GeoScope, filter_conditions, order_key, record_bind
from .minus_exists import emit_minus
from .mixed_store import emit_routed_triple, route_subject
from .optional_crosssubject import (
    emit_rpt_cross_subject_optional,
    is_rpt_cross_subject_optional,
)
from .optional_subquery import (
    certain_variables,
    emit_optional_subquery,
    group_filter_scope,
    group_own_value,
    group_scoped_variables,
)
from .optional_subquery import needs_subquery as needs_optional_subquery
from .paths import emit_path_triple
from .predicates import LoopEmitter, LoopPlan, PredicateCall, extract_predicate_calls, resolve_call
from .resolver import ResolvedClass, ResolvedProperty, SchemaResolver, is_synthetic_iri
from .stored_geometry import read_property, stored_exists, stored_point
from .subselect import emit_to_multiset
from .tenant_scope import enforce_classes_tenant_scope
from .term_boxes import BOX_TAG, TermPlan, unbox
from .term_filters import emit_comparison
from .union_paths import emit_union
from .variable_predicates import emit_variable_predicate_triple

logger = logging.getLogger(__name__)


@dataclass
class _SigilCounters:
    """Monotone counters behind :attr:`_BindingState.counters`."""

    path: int = 0
    bgp: int = 0


@dataclass
class _TenantCommitment:
    """The tenant root entity (e.g. ``"Org"``) a query has committed to
    (PRD §6.5.1). Captured the first time a class with a tenant field
    resolves; a class under a *different* root then raises
    :class:`~arango_sparql.errors.CrossTenantJoinError`. ``None`` until the
    first tenant-scoped class is seen, and for single-tenant mappings.

    One instance per query, shared (not copied) by every nested scope: a
    UNION arm, an OPTIONAL subquery, a MINUS / EXISTS probe, a sub-select.
    Copied, a commitment made inside a scope never reached the parent, and
    a probe or sub-select that did not copy it started uncommitted, so a
    join across roots translated whenever the second root sat in one (#211).
    """

    entity: str | None = None
    admitted: set[str] = field(default_factory=set)
    """Roots whose documents a read let through before any root was
    committed: a copy read on one tenant field held them to the tenant id
    alone (``tenant_scope.py``). Committing another root afterwards is
    refused, since those documents belong to another tenant (recheck of
    #228)."""


@dataclass
class _BindingState:
    """Per-query SPARQL→AQL binding tables.

    Mirrors the ``variableMappings`` / ``documentMappings`` /
    ``fromClauses`` trio in the legacy
    ``references/arango-sparql/src/lib/pgt-translator.js`` so the port
    of each new visitor reads as a structural translation, not a
    rewrite.
    """

    var_to_expr: dict[str, str] = field(default_factory=dict)
    """SPARQL variable name → AQL expression that produces its value
    (e.g. ``?s`` → ``"doc1._uri"``, ``?n`` → ``"doc1.name"``)."""

    var_to_doc_alias: dict[str, str] = field(default_factory=dict)
    """SPARQL variable name → AQL FOR-loop alias whose document
    represents the SPARQL subject (only set for variables we ever bind
    to a physical document)."""

    doc_to_collection: dict[str, str] = field(default_factory=dict)
    doc_to_class: dict[str, ResolvedClass] = field(default_factory=dict)
    doc_collections: dict[str, frozenset[str]] = field(default_factory=dict)
    """AQL alias of a row that is one of several collections' documents (a
    union of a class's members, a range lookup across collections) or an
    edge → the collections it can be in, for reads that depend on where the
    document is (:meth:`AlgebraVisitor._attribute_source`)."""
    """AQL alias → the class whose collection it was opened as, when one was
    given (:meth:`AlgebraVisitor._open_collection`)."""
    outer_subject_homes: dict[str, tuple[str, ResolvedClass]] = field(default_factory=dict)
    """Inside a GRAPH: a subject (variable name or IRI) bound to a document
    outside it → that document's collection and class. A subject with no
    domain to route it is re-read there, on its IRI, under the scope's filter
    (:meth:`AlgebraVisitor._ensure_subject_alias`), rather than in the
    default collection, which may not hold it."""
    relationship_nodes: dict[str, set[str]] = field(default_factory=dict)
    """SPARQL variable → the reified relationships whose entry predicate bound
    it to an edge (plan D8). Carried out of UNION arms, so a node known
    afterwards only by its IRI is read from those relationships' edges rather
    than routed by a data property's domain, which may not name them."""
    reified_edges: dict[str, tuple[str, str]] = field(default_factory=dict)
    reified_sources: dict[str, str] = field(default_factory=dict)
    """Edge alias found by walking a reified relationship backwards from its
    exit's object → alias of the edge's source vertex, which the entry
    triple then binds its subject to (plan D8)."""
    bgp_entries: dict[str, set[str]] = field(default_factory=dict)
    pending_copy_checks: list[tuple[str, dict[str, list[ResolvedClass]], str]] = field(default_factory=list)
    """Union rows of a class's member collections opened in the BGP being
    emitted, to drop repeated copies of once its triples are emitted
    (:func:`.copies.drop_repeated_copies`, #124)."""
    copy_members: dict[str, CopyRow] = field(default_factory=dict)
    """Union row alias → the row standing for every copy of its IRI: its
    members, and the attributes read from its own document and compared;
    any other is read from every copy
    (:func:`.copies.emit_attribute_across_copies`, #147)."""
    """In the BGP being emitted: relationship node variable → the reified
    entry predicates whose object it is. Lets an exit with a known object
    walk the right relationship backwards before its entry is emitted."""
    """Edge alias bound to a reified relationship's node (LDBC plan D8) →
    ``(relationship IRI, alias of the vertex at its far end)``, so an exit
    predicate (``?k :hasPerson ?f``) reaches the vertex its entry predicate's
    traversal already found."""
    const_subject_alias: dict[str, str] = field(default_factory=dict)
    """Constant subject IRI → the alias of the document a type pattern
    opened for it (``<iri> a :C``), so the subject's property triples read
    that document instead of being refused or re-scanned."""
    const_subject_rpt_class: dict[str, ResolvedClass] = field(default_factory=dict)
    """Constant subject IRI → the RPT class a type pattern found it in, so
    its property triples read that triples table (the constant-subject
    counterpart of :attr:`var_to_rpt_class`)."""
    """AQL alias → physical collection name. Used to detect duplicate
    FOR clauses and to drive future joins."""

    tenant: _TenantCommitment = field(default_factory=_TenantCommitment)
    """The query's tenant commitment, shared with every nested scope
    (:meth:`share_query_state`)."""

    term_plan: TermPlan = field(default_factory=TermPlan)
    """The ``VALUES`` constants emitted boxed (:mod:`.term_boxes`, #233),
    from :func:`.term_joins.check_term_joins`; shared with every nested scope
    (:meth:`share_query_state`)."""
    box_tag_placeholder: str | None = None
    """This scope's bind placeholder for :data:`.term_boxes.BOX_TAG`, minted
    the first time a boxed variable is unboxed. Not shared, as
    :attr:`tenant_bind_placeholder` is not handed back: a child discarded after
    a probe pass would leave a shared one undeclared."""

    tenant_bind_placeholder: str | None = None
    """Cached ``@_pN_tenant`` bind placeholder so every tenant
    FILTER in the same query references the same bind variable.
    Without the cache each FOR would mint its own bind, multiplying
    the bind-vars dict and obscuring the AQL. A nested scope inherits the
    parent's (:meth:`share_query_state`) but does not hand back one it
    mints: the bind lives in the child's builder, and a child discarded
    after a probe pass (``union_paths``) would leave it undeclared."""

    guard_binds: dict[tuple[str, str], str] = field(default_factory=dict)
    """Bind parameters of the tenant test (:meth:`AlgebraVisitor._tenant_test`),
    by value: made once per visitor instead of once per walked document."""
    pending_calls: dict[str, PredicateCall] = field(default_factory=dict)
    """Registered-predicate calls in the current BGP, by entity variable,
    waiting for the entity's type pattern to open the loop they shape."""
    narrowed_searches: frozenset[str] = frozenset()
    """The entities whose search the rest of the query narrows after its limit
    (:func:`.search_limits.narrowed_searches`); shared with every nested scope
    (:meth:`share_query_state`)."""
    geo: GeoScope = field(default_factory=GeoScope)
    """This scope's GeoSPARQL calls (:mod:`.geo_functions`). Not shared: it
    holds this builder's bind placeholders and what this body's FILTERs
    require."""
    date_shift_vars: set[str] = field(default_factory=set)
    """SPARQL variables bound to ``date ± duration`` (a BIND of one): their
    lexical form keeps the input's zone, so they compare, sort and aggregate
    by instant (:mod:`date_arithmetic`, #123). A nested scope inherits the
    marks of the variables it is seeded with, and hands back those of the
    variables it binds (#337)."""
    group_own: dict[int, dict[str, str]] = field(default_factory=dict)
    """A group-scoped OPTIONAL (#194), by its algebra node's ``id``: the
    value each group-scoped variable has from the group itself, without the
    outer one (``"null"`` where the group did not bind it). A later
    OPTIONAL in the same group decides its padding against it
    (``optional_subquery.group_own_value``)."""
    hidden_outer: dict[str, str] = field(default_factory=dict)
    """In an OPTIONAL body: the outer variables it does not bind, taken out
    of its scope (#125) → their expressions. An EXISTS probe inside the body
    still reads them, as pyoxigraph and rdflib evaluate it."""
    hidden_outer_unbound: set[str] = field(default_factory=set)
    """Those of :attr:`hidden_outer` an earlier OPTIONAL can leave unbound:
    the probe leaves them free where they are (§18.3; review of #196)."""
    substituted: set[str] = field(default_factory=set)
    """In an EXISTS probe: the variables the outer row substitutes into the
    pattern (SPARQL 1.1 §18.6, ``substitute``) — constants there, which an
    OPTIONAL body inside the probe does not hide."""
    own_group_scoped: set[str] = field(default_factory=set)
    """While an OPTIONAL's required side is visited: the variables bound
    around its group that the group binds on its own
    (:func:`group_scoped_variables`, #194), so not in scope there (#145)."""
    maybe_unbound: set[str] = field(default_factory=set)
    """SPARQL variables that can be unbound in a solution: bound by an
    OPTIONAL, a UNION arm that not every arm binds, a VALUES ``UNDEF``, a
    sub-select column that can be unbound, or an expression over one of
    these. A null in such a variable is SPARQL's *unbound*, which is an
    error inside SUM / AVG / MIN / MAX / GROUP_CONCAT (issue #59). A null
    anywhere else is a stored null on a required triple — no triple, which
    those aggregates already skip — and is left alone."""
    rarely_unbound: set[str] = field(default_factory=set)
    """Of ``maybe_unbound``: computed variables unbound only where their own
    expression errors (#226), so null in few rows. A join on an attribute
    splits the document scan for them, keeping its index (review of #236);
    for an OPTIONAL or VALUES value, often null, the split cost more than
    the FILTER, so they keep it."""
    var_to_rpt_class: dict[str, ResolvedClass] = field(default_factory=dict)
    """SPARQL subject variable → :class:`ResolvedClass` for the RPT
    triples table that backs this subject's class.

    Populated by :meth:`AlgebraVisitor._emit_triple` when a type
    pattern resolves to ``style == "RPT"``. Subsequent property
    triples on the same variable use this entry to (a) know they
    must dispatch through the RPT triple-store reader (PRD §6.6 RPT
    row) and (b) read the per-class column overrides — different
    customer schemas rename the four ``subject_uri`` / ``predicate``
    / ``object_uri`` / ``object_value`` columns and the override
    must travel with the SUBJECT's class, not be re-derived per
    property triple. Variables bound by PG / LPG patterns are absent
    from this dict — that's how :meth:`_emit_triple` distinguishes a
    PG ``?s :p ?o`` from an RPT ``?s :p ?o``.
    """

    projection_vars: list[Variable] = field(default_factory=list)
    """The Project node's PV list, captured by ``visit_SelectQuery`` /
    ``visit_Project`` and consumed by ``_emit_projection``."""

    distinct: bool = False

    counters: _SigilCounters = field(default_factory=lambda: _SigilCounters())
    """Counters for the internal variables the visitor mints
    (``?_path_<n>`` property-path intermediates, ``?_bn_<bgp>_<label>``
    blank-node existentials). One instance per query, shared by every
    child visitor (UNION / OPTIONAL / MINUS / EXISTS / sub-SELECT):
    a child is seeded with the outer scope's bindings, so a child that
    restarted at ``_path_1`` re-used an outer ``_path_1`` and joined
    two unrelated intermediates (LDBC IC6: friend-of-a-friend joined to
    the tag of the outer ``hasTag/foaf:name`` path)."""

    graph_scope: list[Any] = field(default_factory=list)
    """Stack of active SPARQL named-graph scopes. Each entry is the
    ``GRAPH`` term — either an :class:`rdflib.URIRef` (constant graph
    IRI) or an :class:`rdflib.Variable` (graph variable bound by the
    pattern).

    Pushed by :meth:`AlgebraVisitor.visit_Graph` on entry, popped on
    exit, so nested ``GRAPH { GRAPH { … } }`` (legal but rare SPARQL)
    is handled by stack discipline. Every FOR-emitting site
    (:meth:`AlgebraVisitor._open_collection` today; extensible to
    property-path traversal and RPT readers later) consults the top of
    this stack via :meth:`AlgebraVisitor._apply_graph_scope` to attach
    the right ``FILTER`` (constant IRI) or variable binding
    (graph-variable).

    See ADR-0001 for the storage-model rationale; the field name on
    documents is :attr:`SchemaResolver.graph_field` (default
    ``"_graph"``). Empty list = no active GRAPH scope, which is the
    *default-graph* case handled per
    :attr:`SchemaResolver.default_graph_includes_named`."""

    graph_vars_unbound_on_entry: set[str] = field(default_factory=set)
    """The ``GRAPH ?g`` variables of the active scopes that were unbound
    when their GRAPH group began. Such a ``?g`` is the group's own: one an
    OPTIONAL in the group binds first must not then be joined as if an
    earlier OPTIONAL outside had left it unbound (review of #198), since
    the group is evaluated once per named graph."""

    graph_vars_open_on_entry: set[str] = field(default_factory=set)
    """The ``GRAPH ?g`` variables of the active scopes that were bound but
    could be unbound when their GRAPH group began (an OPTIONAL or VALUES
    ``UNDEF`` outside it). A required pattern of the group may fill one
    (SPARQL 1.1 §18.3); an OPTIONAL of the group before that is refused
    (recheck of #198)."""

    optional_rebind_sink: list[tuple[str, str, str]] | None = None
    """Probe-mode collector for ``OPTIONAL`` triples that re-bind an
    already-bound variable. ``None`` outside a MINUS probe (the default),
    where such a re-bind is rejected as unsupported (ADR-0002 Problem 2).

    Inside a MINUS probe (set to ``[]`` by
    :func:`arango_sparql.translate.minus_exists._translate_probe`),
    ``visit_LeftJoin`` does **not** reject the re-bind: per SPARQL
    §18.2.5.2 an OPTIONAL over an in-scope variable is a *conditional
    add* (compatibility test, not a fresh binding). It emits the
    compatibility FILTER inline and appends
    ``(var_name, inner_value_expr, outer_bound_expr)`` here so
    ``emit_minus`` can build the disjoint-domain "overlap" guard
    (§8.3.4) the minuend semantics require."""

    def share_query_state(self, child: _BindingState) -> None:
        """Give a nested scope's *child* state what belongs to the whole
        query rather than to a scope: the name counters and the tenant
        commitment (shared, so what either side does the other sees), and
        the tenant bind the parent already minted.

        Called by :meth:`AlgebraVisitor.new_child`, which makes every child
        visitor, whatever scope state its caller then copies or leaves out
        (#211: the probe and the sub-select had left the tenant commitment
        out, and a copied one never reached the parent).
        """
        child.counters = self.counters
        child.tenant = self.tenant
        child.tenant_bind_placeholder = self.tenant_bind_placeholder
        child.term_plan = self.term_plan
        child.narrowed_searches = self.narrowed_searches


def _subject_equals(value: str) -> Callable[[str], str]:
    """The identity join of a document alias to *value* (:func:`subject_matches`)."""
    return lambda alias: subject_matches(alias, value)


def _column_equals(column: str, value: str) -> Callable[[str], str]:
    """``<alias>.<column> == value``, for a triples-table row."""
    return lambda alias: f"{attribute_ref(alias, column)} == {value}"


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
    """Every triple pattern of the whole query (:func:`_collect_bgp_triples`),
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
    state: _BindingState = field(default_factory=_BindingState)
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
        query's own state (:meth:`_BindingState.share_query_state`), and
        where each constant subject a type pattern placed is stored, since an
        IRI is the same resource everywhere (#338: only the probes passed
        that, so an arm read ``<x>`` from the default collection). What
        depends on the scope, the variables above all, is the caller's.

        ``tests/translate/test_child_scope_state.py`` lists what a child does
        with each :class:`_BindingState` field, and fails on one it does not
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
            subject: home for subject, home in self._subject_homes().items() if ":" in subject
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
        inner, slices = _peel_solution_wrappers(node.p)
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
        """Translate ``CONSTRUCT { …template… } WHERE { …pattern… }``.

        rdflib shape::

            ConstructQuery(
                p = Project(BGP(...))           # optionally Distinct
                template = [(s, p, o), ...]      # the construct template
                datasetClause = None | [...]
            )

        Strategy (mirrors the legacy
        ``rpt-translator.js#translateConstructRPT`` /
        ``pgt-translator.js#translateConstructPGT`` shape):

        1. Drive the inner WHERE pattern (bypassing the synthetic
           ``Project`` rdflib stamps on top — same trick as
           :meth:`visit_AskQuery`) so every variable referenced by the
           template ends up bound in :attr:`_BindingState.var_to_expr`.
        2. For each template triple ``(s, p, o)`` build the AQL
           expression that yields its value at execution time, then
           ask the builder to emit a single ``RETURN
           [{subject,predicate,object}, …]`` clause. The route layer
           feeds each cursor row through the RDF renderer
           (:mod:`arango_sparql.service.protocol.results_rdf`), which
           dedupes triples via :class:`rdflib.Graph` set semantics
           and serialises into the negotiated RDF wire format.
        """

        template = list(getattr(node, "template", []) or [])

        # The Project's PV is the union of vars referenced by the
        # template — we don't need it because we re-derive expressions
        # directly from var_to_expr.
        inner, slices = _peel_solution_wrappers(node.p)
        if inner is None:
            # CONSTRUCT WHERE {} with no pattern is grammatically legal
            # but produces no bindings → no triples. Refuse so the
            # operator notices rather than emit unbound AQL.
            raise UnsupportedSparqlError("CONSTRUCT with an empty WHERE pattern is not supported")

        if not template:
            # ``CONSTRUCT WHERE { … }`` (template-less, SPARQL 1.1
            # §16.2.1 short-form) — synthesise the template from the
            # WHERE BGP's triples. Per the spec, the BGP itself
            # serves as both the matching pattern AND the output
            # template, so every matched binding row produces one
            # output triple per BGP triple. The inner BGP shape is
            # exactly the template shape; if WHERE is wrapped in
            # something more complex (Join, Filter, etc.) we collect
            # triples from every BGP descendant so a query like
            # ``CONSTRUCT WHERE { ?s :a ?o . FILTER (?o > 0) }``
            # still produces the right template.
            template = _collect_bgp_triples(inner)
            if not template:
                raise UnsupportedSparqlError(
                    "CONSTRUCT WHERE pattern has no BGP triples to synthesise a template from"
                )

        self.visit(inner)
        for s in slices:
            self._apply_slice(s)

        triple_exprs: list[tuple[str, str, str]] = []
        for s_term, p_term, o_term in template:
            triple_exprs.append(
                (
                    self._construct_term_to_aql(s_term, "subject"),
                    self._construct_term_to_aql(p_term, "predicate"),
                    self._construct_term_to_aql(o_term, "object"),
                )
            )

        self.builder.return_triples(triple_exprs)

    def _construct_term_to_aql(self, term: Any, position: str) -> str:
        """Render a CONSTRUCT/DESCRIBE template term as an AQL expression.

        * ``Variable``  → the variable's already-bound AQL expression
          (raises :class:`UnsupportedSparqlError` if the WHERE failed
          to bind it — that's a SPARQL contract violation by the user).
        * ``URIRef``    → bind as a ``@_pN_uri`` placeholder.
        * ``Literal``   → bind as a ``@_pN`` placeholder, with the
          Python-typed value preserved through ``Literal.toPython()``.
        * ``BNode``     → bind the lexical ``_:`` form so the renderer
          can rehydrate it. Identical blank-node labels in the same
          template re-bind to distinct ``@_pN`` placeholders because
          each :meth:`AqlQueryBuilder.bind` call mints a fresh
          placeholder; the renderer then uses the lexical form to
          re-link the labels across triples that share the same
          BNode.
        """

        if isinstance(term, Variable):
            mapped = self.state.var_to_expr.get(str(term))
            if mapped is None:
                raise UnsupportedSparqlError(
                    f"CONSTRUCT/DESCRIBE template {position} references "
                    f"unbound variable ?{term}; the WHERE pattern did "
                    f"not bind it"
                )
            # The template is the query's result, as a SELECT's RETURN is.
            return self._value_of(str(term), mapped)
        if isinstance(term, URIRef):
            return self.builder.bind(str(term), hint="uri")
        if isinstance(term, Literal):
            return self.builder.bind(_term_to_python(term))
        if isinstance(term, BNode):
            return self.builder.bind(f"_:{term}", hint="bnode")
        raise UnsupportedSparqlError(
            f"CONSTRUCT/DESCRIBE template {position} term type {type(term).__name__!r} is not supported"
        )

    # ------------------------------------------------------------------
    # DESCRIBE — return all triples about a resource
    # ------------------------------------------------------------------
    def visit_DescribeQuery(self, node: Any) -> Any:
        """Translate ``DESCRIBE`` queries.

        Two rdflib shapes — distinguished by ``node.p``:

        * ``p is None``   → bare ``DESCRIBE <iri> [<iri> ...]``.
          PV is the explicit IRI list; no WHERE pattern to drive.
          v1.0 fallback (matches legacy ``describe-query-helper.js``):
          open a FOR over :attr:`SchemaResolver.default_collection`
          and FILTER on ``_uri``. Multi-IRI bare DESCRIBE is supported
          by ``IN [...]`` rather than emitting multiple FORs.

        * ``p`` is a SELECT-shaped subtree → ``DESCRIBE ?s WHERE { … }``.
          PV is the projection (typically one variable). We drive the
          inner WHERE pattern so every PV variable lands in
          :attr:`_BindingState.var_to_doc_alias` (PG/LPG) or
          :attr:`_BindingState.var_to_rpt_class` (RPT), then emit a
          per-resource ATTRIBUTES expansion or triple-store scan.

        The emitted ``RETURN`` produces *lists of triple dicts* (one
        list per WHERE binding); the route layer flattens them via the
        same renderer CONSTRUCT uses. Mirrors the legacy
        ``rpt-translator.js#translateDescribeRPT`` and
        ``pgt-translator.js#translateDescribePGT`` semantics, except
        we attach the inferred ``rdf:type`` triple on the fly for
        PG/LPG entities so a ``DESCRIBE ?p WHERE { ?p a :Person }``
        round-trips the class membership the renderer otherwise
        couldn't reconstruct from a property-graph row.
        """

        # Prefer the upstream-captured resource list (declared source
        # order) over the algebra's ``PV`` field, which rdflib builds
        # from a set iteration and is therefore PYTHONHASHSEED-unstable
        # — same trick as :attr:`explicit_projection`.
        if self.describe_resources is not None:
            pv = list(self.describe_resources)
        else:
            pv = list(getattr(node, "PV", []) or [])
        if not pv:
            raise UnsupportedSparqlError("DESCRIBE without a resource list is not supported")

        inner = node.p
        if inner is None:
            self._emit_describe_bare(pv)
            return

        # DESCRIBE ?var WHERE { ... } — peel off the SELECT-shaped
        # wrappers and drive the underlying pattern. Like CONSTRUCT,
        # we DON'T want the Project's ``RETURN { ... }`` so we strip
        # it before recursing.
        inner, slices = _peel_solution_wrappers(inner)
        self.visit(inner)
        for s in slices:
            self._apply_slice(s)

        described: list[str] = []
        for term in pv:
            if isinstance(term, Variable):
                described.append(self._describe_variable_subquery(term))
                continue
            if isinstance(term, URIRef):
                # ``DESCRIBE <iri> WHERE { … }`` is the legacy "describe
                # a constant in the context of a WHERE-derived alias
                # set". The inner pattern already opened a FOR; we
                # piggy-back its alias context.
                described.append(self._describe_uri_subquery(term))
                continue
            raise UnsupportedSparqlError(f"DESCRIBE term type {type(term).__name__!r} is not supported")

        if len(described) == 1:
            self.builder.return_triples_subquery(described[0])
        else:
            # Multiple described resources in one query: one flat list per
            # binding row. ``APPEND(a, b, c)`` read ``c`` as its *unique*
            # flag and dropped the third resource's triples (#150).
            payload = "FLATTEN([" + ", ".join(f"({d})" for d in described) + "])"
            self.builder.return_triples_subquery(payload)

    def _describe_variable_subquery(self, var: Variable) -> str:
        """Return the AQL sub-FOR that expands ``?var`` into triples.

        Dispatches on whether the variable was bound by a PG/LPG type
        pattern (we have a FOR alias and emit an ATTRIBUTES fan-out)
        or by an RPT type pattern (we re-scan the triples table
        filtered by ``subject_column == <subject_expr>``).
        """

        name = str(var)
        rpt_class = self.state.var_to_rpt_class.get(name)
        if rpt_class is not None:
            subj_expr = self.state.var_to_expr.get(name)
            if subj_expr is None:
                raise AqlEmitError(
                    f"DESCRIBE ?{name} on an RPT-bound variable is missing its subject expression"
                )
            return self._describe_rpt_subquery(subj_expr, rpt_class)
        alias = self.state.var_to_doc_alias.get(name)
        if alias is None:
            raise UnsupportedSparqlError(
                f"DESCRIBE ?{name} is unbound; the WHERE pattern must "
                f"bind every described variable to a physical document"
            )
        return self._describe_pg_attributes_subquery(alias)

    def _describe_uri_subquery(self, uri: URIRef) -> str:
        """Return the AQL that expands ``<iri>`` into triples in the context
        of an already-open WHERE-derived FOR: :meth:`_describe_constants`,
        a self-contained sub-query, so the WHERE's rows are not multiplied.
        """

        return self._describe_constants([uri])

    def _describe_constants(self, uris: list[Any]) -> str:
        """Return an AQL expression for the list of every triple about the
        constant IRIs *uris*, wherever the mapping can store them (#150).

        Read the default collection only, they failed with "collection not
        found" in a mapping without one (the service's: strict subject
        resolution), and missed every IRI a class places elsewhere. Now:

        * documents, from every document collection
          (:meth:`SchemaResolver.store_sources`) at once, matched on
          their IRI in each collection's ``_uri`` index, held to the tenant
          as a document no class opened is (:meth:`_tenant_test`), and
          fanned out into their attributes as ``DESCRIBE ?s`` does;
        * triples tables (RPT), scanned on their subject column, under their
          class's tenant filter.

        A copy of an IRI in two collections describes both; the renderer
        reads the triples into one graph, so a shared one comes back once.
        """
        if not all(isinstance(u, URIRef) for u in uris):
            raise UnsupportedSparqlError("DESCRIBE without WHERE takes IRIs only")
        collections, tables = self.resolver.store_sources()
        if not collections and not tables:
            raise SchemaResolutionError(
                f"cannot DESCRIBE {', '.join(str(u) for u in uris)}: the mapping places no "
                f"class in a collection, and strict subject resolution is enabled (no "
                f"default-collection fallback)"
            )
        values = "[" + ", ".join(self.builder.bind(str(u), hint="uri") for u in uris) + "]"
        indexes = self.resolver.uri_indexes
        parts: list[str] = []
        if collections:
            child = self.builder.create_child()

            def scan(builder: AqlQueryBuilder, collection: str) -> str:
                # Each collection's ``_uri`` index serves the match; the
                # active named-graph scope applies as a type pattern's does.
                alias = builder.fresh_alias()
                builder.for_(alias, collection)
                builder.filter_raw(subject_in(alias, values))
                scope = self._graph_scope_test(alias)
                if scope is not None:
                    builder.filter_raw(scope)
                if indexes is not None and indexes.scanned(collection, [collection]):
                    self.resolver.warn_unindexed_uri(collection)
                return alias

            if len(collections) == 1:
                doc = scan(child, collections[0])
            else:
                arms: list[str] = []
                for collection in collections:
                    arm = child.create_child()
                    arm.return_scalar(scan(arm, collection))
                    arms.append(child.absorb_child(arm))
                # After the arms, so the row's alias is not one of theirs.
                doc = child.fresh_alias()
                child.for_union(doc, arms, scans_documents=True)
            tenant = self._tenant_test(doc, builder=child)
            if tenant is not None:
                child.filter_raw(tenant)
            child.return_scalar(f"({self._describe_pg_attributes_subquery(doc)})")
            parts.append(self.builder.absorb_child(child))
        for table in tables:
            # A table a tenant-scoped RPT class uses is refused, whichever
            # class reads it (PRD §6.5.1), as every other read of it is.
            self._refuse_tenant_scoped_triples(table.collection)
            child = self.builder.create_child()
            row = child.fresh_alias(prefix="d")
            child.for_(row, table.collection)
            child.filter_raw(f"{attribute_ref(row, table.subject_column)} IN {values}")
            scope = self._graph_scope_test(row)
            if scope is not None:
                child.filter_raw(scope)
            child.return_scalar(
                f"{{subject: {attribute_ref(row, table.subject_column)}, "
                f"predicate: {attribute_ref(row, table.predicate_column)}, "
                f"object: {triple_object_ref(row, table)}}}"
            )
            parts.append(f"[({self.builder.absorb_child(child)})]")
        # A document part is one triple list per document, a table part one
        # list of triples (wrapped once more): FLATTEN to depth 2 yields the
        # triples, whatever the mix.
        return "FLATTEN([" + ", ".join(f"({p})" for p in parts) + "], 2)"

    def _describe_pg_attributes_subquery(self, alias: str) -> str:
        """Return ``(FOR k IN ATTRIBUTES(<alias>) FILTER k NOT IN [<sys>]
        RETURN { subject: <alias>._uri, predicate: k, object: <alias>[k] })``.

        Mirrors the legacy ``describe-query-helper.js#buildPropertyExtraction``
        loop. The system-attribute exclusion list is the same five fields
        the legacy used — they're ArangoDB-internal metadata that has
        no RDF analogue.
        """

        # Match the legacy: hide ``_id``/``_key``/``_rev`` (ArangoDB
        # internal metadata) plus our resolver-synthesised ``_uri`` and
        # ``_type`` (covered separately by the ``rdf:type`` triple when
        # the inner BGP carries one). Keep the literal list inline —
        # binding it would force five extra ``@_pN`` placeholders for
        # zero readability gain.
        return (
            f"FOR k IN ATTRIBUTES({alias}) "
            f"FILTER k NOT IN ['_id', '_key', '_rev', '_uri', '_type'] "
            f"RETURN {{subject: {subject_ref(alias)}, predicate: k, "
            f"object: {alias}[k]}}"
        )

    def _describe_rpt_subquery(
        self,
        subject_expr: str,
        rpt_class: ResolvedClass,
    ) -> str:
        """Return the AQL sub-FOR that scans the RPT triples table for
        every row whose ``subject_column`` matches *subject_expr*.

        ``subject_expr`` is the AQL expression the outer WHERE already
        bound to the SPARQL subject — typically ``t1.subject_uri``
        from the type-pattern FOR. The sub-FOR opens a *second* alias
        over the same triples collection so it can scan every triple
        (not just the ``rdf:type`` row the type pattern keyed on).
        Mirrors ``rpt-translator.js#translateDescribeRPT``.
        """

        alias = self.builder.fresh_alias(prefix="d")
        coll_ref = self.builder.bind_collection(rpt_class.collection)
        coalesce = triple_object_ref(alias, rpt_class)
        return (
            f"FOR {alias} IN {coll_ref} "
            f"FILTER {attribute_ref(alias, rpt_class.subject_column)} == {subject_expr} "
            f"RETURN {{subject: {attribute_ref(alias, rpt_class.subject_column)}, "
            f"predicate: {attribute_ref(alias, rpt_class.predicate_column)}, "
            f"object: {coalesce}}}"
        )

    def _emit_describe_bare(self, resources: list[Any]) -> None:
        """Emit AQL for ``DESCRIBE <iri> [<iri> ...]`` (no WHERE): one row,
        the triples of every described IRI wherever the mapping stores them
        (:meth:`_describe_constants`, #150)."""

        payload = self._describe_constants(resources)
        # One result row per triple, so the row count and the result-row cap
        # count triples, as one row per document did before.
        triple = self.builder.fresh_alias(prefix="t")
        self.builder.for_inline(triple, payload)
        self.builder.return_triples_subquery(f"[{triple}]")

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
        # is no re-bind (#145); ``_emit_optional_side`` joins it with the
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
                self._refuse_graph_var_without_documents(name)
        self._emit_optional_side(node, scope_before)

    def _emit_optional_side(self, node: Any, scope_before: set[str]) -> None:
        """Emit the OPTIONAL side of ``LeftJoin(p1, p2, expr)``, ``p1`` visited.

        *scope_before* is the scope before ``p1`` was visited: the variables
        bound around the group (:func:`group_scoped_variables`, #194).
        """
        p2 = node.p2

        # A variable bound around this OPTIONAL's group, but not by its
        # required side, is not shared with the optional side: the group is
        # evaluated on its own (SPARQL 1.1 §18.5), so the optional side
        # binds it afresh and is joined to the outer value by compatibility
        # (#194). Only the subquery emitter can express that.
        loose = group_scoped_variables(self, scope_before, node)
        if loose:
            own = {name: group_own_value(self, node.p1, name) for name in sorted(loose)}
            untracked = [name for name, value in own.items() if value is None]
            if untracked:
                # The required side binds it in only some solutions in a way
                # whose own value is not recorded (a UNION arm, a VALUES column
                # with UNDEF, a sub-select column, or in a MINUS probe an
                # OPTIONAL its inline conditional add lowered), so the padding
                # test has nothing to compare with: refuse, not guess.
                raise UnsupportedSparqlError(
                    f"OPTIONAL binding ?{untracked[0]}, which the surrounding pattern binds and this "
                    f"group's required side binds in only some solutions (through a UNION arm, a VALUES "
                    f"column with UNDEF, a sub-select column, or inside MINUS an OPTIONAL read inline), "
                    f"is not supported (#194)"
                )
            emit_optional_subquery(self, node, loose={name: value for name, value in own.items() if value})
            return

        # RPT-native cross-subject OPTIONAL (ADR-0002 Problem 1, Option
        # A): the OPTIONAL subject is bound only as a *value* by the
        # required side, and we're in RPT mode, so the OPTIONAL is a
        # plain left-join scan of the triples table.
        if getattr(p2, "name", None) == "BGP" and is_rpt_cross_subject_optional(self, p2, node):
            emit_rpt_cross_subject_optional(self, p2.triples[0], node)
            return

        # Any other shape the inline emitter below cannot lower — a body
        # that is not a plain BGP, or a triple whose subject the required
        # side did not open as a document — is the optional pattern run as
        # a correlated subquery (ADR-0002 Option A, generalised).
        if needs_optional_subquery(self, p2):
            emit_optional_subquery(self, node)
            return
        if getattr(p2, "name", None) != "BGP":
            raise UnsupportedSparqlError(
                f"OPTIONAL whose body is {p2.name!r} (not a plain BGP) is not supported inside a MINUS probe"
            )

        # Walk the optional triples once to collect (var, source_expr)
        # pairs, *without* mutating ``var_to_expr`` yet — the inner
        # FILTER (if any) needs the optional vars in scope to translate
        # but we want to install the final (possibly conditional)
        # bindings after we've decided whether the OPTIONAL block needs
        # an all-or-nothing gate.
        #
        # ``new_bindings`` carries one entry per optional binding; the
        # source expression is either an attribute path
        # (``doc1.email``) for datatype properties or a LET alias
        # (``opt2``) for object properties. The downstream emitter does
        # not need to distinguish the two.
        new_bindings: list[tuple[str, str]] = []  # (sparql_var, source_expr)
        # The datatype bindings read one row per list element: every one under
        # ``fan_out_list_values``, else those declared multi-valued (CDF #220).
        fan_out_vars: set[str] = set()
        # Object-property bindings, emitted together below: an edge can match
        # more than once, so they need rows, not a scalar (issue #48).
        edge_bindings: list[
            tuple[str, ResolvedProperty, str, str]
        ] = []  # (var, prop, edge collection, subject alias)
        seen_vars: set[str] = set()
        # Variables the required side binds in every row, and the optional
        # triples that only re-bind one of them inside a MINUS probe (#143).
        required_certain = (
            certain_variables(node.p1) if self.state.optional_rebind_sink is not None else set()
        )
        noop_rebinds: list[str] = []
        for triple in getattr(p2, "triples", []) or []:
            s, p, o = triple
            # OPTIONAL semantics in AQL only stay simple when the
            # OPTIONAL block doesn't open a new FOR — the AQL "join" is
            # then either an attribute lookup on a doc we've already
            # opened (datatype property) or a single-step OUTBOUND
            # subquery from that doc (object property). Cross-subject
            # OPTIONAL (which would need a real subquery of the form
            # ``LET o = (FOR x IN coll FILTER … RETURN x)[0]``) is the
            # legacy ``aql-translator.js#processOptionalPatterns``
            # branch we'll port when there's a corpus need.
            if not isinstance(s, Variable) or str(s) not in self.state.var_to_doc_alias:
                raise UnsupportedSparqlError(
                    "OPTIONAL whose subject is not already bound by the required side "
                    "is not yet supported (cross-subject LEFT JOIN needs a subquery emitter)"
                )
            if not isinstance(p, URIRef):
                raise UnsupportedSparqlError("OPTIONAL with a variable predicate is not supported")
            if not isinstance(o, Variable):
                # OPTIONAL { ?s :p "literal" } would mean "test for
                # existence of this exact triple", which AQL can't
                # express without a subquery. Refuse for now.
                raise UnsupportedSparqlError("OPTIONAL with a non-variable object is not yet supported")
            o_name = str(o)
            is_rebind = o_name in self.state.var_to_expr
            if is_rebind and self.state.optional_rebind_sink is None:
                # The var was already bound by p1 and we are NOT inside a
                # MINUS probe — OPTIONAL re-binding an in-scope variable
                # would shift semantics from LEFT JOIN toward INNER JOIN.
                # Inside a probe (sink set) this is instead a valid
                # conditional-add per SPARQL §18.2.5.2 (handled below);
                # everywhere else we still reject (ADR-0002 Problem 2).
                raise UnsupportedSparqlError(
                    f"OPTIONAL re-binds variable ?{o_name} that's already bound by the required side"
                )
            if is_rebind and o_name in required_certain:
                # Inside a MINUS probe, the OPTIONAL's own required side binds
                # the variable in every row: a failed match keeps the row
                # unextended (§18.5 LeftJoin), so the triple cannot remove a
                # row or change a shared value. Testing it as a conditional add
                # dropped those rows and kept outer rows MINUS must remove (#143).
                noop_rebinds.append(o_name)
                continue
            if str(s) in self.state.var_to_rpt_class and is_rebind:
                # Reached only inside a MINUS probe (elsewhere the subquery
                # emitter takes a triples-table subject): the reads below are
                # document attribute paths, which cannot read a triples-table
                # row's properties and always come back null. A re-bound shared
                # variable decides the probe, so refuse rather than answer
                # wrongly; an unshared one, filtered or not, cannot change a
                # MINUS result.
                raise UnsupportedSparqlError(
                    f"OPTIONAL binding ?{o_name} on a subject read from a triples table (RPT) "
                    f"is not supported inside MINUS when the binding is shared"
                )
            prop = self.resolver.resolve_property(p)
            subject_alias = self.state.var_to_doc_alias[str(s)]
            if prop.is_object_property:
                if prop.edge_collection is None:
                    raise SchemaResolutionError(
                        self.resolver.no_edge_collection_message(prop, where=" in OPTIONAL")
                    )
                if not is_rebind:
                    edge_bindings.append((o_name, prop, prop.edge_collection, subject_alias))
                    seen_vars.add(o_name)
                    continue
                # Re-bound inside a MINUS / EXISTS probe: the compatibility test
                # below must hold for *some* matching edge (or there is none),
                # so the probe gets one row per edge target, padded with one
                # null row, and the per-row test is unchanged (issue #52; it
                # compared the first edge only).
                [(_, value_expr)] = self._emit_padded_rows(
                    [(o_name, prop, prop.edge_collection, subject_alias)], [], None
                )
            else:
                value_expr = read_property(self, subject_alias, prop)
                if self.resolver.fans_out(prop):
                    fan_out_vars.add(o_name)

            if is_rebind:
                # Conditional-add inside a MINUS probe (SPARQL §18.2.5.2):
                # the optional triple does NOT introduce a fresh binding;
                # it tests compatibility with the value the variable
                # already carries. The optional "matches" iff its value
                # is absent (the optional didn't fire) or equals the
                # existing binding — a null on either side is vacuously
                # compatible. The disjoint-domain "overlap" guard
                # (§8.3.4) is assembled by ``emit_minus`` from the sink.
                bound_expr = self.state.var_to_expr[o_name]
                self.builder.filter_raw(
                    f"({value_expr} == null || {bound_expr} == null || {value_expr} == {bound_expr})"
                )
                assert self.state.optional_rebind_sink is not None
                self.state.optional_rebind_sink.append((o_name, value_expr, bound_expr))
                continue

            new_bindings.append((o_name, value_expr))
            seen_vars.add(o_name)

        if noop_rebinds and len(noop_rebinds) < len(p2.triples):
            # The other triples extend a row only where the re-binding ones
            # match too; the inline emitter cannot gate them on that, so refuse
            # rather than answer wrongly (#143).
            names = ", ".join(f"?{name}" for name in noop_rebinds)
            raise UnsupportedSparqlError(
                f"OPTIONAL inside MINUS that re-binds {names}, already bound by its required side, "
                f"together with other triples is not supported"
            )
        if not new_bindings and not edge_bindings:
            # Empty OPTIONAL (e.g. only a FILTER, no triples) is a
            # no-op under our same-subject restriction — return cleanly
            # rather than emit dead AQL.
            return

        expr = getattr(node, "expr", None)
        has_filter = expr is not None and getattr(expr, "name", "") != "TrueFilter"

        # Rows, not scalars, whenever a binding can match more than once: an
        # edge (issue #48), or an attribute read one triple per list element
        # as in a required triple — any attribute under ``fan_out_list_values``
        # (issue #53), a declared multi-valued one otherwise (CDF #220).
        if edge_bindings or any(var in fan_out_vars for var, _ in new_bindings):
            self._emit_optional_rows(
                edge_bindings, new_bindings, expr if has_filter else None, fan_out_vars=fan_out_vars
            )
            return

        # Fast path: a single new binding, no inner FILTER. For both
        # attribute-path bindings (``doc.attr`` returns null when the
        # attribute is missing — SPARQL's "unbound" already) and edge
        # LETs (the LET evaluates to null when the subquery returned no
        # rows), the source expression is itself the right semantics —
        # no extra null-coalescing needed.
        if not has_filter and len(new_bindings) == 1:
            var, source_expr = new_bindings[0]
            self.state.var_to_expr[var] = source_expr
            self.state.maybe_unbound.add(var)
            return

        # Multi-binding or filtered OPTIONAL needs the all-or-nothing
        # match condition. SPARQL semantics: the OPTIONAL block matches
        # as a unit, so if *any* triple in the group fails (or the
        # inner FILTER rejects the candidate), *every* var the block
        # would have bound becomes unbound.
        #
        # The null-check predicate works for both attribute paths and
        # edge LET aliases — both evaluate to ``null`` when the
        # underlying datum is missing, so ``<expr> != null`` is the
        # uniform "this binding matched" probe.
        null_checks = [f"{source_expr} != null" for _, source_expr in new_bindings]
        if has_filter:
            # Translate the FILTER with the optional vars resolving to
            # their source expressions (the FILTER references them by
            # SPARQL name); we'll rebind to the per-binding LET aliases
            # immediately after.
            for var, source_expr in new_bindings:
                self.state.var_to_expr[var] = source_expr
            aql_filter = self._translate_expr(expr)
            match_terms = [*null_checks, aql_filter]
        else:
            match_terms = null_checks
        match_expr = " && ".join(match_terms)
        if len(match_terms) > 1:
            match_expr = f"({match_expr})"
        for var, source_expr in new_bindings:
            alias = self.builder.fresh_alias(prefix="opt")
            self.builder.let(alias, f"({match_expr} ? {source_expr} : null)")
            self.state.var_to_expr[var] = alias
            self.state.maybe_unbound.add(var)

    def _emit_optional_rows(
        self,
        edge_bindings: list[tuple[str, ResolvedProperty, str, str]],
        attr_bindings: list[tuple[str, str]],
        filter_expr: Any,
        *,
        fan_out_vars: Collection[str] = (),
    ) -> None:
        """An OPTIONAL block with object-property triples: emit its padded rows
        (:meth:`_emit_padded_rows`) and bind the block's variables to them."""
        for var, row_expr in self._emit_padded_rows(
            edge_bindings, attr_bindings, filter_expr, fan_out_vars=fan_out_vars
        ):
            self.state.var_to_expr[var] = row_expr
            self.state.maybe_unbound.add(var)

    def _emit_padded_rows(
        self,
        edge_bindings: list[tuple[str, ResolvedProperty, str, str]],
        attr_bindings: list[tuple[str, str]],
        filter_expr: Any,
        *,
        fan_out_vars: Collection[str] = (),
    ) -> list[tuple[str, str]]:
        """An OPTIONAL block with object-property triples, as a padded left join.

        Returns ``(sparql_var, row expression)`` per variable of the block and
        installs nothing: :meth:`_emit_optional_rows` binds the variables to
        them, and the MINUS / EXISTS re-bind test in :meth:`visit_LeftJoin`
        compares each row against the outer value instead (issue #52).

        SPARQL's LeftJoin keeps every compatible solution of the OPTIONAL
        block (SPARQL 1.1 §18.5), so a subject with two matching edges gives
        two solutions, and one that matches nothing keeps its single solution
        with the block's variables unbound. The block's matches become a
        correlated subquery and the outer query iterates them, padded with one
        ``null`` row when there are none — the shape the RPT cross-subject
        OPTIONAL already emits (``optional_crosssubject.py``)::

            LET <optsub> = (
              FOR <v>, <e> IN OUTBOUND <subject> @@<edges>   -- per edge triple
              [FILTER <e>.<type_field> == @<type>]          -- GENERIC_WITH_TYPE
              FILTER <subject>.<attr> != null               -- per attribute triple
            -- (an attribute that fans out, *fan_out_vars*:
            --  FOR <lv> IN FLATTEN([<subject>.<attr>]) FILTER <lv> != null,
            --  one row per list element; issue #53, CDF #220)
              [FILTER <inner filter>]
              RETURN {f0: <target identity>, f1: <subject>.<attr>, …}
            )
            FOR <optrow> IN (LENGTH(<optsub>) > 0 ? <optsub> : [null])

        The whole block is one subquery, so it still matches as a unit: an
        edge without the block's attribute, or a row the inner FILTER rejects,
        is not a match. It used to follow the first edge only
        (``LIMIT 1 … [0]``), losing a row per extra edge (issue #48). The
        legacy ``aql-translator.js#processOptionalPatterns`` did the same; this
        follows SPARQL, with pyoxigraph as the reference, instead.
        """
        child = self.builder.create_child()
        fields: list[tuple[str, str]] = []  # (sparql_var, source expression in the subquery)
        for var, prop, edge_collection, subject_alias in edge_bindings:
            v_alias = child.fresh_alias(prefix="v")
            e_alias = child.fresh_alias(prefix="e")
            # A symmetric property is read in both directions here too (#133),
            # as the required-side triple reads it (:meth:`_emit_edge_triple`).
            child.for_traversal(
                v_alias,
                e_alias,
                subject_alias,
                edge_collection,
                direction="ANY" if prop.symmetric else "OUTBOUND",
            )
            # The same edge-type filter the required-side triple applies
            # (``_emit_edge_triple``).
            if prop.mapping_style == "GENERIC_WITH_TYPE" and prop.type_field and prop.type_value:
                bind = child.bind(prop.type_value, hint=prop.type_field)
                child.filter_eq(attribute_ref(e_alias, prop.type_field), bind)
            self._guard_tenants(v_alias, child)
            fields.append((var, subject_ref(v_alias)))
        for var, source_expr in attr_bindings:
            if var in fan_out_vars:
                # One row per element, the fan-out a required triple gets
                # (``visit_BGP``): FLATTEN([attr]) is the list's elements, or
                # ``[scalar]``; a missing attribute is ``[null]``, no match.
                value_alias = child.fresh_alias(prefix="lv")
                child.for_inline(value_alias, self._fan_out_source(source_expr))
                child.filter_raw(f"{value_alias} != null")
                fields.append((var, value_alias))
            else:
                child.filter_raw(f"{source_expr} != null")
                fields.append((var, source_expr))
        if filter_expr is not None:
            # The inner FILTER reads the block's variables by SPARQL name, so
            # they resolve to their subquery expressions while it translates;
            # the visitor writes to the child meanwhile, so any bind variable
            # the FILTER needs is minted there and merged by absorb_child.
            for var, source_expr in fields:
                self.state.var_to_expr[var] = source_expr
            parent = self.builder
            self.builder = child
            try:
                aql_filter = self._translate_expr(filter_expr)
            finally:
                self.builder = parent
            child.filter_raw(aql_filter)
        names = [f"f{i}" for i in range(len(fields))]
        projection = ", ".join(f"{name}: {source}" for name, (_, source) in zip(names, fields, strict=True))
        child.return_scalar("{" + projection + "}")

        inner_aql = self.builder.absorb_child(child)
        indented = indent_aql(inner_aql)
        sub_alias = self.builder.fresh_alias(prefix="optsub")
        self.builder.let(sub_alias, f"(\n{indented}\n)")
        row_alias = self.builder.fresh_alias(prefix="optrow")
        self.builder.for_inline(row_alias, f"(LENGTH({sub_alias}) > 0 ? {sub_alias} : [null])")
        return [(var, f"{row_alias}.{name}") for name, (var, _source) in zip(names, fields, strict=True)]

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
        if _expression_variable_names(expr) & self.state.maybe_unbound:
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

    # ------------------------------------------------------------------
    # GROUP BY + aggregates — AggregateJoin(A=[…aggs…], p=Group(p=BGP, expr=keys|None))
    # ------------------------------------------------------------------
    # Map rdflib ``Aggregate_<Name>_`` → AQL aggregate function. rdflib
    # synthesises a Sample for every GROUP BY variable the query projects
    # (the SPARQL spec's "any value within the group, since they're all
    # equal anyway"); those become COLLECT key aliases instead
    # (``_is_group_key_sample``). A SAMPLE the query writes over anything
    # else is a real aggregate: AQL's MAX returns one of the group's values
    # and skips null, as SPARQL's Sample skips an unbound value (#58).
    # The class names rdflib uses (e.g. ``Aggregate_Count``) — note no
    # trailing underscore, despite ``pprintAlgebra`` rendering them as
    # ``Aggregate_Count_{...}`` (the ``_{`` is a separator before the
    # attribute-dict repr, not part of the name).
    _SPARQL_AGG_TO_AQL = {
        "Aggregate_Count": "COUNT",
        "Aggregate_Sum": "SUM",
        "Aggregate_Avg": "AVG",
        "Aggregate_Min": "MIN",
        "Aggregate_Max": "MAX",
        "Aggregate_GroupConcat": "CONCAT_SEPARATOR",
        "Aggregate_Sample": "MAX",
    }

    @staticmethod
    def _is_group_key_sample(agg: Any, group_vars: set[str]) -> bool:
        """Whether *agg* is a Sample of a GROUP BY variable — a COLLECT key.

        rdflib synthesises one for each GROUP BY variable the query projects,
        and a ``SAMPLE(?d)`` the query writes over a grouping variable is the
        same value. Any other Sample — ``SAMPLE(?a)`` over a non-key variable,
        or any SAMPLE in an ungrouped query — picks a value from the group and
        must not group on it: treating it as a key returned one row per
        distinct value (issue #58).
        """
        return (
            agg.name == "Aggregate_Sample" and isinstance(agg.vars, Variable) and str(agg.vars) in group_vars
        )

    def visit_AggregateJoin(self, node: Any) -> Any:
        group = node.p
        if getattr(group, "name", None) != "Group":
            # rdflib always wraps an AggregateJoin in a Group (even
            # ungrouped queries get ``Group(expr=None)``); a different
            # inner node would mean a SPARQL shape we haven't seen.
            raise UnsupportedSparqlError(f"AggregateJoin inner is {group.name!r}, expected 'Group'")

        # Visit the BGP / OPTIONAL / FILTER chain so every variable the
        # aggregates and group keys reference is bound in var_to_expr.
        self.visit(group.p)
        # The pre-COLLECT scope, for aggregate arguments. Only variables bound
        # before the COLLECT are visible inside ``AGGREGATE`` — a COLLECT key
        # alias there is ArangoDB ERR 1512 ("use of unknown variable … in
        # AGGREGATE expression") — but the samples pass below rebinds each
        # GROUP BY variable to its key alias for the projection.
        pattern_scope = dict(self.state.var_to_expr)
        group_exprs = list(getattr(group, "expr", None) or [])
        group_vars = {str(v) for v in group_exprs if isinstance(v, Variable)}
        # Every GROUP BY term is a COLLECT key, projected or not. rdflib only
        # synthesises a Sample for the variables the query projects, so keys
        # taken from the Samples alone dropped the rest: ``GROUP BY ?title
        # ?forum`` projecting only ?title merged forums that share a title
        # (LDBC IC5), and ``GROUP BY STR(?t)`` grouped nothing. Translate the
        # terms the Samples will not cover now, in the pre-COLLECT scope.
        projected_keys = {str(a.vars) for a in node.A if self._is_group_key_sample(a, group_vars)}
        # A GROUP BY variable the pattern never binds is unbound on every row,
        # so it is one constant key (``GROUP BY ?typo ?name`` groups by ?name).
        # Only rdflib's own in-scope set may say so: a variable the visitor
        # failed to bind is still refused, never read as null.
        pattern_vars = getattr(group.p, "_vars", None)

        def group_key_expr(var: str) -> str:
            attr_expr = pattern_scope.get(var)
            if attr_expr is not None:
                return attr_expr
            if pattern_vars is not None and var not in {str(v) for v in pattern_vars}:
                return "null"
            raise UnsupportedSparqlError(f"GROUP BY references unbound variable ?{var}")

        extra_keys: list[tuple[str | None, str]] = []  # (variable or None for an expression, AQL)
        for term in group_exprs:
            if isinstance(term, Variable):
                if str(term) in projected_keys or any(v == str(term) for v, _ in extra_keys):
                    continue
                extra_keys.append((str(term), group_key_expr(str(term))))
            else:
                extra_keys.append((None, self._translate_expr(term)))

        # Pre-allocate the COLLECT-key aliases for every Aggregate_Sample_
        # (one per GROUP BY variable), and rebind each GROUP BY variable to
        # its key alias — what the projection, HAVING and ORDER BY read after
        # the COLLECT. Aggregate *arguments* read ``pattern_scope`` instead:
        # ``COUNT(?d)`` over a grouping variable ``?d`` must count ``doc.d``,
        # since the key alias is not visible inside AGGREGATE.
        keys: list[tuple[str, str]] = []  # (alias, expression) for COLLECT
        sample_remap: dict[str, str] = {}  # __agg_N__ for samples → key alias
        key_alias_by_var: dict[str, str] = {}
        for agg in node.A:
            if not self._is_group_key_sample(agg, group_vars):
                continue
            sparql_var = str(agg.vars)
            # One COLLECT key per GROUP BY variable. A second Sample of it (a
            # ``SAMPLE(?d)`` the query writes beside the projected ``?d``)
            # reuses the key; it used to read the first key's alias as its
            # expression (``grp3 = grp2``), which a COLLECT key cannot see.
            key_alias = key_alias_by_var.get(sparql_var)
            if key_alias is None:
                key_alias = self.builder.fresh_alias(prefix="grp")
                keys.append((key_alias, group_key_expr(sparql_var)))
                key_alias_by_var[sparql_var] = key_alias
            sample_remap[str(agg.res)] = key_alias
            if sparql_var in self.state.date_shift_vars:
                self.state.date_shift_vars.add(str(agg.res))
            # Also rebind the user-facing var: post-COLLECT it must
            # reference the COLLECT key alias, not the (now out-of-scope)
            # FOR alias's attribute.
            self.state.var_to_expr[sparql_var] = key_alias
            self.state.var_to_expr[str(agg.res)] = key_alias
        for sparql_var_or_none, attr_expr in extra_keys:
            key_alias = self.builder.fresh_alias(prefix="grp")
            keys.append((key_alias, attr_expr))
            if sparql_var_or_none is not None:
                # Unprojected, but HAVING and ORDER BY may still read it.
                self.state.var_to_expr[sparql_var_or_none] = key_alias

        # Real aggregates: everything but the group-key Samples.
        aggregates: list[tuple[str, str]] = []  # (alias, "AGG(expr)")
        null_counts: dict[str, str] = {}  # argument expression → alias counting its nulls
        row_count: list[str] = []  # the one COUNT(1) alias, once an ungrouped SUM / AVG needs it
        count_into: str | None = None
        non_sample_aggs = [a for a in node.A if not self._is_group_key_sample(a, group_vars)]

        # Fast-path: a single non-DISTINCT COUNT collapses to the AQL idiom
        # ``WITH COUNT INTO <c>``. That counts rows, while SPARQL's COUNT
        # counts the rows where its argument has a value (§18.5.1.2) and an
        # unbound variable is null here (issue #46), so the idiom stands in
        # only when every row binds the argument (:meth:`_counts_every_row`).
        is_count_shorthand = (
            len(non_sample_aggs) == 1
            and non_sample_aggs[0].name == "Aggregate_Count"
            and non_sample_aggs[0].distinct != "DISTINCT"
            and self._counts_every_row(non_sample_aggs[0], pattern_scope)
        )

        for agg in non_sample_aggs:
            agg_var = str(agg.res)
            distinct = agg.distinct == "DISTINCT"
            agg_alias = self.builder.fresh_alias(prefix="agg")
            if agg.name in ("Aggregate_Min", "Aggregate_Max", "Aggregate_Sample") and self._is_date_valued(
                agg.vars
            ):
                # One of the shifted dates itself, so it compares as they do (#337).
                self.state.date_shift_vars.add(agg_var)

            if is_count_shorthand:
                count_into = agg_alias
                self.state.var_to_expr[agg_var] = agg_alias
                continue

            aql_func = self._SPARQL_AGG_TO_AQL.get(agg.name)
            if aql_func is None:
                raise UnsupportedSparqlError(f"SPARQL aggregate {agg.name!r} is not yet supported")

            if agg.name == "Aggregate_Count":
                if distinct and agg.vars == "*":
                    # Counting distinct *solutions* needs every in-scope
                    # variable as one value; ``COUNT_DISTINCT(1)`` (what this
                    # used to emit) is 1 whatever the data. Refuse until it is
                    # built and cross-validated.
                    raise UnsupportedSparqlError(
                        "COUNT(DISTINCT *) is not supported yet; count DISTINCT over named variables"
                    )
                # A variable the pattern never binds is unbound in every
                # solution, so it counts nothing: ``null`` below.
                arg_expr = self._aggregate_arg_expr(agg, pattern_scope, unbound="null", unbox=False)
                # AQL's COUNT and COUNT_DISTINCT both count null, and an
                # unbound variable is null here (issue #46), so count only
                # the rows where the argument has a value — except where
                # every row has one, and the cheaper COUNT is the same.
                if distinct:
                    # UNIQUE keeps null as one of the values; it is dropped
                    # where the count is read (projection / HAVING / ORDER
                    # BY), as GROUP_CONCAT applies its separator below.
                    aggregates.append((agg_alias, f"UNIQUE({arg_expr})"))
                    self.state.var_to_expr[agg_var] = f"LENGTH(REMOVE_VALUE({agg_alias}, null))"
                    continue
                if self._counts_every_row(agg, pattern_scope):
                    aggregates.append((agg_alias, f"COUNT({arg_expr})"))
                else:
                    aggregates.append((agg_alias, f"SUM({arg_expr} != null ? 1 : 0)"))
                    if not keys:
                        # Ungrouped over no rows, SUM is null and the
                        # SPARQL count is 0.
                        self.state.var_to_expr[agg_var] = f"NOT_NULL({agg_alias}, 0)"
                        continue
            elif agg.name == "Aggregate_GroupConcat":
                # SPARQL GROUP_CONCAT defaults to a single-space
                # separator; the user can override via ``SEPARATOR=…``,
                # which rdflib stores as an rdflib ``Literal`` on
                # ``agg.separator``. Push the separator through
                # ``_term_to_python`` so it goes into the bind-vars
                # dict as a plain string (rdflib Literals don't
                # JSON-encode cleanly).
                #
                # ``CONCAT_SEPARATOR`` is NOT a legal ``COLLECT
                # AGGREGATE`` function (ArangoDB ERR 1574 "invalid
                # aggregate expression" at runtime) — the AGGREGATE
                # clause accepts only the fixed builtin set. So we
                # aggregate the group's values with ``PUSH`` (``UNIQUE``
                # under DISTINCT) and apply CONCAT_SEPARATOR wherever
                # the aggregate variable is *read* (projection / HAVING),
                # via the var_to_expr rebinding below.
                # ``CompValue.get`` is not ``dict.get``: its second
                # positional argument controls variable substitution. Calling
                # ``agg.get("separator", " ")`` therefore returned the key
                # name ``"separator"`` when the clause omitted SEPARATOR.
                if (
                    distinct
                    and isinstance(agg.vars, Variable)
                    and str(agg.vars) in self.state.term_plan.boxed_vars
                ):
                    # De-duplicating boxes keeps 30 and 30.0 apart, as SPARQL
                    # does, but their AQL strings are one text; how a term is
                    # written is #233's other half.
                    raise UnsupportedSparqlError(
                        f"GROUP_CONCAT(DISTINCT ?{agg.vars}) over constants carried as RDF terms "
                        "is not supported yet: AQL writes some distinct terms as one string "
                        "(arango-solutions-org/arango-sparql-py#233)"
                    )
                arg_expr = self._aggregate_arg_expr(agg, pattern_scope)
                raw_sep = getattr(agg, "separator", None)
                separator = _term_to_python(raw_sep) if raw_sep is not None else " "
                sep_bind = self.builder.bind(separator, hint="sep")
                collect_func = "UNIQUE" if distinct else "PUSH"
                aggregates.append((agg_alias, f"{collect_func}({arg_expr})"))
                read = f"CONCAT_SEPARATOR({sep_bind}, {agg_alias})"
                if self._argument_may_be_unbound(agg):
                    read = self._unbound_is_error(read, arg_expr, aggregates, null_counts)
                    self.state.maybe_unbound.add(agg_var)
                self.state.var_to_expr[agg_var] = read
                continue
            else:
                if distinct and agg.name != "Aggregate_Sample":
                    # (SAMPLE(DISTINCT x) is SAMPLE(x): any value either way.)
                    # SUM / AVG / MIN / MAX with DISTINCT: AQL doesn't
                    # have native DISTINCT-aggregates, so we'd need to
                    # rewrite into a COLLECT … INTO subquery. Refuse
                    # for now so the operator notices.
                    raise UnsupportedSparqlError(
                        f"DISTINCT is only supported on COUNT aggregates; got DISTINCT inside {agg.name!r}"
                    )
                arg_expr = self._aggregate_arg_expr(agg, pattern_scope)
                read = agg_alias
                if agg.name in ("Aggregate_Min", "Aggregate_Max") and self._is_date_valued(agg.vars):
                    # A shifted date keeps its input's zone: the least or greatest
                    # instant, read back as its value (#123). ``[instant, value]``
                    # pairs order by instant; an unbound value stays null.
                    aggregates.append(
                        (
                            agg_alias,
                            f"{aql_func}({arg_expr} == null ? null : [{instant(self.builder, arg_expr)}, {arg_expr}])",
                        )
                    )
                    read = f"{agg_alias}[1]"
                else:
                    aggregates.append((agg_alias, f"{aql_func}({arg_expr})"))
                if not keys and agg.name in ("Aggregate_Sum", "Aggregate_Avg"):
                    # Ungrouped over no rows, AQL's SUM / AVG are null; SPARQL's
                    # Sum and Avg of an empty group are 0 (SPARQL 1.1
                    # §18.5.1.3-4) — the read COUNT already uses (issue #49).
                    # MIN / MAX of an empty group are unbound in both. Over rows,
                    # null is a value that is not a number, an error that stays
                    # unbound (#237), so 0 is read only when there are none.
                    if not row_count:
                        row_count.append(self.builder.fresh_alias(prefix="rows"))
                        aggregates.append((row_count[0], "COUNT(1)"))
                    read = f"({row_count[0]} == 0 ? 0 : {agg_alias})"
                if agg.name in ("Aggregate_Sum", "Aggregate_Avg"):
                    # AQL's SUM / AVG are null when a value is not a number
                    # (``SUM(["a", 1])``), as SPARQL's are an error (§18.5.1),
                    # so the result can be unbound and is joined and compared as
                    # such (#237).
                    self.state.maybe_unbound.add(agg_var)
                if agg.name in ("Aggregate_Min", "Aggregate_Max", "Aggregate_Sample"):
                    self.state.maybe_unbound.add(agg_var)
                # SAMPLE skips an unbound value, as COUNT does; the others fail.
                if agg.name != "Aggregate_Sample" and self._argument_may_be_unbound(agg):
                    read = self._unbound_is_error(read, arg_expr, aggregates, null_counts)
                    self.state.maybe_unbound.add(agg_var)
                self.state.var_to_expr[agg_var] = read
                continue

            self.state.var_to_expr[agg_var] = agg_alias

        # Ungrouped queries with no aggregates would just be a COLLECT
        # producing one row of nothing — that's a SPARQL shape we don't
        # see in practice (``SELECT ?x WHERE { … } GROUP BY ?x`` always
        # has at least the Aggregate_Sample_ for ?x). Defer until we
        # have a real corpus example.
        if not keys and not aggregates and count_into is None:
            raise UnsupportedSparqlError(
                "AggregateJoin with neither GROUP BY keys nor aggregates is not supported"
            )

        self.builder.collect(keys=keys, aggregates=aggregates, count_into=count_into)
        if keys:
            self.builder.set_empty_result_fallback()
        self._leave_pattern_scope(pattern_scope)

    def _leave_pattern_scope(self, pattern_scope: dict[str, str]) -> None:
        """After a COLLECT, only its keys and aggregates are in scope.

        A pattern variable that is not a GROUP BY key is out of scope in
        SPARQL after grouping (§18.2.4.1), and its AQL — a FOR alias's
        attribute, a document — is out of scope after the COLLECT. Left in
        ``var_to_expr``, a later join read it: a trailing ``VALUES ?s`` after
        ``SELECT (COUNT(*) AS ?k)`` compared ``doc1`` after the COLLECT, and
        ArangoDB refused it (ERR 1203, issue #116). Now such a VALUES binds a
        variable the solutions do not have, a join with every row, as SPARQL
        and pyoxigraph read it.
        """
        state = self.state
        state.var_to_expr = {
            name: expr for name, expr in state.var_to_expr.items() if pattern_scope.get(name) != expr
        }
        state.var_to_doc_alias = {}
        state.const_subject_alias = {}
        # A GROUP BY key keeps its value, the subject's IRI, and with it the
        # triples table an RPT subject is read from (``DESCRIBE ?s … GROUP BY
        # ?s``); a constant's table does not depend on the scope.
        state.var_to_rpt_class = {k: v for k, v in state.var_to_rpt_class.items() if k in state.var_to_expr}
        state.relationship_nodes = {}
        state.reified_edges = {}
        state.maybe_unbound &= set(state.var_to_expr)
        state.date_shift_vars &= set(state.var_to_expr)

    def _aggregate_arg_expr(
        self, agg: Any, scope: dict[str, str], *, unbound: str | None = None, unbox: bool = True
    ) -> str:
        """Translate the argument of a SPARQL aggregate to an AQL expression.

        Handles three input shapes rdflib produces:
          * ``vars == '*'`` (only legal for COUNT(*)) → AQL ``1``
          * ``vars`` is a Variable → look up in ``scope``, the pre-COLLECT
            bindings (a GROUP BY variable's key alias is not visible inside
            ``AGGREGATE``). A variable the pattern never binds returns
            ``unbound`` when the caller gives one (COUNT: ``null``, which
            counts nothing) and is refused otherwise.
          * ``vars`` is a richer expression node → fall through to the
            FILTER expression translator.

        A variable that can hold a boxed term is read unboxed
        (``translate/term_boxes.py``, #233), unless ``unbox`` is false: COUNT
        keeps the boxes, so ``COUNT(DISTINCT ?x)`` tells ``30`` from ``30.0``.
        """
        v = agg.vars
        if v == "*":
            return "1"
        if isinstance(v, Variable):
            mapped = scope.get(str(v))
            if mapped is None:
                if unbound is not None:
                    return unbound
                raise UnsupportedSparqlError(f"aggregate references unbound variable ?{v}")
            return self._value_of(str(v), mapped) if unbox else mapped
        return self._translate_expr(v)

    def _counts_every_row(self, agg: Any, scope: dict[str, str]) -> bool:
        """Whether ``COUNT(<agg's argument>)`` equals the number of rows.

        True for ``COUNT(*)``, and for a variable bound to the identity of a
        document this builder scans at the top level
        (:meth:`AqlQueryBuilder.scanned_aliases`): that document exists in
        every row, and ``subject_ref`` falls back to its ``_id``, so the value
        is never null. Anything else — an attribute, an OPTIONAL variable, a
        UNION arm's column, an expression — may be null in some rows.
        """
        if agg.vars == "*":
            return True
        if not isinstance(agg.vars, Variable):
            return False
        expr = scope.get(str(agg.vars))
        return expr is not None and any(
            expr == subject_ref(alias) for alias in self.builder.scanned_aliases()
        )

    def _argument_may_be_unbound(self, agg: Any) -> bool:
        """Whether the aggregate's argument can be unbound or an error in some
        solution: a variable in ``state.maybe_unbound``, or an expression whose
        AQL can be null there (``can_be_null``: one over such a variable, or
        arithmetic, which a division by zero or a non-number makes null; #237).
        """
        v = agg.vars
        if v == "*":
            return False
        return can_be_null(v, self.state.maybe_unbound.__contains__)

    def _unbound_is_error(
        self, read: str, arg_expr: str, aggregates: list[tuple[str, str]], null_counts: dict[str, str]
    ) -> str:
        """Wrap an aggregate's read so an unbound value in its group makes it unbound.

        SPARQL evaluates SUM / AVG / MIN / MAX / GROUP_CONCAT over the
        group's values, and an unbound one is an error that makes the whole
        result an error, which projects as unbound (SPARQL 1.1 §18.5.1;
        pyoxigraph agrees). AQL's SUM / AVG / MIN / MAX skip null and
        CONCAT_SEPARATOR drops it, so the group's nulls are counted beside the
        aggregate (one count per argument) and the read is null when there
        are any (issue #59). Over no rows the count is null, ``null > 0`` is
        false, and the read stands — SUM / AVG still give 0 (#49).
        """
        nulls = null_counts.get(arg_expr)
        if nulls is None:
            nulls = self.builder.fresh_alias(prefix="nulls")
            aggregates.append((nulls, f"SUM({arg_expr} == null ? 1 : 0)"))
            null_counts[arg_expr] = nulls
        return f"({nulls} > 0 ? null : {read})"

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
    # ``_bind_subject``) turns shared variables into AQL equality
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
        if _is_empty_bgp(p1) and not _is_empty_bgp(p2):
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
    # is non-empty consults :meth:`_apply_graph_scope` to attach the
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
        self.state.outer_subject_homes = self._subject_homes()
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
                self._refuse_graph_var_without_documents(graph_var)
        finally:
            # Pop in finally so an exception in the inner pattern
            # doesn't leave the scope stack corrupted for any
            # try/except higher up the call chain.
            self.state.graph_scope.pop()
            self.state.var_to_doc_alias, self.state.const_subject_alias = outer_docs, outer_consts
            self.state.outer_subject_homes = outer_homes
            self.state.graph_vars_unbound_on_entry = outer_unbound_on_entry
            self.state.graph_vars_open_on_entry = outer_open_on_entry

    @staticmethod
    def _refuse_graph_var_without_documents(graph_var: str) -> None:
        """Refuse a ``GRAPH ?g`` group no required pattern of its own binds ?g in.

        SPARQL evaluates the group once per named graph (§18.6), so a graph
        where its OPTIONAL has no match still gives a row with ?g bound. The
        translation binds ?g from the documents a pattern reads and has no
        list of the named graphs, so it would leave ?g unbound or lose rows:
        a group of only OPTIONAL, FILTER, BIND or a nested ``GRAPH <iri>``,
        or one whose OPTIONAL binds ?g before a required pattern does
        (review of #198).
        """
        raise UnsupportedSparqlError(
            f"GRAPH ?{graph_var} needs a required pattern of its own group, before any OPTIONAL "
            f"in it, that reads ?{graph_var}'s documents (a triple pattern or a sub-SELECT); "
            f"otherwise the group is evaluated once per named graph, which needs the list of "
            f"named graphs and is not supported"
        )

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
            leading = _order_bgp(
                [t for t in triples if t[1] == RDF.type and str(t[0]) in first], bound, set(entries), exits
            )
            for triple in leading:
                self._emit_triple(triple)
            bound |= {str(term) for t in leading for term in t if isinstance(term, Variable)}
            for triple in _iter_bgp_order(
                [t for t in triples if t not in leading],
                bound,
                set(entries),
                exits,
                lambda t: self._class_walk(t, types, absorbed) is not None,
            ):
                if triple in absorbed:
                    absorbed.remove(triple)  # its walk applied it
                    continue
                type_triple = self._class_walk(triple, types, absorbed)
                if type_triple is not None:
                    self._walk_back_into_class(triple, type_triple)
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
                self._refuse_generated_iri_on_triples(o, resolved.collection, role="class")
                self._emit_rpt_type_pattern(s, o, resolved)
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
                self._open_classes(s, members, f"supertype {str(o)!r}")
                return
            call = self.state.pending_calls.pop(str(s), None) if isinstance(s, Variable) else None
            if call is not None:
                alias, plan = self._open_predicate_loop(call, resolved)
            else:
                alias, plan = self._open_collection(resolved.collection, resolved=resolved), None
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
            self._enforce_tenant_scope(alias, resolved)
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
            self._bind_subject(s, alias)
            if call is not None and plan is not None:
                self._finish_predicate_loop(call, plan)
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
            if self._routes_to_triples(s):
                self._emit_rpt_property_triple(s, p, o, triple)
                return
            # A subject the query never placed, in a mapping with several
            # stores, is read where its triples can be (#191): one triples
            # table through the reader above, anything else (documents, or
            # several stores) through the routed reader. A route always
            # returns here; ``None`` leaves the triple to the readers below.
            route = route_subject(self, s, p)
            if route is not None:
                if route.one_table is not None:
                    self._emit_rpt_property_triple(s, p, o, triple, rpt_class=route.one_table)
                else:
                    emit_routed_triple(self, route, s, p, o, triple)
                return
            prop = self.resolver.resolve_property(p)
            if prop.edge_target_of:
                self._emit_edge_exit(s, prop, o)
                return
            if prop.is_object_property:
                self._emit_edge_triple(s, prop, o, triple)
                return
            alias = self._ensure_subject_alias(s, prop)
            if emit_attribute_across_copies(self, alias, prop, o, triple):
                return
            if alias not in self.state.copy_members:
                # A union row reading its own document has a row per copy
                # that can hold the attribute (:func:`.copies.read_from_own_copy`):
                # reading another copy here too would repeat its value.
                alias = self._attribute_source(alias, prop)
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
                        self.builder.for_inline(value_alias, self._fan_out_source(attr_path))
                        self._record_var_expr(o, value_alias)
                    else:
                        self._record_var_expr(o, attr_path)
                elif existing != attr_path and str(o) in self.state.maybe_unbound:
                    # An earlier OPTIONAL can leave the variable unbound, and
                    # an unbound variable matches any value (§18.3, #193):
                    # every value read joins where it is null, the equal one
                    # where it is bound, and the variable takes the value read
                    # (one per element of a multi-valued attribute).
                    read = attr_path
                    if fan_out:
                        read = self.builder.fresh_alias(prefix="lv")
                        self.builder.for_inline(read, self._fan_out_source(attr_path))
                        self._join_maybe_unbound(str(o), existing, read, f"{read} == {existing}")
                    elif str(o) not in self.state.rarely_unbound or stored_point(alias, prop) is not None:
                        self._join_maybe_unbound(str(o), existing, read, f"{read} == {existing}")
                    else:
                        # A computed value, null only where it errors: split
                        # the document scan, as for a subject, so the bound
                        # value keeps an attribute index (``?t :age ?b`` with
                        # ``?b`` from ``?a + 1`` went from 0.19 s to 2.8 s with
                        # the FILTER; review of #236). Not for an OPTIONAL or
                        # VALUES value: often null, its split cost 9-170x.
                        field_path = prop.field_path
                        self._join_maybe_unbound(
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
                    self.builder.filter_raw(self._value_match_expr(attr_path, existing, fan_out=fan_out))
                # else: the same expression is already bound — the
                # triple just re-states what we already knew, no-op.
            elif isinstance(o, (Literal, URIRef)):
                bind = self.builder.bind(
                    _term_to_python(o),
                    # The hint only decorates the placeholder name; skip it
                    # for a name that is not an identifier (it used to raise).
                    hint=prop.field_name if is_aql_identifier(prop.field_name) else None,
                )
                if self.resolver.fans_out(prop):
                    self.builder.filter_raw(self._value_match_expr(attr_path, bind, fan_out=True))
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
    # Internal: alias / FOR-clause management
    # ------------------------------------------------------------------
    def _open_predicate_loop(self, call: PredicateCall, resolved: ResolvedClass) -> tuple[str, LoopPlan]:
        """Open the entity's loop as a registered predicate's handler plans it
        (:mod:`.predicates`); the plan's SORT / LIMIT and bindings follow in
        :meth:`_finish_predicate_loop`, once the class's own tests are in."""
        if resolved.shard_family is not None:
            raise call.refuse(f"{resolved.iri} is sharded across collections; a predicate loop reads one")
        handler = self.resolver.predicates[call.predicate]
        prop = None
        if call.arguments and isinstance(call.arguments[0], URIRef):
            candidate = self.resolver.resolve_property(call.arguments[0])
            if not candidate.is_object_property:
                prop = candidate
        resolved_call = resolve_call(call, resolved, prop)
        had_loop = self.builder.has_for_clause()
        alias = self.builder.fresh_alias()
        plan = handler(resolved_call, LoopEmitter(self.builder, alias))
        if (plan.sort is not None or plan.limit is not None) and had_loop:
            raise call.refuse(
                "a SORT or LIMIT must apply to the query's first loop; "
                "here another pattern opens a loop before it"
            )
        unknown = sorted(set(plan.bindings) - {str(v) for v in call.subjects[1:]})
        if unknown:
            raise call.refuse(f"the handler bound variables not in its subject list: {unknown}")
        self.builder.for_source(alias, plan.source, search=plan.search, options=plan.options)
        if self.builder.collection_bound_to(plan.source) != resolved.collection:
            # Another source (a view can link several collections): only the
            # class's own documents are its members, whatever the handler
            # restricts. Before the plan's SORT / LIMIT, so they count the
            # class's matches. Left out on the collection itself, where it
            # would only stand between a vector index and its SORT.
            coll = self.builder.bind(resolved.collection, hint="coll")
            self.builder.filter_raw(f"IS_SAME_COLLECTION({coll}, {alias})")
        self.state.doc_to_collection[alias] = resolved.collection
        self.state.doc_to_class[alias] = resolved
        self._apply_graph_scope(alias)
        return alias, plan

    def _finish_predicate_loop(self, call: PredicateCall, plan: LoopPlan) -> None:
        """The plan's SORT, LIMIT and bindings, in the one form ArangoDB
        serves from a vector index: one FILTER before the SORT, and the score
        computed once. Any other form fails the query (ERR 1554) rather than
        running slowly, so a score that is also bound is a LET."""
        bindings = dict(plan.bindings)
        if plan.sort is not None:
            self.builder.merge_last_filters()
            sort = plan.sort
            bound = [name for name, expression in bindings.items() if expression == sort]
            if bound:
                sort = self.builder.fresh_alias(prefix="score")
                self.builder.let(sort, plan.sort)
                bindings.update(dict.fromkeys(bound, sort))
            self.builder.sort_here(sort, descending=plan.descending)
        if plan.limit is not None:
            self.builder.limit_here(plan.limit)
            if str(call.entity) in self.state.narrowed_searches:
                self.resolver.warn_search_limit_first(call.predicate)
        for name, expression in bindings.items():
            if name in self.state.var_to_expr:
                raise UnsupportedSparqlError(
                    f"?{name}, bound by a registered predicate, is already bound", code="E_PREDICATE"
                )
            self.state.var_to_expr[name] = expression

    def _open_collection(
        self,
        collection: str,
        *,
        resolved: ResolvedClass | None = None,
    ) -> str:
        """Mint a fresh alias and emit a FOR clause over *collection*.

        Plain case: emits ``FOR <alias> IN <collection>``. The legacy
        code dedupes by ``fromClauses`` set; we mint a fresh alias per
        call for now (the optimizer in ArangoDB collapses identical
        FORs in the common case). Deduplication can land alongside
        multi-triple BGP join optimization.

        Sharded case (PRD §6.5.3): when *resolved* is supplied and its
        :attr:`ResolvedClass.shard_family` is non-``None``, the FOR is
        replaced by a ``FOR <alias> IN UNION_DISTINCT((FOR a IN
        @@shard1 RETURN a), …)`` fan-out spanning every family member.
        Downstream FILTERs / RETURNs reference ``alias`` exactly the
        way they would for a plain FOR — the union row exposes the
        same columns as a row from any single shard. The builder also
        prepends ``WITH @@shard1, @@shard2, …`` to the rendered query
        so the cluster optimiser locks the family at parse time.

        ``resolved`` is optional because some FOR sites (notably the
        default-collection fallback in :meth:`_ensure_subject_alias`)
        have no ``ResolvedClass`` in hand — the default collection
        cannot, by definition, belong to a customer-declared shard
        family, so plain FOR is the only correct emission there.
        """
        if resolved is not None and resolved.style == "RPT":
            self._refuse_tenant_scoped_triples(resolved.collection)
        alias = self.builder.fresh_alias()
        if resolved is not None and resolved.shard_family is not None:
            # Sharded class: fan out over every member of the family.
            # The visitor still tracks the alias under the *base*
            # collection (the one the resolver selected) so subsequent
            # joins / tenant scoping match exactly the same way they
            # would for a single-shard deployment — downstream code
            # never has to special-case shard fan-out.
            self.builder.for_sharded(alias, resolved.shard_family)
        else:
            self.builder.for_(alias, collection)
        self.state.doc_to_collection[alias] = collection
        self.state.doc_collections[alias] = frozenset(
            resolved.shard_family or (collection,) if resolved is not None else (collection,)
        )
        if resolved is not None:
            self.state.doc_to_class[alias] = resolved
        # Named-graph scoping: when a SPARQL GRAPH wrapper is active
        # (visit_Graph pushed onto state.graph_scope), every FOR
        # opened inside it gets a filter on the document's graph
        # field. Outside any GRAPH wrapper this is also where
        # strict default-graph mode (default_graph_includes_named=False)
        # injects ``FILTER alias.<graph_field> == null`` — kept in
        # one place so PG / LPG / RPT collections all share the same
        # scoping recipe. See ADR-0001.
        self._apply_graph_scope(alias)
        if resolved is None:
            # The default collection, opened for a subject no class placed
            # (and by DESCRIBE): its documents can be of tenant-scoped
            # classes (an LPG shared collection, a PG default set to one), so
            # they are held to the tenant like a walked document (#118).
            self._guard_tenants(alias)
        return alias

    def _graph_scope_test(self, alias: str) -> str | None:
        """The FILTER the active named-graph scope puts on *alias*, without
        binding anything; ``None`` when there is none to apply.

        As :meth:`_apply_graph_scope`, except that a GRAPH variable not bound
        yet is not bound here (whatever document binds it applies the scope);
        the document must still be in some named graph (#195).
        """
        lhs = attribute_ref(alias, self.resolver.graph_field)
        if not self.state.graph_scope:
            return None if self.resolver.default_graph_includes_named else f"{lhs} == null"
        graph_term = self.state.graph_scope[-1]
        if isinstance(graph_term, URIRef):
            return f"{lhs} == {self.builder.bind(str(graph_term), hint='graph')}"
        existing = self.state.var_to_expr.get(str(graph_term))
        if existing is None:
            return f"{lhs} != null"
        if str(graph_term) in self.state.maybe_unbound:
            return f"{lhs} != null && ({existing} == null || {lhs} == {existing})"
        return f"{lhs} == {existing}"

    def _refuse_tenant_scoped_triples(self, collection: str) -> None:
        """Refuse reading a triples table a tenant-scoped RPT class uses.

        RPT rows live in a denormalised triples table whose columns are
        fixed (subject_uri / predicate / object_uri / object_value); a
        per-document ``tenant_field`` would not exist as a column. Refuse
        rather than silently skip: every read of the table comes here (a
        type pattern, a subject routed to a pure triple store, the
        cross-subject OPTIONAL), whichever class it reads through, since
        the table holds the tenant-scoped class's rows too (issue #118).
        """
        scoped = [c for c in self.resolver.tenant_scoped_classes(rpt=True) if c.collection == collection]
        if not scoped:
            return
        cls = scoped[0]
        raise CrossTenantJoinError(
            f"RPT-style class {cls.iri!r} declares phys:tenantField {cls.tenant_field!r} on "
            f"triples table {collection!r}, but RPT triples rows have fixed columns and no tenant "
            f"discriminator; tenant scoping for RPT is not supported in v1.0 (PRD §6.5.1)"
        )

    def _apply_graph_scope(self, alias: str) -> None:
        """Attach the active named-graph scope to a freshly-opened FOR.

        Called from :meth:`_open_collection` immediately after the FOR
        is emitted (and after :meth:`_enforce_tenant_scope` runs, so the
        graph filter sits adjacent to the tenant filter when both
        apply). Three cases:

        1. **No active GRAPH scope, lax default (the v0.9 default).**
           ``default_graph_includes_named=True`` — every document is
           visible regardless of its ``graph_field`` value. Emit
           nothing; preserves the existing translation goldens'
           AQL shape.
        2. **No active GRAPH scope, strict mode.**
           ``default_graph_includes_named=False`` — restrict to
           documents in the default graph. Emit
           ``FILTER alias.<graph_field> == null`` so docs without
           the attribute (or with it explicitly null) match, named
           graphs do not.
        3. **Active GRAPH scope.** The scope term is either a
           constant ``URIRef`` (one bind variable, one ``FILTER ==``)
           or a ``Variable``. For a variable: if it's already bound
           in ``var_to_expr`` (e.g. the GRAPH variable also appears
           outside the scope), emit an equality filter against the
           prior binding so the join fires; otherwise this FOR is
           the canonical binding and we record
           ``var_to_expr[?g] = alias.<graph_field>`` for downstream
           SELECT / FILTER / additional FORs to reuse.

           ``GRAPH ?g`` ranges over the *named* graphs only (SPARQL 1.1
           §13.3): a document whose graph field is null is in the default
           graph, so it is filtered out (``alias.<graph_field> != null``).
           Without that FILTER the default graph's documents matched with
           ``?g`` unbound (#195). A ``?g`` an earlier OPTIONAL or VALUES
           ``UNDEF`` can leave unbound joins any named graph and takes it
           (SPARQL 1.1 §18.3), as a VALUES join does
           (:func:`.subselect._bind_outer_scope`).
        """
        graph_field = self.resolver.graph_field
        lhs = attribute_ref(alias, graph_field)
        if not self.state.graph_scope:
            if not self.resolver.default_graph_includes_named:
                # Strict default-graph mode — match SPARQL §8.3
                # semantics literally. AQL treats a missing attribute
                # as null, so this also matches docs that pre-date
                # the graph_field convention.
                self.builder.filter_raw(f"{lhs} == null")
            return

        graph_term = self.state.graph_scope[-1]
        if isinstance(graph_term, URIRef):
            bind = self.builder.bind(str(graph_term), hint="graph")
            self.builder.filter_eq(lhs, bind)
            return

        # graph_term is a Variable (validated in visit_Graph). Only a named
        # graph's documents are in scope (#195): ``!= null`` where nothing
        # else excludes the default graph's.
        var_name = str(graph_term)
        existing = self.state.var_to_expr.get(var_name)
        if existing is not None and var_name in self.state.maybe_unbound:
            if var_name in self.state.graph_vars_unbound_on_entry:
                # An OPTIONAL of this GRAPH group bound ?g first.
                self._refuse_graph_var_without_documents(var_name)
            # Unbound on this row (an OPTIONAL or VALUES UNDEF outside the
            # GRAPH): compatible with any named graph, and takes it.
            self.builder.filter_raw(f"{lhs} != null")
            self.builder.filter_raw(f"({existing} == null || {lhs} == {existing})")
            self.state.var_to_expr[var_name] = f"NOT_NULL({existing}, {lhs})"
            self.state.maybe_unbound.discard(var_name)
            return
        if existing is None:
            # First FOR inside this scope: this alias's graph_field
            # is the canonical binding for ?g. Downstream sibling FORs
            # in the same scope will fall into the ``existing`` branch
            # and emit an equality FILTER, which is how SPARQL's
            # implicit-join semantics fire for the graph variable.
            self.builder.filter_raw(f"{lhs} != null")
            self.state.var_to_expr[var_name] = lhs
        else:
            # ?g is already bound — either by a prior FOR in this
            # same GRAPH scope, or by a sibling pattern outside the
            # GRAPH wrapper that binds ?g from a different source.
            # Either way the join is the same shape: equality between
            # this alias's graph_field and the existing expression.
            self.builder.filter_raw(f"{lhs} == {existing}")

    def _guard_tenants(self, doc: str, builder: AqlQueryBuilder | None = None) -> None:
        """FILTER *doc* by :meth:`_tenant_test`, when the mapping scopes tenants."""
        test = self._tenant_test(doc, builder)
        if test is not None:
            (builder or self.builder).filter_raw(test)

    def _tenant_test(self, doc: str, builder: AqlQueryBuilder | None = None) -> str | None:
        """Hold a document a walk reached to the tenant (issue #118).

        *doc* is an AQL document expression: an edge's far vertex, the source
        of a backward walk, a document read from the default collection, or
        the endpoint of a relationship node read on its own
        (``DOCUMENT(k._from)``). No class opened it, so no class applied its
        tenant FILTER. A document of a tenant-scoped class (its collection,
        and its label in a shared one) must carry the tenant; a document of
        any other class passes. Without a tenant context such documents are
        not visible, as a reader with no tenant sees none of them.

        One ternary per tenant field, keyed by the collection read from
        ``_id``: an AND of per-class ``(!in_class || tenant)`` terms over the
        hops of a ``:p+`` path made ArangoDB's planner expand it until it
        ran out of memory. Collection and label lists are bound once per
        sub-query. Classes under several tenant roots (``phys:tenantEntity``)
        cannot be scoped by one tenant, so such a walk is refused.
        """
        classes = self.resolver.tenant_scoped_classes()
        if not classes:
            return None
        roots = sorted({c.tenant_entity for c in classes if c.tenant_entity})
        if len(roots) > 1:
            raise CrossTenantJoinError(
                f"the mapping scopes classes under several tenant roots ({', '.join(roots)}); a walk "
                f"can reach documents of any of them, and one tenant cannot scope them all (PRD §6.5.1)"
            )
        if self.tenant_id is not None and self.state.tenant_bind_placeholder is None:
            self.state.tenant_bind_placeholder = self.builder.bind(self.tenant_id, hint="tenant")
        # Per (tenant field, label field): the collections whose every
        # document is scoped, and per shared collection the scoped labels. A
        # label is scoped only in the collection that declares it: a
        # non-tenant class may reuse it elsewhere (review P6).
        groups: dict[tuple[str, str | None], dict[str, set[str]]] = {}
        for cls in classes:
            assert cls.tenant_field is not None  # tenant_scoped_classes guarantees it
            label_field = cls.type_field if cls.type_field and cls.type_value else None
            by_collection = groups.setdefault((cls.tenant_field, label_field), {})
            for name in cls.shard_family or (cls.collection,):
                labels = by_collection.setdefault(name, set())
                if label_field and cls.type_value:
                    labels.add(cls.type_value)
        # Null-safe and warning-free for a missing document (a dangling edge
        # end): PARSE_IDENTIFIER(null) and INTERSECTION(null, …) warn.
        empty, slash = self._guard_bind("", "empty"), self._guard_bind("/", "slash")
        collection = f"FIRST(SPLIT(NOT_NULL({doc}._id, {empty}), {slash}))"
        terms = []
        for (tenant_field, label_field), by_collection in sorted(groups.items(), key=repr):
            condition = f"{collection} IN {self._guard_bind(sorted(by_collection), 'tenant_colls')}"
            if label_field:
                # The collection's own scoped labels, looked up in one bound
                # object: one term per group, however many collections.
                labels_by_collection = {
                    name: sorted(labels) for name, labels in sorted(by_collection.items())
                }
                condition += (
                    f" && LENGTH(INTERSECTION(TO_ARRAY({attribute_ref(doc, label_field)}), TRANSLATE("
                    f"{collection}, {self._guard_bind(labels_by_collection, 'tenant_labels')}, "
                    f"{self._guard_bind([], 'none')}))) > 0"
                )
            check = (
                f"{attribute_ref(doc, tenant_field)} == {self.state.tenant_bind_placeholder}"
                if self.tenant_id is not None
                else "false"
            )
            terms.append(f"({condition} ? {check} : true)")
        return " && ".join(terms)

    def _guard_bind(self, value: Any, hint: str) -> str:
        """A bind parameter for the tenant test's constants, made once per
        visitor (one sub-query), so a long path does not mint one per hop.
        Not shared with child visitors: a bind minted in a child that is
        later discarded would be missing, and an unused one is refused."""
        key = (hint, repr(value))
        cached = self.state.guard_binds.get(key)
        if cached is None:
            cached = self.state.guard_binds[key] = self.builder.bind(value, hint=hint)
        return cached

    def _guard_relationship_endpoints(self, alias: str, classes: list[ResolvedClass]) -> None:
        """A relationship node (D8) read on its own is an edge document:
        both its endpoints are held to the tenant (issue #118). In a union
        with vertex classes, a row with no ``_from`` is not an edge."""
        if not any(c.style == "EDGE" for c in classes) or not self.resolver.tenant_scoped_classes():
            return
        tests = [self._tenant_test(f"DOCUMENT({alias}.{end})") for end in ("_from", "_to")]
        self.builder.filter_raw(f"({alias}._from == null || ({' && '.join(t for t in tests if t)}))")

    def _enforce_tenant_scope(
        self, alias: str, resolved: ResolvedClass, builder: AqlQueryBuilder | None = None
    ) -> None:
        """Emit the per-entity tenant FILTER for an opened FOR alias.

        PRD §6.5.1: every read of a tenant-scoped entity gets a
        ``FILTER doc.<tenant_field> == @tenant_id`` predicate so the
        result set never crosses tenant boundaries. The bind value
        comes from the visitor's ``tenant_id`` (typically populated
        from the session's ``X-Tenant-Id`` header) and is cached on
        the binding state so every FOR in the same query references
        the same bind variable.

        Cross-tenant joins are rejected here too: when a second
        class in the same BGP reports a ``tenant_entity`` that
        differs from the one already committed to, the visitor
        raises :class:`CrossTenantJoinError` rather than emit AQL
        that joins across tenant roots. Two classes that share the
        same ``tenant_entity`` value (e.g. ``Person`` and ``Doc``
        both rooted at ``"Org"``) compose freely.

        One class only: a read of several classes goes through
        :func:`.tenant_scope.enforce_classes_tenant_scope`, which holds each
        document to its own class's field when they differ (#218).
        """
        placeholder = self._tenant_placeholder(resolved)
        if placeholder is not None:
            assert resolved.tenant_field is not None  # _tenant_placeholder guarantees it
            (builder or self.builder).filter_eq(attribute_ref(alias, resolved.tenant_field), placeholder)

    def _tenant_placeholder(self, resolved: ResolvedClass) -> str | None:
        """Commit the query to *resolved*'s tenant root and return the tenant
        bind placeholder; ``None`` for a class that is not tenant-scoped.

        Raises :class:`CrossTenantJoinError` for a second tenant root, or a
        tenant-scoped class with no tenant context (PRD §6.5.1)."""
        if resolved.tenant_field is None:
            return None
        if resolved.tenant_entity is not None:
            committed = self.state.tenant.entity
            if committed is None:
                admitted = self.state.tenant.admitted - {resolved.tenant_entity}
                if admitted:
                    raise CrossTenantJoinError(
                        f"SPARQL query reads entities under tenant root {resolved.tenant_entity!r} after a "
                        f"read that admitted documents under {', '.join(sorted(admitted))!r} by their tenant "
                        f"id alone; one tenant cannot scope both roots (PRD §6.5.1)"
                    )
                self.state.tenant.entity = resolved.tenant_entity
            elif committed != resolved.tenant_entity:
                # Not only a join: a UNION of separately rooted arms is refused
                # too, since one tenant cannot scope both roots (#211).
                raise CrossTenantJoinError(
                    f"SPARQL query reads entities under two tenant roots, "
                    f"{committed!r} and {resolved.tenant_entity!r}, joined or not; "
                    f"one tenant cannot scope both, so a query across tenant roots "
                    f"is forbidden (PRD §6.5.1)"
                )
        if self.tenant_id is None:
            # A tenant-scoped class with no tenant context would
            # silently leak rows across tenants — refuse rather than
            # emit unbound AQL.
            raise CrossTenantJoinError(
                f"class {resolved.iri!r} is tenant-scoped under "
                f"{resolved.tenant_entity or '<unspecified>'!r} but no "
                f"tenant context was supplied to the translator "
                f"(missing X-Tenant-Id header or "
                f"ARANGO_SPARQL_DEFAULT_TENANT env)"
            )
        if self.state.tenant_bind_placeholder is None:
            self.state.tenant_bind_placeholder = self.builder.bind(self.tenant_id, hint="tenant")
        return self.state.tenant_bind_placeholder

    @staticmethod
    def _refuse_generated_iri_on_triples(iri: Any, table: str, *, role: str) -> None:
        """Refuse a class or predicate IRI the mapping invented
        (``urn:arango-sparql:concept#…``) where a triples table would compare it.

        A triples table stores the data's own IRIs in its predicate and
        ``rdf:type`` rows, never one :class:`SchemaResolver` generated for a
        mapping label, so the FILTER could only ever return no rows: a silent
        wrong answer (AGENTS.md, "never emit silently wrong AQL"). Schema
        detection without an ontology describes a triple store per table, with
        no classes or properties of its own (PRD §6.3.2).
        """
        if not is_synthetic_iri(iri):
            return
        if role == "class":
            advice = (
                "To query it by class, supply an ontology that declares the data's class "
                'IRIs with phys:mappingStyle "RPT"'
            )
        else:
            advice = "Use the predicate IRI the data stores"
        raise SchemaResolutionError(
            f"{role} {str(iri)!r} is an IRI generated from the mapping, which the triples "
            f"table {table!r} never stores, so it would match no rows: a schema detected "
            f"without an ontology describes a triple store per table, with no classes or "
            f"properties of its own (PRD §6.3.2). {advice}"
        )

    def _emit_rpt_type_pattern(
        self,
        subject: Any,
        class_iri: URIRef,
        resolved: ResolvedClass,
    ) -> None:
        """Emit the AQL for ``?s a :C`` against an RPT-style class.

        RPT (RDF Property Triples, PRD §6.1 / §6.6) stores every
        triple as a row in a denormalised ``_triples``-style
        collection with ``subject_uri`` / ``predicate`` /
        ``object_uri`` / ``object_value`` columns (overridable per
        class via ``phys:*Column``). A type pattern ``?s a :C``
        becomes a row scan with two equality FILTERs — one on the
        ``rdf:type`` predicate IRI and one on the class IRI in the
        ``object_uri`` column — and binds ``?s`` to the row's
        ``subject_uri`` value so subsequent property triples on the
        same variable can read the same triples table.

        Mirrors the legacy ``rpt-translator.js`` ``translateSelectRPT``
        loop's first branch.
        """
        triples_alias = self._open_collection(resolved.collection, resolved=resolved)
        rdf_type_bind = self.builder.bind(str(RDF.type), hint="rdftype")
        class_bind = self.builder.bind(str(class_iri), hint="cls")
        self.builder.filter_eq(attribute_ref(triples_alias, resolved.predicate_column), rdf_type_bind)
        self.builder.filter_eq(attribute_ref(triples_alias, resolved.object_uri_column), class_bind)
        if isinstance(subject, Variable):
            name = str(subject)
            subj_expr = attribute_ref(triples_alias, resolved.subject_column)
            existing_alias = self.state.var_to_doc_alias.get(name)
            existing_expr = self.state.var_to_expr.get(name)
            if existing_alias is None and existing_expr is None:
                # First binding — record the RPT context AND the
                # subject-URI expression so a follow-up property
                # triple knows it's RPT-bound.
                self.state.var_to_doc_alias[name] = triples_alias
                self.state.var_to_expr[name] = subj_expr
                self.state.var_to_rpt_class[name] = resolved
                return
            # ``?s`` was already bound by an earlier triple — could
            # be a sibling type pattern (multi-class subject) or a
            # PG/RPT mixed binding. Emit an equality FILTER so the
            # cross-product collapses to the SPARQL join.
            existing_uri_expr = (
                subject_ref(existing_alias)
                if existing_alias and name not in self.state.var_to_rpt_class
                else existing_expr
            )
            if existing_uri_expr != subj_expr:
                # An earlier OPTIONAL can leave a value-bound ?s unbound
                # (SPARQL 1.1 §18.3): the row joins every subject of the class
                # and ?s takes it (#190), as the RPT property-triple join does.
                joined = (
                    existing_alias is None
                    and existing_expr is not None
                    and self._join_maybe_unbound(
                        name,
                        existing_expr,
                        subj_expr,
                        _column_equals(resolved.subject_column, existing_expr),
                        alias=triples_alias,
                    )
                )
                if not joined:
                    self.builder.filter_raw(f"{subj_expr} == {existing_uri_expr}")
            # If the prior binding was PG (no rpt_class entry) and
            # this one is RPT, record the RPT class too so subsequent
            # property triples on this var dispatch through the RPT
            # reader. The PG side already has its own FOR open and
            # the equality FILTER joins them — exactly the §3.4
            # mixed-model BGP join.
            self.state.var_to_rpt_class.setdefault(name, resolved)
            return
        if isinstance(subject, URIRef):
            uri_bind = self.builder.bind(str(subject), hint="uri")
            self.builder.filter_eq(attribute_ref(triples_alias, resolved.subject_column), uri_bind)
            self.state.const_subject_rpt_class.setdefault(str(subject), resolved)
            return
        raise UnsupportedSparqlError(
            f"RPT type pattern subject term type {type(subject).__name__!r} is not supported"
        )

    def _routes_to_triples(self, subject: Any) -> bool:
        """Whether ``subject :p ?o`` reads the RPT triples table.

        True for a subject an RPT type pattern already bound, and — when
        the whole mapping is one triple store
        (:meth:`SchemaResolver.triple_store_class`) — for any subject no
        document FOR has bound: a constant IRI, a variable bound only to a
        value (an earlier triple's object, a ``VALUES`` row), or a variable
        seen for the first time. In a triple store those triples can only
        be in the table, so routing there is the one correct reading, not a
        guess. Records the routing in ``var_to_rpt_class``.
        """
        if isinstance(subject, Variable) and str(subject) in self.state.var_to_rpt_class:
            return True
        if isinstance(subject, URIRef) and str(subject) in self.state.const_subject_rpt_class:
            return True
        store = self.resolver.triple_store_class()
        if store is None:
            return False
        if isinstance(subject, URIRef):
            return True
        if isinstance(subject, Variable) and str(subject) not in self.state.var_to_doc_alias:
            self.state.var_to_rpt_class[str(subject)] = store
            return True
        return False

    def _emit_rpt_property_triple(
        self,
        subject: Variable | URIRef,
        predicate: URIRef,
        obj: Any,
        triple: tuple[Any, Any, Any],
        *,
        rpt_class: ResolvedClass | None = None,
    ) -> None:
        """Emit the AQL for ``?s :p ?o`` where ``?s`` is RPT-bound.

        *rpt_class* is the table :func:`.mixed_store.route_subject` chose for
        a subject the query never placed (#191). That choice is this triple's
        only: the subject's next triple may be in another store, so it is
        not recorded as the subject's class, and a subject first seen here
        is bound to its value, not opened as a triples row.

        Opens a fresh FOR over the same triples table, FILTERs by the
        predicate IRI and joins on the subject URI captured in
        :attr:`_BindingState.var_to_expr`. Object binding follows the
        legacy ``rpt-translator.js`` shape:

        * Variable object → bind to
          ``NOT_NULL(t.object_uri, t.object_value)`` so the same var
          can later be joined against either a URI or a literal
          column from another triple.
        * IRI object → equality FILTER on either ``object_uri`` or
          ``object_value`` (legacy permissively matched both columns
          to handle datasets where the loader stored URIs in the
          value column).
        * Literal object → equality FILTER on ``object_value`` only,
          since RDF literals never live in the URI column.
        """
        routed = rpt_class is not None
        if rpt_class is None and isinstance(subject, URIRef):
            known = self.state.const_subject_rpt_class.get(str(subject)) or self.resolver.triple_store_class()
            if known is None:
                raise AqlEmitError(
                    f"RPT property triple on constant subject {subject} outside a triple store"
                )
            rpt_class = known
        elif rpt_class is None:
            rpt_class = self.state.var_to_rpt_class[str(subject)]
        self._refuse_generated_iri_on_triples(predicate, rpt_class.collection, role="predicate")
        triples_alias = self._open_collection(rpt_class.collection, resolved=rpt_class)
        # Record the per-class metadata so the OBJECT variable, if
        # bound here, joins through the same column overrides the
        # subject's class declared.
        pred_bind = self.builder.bind(str(predicate), hint="pred")
        self.builder.filter_eq(attribute_ref(triples_alias, rpt_class.predicate_column), pred_bind)
        new_subj_expr = attribute_ref(triples_alias, rpt_class.subject_column)
        if isinstance(subject, URIRef):
            uri_bind = self.builder.bind(str(subject), hint="uri")
            self.builder.filter_eq(new_subj_expr, uri_bind)
        else:
            # Join on subject URI: the subject's value lives in
            # ``var_to_expr`` (set by the type pattern emitter, or by an
            # earlier triple that bound it as an object). A subject seen
            # for the first time in a triple store binds here, the same
            # way the type pattern emitter binds it.
            subj_expr = self.state.var_to_expr.get(str(subject))
            if subj_expr is None:
                if not routed and self.resolver.triple_store_class() is None:
                    raise AqlEmitError(f"RPT property triple references unbound subject ?{subject}")
                if not routed:
                    self.state.var_to_doc_alias[str(subject)] = triples_alias
                self.state.var_to_expr[str(subject)] = new_subj_expr
            elif subj_expr != new_subj_expr and not self._join_maybe_unbound(
                # An earlier OPTIONAL can leave the subject unbound (SPARQL 1.1
                # §18.3): the row joins every triple and the subject takes the
                # triple's, as a VALUES join does (4184932; #190).
                str(subject),
                subj_expr,
                new_subj_expr,
                _column_equals(rpt_class.subject_column, subj_expr),
                alias=triples_alias,
            ):
                self.builder.filter_raw(f"{new_subj_expr} == {subj_expr}")
        # OBJECT — variable / IRI / literal each take a different shape.
        coalesce_expr = triple_object_ref(triples_alias, rpt_class)
        if isinstance(obj, Variable):
            o_name = str(obj)
            existing = self.state.var_to_expr.get(o_name)
            if existing is None:
                self.state.var_to_expr[o_name] = coalesce_expr
            elif existing != coalesce_expr and not self._join_maybe_unbound(
                o_name, existing, coalesce_expr, f"{coalesce_expr} == {existing}"
            ):
                # Object var was bound by a prior triple to a
                # different expression (PG ``doc._uri``, another RPT
                # COALESCE on a different alias, or an attribute
                # lookup); emit equality FILTER so the cross-product
                # gets pruned to the SPARQL join — same recipe as
                # the PG path.
                self.builder.filter_raw(f"{coalesce_expr} == {existing}")
            return
        if isinstance(obj, URIRef):
            uri_bind = self.builder.bind(str(obj), hint="obj")
            # Match either column — datasets that loaded URIs into
            # ``object_value`` (rare but observed in legacy fixtures)
            # still bind correctly. Mirrors the legacy
            # ``rpt-translator.js`` OR-filter.
            self.builder.filter_raw(triple_object_is_iri(triples_alias, rpt_class, uri_bind))
            return
        if isinstance(obj, Literal):
            val_bind = self.builder.bind(_term_to_python(obj), hint="obj")
            self.builder.filter_eq(attribute_ref(triples_alias, rpt_class.object_value_column), val_bind)
            return
        raise UnsupportedSparqlError(
            f"RPT property triple object term type {type(obj).__name__!r} "
            f"is not supported (triple {triple!r})"
        )

    def _emit_edge_triple(
        self,
        subject: Any,
        prop: Any,
        obj: Any,
        triple: tuple[Any, Any, Any],
    ) -> None:
        """Emit an AQL traversal for an object-property triple.

        Implements the PRD §6.1 relationship styles:

        * ``DEDICATED_COLLECTION`` (PG-typed edge) — one edge collection
          per relationship type → ``FOR v, e IN OUTBOUND <s> @@edgeColl``.
        * ``GENERIC_WITH_TYPE`` (LPG-typed edge) — shared edge collection
          discriminated by ``phys:typeField`` / ``phys:typeValue`` →
          the same traversal plus ``FILTER e.<typeField> == @<typeValue>``.

        ``RPT_EDGE`` (RDF triple-store object property) is NOT routed
        here — it goes through the ``_triples`` reader once the RPT
        emitter lands (PRD §6.6 RPT row, tracked separately).

        The traversal target vertex's ``_uri`` is bound to the SPARQL
        object the same way the BGP entity reader binds subject ``_uri``,
        so a chain like ``?a :knows ?b . ?b a :Person ; :name ?n``
        joins on ``?b._uri`` automatically via the existing
        :meth:`_bind_subject` machinery — no new join logic needed.
        """
        if prop.mapping_style == "RPT_EDGE":
            # Reached only when the subject is NOT RPT-bound (an RPT-bound
            # subject takes _emit_rpt_property_triple). An RPT_EDGE's
            # "edge collection" is the triples table — a document
            # collection — so a traversal over it fails at execution with
            # ERR 1218. Refuse at translate time instead of emitting AQL
            # that cannot run. Found by the schema_live tier: LPG ``Doc``
            # subject + RPT ``TAGGED_WITH`` predicate.
            raise UnsupportedSparqlError(
                f"object property {prop.iri!r} is stored as RDF triples "
                f"(RPT_EDGE) but its subject is bound to a non-RPT "
                f"collection; joining a PG/LPG subject onto triples rows is "
                f"not supported yet (PRD §3.4 / §6.6 mixed-model row). Bind "
                f"the subject through its RPT class, or map the relationship "
                f"to an edge collection"
            )
        if prop.edge_collection is None:
            raise SchemaResolutionError(self.resolver.no_edge_collection_message(prop))

        if prop.reified_edge:
            # D8: the object is an edge, not a vertex to walk back from.
            self._emit_reified_entry(subject, prop, obj)
            return
        reverse_source = self._reverse_traversal_source(subject, prop, obj)
        if reverse_source is not None:
            # The subject is unknown but the object is a document: walk the
            # edge backwards from it. One edge collection can reach several
            # subject classes (LDBC ``?m :hasCreator ?p`` finds posts and
            # comments alike), but it can also reach a copy of the same IRI
            # in another collection (the W3C loader stores a typed resource
            # in ``Document`` and in its class collection, each with its own
            # edges), which duplicated rows (W3C ``sparqldl-07``). So keep
            # the vertices in the collections the forward plan reads.
            v_alias = self.builder.fresh_alias(prefix="v")
            e_alias = self.builder.fresh_alias(prefix="e")
            self.builder.for_traversal(
                v_alias,
                e_alias,
                reverse_source,
                prop.edge_collection,
                direction="ANY" if prop.symmetric else "INBOUND",
            )
            self._filter_edge_type(prop, e_alias)
            self._keep_subject_collections(v_alias, prop)
            self._guard_tenants(v_alias)
            self.state.doc_to_collection[v_alias] = prop.edge_collection
            self._record_vertex_home(v_alias, self.resolver.domain_classes(prop.iri), domain_of=prop.iri)
            self._bind_subject(subject, v_alias)
            return

        subject_alias = self._ensure_subject_alias(subject, prop)
        v_alias = self.builder.fresh_alias(prefix="v")
        e_alias = self.builder.fresh_alias(prefix="e")
        self.builder.for_traversal(
            v_alias,
            e_alias,
            subject_alias,
            prop.edge_collection,
            direction="ANY" if prop.symmetric else "OUTBOUND",
        )
        self._filter_edge_type(prop, e_alias)
        self._guard_tenants(v_alias)
        # ``v_alias`` is the traversal vertex and is what binds to the SPARQL
        # object (a reified relationship binds the edge instead:
        # :meth:`_emit_reified_entry`).
        self.state.doc_to_collection[v_alias] = prop.edge_collection
        self._record_vertex_home(v_alias, self._usable_range(prop))
        self._bind_vertex_object(obj, v_alias, prop, triple)

    def _emit_reified_entry(self, subject: Any, prop: Any, obj: Any) -> None:
        """``?s p ?k`` for a reified relationship ``p`` (LDBC plan decision D8).

        RDF reifies a relationship that carries data as a node: LDBC writes
        ``?p :knows ?k . ?k :hasPerson ?f ; :creationDate ?d``. In ArangoDB
        that node is the edge document (its ``_uri`` is the node's IRI, its
        attributes the node's data), so ``?k`` binds to the traversal's edge,
        not its far vertex; the far vertex is recorded for an exit predicate
        (:meth:`_emit_edge_exit`), and ``?k :creationDate ?d`` reads the edge
        through the ordinary attribute path.
        """
        bound_edge = self.state.var_to_doc_alias.get(str(obj)) if isinstance(obj, Variable) else None
        source = self.state.reified_sources.get(bound_edge) if bound_edge is not None else None
        if bound_edge is not None and source is not None:
            # The exit walked this edge backwards already: its source is the
            # subject. Another relationship's edge is no ``prop`` triple.
            if self.state.reified_edges[bound_edge][0] != prop.iri:
                self.builder.filter_raw("false")
            self._bind_vertex_object(subject, source, prop)
            return
        subject_alias = self._ensure_subject_alias(subject, prop)
        v_alias = self.builder.fresh_alias(prefix="v")
        e_alias = self.builder.fresh_alias(prefix="e")
        self.builder.for_traversal(
            v_alias,
            e_alias,
            subject_alias,
            prop.edge_collection,
            direction="ANY" if prop.symmetric else "OUTBOUND",
        )
        self._filter_edge_type(prop, e_alias)
        self._guard_tenants(v_alias)
        self.state.reified_edges[e_alias] = (prop.iri, v_alias)
        self.state.doc_collections[e_alias] = frozenset({prop.edge_collection})
        if isinstance(obj, Variable):
            self.state.relationship_nodes.setdefault(str(obj), set()).add(prop.iri)
        self._bind_vertex_object(obj, e_alias, prop)

    def _emit_edge_exit(self, subject: Any, prop: Any, obj: Any) -> None:
        """``?k p ?o`` for an exit predicate of reified relationships (D8):
        ``?o`` is the vertex at the far end of the edge ``?k`` is bound to.

        ``?k`` must already be bound to such an edge by its entry predicate
        (the join order puts the triple whose subject is known first). An
        exit that does not belong to that edge's relationship matches
        nothing, as in RDF; a declared ``rdfs:range`` keeps only vertices of
        that class (LDBC ``likes`` reaches a Post by ``hasPost`` and a
        Comment by ``hasComment``).
        """
        e_alias = self.state.var_to_doc_alias.get(str(subject)) if isinstance(subject, Variable) else None
        found = self.state.reified_edges.get(e_alias) if e_alias is not None else None
        if found is None and e_alias is None and self._walk_exit_backwards(subject, prop, obj):
            return
        if found is None:
            raise UnsupportedSparqlError(
                f"{prop.iri!r} leads from a relationship node to its target, so its subject "
                f"{subject} must be bound by the relationship's entry predicate (one of "
                f"{', '.join(prop.edge_target_of)}) in the same group pattern"
            )
        relationship, v_alias = found
        if relationship not in prop.edge_target_of:
            # No such triple in RDF: no rows, but the object stays bound so
            # it can still be projected.
            self.builder.filter_raw("false")
        elif self._usable_range(prop):
            classes = self._concrete_classes(prop.range_iris)
            tests = []
            for collection in sorted({c.collection for c in classes}):
                members = [c for c in classes if c.collection == collection]
                coll = f"IS_SAME_COLLECTION({self.builder.bind(collection, hint='coll')}, {v_alias})"
                label = self._class_tests(self.builder, v_alias, members, f"the rdfs:range of {prop.iri!r}")
                tests.append(coll if not label else f"({coll} && {label[0]})")
            self.builder.filter_raw(tests[0] if len(tests) == 1 else "(" + " || ".join(tests) + ")")
        self._bind_vertex_object(obj, v_alias, prop)

    def _walk_exit_backwards(self, node: Any, prop: Any, obj: Any) -> bool:
        """``?k p ?o`` with ``?k`` not bound yet and ``?o`` known: walk the
        relationship backwards from ``?o`` (LDBC IC5's ``?mem :hasPerson
        ?fr`` with ``?fr`` from a sub-select), binding ``?k`` to the edge and
        recording its source vertex for the entry triple (``?forum
        :hasMember ?mem``), which the same BGP must hold. Forwards, every
        forum would be read and its members compared to ``?fr``.

        ``False`` when that cannot be done (no single relationship, or the
        object cannot be found as a document); the caller then refuses.
        """
        if not isinstance(node, Variable) or str(node) in self.state.var_to_expr:
            return False
        relationships = set(prop.edge_target_of) & self.state.bgp_entries.get(str(node), set())
        if len(relationships) != 1:
            return False
        target = self._object_document(obj, prop.range_iris)
        if target is None:
            return False
        relationship = self.resolver.resolve_property(next(iter(relationships)))
        assert relationship.edge_collection is not None  # reified: resolver guarantees it
        src_alias = self.builder.fresh_alias(prefix="v")
        e_alias = self.builder.fresh_alias(prefix="e")
        self.builder.for_traversal(
            src_alias,
            e_alias,
            target,
            relationship.edge_collection,
            direction="ANY" if relationship.symmetric else "INBOUND",
        )
        self._filter_edge_type(relationship, e_alias)
        self._guard_tenants(src_alias)
        self.state.reified_edges[e_alias] = (relationship.iri, target)
        self.state.reified_sources[e_alias] = src_alias
        self.state.relationship_nodes.setdefault(str(node), set()).add(relationship.iri)
        self._bind_subject(node, e_alias)
        if isinstance(obj, Variable) and str(obj) not in self.state.var_to_doc_alias:
            self.state.var_to_doc_alias[str(obj)] = target
        return True

    def _bind_vertex_object(self, obj: Any, alias: str, prop: Any, triple: Any = None) -> None:
        """Bind the object of an edge-backed triple to the document at *alias*.

        A fresh variable takes the document, so a follow-up ``?o a :Person``
        or ``?o :name ?n`` reuses it instead of opening an unrelated FOR. A
        variable already bound (a type pattern placed first, another edge
        landing on it) or a constant IRI is matched on its identity, which
        keeps the join from becoming a cross product. A literal object of an
        object property only matches if the literal *is* the IRI, which is
        ill-defined for documents, so it is refused.
        """
        target = subject_ref(alias)
        if isinstance(obj, Variable):
            name = str(obj)
            existing_alias = self.state.var_to_doc_alias.get(name)
            existing_expr = self.state.var_to_expr.get(name)
            if existing_alias is None and existing_expr is None:
                self._bind_subject(obj, alias)
                return
            existing = subject_ref(existing_alias) if existing_alias else existing_expr
            if (
                existing_alias is None
                and existing_expr is not None
                and self._join_maybe_unbound(name, existing_expr, target, f"{target} == {existing_expr}")
            ):
                self.state.var_to_doc_alias[name] = alias
                return
            if existing != target:
                self.builder.filter_raw(f"{target} == {existing}")
            return
        if isinstance(obj, URIRef):
            self.builder.filter_raw(subject_matches(alias, self.builder.bind(str(obj), hint="uri")))
            return
        where = f" (triple {triple!r})" if triple is not None else ""
        raise UnsupportedSparqlError(
            f"object property {prop.iri!r} with non-IRI object is not supported{where}"
        )

    def _filter_edge_type(self, prop: Any, e_alias: str) -> None:
        """``GENERIC_WITH_TYPE`` shares one edge collection across many
        relationship types; the discriminator FILTER is what keeps an
        ``?a :knows ?b`` traversal from also returning ``:worksAt`` /
        ``:livesIn`` rows that happen to ride the same collection."""
        if prop.mapping_style == "GENERIC_WITH_TYPE" and prop.type_field and prop.type_value:
            bind = self.builder.bind(prop.type_value, hint=prop.type_field)
            self.builder.filter_eq(attribute_ref(e_alias, prop.type_field), bind)

    def _reverse_traversal_source(self, subject: Any, prop: Any, obj: Any) -> str | None:
        """The alias to traverse ``prop`` backwards from, or ``None``.

        Only when the subject is a variable nothing has bound yet: a bound
        subject is walked forwards as before. The object must be found as a
        document (:meth:`_object_document`).
        """
        if not isinstance(subject, Variable):
            return None
        name = str(subject)
        if name in self.state.var_to_doc_alias or name in self.state.var_to_expr:
            return None
        return self._object_document(obj, prop.range_iris)

    def _object_document(self, obj: Any, range_iris: tuple[str, ...]) -> str | None:
        """The alias of the document a known object is, opening it if needed.

        A variable bound to a document is that document. A variable known
        only by its value (a sub-select column, a VALUES row, a UNION row) or
        a constant IRI is looked up in the property's ``rdfs:range`` classes
        (every one of a repeated range, a supertype's members: issue #122),
        when they are stored as documents, by an indexed ``_uri`` match:
        walking an edge backwards from it beats scanning every possible
        subject (LDBC: ``?m :hasCreator ?fr`` with ``?fr`` from a sub-select
        scanned every message). ``None`` when the object cannot be found
        that way. The range is trusted as where the object is stored, as
        :meth:`_route_by_domain` trusts the domain: an object stored outside
        it is not found (PRD §6.1). An object already bound to a document
        is walked from every document carrying its IRI
        (:meth:`_every_copy`).
        """
        if isinstance(obj, Variable):
            name = str(obj)
            alias = self.state.var_to_doc_alias.get(name)
            if alias is not None:
                return self._every_copy(alias, range_iris)
            value = self.state.var_to_expr.get(name)
            if value is None:
                return None
        elif isinstance(obj, URIRef):
            known = self.state.const_subject_alias.get(str(obj))
            if known is not None:
                return self._every_copy(known, range_iris)
            value = None
        else:
            return None
        by_collection = self._range_classes(range_iris)
        if not by_collection:
            return None
        # A value an earlier OPTIONAL can leave unbound joins any document
        # (SPARQL 1.1 §18.3, #193): the lookup keeps every range document
        # when it is null, and the variable then takes the document's identity.
        open_value = value is not None and str(obj) in self.state.maybe_unbound

        def join(builder: AqlQueryBuilder, alias: str, value: str | None = value) -> None:
            if value is None:
                builder.filter_raw(subject_matches(alias, self.builder.bind(str(obj), hint="uri")))
            elif open_value:
                self._emit_unbound_join(value, _subject_equals(value), alias=alias, builder=builder)
            else:
                builder.filter_raw(subject_matches_value(alias, value))

        if len(by_collection) == 1:
            ((collection, classes),) = by_collection.items()
            alias = self._open_collection(collection, resolved=classes[0])
            for test in self._class_tests(self.builder, alias, classes, "the rdfs:range"):
                self.builder.filter_raw(test)
            enforce_classes_tenant_scope(self, alias, classes)
            join(self.builder, alias)
        else:
            # The range's classes span several collections: one indexed
            # lookup per collection, each read as a document of its classes.
            arms = []
            for collection, classes in by_collection.items():
                child = self.builder.create_child()
                inner = child.fresh_alias()
                child.for_(inner, collection)
                for test in self._class_tests(child, inner, classes, "the rdfs:range"):
                    child.filter_raw(test)
                enforce_classes_tenant_scope(self, inner, classes, builder=child)
                join(child, inner)
                child.return_scalar(inner)
                arms.append(self.builder.absorb_child(child))
            alias = self.builder.fresh_alias()
            self.builder.for_union(alias, arms, scans_documents=True)
            self.state.doc_collections[alias] = frozenset(by_collection)
            # The named-graph scope applies to the union row, as one
            # collection's scan applies it (:meth:`_open_collection`): an
            # unbound ``GRAPH ?g`` is bound here. A per-arm test could only
            # filter, and left ``?g`` unbound (AqlEmitError).
            self._apply_graph_scope(alias)
        if open_value:
            # Bound, the document is the one the value names, so its identity
            # is the same value; unbound, it is whichever document matched.
            self.state.var_to_doc_alias[str(obj)] = alias
            self.state.var_to_expr[str(obj)] = subject_ref(alias)
            self.state.maybe_unbound.discard(str(obj))
        elif value is not None:
            # The variable keeps its value expression; its document is this.
            self.state.var_to_doc_alias[str(obj)] = alias
        else:
            self.state.const_subject_alias[str(obj)] = alias
        return alias

    def _attribute_source(self, alias: str, prop: ResolvedProperty) -> str:
        """The documents to read *prop*'s attribute from, for the subject at *alias*.

        One IRI can be several documents (a PG entity of two classes), and
        an attribute is stored on the copy in its property's ``rdfs:domain``
        (trusted as where the subjects are, as for routing). A subject bound
        to a copy elsewhere (``:a :knows ?b . ?b a :Employee ; :salary ?s``
        binds ``?b`` to the ``Person`` copy the edge reached) read the
        attribute from that copy and missed it (#120, #105). When the bound
        document is known to be outside the domain's collections, the
        attribute is read from every copy with the subject's IRI in them
        (:meth:`_every_copy`). Otherwise — it is in one of them, its
        collection is not known, or no domain is declared — it is read from
        the bound document, as before, so the usual read costs nothing more.
        """
        domain = self.resolver.domain_classes(prop.iri)
        by_collection = self._range_classes(domain)
        if not by_collection:
            return alias
        known = self._doc_collections(alias)
        if not known or known <= set(by_collection):
            # Unknown (a vertex walked over a property with no declared
            # range): read the bound document, as for a backward walk with no
            # range (:meth:`_every_copy`) — looking in every domain collection
            # would cost a lookup per collection on every row (LDBC's shared
            # ``id`` names ten), for a layout that rarely needs it.
            return alias
        return self._every_copy(alias, domain, only_outside=True, missing=prop)

    def _doc_collections(self, alias: str) -> frozenset[str]:
        """The collections the document at *alias* is known to be in; empty
        when that is not known (a traversal vertex with no class home)."""
        known = self.state.doc_collections.get(alias)
        if known is not None:
            return known
        resolved = self.state.doc_to_class.get(alias)
        if resolved is not None:
            return frozenset(resolved.shard_family or (resolved.collection,))
        # Not ``doc_to_collection``: a traversal vertex is recorded there
        # under the edge collection it was reached through.
        return frozenset()

    def _every_copy(
        self,
        alias: str,
        range_iris: tuple[str, ...],
        *,
        only_outside: bool = False,
        missing: ResolvedProperty | None = None,
    ) -> str:
        """The documents carrying the IRI of the document at *alias* that an
        edge can point at, as one alias to walk backwards from (issue #105).

        One IRI can be several documents (an entity of two classes, one
        document per named graph), and an edge points at one of them, not
        necessarily the one bound: walking back from that one alone missed
        the others' edges, where the forward plan, which joins on the IRI,
        finds them. The copies are looked up by an indexed ``_uri`` match in
        the collections of the property's declared ``rdfs:range`` (trusted
        as where the object is stored, PRD §6.1), each read as a document of
        that class would be: its tenant FILTER, and the active named-graph
        scope (:meth:`_graph_scope_test`) — the scope's graph, not the bound
        document's: an object bound outside ``GRAPH :g`` is walked inside it
        from its copy in ``:g``. The bound
        document is kept too when it is in none of those collections, so an
        edge into it is never lost; the arms are disjoint, so each document
        is walked once (a plain ``UNION``: ``UNION_DISTINCT`` compares whole
        documents, LDBC IC8 PG ran 0.06 s → 0.18 s with it).

        *only_outside* (an attribute read, :meth:`_attribute_source`): the
        bound document always, and its copies only when it is outside the
        collections (and, given *missing*, a property, lacks that
        attribute); a document inside them is read alone, at no lookup.

        With no declared range (the W3C loader's layout, for one) the walk
        starts from the bound document alone, as before: looking in every
        mapped collection would read collections the database may not have
        (ERR 1203, the ``Document`` default of the ``/sparql`` route among
        them), so an edge into another copy there is a known limit (#105).
        A union row standing for every copy of its IRI (``copy_members``)
        is the exception: its members, which the union has just read, are
        walked from, range or not (a property path into it, #242).
        """
        by_collection = self._range_classes(range_iris)
        row = self.state.copy_members.get(alias)
        if row is not None and not only_outside:
            # A union row standing for every copy of its IRI: an edge into a
            # member's copy outside the range was found from that copy's own
            # row, which the copy check may have dropped (review of #171).
            # With no range too (a path into the row, #242): the union has
            # just read the members, so they exist.
            for collection, classes in row.members.items():
                by_collection.setdefault(collection, classes)
        if not by_collection:
            return alias
        in_scope = self._graph_scope_test
        arms = []
        bound = self.builder.create_child()
        inner = bound.fresh_alias()
        bound.for_inline(inner, f"[{alias}]")
        if not only_outside:
            elsewhere = " || ".join(
                f"IS_SAME_COLLECTION({bound.bind(c, hint='coll')}, {inner})" for c in by_collection
            )
            bound.filter_raw(f"!({elsewhere})")
        bound.return_scalar(inner)
        arms.append(self.builder.absorb_child(bound))
        for collection, classes in by_collection.items():
            child = self.builder.create_child()
            inner = child.fresh_alias()
            child.for_(inner, collection)
            if only_outside:
                # Only for a bound document outside the collections: ArangoDB
                # hoists this test, which does not depend on the loop, above
                # the lookup, so a document inside them costs none (#120).
                outside = " || ".join(
                    f"IS_SAME_COLLECTION({child.bind(c, hint='coll')}, {alias})" for c in by_collection
                )
                child.filter_raw(f"!({outside})")
                if missing is not None:
                    # Nor for one that carries the attribute itself: reading
                    # its copies too returned its value twice (review of #141).
                    child.filter_raw(f"!({stored_exists(child, alias, missing)})")
            child.filter_raw(subject_matches_value(inner, subject_ref(alias)))
            scope = in_scope(inner)
            if scope is not None:
                child.filter_raw(scope)
            # A copy looked up by ``_uri``: no class test holds it to *classes*.
            enforce_classes_tenant_scope(self, inner, classes, builder=child, class_tested=False)
            child.return_scalar(inner)
            arms.append(self.builder.absorb_child(child))
        copies = self.builder.fresh_alias()
        self.builder.for_union(copies, arms, scans_documents=True)
        return copies

    def _class_walk(
        self,
        triple: tuple[Any, Any, Any],
        types: dict[str, list[tuple[Any, Any, Any]]],
        absorbed: list[tuple[Any, Any, Any]],
    ) -> tuple[Any, Any, Any] | None:
        """The type pattern a backward walk over *triple* can apply, or ``None``.

        ``?s :p ?o`` qualifies when ``?s`` is not bound yet, ``?o`` is a
        document (a variable bound to one, or a constant already read), ``:p``
        is a plain edge with a declared ``rdfs:range`` of document classes
        (where the object's copies are looked for, :meth:`_every_copy`), and
        *types* holds exactly one type pattern for ``?s`` that no walk has
        applied yet, of a class stored as documents in one collection (not
        RPT, not a supertype, not sharded). Without the walk, that type
        pattern would scan its class and walk ``:p`` forwards from every
        document of it (:meth:`_walk_back_into_class`).
        """
        s, p, o = triple
        if not isinstance(s, Variable) or not isinstance(p, URIRef) or p == RDF.type:
            return None
        name = str(s)
        if (
            name in self.state.var_to_doc_alias
            or name in self.state.var_to_expr
            or name in self.state.bgp_entries
        ):
            return None
        pending = [t for t in types.get(name, []) if t not in absorbed]
        if len(types.get(name, [])) != 1 or len(pending) != 1:
            return None
        if isinstance(o, Variable):
            if str(o) not in self.state.var_to_doc_alias:
                return None
        elif not (isinstance(o, URIRef) and str(o) in self.state.const_subject_alias):
            return None
        try:
            prop = self.resolver.resolve_property(p)
            resolved = self.resolver.resolve_class(pending[0][2])
        except SchemaResolutionError:
            return None
        if (
            not prop.edge_collection
            or prop.reified_edge
            or prop.mapping_style == "RPT_EDGE"
            or self.resolver.is_edge_exit(p)
            or resolved.style in ("RPT", "UNION")
            or resolved.shard_family is not None
            or not self._range_classes(prop.range_iris)
        ):
            return None
        return pending[0]

    def _walk_back_into_class(self, triple: tuple[Any, Any, Any], type_triple: tuple[Any, Any, Any]) -> None:
        """``?s :p ?o . ?s a :C`` with ``?o`` a document: walk ``:p`` backwards
        from ``?o`` and keep the vertices in ``:C``, instead of scanning ``:C``
        and walking ``:p`` forwards from each of its documents.

        The walk keeps exactly the vertices the type pattern's scan would
        read — its collection, label, named-graph scope and tenant — so the
        vertex is the class's document itself, never a copy tested in its
        place (PR #101's mistake, reverted in #103). It starts from every
        document carrying ``?o``'s IRI in ``:p``'s range, and from ``?o``'s
        own document (:meth:`_every_copy`), where the forward walk compared
        the IRI of whatever it reached: the same (document, edge) pairs,
        unless an edge points at a copy of ``?o`` that is neither of those —
        stored outside the declared range, which is trusted as for any
        backward walk (PRD §6.1).
        """
        s, p, o = triple
        prop = self.resolver.resolve_property(p)
        resolved = self.resolver.resolve_class(type_triple[2])
        assert prop.edge_collection is not None  # _class_walk checked it
        target = (
            self.state.var_to_doc_alias[str(o)]
            if isinstance(o, Variable)
            else self.state.const_subject_alias[str(o)]
        )
        source = self._every_copy(target, prop.range_iris)
        v_alias = self.builder.fresh_alias(prefix="v")
        e_alias = self.builder.fresh_alias(prefix="e")
        self.builder.for_traversal(
            v_alias, e_alias, source, prop.edge_collection, direction="ANY" if prop.symmetric else "INBOUND"
        )
        self._filter_edge_type(prop, e_alias)
        # What the type pattern's scan applies (:meth:`_open_collection`,
        # then Case 1 of :meth:`_emit_triple`), applied to the vertex.
        self._apply_graph_scope(v_alias)
        self.builder.filter_raw(
            f"IS_SAME_COLLECTION({self.builder.bind(resolved.collection, hint='coll')}, {v_alias})"
        )
        if resolved.type_field and resolved.type_value:
            bind = self.builder.bind(
                resolved.type_value,
                hint=resolved.type_field if is_aql_identifier(resolved.type_field) else None,
            )
            self.builder.filter_raw(
                type_predicate(v_alias, resolved.type_field, bind, is_array=resolved.type_field_is_array)
            )
        self._enforce_tenant_scope(v_alias, resolved)
        self.state.doc_to_collection[v_alias] = resolved.collection
        self.state.doc_to_class[v_alias] = resolved
        self._bind_subject(s, v_alias)

    def _record_vertex_home(
        self, v_alias: str, class_iris: tuple[str, ...], *, domain_of: str | None = None
    ) -> None:
        """Record the class a traversal vertex is a document of, when the
        property's domain or range (*class_iris*) puts it in one collection
        under one tenant scoping, so a GRAPH scope can re-read it there
        (:meth:`_reopen_at_home`). The traversal itself reaches any
        collection; with no such class the vertex has no known home.

        The collections of those classes, however many, are recorded too: the
        declared range (domain) is trusted as where the vertex is stored (PRD
        §6.1), so an attribute read knows it needs no other copy
        (:meth:`_attribute_source`)."""
        try:
            classes = self._concrete_classes(class_iris, domain_of=domain_of)
        except SchemaResolutionError:
            return
        if not classes or any(c.style == "RPT" for c in classes):
            return
        self.state.doc_collections[v_alias] = frozenset(
            name for c in classes for name in (c.shard_family or (c.collection,))
        )
        if (
            len({c.collection for c in classes}) == 1
            and len({(c.tenant_field, c.tenant_entity) for c in classes}) == 1
        ):
            self.state.doc_to_class[v_alias] = classes[0]

    def _range_classes(self, range_iris: tuple[str, ...]) -> dict[str, list[ResolvedClass]]:
        """The document classes of a declared ``rdfs:range`` (each of a
        repeated range, a supertype's members), by the collection each is
        stored in (a sharded class in each member of its family); empty when
        there is no range or it is not stored as documents (RPT)."""
        if not range_iris or not self._declared_range(range_iris, "an rdfs:range"):
            return {}
        try:
            classes = self._concrete_classes(range_iris)
        except SchemaResolutionError:
            return {}
        if not classes or any(c.style == "RPT" for c in classes):
            return {}
        out: dict[str, list[ResolvedClass]] = {}
        for c in classes:
            for name in c.shard_family or (c.collection,):
                out.setdefault(name, []).append(c)
        return dict(sorted(out.items()))

    def _usable_range(self, prop: ResolvedProperty) -> tuple[str, ...]:
        """*prop*'s range classes, or none when the range names an undeclared
        class (:meth:`_declared_range`)."""
        if prop.range_iris and self._declared_range(prop.range_iris, f"the rdfs:range of {prop.iri!r}"):
            return prop.range_iris
        return ()

    def _declared_range(self, range_iris: tuple[str, ...], where: str) -> bool:
        """Whether every class of a range is declared. One that is not says
        nothing about where the objects are, so the range is not used to look
        them up (#126): the walk starts from the bound document, as with no
        range. Looking in the default collection instead, as a domain does,
        would read a collection the database may not have (ERR 1203, #109)."""
        if self.resolver.permissive_class_resolution:
            return True
        undeclared = [iri for iri in range_iris if not self.resolver.declares_class(iri)]
        for iri in undeclared:
            self.resolver.warn_undeclared_range(iri, where)
        return not undeclared

    def _concrete_classes(
        self, class_iris: tuple[str, ...] | list[str], *, domain_of: str | None = None
    ) -> list[ResolvedClass]:
        """Resolve *class_iris*, without duplicates: a ``UNION`` supertype
        stands for its members (:meth:`SchemaResolver.supertype_members`), a
        reified relationship for its edges
        (:meth:`SchemaResolver.relationship_edge_class`, plan D8).

        *domain_of* (a property IRI) reads *class_iris* as its ``rdfs:domain``:
        an undeclared class there stands for the default collection
        (:meth:`SchemaResolver.undeclared_class_fallback`, #126), unless strict
        subject resolution refuses that fallback; then it raises, as a type
        pattern on it does."""
        out: list[ResolvedClass] = []
        for iri in class_iris:
            if (
                domain_of is not None
                and not self.resolver.strict_subject_resolution
                and not self.resolver.permissive_class_resolution
                and not self.resolver.declares_class(iri)
            ):
                fallback = self.resolver.undeclared_class_fallback(iri, f"the rdfs:domain of {domain_of!r}")
                if fallback not in out:
                    out.append(fallback)
                continue
            if self.resolver.is_reified_entry(iri):
                # A reified relationship in a domain (D8): its edges.
                edge_class = self.resolver.relationship_edge_class(iri)
                if edge_class not in out:
                    out.append(edge_class)
                continue
            resolved = self.resolver.resolve_class(iri)
            members = self.resolver.supertype_members(iri) if resolved.style == "UNION" else (resolved,)
            out.extend(m for m in members if m not in out)
        return out

    def _keep_subject_collections(self, v_alias: str, prop: Any) -> None:
        """Restrict a reverse traversal's vertex to the subject's collections.

        The forward plan reads an untyped subject from its property's
        ``rdfs:domain`` collections (:meth:`_route_by_domain`), else from the
        default collection; the reverse walk keeps only vertices there, and
        applies the tenant FILTER the forward plan's class would have. A
        strict mapping with no domain has no forward plan to match (it
        refuses the subject), so its vertices stay as the edge finds them.
        """
        classes = self._concrete_classes(self.resolver.domain_classes(prop.iri), domain_of=prop.iri)
        if any(c.style == "RPT" for c in classes):
            classes = []  # as _route_by_domain: an RPT domain does not route
        if classes:
            collections = sorted({c.collection for c in classes})
        elif not self.resolver.strict_subject_resolution:
            collections = [self.resolver.default_collection]
        else:
            return
        tests = [f"IS_SAME_COLLECTION({self.builder.bind(c, hint='coll')}, {v_alias})" for c in collections]
        self.builder.filter_raw(tests[0] if len(tests) == 1 else "(" + " || ".join(tests) + ")")
        # The vertex is held to every tenant-scoped class of its collection
        # by the caller's walk test (``_guard_tenants``); the domain classes'
        # roots are committed here (#218; it used to filter on classes[0]).
        for cls in classes:
            self._tenant_placeholder(cls)

    def _route_by_domain(self, subject: Any, prop: Any) -> str | None:
        """Open the collection ``prop``'s ``rdfs:domain`` puts *subject* in.

        For a subject no type pattern named — a constant IRI, a variable
        bound only to a value, a fresh variable — the property's domain says
        what it is (RDF: every subject of the property belongs to the
        domain), read by :meth:`_open_classes`. A ``UNION`` supertype in the
        domain stands for its members. Returns ``None`` when the domain
        cannot help (none declared, or an RPT class).
        """
        class_iris = self.resolver.domain_classes(prop.iri)
        if not class_iris:
            return None
        classes = self._concrete_classes(class_iris, domain_of=prop.iri)
        if any(c.style == "RPT" for c in classes):
            return None
        return self._open_classes(subject, classes, f"the rdfs:domain of {prop.iri!r}")

    def _open_classes(self, subject: Any, classes: list[ResolvedClass], what: str) -> str:
        """Open the documents of *classes* and bind *subject* to them.

        One collection opens that collection, with its label test in LPG (an
        any-of test for several LABEL classes sharing it). Classes spanning
        several collections (PG's Post ∪ Comment) read all of them
        (:meth:`_open_class_union`, plan decision D9). *what* names the
        source of the classes in error messages (a domain, a supertype).
        """
        by_collection: dict[str, list[ResolvedClass]] = {}
        for c in classes:
            by_collection.setdefault(c.collection, []).append(c)
        if len(by_collection) > 1:
            return self._open_class_union(subject, by_collection, what)
        anchor = classes[0]
        alias = self._open_collection(anchor.collection, resolved=anchor)
        for test in self._class_tests(self.builder, alias, classes, what):
            self.builder.filter_raw(test)
        enforce_classes_tenant_scope(self, alias, classes)
        self._guard_relationship_endpoints(alias, classes)
        self._bind_opened_subject(subject, alias, matched=False)
        return alias

    def _bind_opened_subject(self, subject: Any, alias: str, *, matched: bool) -> None:
        """Tie *subject* to the documents just opened at *alias*.

        A constant subject is one document: joined to its earlier alias, or
        matched on its IRI here unless *matched* (the union arms already
        did). A variable binds to the alias; one the union arms already
        matched to its value just records the alias.
        """
        if not isinstance(subject, URIRef):
            if matched:
                self.state.var_to_doc_alias[str(subject)] = alias
                return
            self._bind_subject(subject, alias)
            return
        previous = self.state.const_subject_alias.get(str(subject))
        if previous is not None:
            self.builder.filter_raw(subject_matches_value(alias, subject_ref(previous)))
            return
        if not matched:
            uri_bind = self.builder.bind(str(subject), hint="uri")
            self.builder.filter_raw(subject_matches(alias, uri_bind))
        self.state.const_subject_alias[str(subject)] = alias

    def _class_tests(
        self, builder: AqlQueryBuilder, alias: str, classes: list[ResolvedClass], what: str
    ) -> list[str]:
        """The class test for a document of *classes*, all in one collection.

        Nothing when the collection holds only those classes (PG); an any-of
        label test when they are LABEL classes sharing a type field (LPG).
        """
        labelled = [c for c in classes if c.type_field and c.type_value]
        if not labelled:
            return []
        if (
            len(labelled) != len(classes)
            or len({(c.type_field, c.type_field_is_array) for c in labelled}) != 1
        ):
            raise UnsupportedSparqlError(
                f"{what} mixes classes with different type fields in "
                f"collection {classes[0].collection!r}; cannot test the subject's class"
            )
        tests = []
        for c in labelled:
            assert c.type_field is not None and c.type_value is not None
            bind = builder.bind(c.type_value, hint=c.type_field if is_aql_identifier(c.type_field) else None)
            tests.append(type_predicate(alias, c.type_field, bind, is_array=c.type_field_is_array))
        return [tests[0] if len(tests) == 1 else "(" + " || ".join(tests) + ")"]

    def _open_class_union(
        self, subject: Any, by_collection: dict[str, list[ResolvedClass]], what: str
    ) -> str:
        """Read a subject whose classes span several collections from all of
        them (plan decision D9): LDBC's ``?m :hasCreator ?p`` finds the
        message in ``Post`` or in ``Comment``, and so does ``?m a :Message``
        for a ``UNION`` supertype.

        One ``FOR … IN UNION(…)`` arm per collection, each with its own class
        test, and for a constant subject its own indexed ``_uri`` match. The
        tenant and named-graph filters apply to the union row; classes scoped
        by different tenant fields are told apart by collection and label
        (:func:`.tenant_scope.enforce_classes_tenant_scope`, #218). Sharded
        classes are refused:
        a union of shard families is not built yet.

        AQL materialises every ``UNION`` argument before the outer ``FOR``
        runs, so the arms carry the subject's match whenever there is one (a
        constant IRI, a known value) and return only those documents. An
        unconstrained subject's arms hold every member document in memory
        (157 MB peak for LDBC SF0.1's 287k messages; PRD §6.1 known limit).
        Returning ``_id`` handles and reading each back with ``DOCUMENT()``
        was tried and is worse inside an aggregating sub-query, where the
        copies ``DOCUMENT()`` returns are held: LDBC IC3 went from 164 MB to
        over the 1 GB cap.
        """
        classes = [c for members in by_collection.values() for c in members]
        sharded = sorted({c.collection for c in classes if c.shard_family is not None})
        if sharded:
            raise UnsupportedSparqlError(
                f"{what} spans several collections, and {sharded} are sharded; reading "
                f"the subject {subject} across shard families is not supported"
            )
        open_value = False
        if isinstance(subject, URIRef):
            match_in_arms = str(subject) not in self.state.const_subject_alias
            match_value = self.builder.bind(str(subject), hint="uri") if match_in_arms else None
        else:
            # A variable that already has a value (a sub-select column, a
            # VALUES row) but no document: match it inside each arm too. AQL
            # materialises each UNION arm, so a filter after the union
            # would first copy every document of every member collection.
            name = str(subject)
            prior = self.state.var_to_expr.get(name)
            match_in_arms = prior is not None and name not in self.state.var_to_doc_alias
            match_value = prior if match_in_arms else None
            # One an earlier OPTIONAL can leave unbound matches every document
            # where it is (SPARQL 1.1 §18.3, #193).
            open_value = match_in_arms and name in self.state.maybe_unbound
            if open_value and not copies_interchangeable(self, subject):
                # Where it is unbound every member document would join, and an
                # entity with a copy in two members would come back once per
                # copy: keeping one per IRI needs the copies to be
                # interchangeable (``copies.copies_interchangeable``), which a
                # triple on the subject here rules out. Join it as a value, as
                # before #193: the rows where it is unbound find nothing (#210;
                # review of #196). Refusing instead failed LDBC IC7, whose
                # MIN() result is only possibly unbound.
                open_value = False
        arm_aqls: list[str] = []
        for collection in sorted(by_collection):
            # One child per arm, as SPARQL UNION arms are built: its scan,
            # its class test and, for a constant subject, its indexed
            # ``_uri`` match, so each collection's index serves the lookup.
            child = self.builder.create_child()
            inner = child.fresh_alias()
            child.for_(inner, collection)
            for test in self._class_tests(child, inner, by_collection[collection], what):
                child.filter_raw(test)
            if match_value is not None and open_value:
                self._emit_unbound_join(match_value, _subject_equals(match_value), alias=inner, builder=child)
            elif match_value is not None:
                child.filter_raw(
                    subject_matches(inner, match_value)
                    if isinstance(subject, URIRef)
                    else subject_matches_value(inner, match_value)
                )
            child.return_scalar(inner)
            arm_aqls.append(self.builder.absorb_child(child))
        alias = self.builder.fresh_alias()
        self.builder.for_union(alias, arm_aqls, scans_documents=True)
        self.state.doc_collections[alias] = frozenset(by_collection)
        if copies_interchangeable(self, subject):
            # Checked once the BGP's triples have filtered the rows
            # (:func:`.copies.drop_repeated_copies`): probing every document
            # of every member first cost LDBC IS4 0.1 s -> 3.5 s. The row
            # stands for every copy that agrees on what it reads from its own
            # document; its other attributes are read from all of them (#147).
            self.state.pending_copy_checks.append((alias, by_collection, what))
            self.state.copy_members[alias] = CopyRow(by_collection)
        self._apply_graph_scope(alias)
        enforce_classes_tenant_scope(self, alias, classes)
        self._guard_relationship_endpoints(alias, classes)
        self._bind_opened_subject(subject, alias, matched=match_in_arms)
        if open_value:
            # Bound, the document is the one the value names; unbound, it is
            # whichever matched, so the variable reads the document either way.
            self.state.var_to_expr[str(subject)] = subject_ref(alias)
            self.state.maybe_unbound.discard(str(subject))
        return alias

    def _ensure_subject_alias(self, subject: Any, prop: Any | None = None) -> str:
        """Return the AQL alias whose document is *subject*, opening a
        fresh FOR over the default collection if we haven't seen this
        subject before.

        For a URI subject (``<http://...>``) we open a default-collection
        FOR and add an ``_uri`` filter — same shape as the legacy
        ``pattern.subject.termType === 'NamedNode'`` branch.

        Path-aware join enforcement: a Variable that has a prior
        ``var_to_expr`` binding but no ``var_to_doc_alias`` binding
        arises when an earlier triple bound the variable to an
        attribute expression (``doc1.p``) without ever materialising
        it as a document. Property-path sequence expansion produces
        exactly this shape: ``?s :p/:q ?o`` desugars to
        ``?s :p ?_path_1 . ?_path_1 :q ?o``, and the second triple's
        ``_ensure_subject_alias(?_path_1)`` call needs to join the
        fresh FOR's ``_uri`` to the prior expression so the
        intermediate is not a free Cartesian-product variable. Object
        triples already handle this on the right-hand side
        (``_emit_triple`` Case 2's Variable branch); we mirror that
        on the subject side here.
        """
        if isinstance(subject, Variable):
            existing = self.state.var_to_doc_alias.get(str(subject))
            if existing is not None:
                return existing
            relationships = self.state.relationship_nodes.get(str(subject))
            if relationships:
                # A relationship node known only by its IRI (bound to an edge
                # inside UNION arms, LDBC IS3): its edges, whatever the data
                # property's domain says (plan D8).
                return self._open_classes(
                    subject,
                    [self.resolver.relationship_edge_class(r) for r in sorted(relationships)],
                    f"the relationship node {subject}",
                )
            routed = self._route_by_domain(subject, prop) if prop is not None else None
            if routed is not None:
                return routed
            home = self._reopen_at_home(subject)
            if home is not None:
                return home
            if self.resolver.strict_subject_resolution:
                raise SchemaResolutionError(
                    f"cannot route subject variable {str(subject)!r} to a "
                    f"collection: it has no rdf:type constraint to map it to a "
                    f"class, and strict subject resolution is enabled (no "
                    f"default-collection fallback). Add a type pattern such as "
                    f"'{str(subject)} a :YourClass' so the translator knows "
                    f"which collection to scan."
                )
            alias = self._open_collection(self.resolver.default_collection)
            # ``_bind_subject`` joins the new FOR to any prior binding of
            # the variable (the implicit join the SPARQL spec demands).
            self._bind_subject(subject, alias)
            return alias
        if isinstance(subject, URIRef):
            known = self.state.const_subject_alias.get(str(subject))
            if known is not None:
                return known
            routed = self._route_by_domain(subject, prop) if prop is not None else None
            if routed is not None:
                return routed
            home = self._reopen_at_home(subject)
            if home is not None:
                return home
            if self.resolver.strict_subject_resolution:
                raise SchemaResolutionError(
                    f"cannot route subject IRI {str(subject)!r} to a collection: "
                    f"no owl:Class with a phys:collectionName covers it, and "
                    f"strict subject resolution is enabled (no default-collection "
                    f"fallback). Give the subject a type pattern ('{str(subject)} "
                    f"a :YourClass'), or map its collection in the ontology."
                )
            alias = self._open_collection(self.resolver.default_collection)
            bind = self.builder.bind(str(subject), hint="uri")
            self.builder.filter_raw(subject_matches(alias, bind))
            return alias
        raise UnsupportedSparqlError(f"subject term type {type(subject).__name__!r} is not supported")

    def _subject_homes(self) -> dict[str, tuple[str, ResolvedClass]]:
        """The class collection of every subject this scope has a document
        for, plus the homes it inherited: what a scope that cannot reuse the
        document (a GRAPH, a MINUS / EXISTS probe) re-reads it from."""
        homes = dict(self.state.outer_subject_homes)
        for key, alias in [*self.state.var_to_doc_alias.items(), *self.state.const_subject_alias.items()]:
            # Only a document opened as a class has a known home: an edge's
            # far vertex is recorded under the edge collection, and a union
            # row has no one collection (review of 43ee964).
            resolved = self.state.doc_to_class.get(alias)
            if resolved is not None:
                homes[key] = (resolved.collection, resolved)
        return homes

    def _reopen_at_home(self, subject: Variable | URIRef) -> str | None:
        """Inside a GRAPH or a MINUS / EXISTS probe, re-read a subject bound
        outside it in the collection its outer document is in, on its IRI,
        under the scope's filter; or ``None`` when it was not bound outside
        (review R128-1; #90 for probes).

        The outer document itself is hidden in the scope (#119: it is the
        copy in another graph). With no domain to route by, the default
        collection was read instead, which need not hold the subject: ERR 1203
        when it does not exist, ``[]`` when it does, a refusal under strict
        subject resolution. 0.6.0 answered from the outer copy.
        """
        home = self.state.outer_subject_homes.get(str(subject))
        if home is None:
            return None
        collection, resolved = home
        alias = self._open_collection(collection, resolved=resolved)
        self._enforce_tenant_scope(alias, resolved)
        if isinstance(subject, Variable):
            self._bind_subject(subject, alias)
        else:
            self.builder.filter_raw(subject_matches(alias, self.builder.bind(str(subject), hint="uri")))
            self.state.const_subject_alias[str(subject)] = alias
        return alias

    def _bind_subject(self, subject: Any, alias: str) -> None:
        """Record that *alias*'s document represents the SPARQL *subject*.

        If the subject Variable is already bound to a *different* alias
        (which happens when two type patterns hit the same variable —
        e.g. ``?s a :Person . ?s a :Employee``), emit an equality
        FILTER to enforce the multi-class constraint rather than
        silently dropping the second alias's relationship to the
        variable. Otherwise the second FOR would float free of the
        first and the engine would emit the Cartesian product.

        The same holds when the variable already has a *value* but no
        document: a VALUES row, a BIND, an earlier triple's object, a
        sub-select column, or — inside a MINUS / EXISTS probe — the outer
        row's identity, which ``minus_exists`` pre-seeds so that "shared
        variables turn into equality FILTERs". The new FOR's identity must
        equal that value. Without the FILTER the FOR ranges over every
        document of the class: a cross product, or a probe that ignores the
        outer row (issue #51). This was enforced only on the
        default-collection path (``_ensure_subject_alias``); a type pattern
        reaches here directly.
        """
        if not isinstance(subject, Variable):
            return
        name = str(subject)
        existing_alias = self.state.var_to_doc_alias.get(name)
        if existing_alias is None:
            self.state.var_to_doc_alias[name] = alias
            prior_expr = self.state.var_to_expr.get(name)
            new_expr = subject_ref(alias)
            if prior_expr is None:
                self.state.var_to_expr[name] = new_expr
                return
            if prior_expr == new_expr:
                return
            # Possibly unbound (§18.3): every document joins and the variable
            # takes its identity; bound, the document is the one it names, so
            # its identity is the same value either way (#193).
            if not self._join_maybe_unbound(
                name, prior_expr, new_expr, _subject_equals(prior_expr), alias=alias
            ):
                # Index-friendly and null-safe (``subject_matches_value``):
                # the ``NOT_NULL(...) == value`` form hid both indexes.
                self.builder.filter_raw(subject_matches_value(alias, prior_expr))
            return
        if existing_alias == alias:
            return
        # The same IRI, not the same document: an entity of two classes is a
        # document in each (PRD §6.1). Written so the new FOR is an index
        # lookup on ``_uri`` / ``_id`` rather than a scan per outer row.
        self.builder.filter_raw(subject_matches_value(alias, subject_ref(existing_alias)))

    def _join_maybe_unbound(
        self,
        name: str,
        existing: str,
        new_expr: str,
        match: str | Callable[[str], str],
        *,
        alias: str | None = None,
        attribute: bool = False,
    ) -> bool:
        """Join *name*, which an earlier OPTIONAL can leave unbound, to *new_expr*.

        An unbound variable is compatible with any value (SPARQL 1.1 §18.3):
        the row joins where *existing* is null and otherwise must pass
        ``match(alias)``, the ordinary equality join; the variable then reads
        *new_expr*, which equals *existing* wherever that was bound. ``False``,
        with nothing emitted, when the variable is certainly bound, so the
        caller's usual equality FILTER (and its index) applies (#193; the
        triples-table subject in #190, VALUES ``UNDEF`` in 4184932).
        """
        if name not in self.state.maybe_unbound:
            return False
        self._emit_unbound_join(existing, match, alias=alias, attribute=attribute)
        self.state.var_to_expr[name] = new_expr
        self.state.maybe_unbound.discard(name)
        return True

    def _emit_unbound_join(
        self,
        existing: str,
        match: str | Callable[[str], str],
        *,
        alias: str | None = None,
        builder: AqlQueryBuilder | None = None,
        attribute: bool = False,
    ) -> None:
        """Emit the compatible join of a value that can be null: the one
        place the triple emitters write it. (A VALUES or sub-select column
        joined to the outer scope, where either side can be null, has its
        own two-sided form in ``subselect._bind_outer_scope``.)

        Where *alias* is a plain collection scan the scan itself is split
        (:meth:`AqlQueryBuilder.split_scan_on_value`), so a bound value keeps
        its ``_uri`` / primary index lookup and only a null one scans. Where
        it is not (a traversal vertex, an attribute value, no alias), the join
        is the FILTER ``(existing == null || match)``, which costs no index.
        """
        target = builder if builder is not None else self.builder
        if (
            alias is not None
            and callable(match)
            and target.split_scan_on_value(
                alias,
                existing,
                match,
                attribute=attribute,
                structural_fields=self.resolver.structural_fields() if attribute else frozenset(),
            )
        ):
            return
        if callable(match):
            if alias is None:
                raise AqlEmitError("a document match needs the alias it tests")
            match = match(alias)
        target.filter_raw(f"({existing} == null || {match})")

    def _value_match_expr(self, attr_path: str, value_expr: str, *, fan_out: bool) -> str:
        """Equality between an attribute read and a value expression.

        Plain ``==`` normally. When the attribute fans out
        (:meth:`SchemaResolver.fans_out`: every attribute under
        ``fan_out_list_values``, else one declared multi-valued), a
        list-valued attribute represents multiple triples, so the
        match is a membership test over ``FLATTEN([attr])`` — which
        is ``[v1, v2, …]`` for a list attribute and ``[scalar]`` for
        a scalar, so one ``IN`` covers both cases (verified against a
        live ArangoDB). ``FLATTEN`` (vs. an ``IS_LIST`` ternary) keeps
        the emission free of the conditional the fan-out FOR also
        avoids."""
        if fan_out:
            return f"{value_expr} IN FLATTEN([{attr_path}])"
        return f"{attr_path} == {value_expr}"

    def _fan_out_source(self, attr_path: str) -> str:
        """The list a fan-out FOR iterates for *attr_path*:
        ``FLATTEN([attr])`` — the attribute's elements when it is a
        list, or a one-element ``[scalar]`` otherwise."""
        return f"FLATTEN([{attr_path}])"

    def _record_var_expr(self, var: Variable, expr: str) -> None:
        # First binding wins, matching legacy semantics: a variable that
        # appears in two triples gets its first-seen expression and any
        # later occurrence is enforced via FILTER (handled when we wire
        # multi-triple BGP joins).
        self.state.var_to_expr.setdefault(str(var), expr)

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
            return self.builder.bind(_term_to_python(expr))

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


# ----------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------
def _expression_variable_names(node: Any) -> set[str]:
    """Names of every SPARQL Variable inside an rdflib expression tree.

    rdflib expressions are ``CompValue`` mappings whose operands sit under
    varying keys (``expr``, ``other``, ``arg``, …) and in lists, so this
    walks every value rather than a fixed set of attributes.
    """
    out: set[str] = set()
    stack = [node]
    while stack:
        item = stack.pop()
        if isinstance(item, Variable):
            out.add(str(item))
        elif isinstance(item, dict):
            stack.extend(item.values())
        elif isinstance(item, list | tuple):
            stack.extend(item)
    return out


def _term_known(term: Any, bound: set[str]) -> bool:
    """A constant, or a variable some earlier pattern already bound."""
    if isinstance(term, Variable):
        return str(term) in bound
    return isinstance(term, (URIRef, Literal))


def _join_rank(
    triple: tuple[Any, Any, Any],
    bound: set[str],
    relationship_nodes: set[str],
    exits: set[str],
    walks: bool = False,
) -> int:
    """Lower = emit earlier. See :func:`_order_bgp`."""
    s, p, o = triple
    is_type = isinstance(p, URIRef) and p == RDF.type and isinstance(o, URIRef)
    subject_known = _term_known(s, bound)
    if not subject_known and isinstance(s, Variable) and str(s) in relationship_nodes:
        # An exit with a known object walks its relationship backwards.
        return 4 if str(p) in exits and _term_known(o, bound) else 6
    if is_type:
        return 0 if subject_known else 3
    if subject_known:
        return 1
    if walks:
        return 2
    if _term_known(o, bound):
        return 4
    return 5


def _order_bgp(
    triples: list[tuple[Any, Any, Any]],
    bound: set[str],
    relationship_nodes: set[str] | None = None,
    exits: set[str] | None = None,
) -> list[tuple[Any, Any, Any]]:
    """:func:`_iter_bgp_order` with no walks into a class, as a list."""
    return list(_iter_bgp_order(triples, bound, relationship_nodes, exits))


def _iter_bgp_order(
    triples: list[tuple[Any, Any, Any]],
    bound: set[str],
    relationship_nodes: set[str] | None = None,
    exits: set[str] | None = None,
    walks: Callable[[tuple[Any, Any, Any]], bool] | None = None,
) -> Iterator[tuple[Any, Any, Any]]:
    """Greedy, binding-aware order for a BGP's triples.

    Each step takes the lowest-ranked remaining triple, then counts its
    variables as bound:

      0. a type check on a subject already known (a filter, nothing more);
      1. a triple whose subject is known — a constant, a variable bound by an
         outer pattern, or the object of a triple already emitted — so the
         nested FOR is an index lookup, and chains (person → city → id)
         follow themselves;
      2. an edge walked backwards into its subject's class (*walks*, asked
         again before each choice, after the caller emitted the previous
         triple: :meth:`AlgebraVisitor._class_walk`). ``?post :hasCreator
         ?foaf ; a :Post`` with ``?foaf`` a document reaches the friend's
         posts from the friend instead of scanning every post per friend
         (LDBC IC10), and the walk applies the type pattern's tests itself;
      3. a type pattern on an unknown subject — it anchors the subject to its
         class's collection (which PG / LPG routing needs before that
         subject's property triples) at the cost of a class scan;
      4. a triple whose object is known (a reverse lookup);
      5. anything else;
      6. a triple about a relationship node (D8) not bound yet: its entry
         triple (``?p :knows ?k``) binds it to an edge, which its exit and
         attribute triples need — except an exit whose object is known
         (``?m :hasPerson ?fr``), which ranks 4: it walks the relationship
         backwards from the object, binding the edge and its source.

    Ties keep rdflib's order, so output stays deterministic. Property-path
    triples rank like plain ones; their desugaring sees the same bindings.
    """
    bound = set(bound)
    remaining = list(enumerate(triples))
    while remaining:
        best = min(
            remaining,
            key=lambda item: (
                _join_rank(
                    item[1],
                    bound,
                    relationship_nodes or set(),
                    exits or set(),
                    walks is not None and walks(item[1]),
                ),
                item[0],
            ),
        )
        remaining.remove(best)
        yield best[1]
        for term in best[1]:
            if isinstance(term, Variable):
                bound.add(str(term))


def _is_empty_bgp(node: Any) -> bool:
    """``True`` iff *node* is a ``BGP`` algebra node with zero
    triples.

    Used by :meth:`AlgebraVisitor.visit_Join` to detect the
    common ``Join(BGP[], BGP[triples])`` shape rdflib produces
    for ``Builtin_EXISTS`` / probe inner patterns, so the
    non-empty arm walks first and the empty arm becomes a true
    no-op (``visit_BGP``'s degenerate-FOR opener only fires when
    no other FOR has been emitted yet).
    """
    return getattr(node, "name", None) == "BGP" and not getattr(node, "triples", None)


def collect_query_triples(node: Any) -> list[tuple[Any, Any, Any]]:
    """Every triple pattern under *node* (BGPs of every group, OPTIONAL,
    UNION, GRAPH, sub-selects): :attr:`AlgebraVisitor.query_triples`."""
    return _collect_bgp_triples(node)


def _collect_bgp_triples(node: Any) -> list[tuple[Any, Any, Any]]:
    """Walk *node*'s subtree collecting every triple from every BGP
    descendant, in walk order.

    Used by :meth:`AlgebraVisitor.visit_ConstructQuery` to synthesise
    the implicit template that ``CONSTRUCT WHERE { … }`` (SPARQL 1.1
    §16.2.1 short-form) leaves blank. The spec mandates "the
    template is the BGP", but a real WHERE may wrap the BGP in
    ``Join``, ``Filter``, etc.; we walk past those wrappers and
    pick up every BGP we find so the template stays faithful even
    when the user adds a FILTER constraint that isn't itself a
    template triple.

    Triples from ``OPTIONAL`` (`LeftJoin`) are intentionally
    included — the spec treats the BGP under OPTIONAL as part of
    the matching pattern, and any binding that survives the
    OPTIONAL also surfaces in the output template. Unbound
    variables (no row matched the OPTIONAL) would raise in
    :meth:`_construct_term_to_aql`, which the spec accepts as a
    legitimate failure mode for malformed templates.
    """
    out: list[tuple[Any, Any, Any]] = []
    _walk_for_bgp_triples(node, out)
    return out


def _peel_solution_wrappers(node: Any) -> tuple[Any, list[Any]]:
    """Strip the SELECT-shaped wrappers rdflib stamps on an ASK,
    CONSTRUCT or DESCRIBE WHERE, returning the pattern and any ``Slice``
    nodes found.

    Visiting the ``Project`` would emit a ``RETURN { … }`` before the
    query's own RETURN. ``LIMIT``/``OFFSET`` arrive as a
    ``Slice`` above the Project; the caller re-applies them with
    :meth:`AlgebraVisitor._apply_slice` after driving the pattern, so
    they cut the WHERE solutions before the template is instantiated
    (SPARQL 1.1 §16.2, #164). ``ORDER BY`` sits below the Project and
    is visited with the pattern.
    """
    slices: list[Any] = []
    while node is not None and getattr(node, "name", None) in ("Project", "Distinct", "Slice"):
        if node.name == "Slice":
            slices.append(node)
        node = node.p
    return node, slices


def _walk_for_bgp_triples(node: Any, out: list[tuple[Any, Any, Any]]) -> None:
    """Recursive helper for :func:`_collect_bgp_triples`."""
    if node is None:
        return
    if getattr(node, "name", None) == "BGP":
        for triple in getattr(node, "triples", []) or []:
            out.append(triple)
        return
    for attr in ("p", "p1", "p2"):
        child = getattr(node, attr, None)
        if child is not None and hasattr(child, "name"):
            _walk_for_bgp_triples(child, out)


_DATE_TYPES = frozenset({str(XSD.date), str(XSD.dateTime)})


def _is_non_date_literal(term: Any) -> bool:
    """A literal the query writes with a type other than xsd:date /
    xsd:dateTime (a plain string, a number): never a date's equal."""
    return isinstance(term, Literal) and str(term.datatype or XSD.string) not in _DATE_TYPES


def _term_to_python(term: Any) -> Any:
    """Convert an rdflib Literal/URIRef into a JSON-safe Python value.

    Literals use ``Literal.toPython()`` so xsd:integer/xsd:decimal/
    xsd:dateTime round-trip through ArangoDB as the right primitive
    type rather than as their lexical form.

    A duration has no JSON form AQL can compare or return with SPARQL's
    semantics (``P1D`` equals ``PT24H``); it is supported only as the
    operand of ``date ± duration`` (:meth:`AlgebraVisitor._date_shift`),
    and refused anywhere else rather than bound as a ``timedelta`` the
    driver cannot serialise.
    """
    if is_duration_literal(term):
        raise UnsupportedSparqlError(
            f"an xsd:duration value ({term}) is supported only when added to or "
            "subtracted from a date or dateTime"
        )
    if isinstance(term, Literal):
        value = term.toPython()
        # ``xsd:decimal`` round-trips through rdflib as
        # ``decimal.Decimal``, which neither ``json`` nor python-arango
        # can serialize as a bind value (live-execution failure:
        # "Object of type Decimal is not JSON serializable"). AQL has
        # no decimal type anyway — degrade to float, the same precision
        # ArangoDB stores.
        if isinstance(value, decimal.Decimal):
            return float(value)
        if isinstance(value, datetime.date | datetime.time):
            # python-arango JSON-encodes bind values. rdflib converts XSD
            # date/time literals to Python temporal objects, which are not
            # JSON serializable; the physical document model stores their
            # lexical RDF form and the expression layer parses it as needed.
            return str(term)
        return value
    if isinstance(term, URIRef):
        return str(term)
    return term
