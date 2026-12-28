"""Opening a collection, and the named graph its documents must be in.

Every FOR over a class's collection starts at :func:`open_collection`, which
adds the active GRAPH scope (ADR-0001) and the tenant test
(:mod:`.tenant_scope`), so no read of a class can leave either out.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from rdflib import URIRef

from ..errors import UnsupportedSparqlError
from .aql_text import attribute_ref
from .predicates import LoopEmitter, LoopPlan, PredicateCall, resolve_call
from .resolved import ResolvedClass
from .tenant_scope import guard_tenants, refuse_tenant_scoped_triples

if TYPE_CHECKING:
    from .visitor import AlgebraVisitor


def open_predicate_loop(
    visitor: AlgebraVisitor, call: PredicateCall, resolved: ResolvedClass
) -> tuple[str, LoopPlan]:
    """Open the entity's loop as a registered predicate's handler plans it
    (:mod:`.predicates`); the plan's SORT / LIMIT and bindings follow in
    :func:`finish_predicate_loop`, once the class's own tests are in."""
    if resolved.shard_family is not None:
        raise call.refuse(f"{resolved.iri} is sharded across collections; a predicate loop reads one")
    handler = visitor.resolver.predicates[call.predicate]
    prop = None
    if call.arguments and isinstance(call.arguments[0], URIRef):
        candidate = visitor.resolver.resolve_property(call.arguments[0])
        if not candidate.is_object_property:
            prop = candidate
    resolved_call = resolve_call(call, resolved, prop)
    had_loop = visitor.builder.has_for_clause()
    alias = visitor.builder.fresh_alias()
    plan = handler(resolved_call, LoopEmitter(visitor.builder, alias))
    if (plan.sort is not None or plan.limit is not None) and had_loop:
        raise call.refuse(
            "a SORT or LIMIT must apply to the query's first loop; "
            "here another pattern opens a loop before it"
        )
    unknown = sorted(set(plan.bindings) - {str(v) for v in call.subjects[1:]})
    if unknown:
        raise call.refuse(f"the handler bound variables not in its subject list: {unknown}")
    visitor.builder.for_source(alias, plan.source, search=plan.search, options=plan.options)
    if visitor.builder.collection_bound_to(plan.source) != resolved.collection:
        # Another source (a view can link several collections): only the
        # class's own documents are its members, whatever the handler
        # restricts. Before the plan's SORT / LIMIT, so they count the
        # class's matches. Left out on the collection itself, where it
        # would only stand between a vector index and its SORT.
        coll = visitor.builder.bind(resolved.collection, hint="coll")
        visitor.builder.filter_raw(f"IS_SAME_COLLECTION({coll}, {alias})")
    visitor.state.doc_to_collection[alias] = resolved.collection
    visitor.state.doc_to_class[alias] = resolved
    apply_graph_scope(visitor, alias)
    return alias, plan


def finish_predicate_loop(visitor: AlgebraVisitor, call: PredicateCall, plan: LoopPlan) -> None:
    """The plan's SORT, LIMIT and bindings, in the one form ArangoDB
    serves from a vector index: one FILTER before the SORT, and the score
    computed once. Any other form fails the query (ERR 1554) rather than
    running slowly, so a score that is also bound is a LET."""
    bindings = dict(plan.bindings)
    if plan.sort is not None:
        visitor.builder.merge_last_filters()
        sort = plan.sort
        bound = [name for name, expression in bindings.items() if expression == sort]
        if bound:
            sort = visitor.builder.fresh_alias(prefix="score")
            visitor.builder.let(sort, plan.sort)
            bindings.update(dict.fromkeys(bound, sort))
        visitor.builder.sort_here(sort, descending=plan.descending)
    if plan.limit is not None:
        visitor.builder.limit_here(plan.limit)
        if str(call.entity) in visitor.state.narrowed_searches:
            visitor.resolver.warn_search_limit_first(call.predicate)
    if plan.approximate:
        visitor.resolver.warn_search_approximate(call.predicate)
    for name, expression in bindings.items():
        if name in visitor.state.var_to_expr:
            raise UnsupportedSparqlError(
                f"?{name}, bound by a registered predicate, is already bound", code="E_PREDICATE"
            )
        visitor.state.var_to_expr[name] = expression


def open_collection(
    visitor: AlgebraVisitor,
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
    default-collection fallback in :func:`.subjects.ensure_subject_alias`)
    have no ``ResolvedClass`` in hand — the default collection
    cannot, by definition, belong to a customer-declared shard
    family, so plain FOR is the only correct emission there.
    """
    if resolved is not None and resolved.style == "RPT":
        refuse_tenant_scoped_triples(visitor, resolved.collection)
    alias = visitor.builder.fresh_alias()
    if resolved is not None and resolved.shard_family is not None:
        # Sharded class: fan out over every member of the family.
        # The visitor still tracks the alias under the *base*
        # collection (the one the resolver selected) so subsequent
        # joins / tenant scoping match exactly the same way they
        # would for a single-shard deployment — downstream code
        # never has to special-case shard fan-out.
        visitor.builder.for_sharded(alias, resolved.shard_family)
    else:
        visitor.builder.for_(alias, collection)
    visitor.state.doc_to_collection[alias] = collection
    visitor.state.doc_collections[alias] = frozenset(
        resolved.shard_family or (collection,) if resolved is not None else (collection,)
    )
    if resolved is not None:
        visitor.state.doc_to_class[alias] = resolved
    # Named-graph scoping: when a SPARQL GRAPH wrapper is active
    # (visit_Graph pushed onto state.graph_scope), every FOR
    # opened inside it gets a filter on the document's graph
    # field. Outside any GRAPH wrapper this is also where
    # strict default-graph mode (default_graph_includes_named=False)
    # injects ``FILTER alias.<graph_field> == null`` — kept in
    # one place so PG / LPG / RPT collections all share the same
    # scoping recipe. See ADR-0001.
    apply_graph_scope(visitor, alias)
    if resolved is None:
        # The default collection, opened for a subject no class placed
        # (and by DESCRIBE): its documents can be of tenant-scoped
        # classes (an LPG shared collection, a PG default set to one), so
        # they are held to the tenant like a walked document (#118).
        guard_tenants(visitor, alias)
    return alias


def graph_scope_test(visitor: AlgebraVisitor, alias: str) -> str | None:
    """The FILTER the active named-graph scope puts on *alias*, without
    binding anything; ``None`` when there is none to apply.

    As :func:`apply_graph_scope`, except that a GRAPH variable not bound
    yet is not bound here (whatever document binds it applies the scope);
    the document must still be in some named graph (#195).
    """
    lhs = attribute_ref(alias, visitor.resolver.graph_field)
    if not visitor.state.graph_scope:
        return None if visitor.resolver.default_graph_includes_named else f"{lhs} == null"
    graph_term = visitor.state.graph_scope[-1]
    if isinstance(graph_term, URIRef):
        return f"{lhs} == {visitor.builder.bind(str(graph_term), hint='graph')}"
    existing = visitor.state.var_to_expr.get(str(graph_term))
    if existing is None:
        return f"{lhs} != null"
    if str(graph_term) in visitor.state.maybe_unbound:
        return f"{lhs} != null && ({existing} == null || {lhs} == {existing})"
    return f"{lhs} == {existing}"


def refuse_graph_var_without_documents(graph_var: str) -> None:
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


def apply_graph_scope(visitor: AlgebraVisitor, alias: str) -> None:
    """Attach the active named-graph scope to a freshly-opened FOR.

    Called from :func:`open_collection` immediately after the FOR
    is emitted (and after :func:`.tenant_scope.enforce_tenant_scope` runs, so the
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
    graph_field = visitor.resolver.graph_field
    lhs = attribute_ref(alias, graph_field)
    if not visitor.state.graph_scope:
        if not visitor.resolver.default_graph_includes_named:
            # Strict default-graph mode — match SPARQL §8.3
            # semantics literally. AQL treats a missing attribute
            # as null, so this also matches docs that pre-date
            # the graph_field convention.
            visitor.builder.filter_raw(f"{lhs} == null")
        return

    graph_term = visitor.state.graph_scope[-1]
    if isinstance(graph_term, URIRef):
        bind = visitor.builder.bind(str(graph_term), hint="graph")
        visitor.builder.filter_eq(lhs, bind)
        return

    # graph_term is a Variable (validated in visit_Graph). Only a named
    # graph's documents are in scope (#195): ``!= null`` where nothing
    # else excludes the default graph's.
    var_name = str(graph_term)
    existing = visitor.state.var_to_expr.get(var_name)
    if existing is not None and var_name in visitor.state.maybe_unbound:
        if var_name in visitor.state.graph_vars_unbound_on_entry:
            # An OPTIONAL of this GRAPH group bound ?g first.
            refuse_graph_var_without_documents(var_name)
        # Unbound on this row (an OPTIONAL or VALUES UNDEF outside the
        # GRAPH): compatible with any named graph, and takes it.
        visitor.builder.filter_raw(f"{lhs} != null")
        visitor.builder.filter_raw(f"({existing} == null || {lhs} == {existing})")
        visitor.state.var_to_expr[var_name] = f"NOT_NULL({existing}, {lhs})"
        visitor.state.maybe_unbound.discard(var_name)
        return
    if existing is None:
        # First FOR inside this scope: this alias's graph_field
        # is the canonical binding for ?g. Downstream sibling FORs
        # in the same scope will fall into the ``existing`` branch
        # and emit an equality FILTER, which is how SPARQL's
        # implicit-join semantics fire for the graph variable.
        visitor.builder.filter_raw(f"{lhs} != null")
        visitor.state.var_to_expr[var_name] = lhs
    else:
        # ?g is already bound — either by a prior FOR in this
        # same GRAPH scope, or by a sibling pattern outside the
        # GRAPH wrapper that binds ?g from a different source.
        # Either way the join is the same shape: equality between
        # this alias's graph_field and the existing expression.
        visitor.builder.filter_raw(f"{lhs} == {existing}")
