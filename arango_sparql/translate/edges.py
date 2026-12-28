"""Triples whose predicate is a stored edge.

``?s :p ?o`` walks *p*'s edge collection from whichever end is known
(:func:`emit_edge_triple`); a reified relationship binds the edge itself (LDBC
plan decision D8, :func:`_emit_reified_entry` and :func:`emit_edge_exit`). A walk
that starts from an object starts from every document carrying its IRI
(:func:`every_copy`): an IRI is a resource, not one document (#103).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from rdflib import RDF, URIRef, Variable

from ..errors import SchemaResolutionError, UnsupportedSparqlError
from .aql_text import (
    attribute_ref,
    is_aql_identifier,
    subject_matches,
    subject_matches_value,
    subject_ref,
    type_predicate,
)
from .builder import (
    AqlQueryBuilder,
)
from .class_ranges import class_tests, concrete_classes, range_classes, usable_range
from .resolver import ResolvedProperty
from .scan_scope import apply_graph_scope, graph_scope_test, open_collection
from .stored_geometry import stored_exists
from .subjects import (
    bind_subject,
    doc_collections,
    ensure_subject_alias,
    keep_subject_collections,
    record_vertex_home,
)
from .tenant_scope import enforce_classes_tenant_scope, enforce_tenant_scope, guard_tenants
from .unbound_join import emit_unbound_join, join_maybe_unbound, subject_equals

if TYPE_CHECKING:
    from .visitor import AlgebraVisitor


def emit_edge_triple(
    visitor: AlgebraVisitor,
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
    :func:`.subjects.bind_subject` machinery — no new join logic needed.
    """
    if prop.mapping_style == "RPT_EDGE":
        # Reached only when the subject is NOT RPT-bound (an RPT-bound
        # subject takes emit_rpt_property_triple). An RPT_EDGE's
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
        raise SchemaResolutionError(visitor.resolver.no_edge_collection_message(prop))

    if prop.reified_edge:
        # D8: the object is an edge, not a vertex to walk back from.
        _emit_reified_entry(visitor, subject, prop, obj)
        return
    reverse_source = _reverse_traversal_source(visitor, subject, prop, obj)
    if reverse_source is not None:
        # The subject is unknown but the object is a document: walk the
        # edge backwards from it. One edge collection can reach several
        # subject classes (LDBC ``?m :hasCreator ?p`` finds posts and
        # comments alike), but it can also reach a copy of the same IRI
        # in another collection (the W3C loader stores a typed resource
        # in ``Document`` and in its class collection, each with its own
        # edges), which duplicated rows (W3C ``sparqldl-07``). So keep
        # the vertices in the collections the forward plan reads.
        v_alias, _ = walk_edge(visitor, prop, reverse_source, backwards=True)
        keep_subject_collections(visitor, v_alias, prop)
        guard_tenants(visitor, v_alias)
        visitor.state.doc_to_collection[v_alias] = prop.edge_collection
        record_vertex_home(visitor, v_alias, visitor.resolver.domain_classes(prop.iri), domain_of=prop.iri)
        bind_subject(visitor, subject, v_alias)
        return

    subject_alias = ensure_subject_alias(visitor, subject, prop)
    v_alias, _ = walk_edge(visitor, prop, subject_alias)
    guard_tenants(visitor, v_alias)
    # ``v_alias`` is the traversal vertex and is what binds to the SPARQL
    # object (a reified relationship binds the edge instead:
    # :func:`_emit_reified_entry`).
    visitor.state.doc_to_collection[v_alias] = prop.edge_collection
    record_vertex_home(visitor, v_alias, usable_range(visitor, prop))
    bind_vertex_object(visitor, obj, v_alias, prop, triple)


def _emit_reified_entry(visitor: AlgebraVisitor, subject: Any, prop: Any, obj: Any) -> None:
    """``?s p ?k`` for a reified relationship ``p`` (LDBC plan decision D8).

    RDF reifies a relationship that carries data as a node: LDBC writes
    ``?p :knows ?k . ?k :hasPerson ?f ; :creationDate ?d``. In ArangoDB
    that node is the edge document (its ``_uri`` is the node's IRI, its
    attributes the node's data), so ``?k`` binds to the traversal's edge,
    not its far vertex; the far vertex is recorded for an exit predicate
    (:func:`emit_edge_exit`), and ``?k :creationDate ?d`` reads the edge
    through the ordinary attribute path.
    """
    bound_edge = visitor.state.var_to_doc_alias.get(str(obj)) if isinstance(obj, Variable) else None
    source = visitor.state.reified_sources.get(bound_edge) if bound_edge is not None else None
    if bound_edge is not None and source is not None:
        # The exit walked this edge backwards already: its source is the
        # subject. Another relationship's edge is no ``prop`` triple.
        if visitor.state.reified_edges[bound_edge][0] != prop.iri:
            visitor.builder.filter_raw("false")
        bind_vertex_object(visitor, subject, source, prop)
        return
    subject_alias = ensure_subject_alias(visitor, subject, prop)
    v_alias, e_alias = walk_edge(visitor, prop, subject_alias)
    guard_tenants(visitor, v_alias)
    visitor.state.reified_edges[e_alias] = (prop.iri, v_alias)
    visitor.state.doc_collections[e_alias] = frozenset({prop.edge_collection})
    if isinstance(obj, Variable):
        visitor.state.relationship_nodes.setdefault(str(obj), set()).add(prop.iri)
    bind_vertex_object(visitor, obj, e_alias, prop)


def emit_edge_exit(visitor: AlgebraVisitor, subject: Any, prop: Any, obj: Any) -> None:
    """``?k p ?o`` for an exit predicate of reified relationships (D8):
    ``?o`` is the vertex at the far end of the edge ``?k`` is bound to.

    ``?k`` must already be bound to such an edge by its entry predicate
    (the join order puts the triple whose subject is known first). An
    exit that does not belong to that edge's relationship matches
    nothing, as in RDF; a declared ``rdfs:range`` keeps only vertices of
    that class (LDBC ``likes`` reaches a Post by ``hasPost`` and a
    Comment by ``hasComment``).
    """
    e_alias = visitor.state.var_to_doc_alias.get(str(subject)) if isinstance(subject, Variable) else None
    found = visitor.state.reified_edges.get(e_alias) if e_alias is not None else None
    if found is None and e_alias is None and _walk_exit_backwards(visitor, subject, prop, obj):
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
        visitor.builder.filter_raw("false")
    elif usable_range(visitor, prop):
        classes = concrete_classes(visitor, prop.range_iris)
        tests = []
        for collection in sorted({c.collection for c in classes}):
            members = [c for c in classes if c.collection == collection]
            coll = f"IS_SAME_COLLECTION({visitor.builder.bind(collection, hint='coll')}, {v_alias})"
            label = class_tests(visitor, visitor.builder, v_alias, members, f"the rdfs:range of {prop.iri!r}")
            tests.append(coll if not label else f"({coll} && {label[0]})")
        visitor.builder.filter_raw(tests[0] if len(tests) == 1 else "(" + " || ".join(tests) + ")")
    bind_vertex_object(visitor, obj, v_alias, prop)


def _walk_exit_backwards(visitor: AlgebraVisitor, node: Any, prop: Any, obj: Any) -> bool:
    """``?k p ?o`` with ``?k`` not bound yet and ``?o`` known: walk the
    relationship backwards from ``?o`` (LDBC IC5's ``?mem :hasPerson
    ?fr`` with ``?fr`` from a sub-select), binding ``?k`` to the edge and
    recording its source vertex for the entry triple (``?forum
    :hasMember ?mem``), which the same BGP must hold. Forwards, every
    forum would be read and its members compared to ``?fr``.

    ``False`` when that cannot be done (no single relationship, or the
    object cannot be found as a document); the caller then refuses.
    """
    if not isinstance(node, Variable) or str(node) in visitor.state.var_to_expr:
        return False
    relationships = set(prop.edge_target_of) & visitor.state.bgp_entries.get(str(node), set())
    if len(relationships) != 1:
        return False
    target = _object_document(visitor, obj, prop.range_iris)
    if target is None:
        return False
    relationship = visitor.resolver.resolve_property(next(iter(relationships)))
    assert relationship.edge_collection is not None  # reified: resolver guarantees it
    src_alias, e_alias = walk_edge(visitor, relationship, target, backwards=True)
    guard_tenants(visitor, src_alias)
    visitor.state.reified_edges[e_alias] = (relationship.iri, target)
    visitor.state.reified_sources[e_alias] = src_alias
    visitor.state.relationship_nodes.setdefault(str(node), set()).add(relationship.iri)
    bind_subject(visitor, node, e_alias)
    if isinstance(obj, Variable) and str(obj) not in visitor.state.var_to_doc_alias:
        visitor.state.var_to_doc_alias[str(obj)] = target
    return True


def bind_vertex_object(visitor: AlgebraVisitor, obj: Any, alias: str, prop: Any, triple: Any = None) -> None:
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
        existing_alias = visitor.state.var_to_doc_alias.get(name)
        existing_expr = visitor.state.var_to_expr.get(name)
        if existing_alias is None and existing_expr is None:
            bind_subject(visitor, obj, alias)
            return
        existing = subject_ref(existing_alias) if existing_alias else existing_expr
        if (
            existing_alias is None
            and existing_expr is not None
            and join_maybe_unbound(visitor, name, existing_expr, target, f"{target} == {existing_expr}")
        ):
            visitor.state.var_to_doc_alias[name] = alias
            return
        if existing != target:
            visitor.builder.filter_raw(f"{target} == {existing}")
        return
    if isinstance(obj, URIRef):
        visitor.builder.filter_raw(subject_matches(alias, visitor.builder.bind(str(obj), hint="uri")))
        return
    where = f" (triple {triple!r})" if triple is not None else ""
    raise UnsupportedSparqlError(f"object property {prop.iri!r} with non-IRI object is not supported{where}")


def walk_edge(
    visitor: AlgebraVisitor,
    prop: ResolvedProperty,
    source: str,
    builder: AqlQueryBuilder | None = None,
    *,
    backwards: bool = False,
) -> tuple[str, str]:
    """Walk one edge of *prop* from the document at *source*; returns the
    aliases of the vertex reached and of the edge.

    A symmetric property is read in both directions of each stored edge
    (#133). ``GENERIC_WITH_TYPE`` shares one edge collection across many
    relationship types; the discriminator FILTER is what keeps an
    ``?a :knows ?b`` traversal from also returning ``:worksAt`` /
    ``:livesIn`` rows that happen to ride the same collection.

    The vertex is not yet held to the caller's tenant: a caller that needs
    other tests first adds them, then calls :func:`.tenant_scope.guard_tenants`.
    """
    builder = builder or visitor.builder
    assert prop.edge_collection is not None  # every caller checked it
    v_alias = builder.fresh_alias(prefix="v")
    e_alias = builder.fresh_alias(prefix="e")
    direction = "ANY" if prop.symmetric else ("INBOUND" if backwards else "OUTBOUND")
    builder.for_traversal(v_alias, e_alias, source, prop.edge_collection, direction=direction)
    if prop.mapping_style == "GENERIC_WITH_TYPE" and prop.type_field and prop.type_value:
        bind = builder.bind(prop.type_value, hint=prop.type_field)
        builder.filter_eq(attribute_ref(e_alias, prop.type_field), bind)
    return v_alias, e_alias


def _reverse_traversal_source(visitor: AlgebraVisitor, subject: Any, prop: Any, obj: Any) -> str | None:
    """The alias to traverse ``prop`` backwards from, or ``None``.

    Only when the subject is a variable nothing has bound yet: a bound
    subject is walked forwards as before. The object must be found as a
    document (:func:`_object_document`).
    """
    if not isinstance(subject, Variable):
        return None
    name = str(subject)
    if name in visitor.state.var_to_doc_alias or name in visitor.state.var_to_expr:
        return None
    return _object_document(visitor, obj, prop.range_iris)


def _object_document(visitor: AlgebraVisitor, obj: Any, range_iris: tuple[str, ...]) -> str | None:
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
    :func:`.subjects._route_by_domain` trusts the domain: an object stored outside
    it is not found (PRD §6.1). An object already bound to a document
    is walked from every document carrying its IRI
    (:func:`_every_copy`).
    """
    if isinstance(obj, Variable):
        name = str(obj)
        alias = visitor.state.var_to_doc_alias.get(name)
        if alias is not None:
            return _every_copy(visitor, alias, range_iris)
        value = visitor.state.var_to_expr.get(name)
        if value is None:
            return None
    elif isinstance(obj, URIRef):
        known = visitor.state.const_subject_alias.get(str(obj))
        if known is not None:
            return _every_copy(visitor, known, range_iris)
        value = None
    else:
        return None
    by_collection = range_classes(visitor, range_iris)
    if not by_collection:
        return None
    # A value an earlier OPTIONAL can leave unbound joins any document
    # (SPARQL 1.1 §18.3, #193): the lookup keeps every range document
    # when it is null, and the variable then takes the document's identity.
    open_value = value is not None and str(obj) in visitor.state.maybe_unbound

    def join(builder: AqlQueryBuilder, alias: str, value: str | None = value) -> None:
        if value is None:
            builder.filter_raw(subject_matches(alias, visitor.builder.bind(str(obj), hint="uri")))
        elif open_value:
            emit_unbound_join(visitor, value, subject_equals(value), alias=alias, builder=builder)
        else:
            builder.filter_raw(subject_matches_value(alias, value))

    if len(by_collection) == 1:
        ((collection, classes),) = by_collection.items()
        alias = open_collection(visitor, collection, resolved=classes[0])
        for test in class_tests(visitor, visitor.builder, alias, classes, "the rdfs:range"):
            visitor.builder.filter_raw(test)
        enforce_classes_tenant_scope(visitor, alias, classes)
        join(visitor.builder, alias)
    else:
        # The range's classes span several collections: one indexed
        # lookup per collection, each read as a document of its classes.
        arms = []
        for collection, classes in by_collection.items():
            child = visitor.builder.create_child()
            inner = child.fresh_alias()
            child.for_(inner, collection)
            for test in class_tests(visitor, child, inner, classes, "the rdfs:range"):
                child.filter_raw(test)
            enforce_classes_tenant_scope(visitor, inner, classes, builder=child)
            join(child, inner)
            child.return_scalar(inner)
            arms.append(visitor.builder.absorb_child(child))
        alias = visitor.builder.fresh_alias()
        visitor.builder.for_union(alias, arms, scans_documents=True)
        visitor.state.doc_collections[alias] = frozenset(by_collection)
        # The named-graph scope applies to the union row, as one
        # collection's scan applies it (:func:`.scan_scope.open_collection`): an
        # unbound ``GRAPH ?g`` is bound here. A per-arm test could only
        # filter, and left ``?g`` unbound (AqlEmitError).
        apply_graph_scope(visitor, alias)
    if open_value:
        # Bound, the document is the one the value names, so its identity
        # is the same value; unbound, it is whichever document matched.
        visitor.state.var_to_doc_alias[str(obj)] = alias
        visitor.state.var_to_expr[str(obj)] = subject_ref(alias)
        visitor.state.maybe_unbound.discard(str(obj))
    elif value is not None:
        # The variable keeps its value expression; its document is this.
        visitor.state.var_to_doc_alias[str(obj)] = alias
    else:
        visitor.state.const_subject_alias[str(obj)] = alias
    return alias


def attribute_source(visitor: AlgebraVisitor, alias: str, prop: ResolvedProperty) -> str:
    """The documents to read *prop*'s attribute from, for the subject at *alias*.

    One IRI can be several documents (a PG entity of two classes), and
    an attribute is stored on the copy in its property's ``rdfs:domain``
    (trusted as where the subjects are, as for routing). A subject bound
    to a copy elsewhere (``:a :knows ?b . ?b a :Employee ; :salary ?s``
    binds ``?b`` to the ``Person`` copy the edge reached) read the
    attribute from that copy and missed it (#120, #105). When the bound
    document is known to be outside the domain's collections, the
    attribute is read from every copy with the subject's IRI in them
    (:func:`_every_copy`). Otherwise — it is in one of them, its
    collection is not known, or no domain is declared — it is read from
    the bound document, as before, so the usual read costs nothing more.
    """
    domain = visitor.resolver.domain_classes(prop.iri)
    by_collection = range_classes(visitor, domain)
    if not by_collection:
        return alias
    known = doc_collections(visitor, alias)
    if not known or known <= set(by_collection):
        # Unknown (a vertex walked over a property with no declared
        # range): read the bound document, as for a backward walk with no
        # range (:func:`_every_copy`) — looking in every domain collection
        # would cost a lookup per collection on every row (LDBC's shared
        # ``id`` names ten), for a layout that rarely needs it.
        return alias
    return _every_copy(visitor, alias, domain, only_outside=True, missing=prop)


def _every_copy(
    visitor: AlgebraVisitor,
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
    scope (:func:`.scan_scope.graph_scope_test`) — the scope's graph, not the bound
    document's: an object bound outside ``GRAPH :g`` is walked inside it
    from its copy in ``:g``. The bound
    document is kept too when it is in none of those collections, so an
    edge into it is never lost; the arms are disjoint, so each document
    is walked once (a plain ``UNION``: ``UNION_DISTINCT`` compares whole
    documents, LDBC IC8 PG ran 0.06 s → 0.18 s with it).

    *only_outside* (an attribute read, :func:`attribute_source`): the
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
    by_collection = range_classes(visitor, range_iris)
    row = visitor.state.copy_members.get(alias)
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
    arms = []
    bound = visitor.builder.create_child()
    inner = bound.fresh_alias()
    bound.for_inline(inner, f"[{alias}]")
    if not only_outside:
        elsewhere = " || ".join(
            f"IS_SAME_COLLECTION({bound.bind(c, hint='coll')}, {inner})" for c in by_collection
        )
        bound.filter_raw(f"!({elsewhere})")
    bound.return_scalar(inner)
    arms.append(visitor.builder.absorb_child(bound))
    for collection, classes in by_collection.items():
        child = visitor.builder.create_child()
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
        scope = graph_scope_test(visitor, inner)
        if scope is not None:
            child.filter_raw(scope)
        # A copy looked up by ``_uri``: no class test holds it to *classes*.
        enforce_classes_tenant_scope(visitor, inner, classes, builder=child, class_tested=False)
        child.return_scalar(inner)
        arms.append(visitor.builder.absorb_child(child))
    copies = visitor.builder.fresh_alias()
    visitor.builder.for_union(copies, arms, scans_documents=True)
    return copies


def class_walk(
    visitor: AlgebraVisitor,
    triple: tuple[Any, Any, Any],
    types: dict[str, list[tuple[Any, Any, Any]]],
    absorbed: list[tuple[Any, Any, Any]],
) -> tuple[Any, Any, Any] | None:
    """The type pattern a backward walk over *triple* can apply, or ``None``.

    ``?s :p ?o`` qualifies when ``?s`` is not bound yet, ``?o`` is a
    document (a variable bound to one, or a constant already read), ``:p``
    is a plain edge with a declared ``rdfs:range`` of document classes
    (where the object's copies are looked for, :func:`_every_copy`), and
    *types* holds exactly one type pattern for ``?s`` that no walk has
    applied yet, of a class stored as documents in one collection (not
    RPT, not a supertype, not sharded). Without the walk, that type
    pattern would scan its class and walk ``:p`` forwards from every
    document of it (:func:`walk_back_into_class`).
    """
    s, p, o = triple
    if not isinstance(s, Variable) or not isinstance(p, URIRef) or p == RDF.type:
        return None
    name = str(s)
    if (
        name in visitor.state.var_to_doc_alias
        or name in visitor.state.var_to_expr
        or name in visitor.state.bgp_entries
    ):
        return None
    pending = [t for t in types.get(name, []) if t not in absorbed]
    if len(types.get(name, [])) != 1 or len(pending) != 1:
        return None
    if isinstance(o, Variable):
        if str(o) not in visitor.state.var_to_doc_alias:
            return None
    elif not (isinstance(o, URIRef) and str(o) in visitor.state.const_subject_alias):
        return None
    try:
        prop = visitor.resolver.resolve_property(p)
        resolved = visitor.resolver.resolve_class(pending[0][2])
    except SchemaResolutionError:
        return None
    if (
        not prop.edge_collection
        or prop.reified_edge
        or prop.mapping_style == "RPT_EDGE"
        or visitor.resolver.is_edge_exit(p)
        or resolved.style in ("RPT", "UNION")
        or resolved.shard_family is not None
        or not range_classes(visitor, prop.range_iris)
    ):
        return None
    return pending[0]


def walk_back_into_class(
    visitor: AlgebraVisitor, triple: tuple[Any, Any, Any], type_triple: tuple[Any, Any, Any]
) -> None:
    """``?s :p ?o . ?s a :C`` with ``?o`` a document: walk ``:p`` backwards
    from ``?o`` and keep the vertices in ``:C``, instead of scanning ``:C``
    and walking ``:p`` forwards from each of its documents.

    The walk keeps exactly the vertices the type pattern's scan would
    read — its collection, label, named-graph scope and tenant — so the
    vertex is the class's document itself, never a copy tested in its
    place (PR #101's mistake, reverted in #103). It starts from every
    document carrying ``?o``'s IRI in ``:p``'s range, and from ``?o``'s
    own document (:func:`_every_copy`), where the forward walk compared
    the IRI of whatever it reached: the same (document, edge) pairs,
    unless an edge points at a copy of ``?o`` that is neither of those —
    stored outside the declared range, which is trusted as for any
    backward walk (PRD §6.1).
    """
    s, p, o = triple
    prop = visitor.resolver.resolve_property(p)
    resolved = visitor.resolver.resolve_class(type_triple[2])
    assert prop.edge_collection is not None  # class_walk checked it
    target = (
        visitor.state.var_to_doc_alias[str(o)]
        if isinstance(o, Variable)
        else visitor.state.const_subject_alias[str(o)]
    )
    source = _every_copy(visitor, target, prop.range_iris)
    v_alias, _ = walk_edge(visitor, prop, source, backwards=True)
    # What the type pattern's scan applies (:func:`.scan_scope.open_collection`,
    # then Case 1 of :meth:`_emit_triple`), applied to the vertex.
    apply_graph_scope(visitor, v_alias)
    visitor.builder.filter_raw(
        f"IS_SAME_COLLECTION({visitor.builder.bind(resolved.collection, hint='coll')}, {v_alias})"
    )
    if resolved.type_field and resolved.type_value:
        bind = visitor.builder.bind(
            resolved.type_value,
            hint=resolved.type_field if is_aql_identifier(resolved.type_field) else None,
        )
        visitor.builder.filter_raw(
            type_predicate(v_alias, resolved.type_field, bind, is_array=resolved.type_field_is_array)
        )
    enforce_tenant_scope(visitor, v_alias, resolved)
    visitor.state.doc_to_collection[v_alias] = resolved.collection
    visitor.state.doc_to_class[v_alias] = resolved
    bind_subject(visitor, s, v_alias)
