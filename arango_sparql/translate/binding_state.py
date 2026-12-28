"""What one :class:`~.visitor.AlgebraVisitor` scope knows about its variables.

:class:`BindingState` is the visitor's memory: which AQL each SPARQL variable
reads, which document each subject is, and what a nested scope shares with the
query (:meth:`BindingState.share_query_state`).
``tests/translate/test_child_scope_state.py`` requires every field to say what a
child scope does with it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from rdflib import Variable

from .copies import CopyRow
from .geo_functions import GeoScope
from .predicates import PredicateCall
from .resolver import ResolvedClass
from .term_boxes import TermPlan


@dataclass
class SigilCounters:
    """Monotone counters behind :attr:`BindingState.counters`."""

    path: int = 0
    bgp: int = 0


@dataclass
class TenantCommitment:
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
class BindingState:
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

    tenant: TenantCommitment = field(default_factory=TenantCommitment)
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

    counters: SigilCounters = field(default_factory=lambda: SigilCounters())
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

    def share_query_state(self, child: BindingState) -> None:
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
