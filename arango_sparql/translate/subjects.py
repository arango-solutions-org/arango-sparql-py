"""Which document a triple's subject is, and in which collection to look for it.

A subject may already be bound to a document, be known by its IRI alone, or be
new. :func:`ensure_subject_alias` finds or opens its document: where a type
pattern placed it, else in the classes of the property's ``rdfs:domain``, else in
the default collection. :func:`bind_subject` ties a document to the subject's
term.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from rdflib import URIRef, Variable

from ..errors import SchemaResolutionError, UnsupportedSparqlError
from .aql_text import subject_matches, subject_matches_value, subject_ref
from .class_ranges import class_tests, concrete_classes
from .copies import CopyRow, copies_interchangeable
from .resolved import ResolvedClass
from .scan_scope import apply_graph_scope, open_collection
from .tenant_scope import (
    enforce_classes_tenant_scope,
    enforce_tenant_scope,
    guard_relationship_endpoints,
    tenant_placeholder,
)
from .unbound_join import emit_unbound_join, join_maybe_unbound, subject_equals

if TYPE_CHECKING:
    from .visitor import AlgebraVisitor


def doc_collections(visitor: AlgebraVisitor, alias: str) -> frozenset[str]:
    """The collections the document at *alias* is known to be in; empty
    when that is not known (a traversal vertex with no class home)."""
    known = visitor.state.doc_collections.get(alias)
    if known is not None:
        return known
    resolved = visitor.state.doc_to_class.get(alias)
    if resolved is not None:
        return frozenset(resolved.shard_family or (resolved.collection,))
    # Not ``doc_to_collection``: a traversal vertex is recorded there
    # under the edge collection it was reached through.
    return frozenset()


def record_vertex_home(
    visitor: AlgebraVisitor, v_alias: str, class_iris: tuple[str, ...], *, domain_of: str | None = None
) -> None:
    """Record the class a traversal vertex is a document of, when the
    property's domain or range (*class_iris*) puts it in one collection
    under one tenant scoping, so a GRAPH scope can re-read it there
    (:func:`_reopen_at_home`). The traversal itself reaches any
    collection; with no such class the vertex has no known home.

    The collections of those classes, however many, are recorded too: the
    declared range (domain) is trusted as where the vertex is stored (PRD
    §6.1), so an attribute read knows it needs no other copy
    (:func:`.edges.attribute_source`)."""
    try:
        classes = concrete_classes(visitor, class_iris, domain_of=domain_of)
    except SchemaResolutionError:
        return
    if not classes or any(c.style == "RPT" for c in classes):
        return
    visitor.state.doc_collections[v_alias] = frozenset(
        name for c in classes for name in (c.shard_family or (c.collection,))
    )
    if (
        len({c.collection for c in classes}) == 1
        and len({(c.tenant_field, c.tenant_entity) for c in classes}) == 1
    ):
        visitor.state.doc_to_class[v_alias] = classes[0]


def keep_subject_collections(visitor: AlgebraVisitor, v_alias: str, prop: Any) -> None:
    """Restrict a reverse traversal's vertex to the subject's collections.

    The forward plan reads an untyped subject from its property's
    ``rdfs:domain`` collections (:func:`_route_by_domain`), else from the
    default collection; the reverse walk keeps only vertices there, and
    applies the tenant FILTER the forward plan's class would have. A
    strict mapping with no domain has no forward plan to match (it
    refuses the subject), so its vertices stay as the edge finds them.
    """
    classes = concrete_classes(visitor, visitor.resolver.domain_classes(prop.iri), domain_of=prop.iri)
    if any(c.style == "RPT" for c in classes):
        classes = []  # as _route_by_domain: an RPT domain does not route
    if classes:
        collections = sorted({c.collection for c in classes})
    elif not visitor.resolver.strict_subject_resolution:
        collections = [visitor.resolver.default_collection]
    else:
        return
    tests = [f"IS_SAME_COLLECTION({visitor.builder.bind(c, hint='coll')}, {v_alias})" for c in collections]
    visitor.builder.filter_raw(tests[0] if len(tests) == 1 else "(" + " || ".join(tests) + ")")
    # The vertex is held to every tenant-scoped class of its collection
    # by the caller's walk test (``guard_tenants``); the domain classes'
    # roots are committed here (#218; it used to filter on classes[0]).
    for cls in classes:
        tenant_placeholder(visitor, cls)


def _route_by_domain(visitor: AlgebraVisitor, subject: Any, prop: Any) -> str | None:
    """Open the collection ``prop``'s ``rdfs:domain`` puts *subject* in.

    For a subject no type pattern named — a constant IRI, a variable
    bound only to a value, a fresh variable — the property's domain says
    what it is (RDF: every subject of the property belongs to the
    domain), read by :func:`open_classes`. A ``UNION`` supertype in the
    domain stands for its members. Returns ``None`` when the domain
    cannot help (none declared, or an RPT class).
    """
    class_iris = visitor.resolver.domain_classes(prop.iri)
    if not class_iris:
        return None
    classes = concrete_classes(visitor, class_iris, domain_of=prop.iri)
    if any(c.style == "RPT" for c in classes):
        return None
    return open_classes(visitor, subject, classes, f"the rdfs:domain of {prop.iri!r}")


def open_classes(visitor: AlgebraVisitor, subject: Any, classes: list[ResolvedClass], what: str) -> str:
    """Open the documents of *classes* and bind *subject* to them.

    One collection opens that collection, with its label test in LPG (an
    any-of test for several LABEL classes sharing it). Classes spanning
    several collections (PG's Post ∪ Comment) read all of them
    (:func:`_open_class_union`, plan decision D9). *what* names the
    source of the classes in error messages (a domain, a supertype).
    """
    by_collection: dict[str, list[ResolvedClass]] = {}
    for c in classes:
        by_collection.setdefault(c.collection, []).append(c)
    if len(by_collection) > 1:
        return _open_class_union(visitor, subject, by_collection, what)
    anchor = classes[0]
    alias = open_collection(visitor, anchor.collection, resolved=anchor)
    for test in class_tests(visitor, visitor.builder, alias, classes, what):
        visitor.builder.filter_raw(test)
    enforce_classes_tenant_scope(visitor, alias, classes)
    guard_relationship_endpoints(visitor, alias, classes)
    _bind_opened_subject(visitor, subject, alias, matched=False)
    return alias


def _bind_opened_subject(visitor: AlgebraVisitor, subject: Any, alias: str, *, matched: bool) -> None:
    """Tie *subject* to the documents just opened at *alias*.

    A constant subject is one document: joined to its earlier alias, or
    matched on its IRI here unless *matched* (the union arms already
    did). A variable binds to the alias; one the union arms already
    matched to its value just records the alias.
    """
    if not isinstance(subject, URIRef):
        if matched:
            visitor.state.var_to_doc_alias[str(subject)] = alias
            return
        bind_subject(visitor, subject, alias)
        return
    previous = visitor.state.const_subject_alias.get(str(subject))
    if previous is not None:
        visitor.builder.filter_raw(subject_matches_value(alias, subject_ref(previous)))
        return
    if not matched:
        uri_bind = visitor.builder.bind(str(subject), hint="uri")
        visitor.builder.filter_raw(subject_matches(alias, uri_bind))
    visitor.state.const_subject_alias[str(subject)] = alias


def _open_class_union(
    visitor: AlgebraVisitor, subject: Any, by_collection: dict[str, list[ResolvedClass]], what: str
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
        match_in_arms = str(subject) not in visitor.state.const_subject_alias
        match_value = visitor.builder.bind(str(subject), hint="uri") if match_in_arms else None
    else:
        # A variable that already has a value (a sub-select column, a
        # VALUES row) but no document: match it inside each arm too. AQL
        # materialises each UNION arm, so a filter after the union
        # would first copy every document of every member collection.
        name = str(subject)
        prior = visitor.state.var_to_expr.get(name)
        match_in_arms = prior is not None and name not in visitor.state.var_to_doc_alias
        match_value = prior if match_in_arms else None
        # One an earlier OPTIONAL can leave unbound matches every document
        # where it is (SPARQL 1.1 §18.3, #193).
        open_value = match_in_arms and name in visitor.state.maybe_unbound
        if open_value and not copies_interchangeable(visitor, subject):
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
        child = visitor.builder.create_child()
        inner = child.fresh_alias()
        child.for_(inner, collection)
        for test in class_tests(visitor, child, inner, by_collection[collection], what):
            child.filter_raw(test)
        if match_value is not None and open_value:
            emit_unbound_join(visitor, match_value, subject_equals(match_value), alias=inner, builder=child)
        elif match_value is not None:
            child.filter_raw(
                subject_matches(inner, match_value)
                if isinstance(subject, URIRef)
                else subject_matches_value(inner, match_value)
            )
        child.return_scalar(inner)
        arm_aqls.append(visitor.builder.absorb_child(child))
    alias = visitor.builder.fresh_alias()
    visitor.builder.for_union(alias, arm_aqls, scans_documents=True)
    visitor.state.doc_collections[alias] = frozenset(by_collection)
    if copies_interchangeable(visitor, subject):
        # Checked once the BGP's triples have filtered the rows
        # (:func:`.copies.drop_repeated_copies`): probing every document
        # of every member first cost LDBC IS4 0.1 s -> 3.5 s. The row
        # stands for every copy that agrees on what it reads from its own
        # document; its other attributes are read from all of them (#147).
        visitor.state.pending_copy_checks.append((alias, by_collection, what))
        visitor.state.copy_members[alias] = CopyRow(by_collection)
    apply_graph_scope(visitor, alias)
    enforce_classes_tenant_scope(visitor, alias, classes)
    guard_relationship_endpoints(visitor, alias, classes)
    _bind_opened_subject(visitor, subject, alias, matched=match_in_arms)
    if open_value:
        # Bound, the document is the one the value names; unbound, it is
        # whichever matched, so the variable reads the document either way.
        visitor.state.var_to_expr[str(subject)] = subject_ref(alias)
        visitor.state.maybe_unbound.discard(str(subject))
    return alias


def ensure_subject_alias(visitor: AlgebraVisitor, subject: Any, prop: Any | None = None) -> str:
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
    ``ensure_subject_alias(?_path_1)`` call needs to join the
    fresh FOR's ``_uri`` to the prior expression so the
    intermediate is not a free Cartesian-product variable. Object
    triples already handle this on the right-hand side
    (``_emit_triple`` Case 2's Variable branch); we mirror that
    on the subject side here.
    """
    if isinstance(subject, Variable):
        existing = visitor.state.var_to_doc_alias.get(str(subject))
        if existing is not None:
            return existing
        relationships = visitor.state.relationship_nodes.get(str(subject))
        if relationships:
            # A relationship node known only by its IRI (bound to an edge
            # inside UNION arms, LDBC IS3): its edges, whatever the data
            # property's domain says (plan D8).
            return open_classes(
                visitor,
                subject,
                [visitor.resolver.relationship_edge_class(r) for r in sorted(relationships)],
                f"the relationship node {subject}",
            )
        routed = _route_by_domain(visitor, subject, prop) if prop is not None else None
        if routed is not None:
            return routed
        home = _reopen_at_home(visitor, subject)
        if home is not None:
            return home
        if visitor.resolver.strict_subject_resolution:
            raise SchemaResolutionError(
                f"cannot route subject variable {str(subject)!r} to a "
                f"collection: it has no rdf:type constraint to map it to a "
                f"class, and strict subject resolution is enabled (no "
                f"default-collection fallback). Add a type pattern such as "
                f"'{str(subject)} a :YourClass' so the translator knows "
                f"which collection to scan."
            )
        alias = open_collection(visitor, visitor.resolver.default_collection)
        # ``bind_subject`` joins the new FOR to any prior binding of
        # the variable (the implicit join the SPARQL spec demands).
        bind_subject(visitor, subject, alias)
        return alias
    if isinstance(subject, URIRef):
        known = visitor.state.const_subject_alias.get(str(subject))
        if known is not None:
            return known
        routed = _route_by_domain(visitor, subject, prop) if prop is not None else None
        if routed is not None:
            return routed
        home = _reopen_at_home(visitor, subject)
        if home is not None:
            return home
        if visitor.resolver.strict_subject_resolution:
            raise SchemaResolutionError(
                f"cannot route subject IRI {str(subject)!r} to a collection: "
                f"no owl:Class with a phys:collectionName covers it, and "
                f"strict subject resolution is enabled (no default-collection "
                f"fallback). Give the subject a type pattern ('{str(subject)} "
                f"a :YourClass'), or map its collection in the ontology."
            )
        alias = open_collection(visitor, visitor.resolver.default_collection)
        bind = visitor.builder.bind(str(subject), hint="uri")
        visitor.builder.filter_raw(subject_matches(alias, bind))
        return alias
    raise UnsupportedSparqlError(f"subject term type {type(subject).__name__!r} is not supported")


def subject_homes(visitor: AlgebraVisitor) -> dict[str, tuple[str, ResolvedClass]]:
    """The class collection of every subject this scope has a document
    for, plus the homes it inherited: what a scope that cannot reuse the
    document (a GRAPH, a MINUS / EXISTS probe) re-reads it from."""
    homes = dict(visitor.state.outer_subject_homes)
    for key, alias in [*visitor.state.var_to_doc_alias.items(), *visitor.state.const_subject_alias.items()]:
        # Only a document opened as a class has a known home: an edge's
        # far vertex is recorded under the edge collection, and a union
        # row has no one collection (review of 43ee964).
        resolved = visitor.state.doc_to_class.get(alias)
        if resolved is not None:
            homes[key] = (resolved.collection, resolved)
    return homes


def _reopen_at_home(visitor: AlgebraVisitor, subject: Variable | URIRef) -> str | None:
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
    home = visitor.state.outer_subject_homes.get(str(subject))
    if home is None:
        return None
    collection, resolved = home
    alias = open_collection(visitor, collection, resolved=resolved)
    enforce_tenant_scope(visitor, alias, resolved)
    if isinstance(subject, Variable):
        bind_subject(visitor, subject, alias)
    else:
        visitor.builder.filter_raw(subject_matches(alias, visitor.builder.bind(str(subject), hint="uri")))
        visitor.state.const_subject_alias[str(subject)] = alias
    return alias


def bind_subject(visitor: AlgebraVisitor, subject: Any, alias: str) -> None:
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
    default-collection path (``ensure_subject_alias``); a type pattern
    reaches here directly.
    """
    if not isinstance(subject, Variable):
        return
    name = str(subject)
    existing_alias = visitor.state.var_to_doc_alias.get(name)
    if existing_alias is None:
        visitor.state.var_to_doc_alias[name] = alias
        prior_expr = visitor.state.var_to_expr.get(name)
        new_expr = subject_ref(alias)
        if prior_expr is None:
            visitor.state.var_to_expr[name] = new_expr
            return
        if prior_expr == new_expr:
            return
        # Possibly unbound (§18.3): every document joins and the variable
        # takes its identity; bound, the document is the one it names, so
        # its identity is the same value either way (#193).
        if not join_maybe_unbound(
            visitor, name, prior_expr, new_expr, subject_equals(prior_expr), alias=alias
        ):
            # Index-friendly and null-safe (``subject_matches_value``):
            # the ``NOT_NULL(...) == value`` form hid both indexes.
            visitor.builder.filter_raw(subject_matches_value(alias, prior_expr))
        return
    if existing_alias == alias:
        return
    # The same IRI, not the same document: an entity of two classes is a
    # document in each (PRD §6.1). Written so the new FOR is an index
    # lookup on ``_uri`` / ``_id`` rather than a scan per outer row.
    visitor.builder.filter_raw(subject_matches_value(alias, subject_ref(existing_alias)))
