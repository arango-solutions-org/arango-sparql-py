"""Hold a read of several classes to the tenant, each document by its own class (#218).

PRD §6.5.1: every read of a tenant-scoped class filters its documents on the
class's ``phys:tenantField``. A read can cover several classes at once: an
LPG collection whose labels are different classes, a property whose domain
names several, a supertype, a mixed-store routed read. When those classes
are scoped the same way (one tenant field, one tenant root, or none), one
``FILTER doc.<field> == @tenant`` holds every document, as before.

When they differ, the reads applied the first class's field to every
document (``Person`` documents carry ``org``, ``Doc`` documents ``ws``: every
Person was dropped, and one with a ``ws`` equal to the tenant passed whatever
its ``org``), or every distinct field to every document, which drops them
all. :func:`enforce_classes_tenant_scope` instead tests each document
against the class it belongs to::

    FILTER (!(<doc is a Person>) || doc.org == @tenant)
        && (!(<doc is a Doc>) || doc.ws == @tenant)

A document of a listed class with no tenant field passes; one with labels
of two listed scoped classes is held to both. Membership is the class's
label (its ``phys:typeField``) and, when the classes span collections, its
collection. That holds only where the read itself tests each document's
class. A read that does not (a copy of an IRI looked up by ``_uri``) may
meet a document of a class it does not name, so it also tests the document
against every tenant-scoped class stored in its collection: on that class's
field when the class is under the query's tenant root, and as not visible
when it is under another root or there is no tenant context. Those classes
commit no root. Two classes in one collection with no label to tell them
apart cannot be scoped differently, so that read is refused. Every listed
class's tenant root is committed, so classes under two roots are refused as
a join across them is (:class:`CrossTenantJoinError`).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from ..errors import CrossTenantJoinError, UnsupportedSparqlError
from .aql_text import attribute_ref, is_aql_identifier, type_predicate
from .builder import AqlQueryBuilder

if TYPE_CHECKING:
    from .resolver import ResolvedClass
    from .visitor import AlgebraVisitor


def enforce_classes_tenant_scope(
    visitor: AlgebraVisitor,
    alias: str,
    classes: Sequence[ResolvedClass],
    builder: AqlQueryBuilder | None = None,
    *,
    class_tested: bool = True,
) -> None:
    """Emit the tenant FILTER for *alias*, a document of one of *classes*.

    *class_tested* says the read already holds *alias* to *classes* (their
    collection and label test). A read that does not — a copy of an IRI
    looked up by ``_uri``, a vertex a reverse walk reached — can meet a
    document of another class stored in the same collection, so when the
    tenant fields there differ it is held, by its label and collection, to
    every tenant-scoped class stored there as well (review of #228, where
    such a copy of a t2 class passed); see :func:`_unlisted_placeholder`.
    """
    if not classes:
        return
    target = builder or visitor.builder
    listed = list(classes)
    # Every listed class's tenant root is committed: two roots are refused.
    placeholders: list[str | None] = [tenant_placeholder(visitor, cls) for cls in listed]
    if not class_tested:
        # The document may be of any class stored where it is read, so it is
        # held to every tenant-scoped one there too (review of #228, where a
        # copy of an unlisted t2 class passed). Those classes commit no root.
        stored = {name for cls in listed for name in (cls.shard_family or (cls.collection,))}
        for cls in visitor.resolver.tenant_scoped_classes():
            if stored & set(cls.shard_family or (cls.collection,)) and all(cls.iri != c.iri for c in listed):
                listed.append(cls)
                placeholders.append(_unlisted_placeholder(visitor, cls))
    if len({cls.tenant_field for cls in listed}) == 1 and _HIDDEN not in placeholders:
        # Scoped alike (one field, whatever the roots), or not at all: the
        # single, index-friendly FILTER. No unlisted class needs placing
        # under a root then (recheck of #228: refusing here refused reads
        # main answered). A listed class carries a bind when any does.
        bind = next((b for b in placeholders if b and b != _UNDECIDED), None)
        field = listed[0].tenant_field
        if bind is not None and field is not None:
            target.filter_eq(attribute_ref(alias, field), bind)
            # An undecided class's documents pass on the tenant id alone; a
            # root committed later must be theirs (``TenantCommitment``).
            admitted = visitor.state.tenant.admitted | {
                cls.tenant_entity
                for cls, placeholder in zip(listed, placeholders, strict=True)
                if placeholder == _UNDECIDED and cls.tenant_entity
            }
            if len(admitted) > 1:
                # One tenant id under two roots is two tenants: refused even
                # if the query never commits a root (fifth recheck of #228).
                raise CrossTenantJoinError(
                    f"a read of the copies of an IRI admits documents under tenant roots "
                    f"{', '.join(sorted(admitted))} by their tenant id alone; one tenant cannot scope "
                    f"both (PRD §6.5.1)"
                )
            visitor.state.tenant.admitted = admitted
        return
    undecided = [cls for cls, bind in zip(listed, placeholders, strict=True) if bind == _UNDECIDED]
    if undecided:
        roots = sorted({c.tenant_entity for c in visitor.resolver.tenant_scoped_classes() if c.tenant_entity})
        raise CrossTenantJoinError(
            f"a read of the copies of an IRI can reach documents of {undecided[0].iri!r}, under tenant root "
            f"{undecided[0].tenant_entity!r}, before the query names a class under one of the mapping's "
            f"roots ({', '.join(roots)}); one tenant id cannot be placed under a root (PRD §6.5.1)"
        )
    spans_collections = len({c.collection for c in listed}) > 1
    terms = []
    for cls, placeholder in zip(listed, placeholders, strict=True):
        if placeholder is None:
            continue
        assert cls.tenant_field is not None  # tenant_scoped_classes / tenant_placeholder guarantee it
        member = _membership(target, alias, cls, listed, spans_collections)
        test = (
            "false"
            if placeholder == _HIDDEN
            else f"{attribute_ref(alias, cls.tenant_field)} == {placeholder}"
        )
        terms.append(f"(!({member}) || {test})")
    if terms:
        target.filter_raw(terms[0] if len(terms) == 1 else " && ".join(terms))


_HIDDEN = "false"
_UNDECIDED = "undecided"


def _unlisted_placeholder(visitor: AlgebraVisitor, cls: ResolvedClass) -> str:
    """The tenant bind for a scoped class the read does not name, or
    ``_HIDDEN`` when its documents cannot be visible to this query.

    Hidden without a tenant context (as a walked document is), and when the
    class is under another tenant root than the query: the same tenant id
    under another root is another tenant. When the query has committed no
    root yet, the class is checked on its field if the mapping has one root
    at most, and is ``_UNDECIDED`` otherwise: the caller refuses the read
    unless one field holds every class there."""
    if visitor.tenant_id is None:
        return _HIDDEN
    committed = visitor.state.tenant.entity
    if cls.tenant_entity is not None:
        if committed is not None and committed != cls.tenant_entity:
            return _HIDDEN
        if committed is None:
            roots = sorted(
                {c.tenant_entity for c in visitor.resolver.tenant_scoped_classes() if c.tenant_entity}
            )
            if len(roots) > 1:
                # Which root the tenant id belongs to is not known yet: a
                # pattern read later may commit one. Hiding these copies
                # dropped t1 rows depending on pattern order (second recheck
                # of #228); the caller refuses the read if it needs this
                # class's own test.
                return _UNDECIDED
    if visitor.state.tenant_bind_placeholder is None:
        visitor.state.tenant_bind_placeholder = visitor.builder.bind(visitor.tenant_id, hint="tenant")
    return visitor.state.tenant_bind_placeholder


def _membership(
    builder: AqlQueryBuilder,
    alias: str,
    cls: ResolvedClass,
    classes: Sequence[ResolvedClass],
    spans_collections: bool,
) -> str:
    """The test that *alias* is a document of *cls*, among *classes*."""
    tests = []
    if spans_collections:
        names = cls.shard_family or (cls.collection,)
        same = [f"IS_SAME_COLLECTION({builder.bind(name, hint='coll')}, {alias})" for name in names]
        tests.append(same[0] if len(same) == 1 else "(" + " || ".join(same) + ")")
    if cls.type_field and cls.type_value:
        bind = builder.bind(
            cls.type_value, hint=cls.type_field if is_aql_identifier(cls.type_field) else None
        )
        tests.append(type_predicate(alias, cls.type_field, bind, is_array=cls.type_field_is_array))
    else:
        others = [
            c
            for c in classes
            if c is not cls and c.collection == cls.collection and c.tenant_field != cls.tenant_field
        ]
        if others:
            raise UnsupportedSparqlError(
                f"classes {cls.iri!r} and {others[0].iri!r} share collection {cls.collection!r} "
                f"with no type field to tell their documents apart, but are tenant-scoped "
                f"differently; one read cannot hold each document to its own class's tenant "
                f"field (PRD §6.5.1)"
            )
    return " && ".join(tests)


def refuse_tenant_scoped_triples(visitor: AlgebraVisitor, collection: str) -> None:
    """Refuse reading a triples table a tenant-scoped RPT class uses.

    RPT rows live in a denormalised triples table whose columns are
    fixed (subject_uri / predicate / object_uri / object_value); a
    per-document ``tenant_field`` would not exist as a column. Refuse
    rather than silently skip: every read of the table comes here (a
    type pattern, a subject routed to a pure triple store, the
    cross-subject OPTIONAL), whichever class it reads through, since
    the table holds the tenant-scoped class's rows too (issue #118).
    """
    scoped = [c for c in visitor.resolver.tenant_scoped_classes(rpt=True) if c.collection == collection]
    if not scoped:
        return
    cls = scoped[0]
    raise CrossTenantJoinError(
        f"RPT-style class {cls.iri!r} declares phys:tenantField {cls.tenant_field!r} on "
        f"triples table {collection!r}, but RPT triples rows have fixed columns and no tenant "
        f"discriminator; tenant scoping for RPT is not supported in v1.0 (PRD §6.5.1)"
    )


def guard_tenants(visitor: AlgebraVisitor, doc: str, builder: AqlQueryBuilder | None = None) -> None:
    """FILTER *doc* by :func:`tenant_test`, when the mapping scopes tenants."""
    test = tenant_test(visitor, doc, builder)
    if test is not None:
        (builder or visitor.builder).filter_raw(test)


def tenant_test(visitor: AlgebraVisitor, doc: str, builder: AqlQueryBuilder | None = None) -> str | None:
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
    classes = visitor.resolver.tenant_scoped_classes()
    if not classes:
        return None
    roots = sorted({c.tenant_entity for c in classes if c.tenant_entity})
    if len(roots) > 1:
        raise CrossTenantJoinError(
            f"the mapping scopes classes under several tenant roots ({', '.join(roots)}); a walk "
            f"can reach documents of any of them, and one tenant cannot scope them all (PRD §6.5.1)"
        )
    if visitor.tenant_id is not None and visitor.state.tenant_bind_placeholder is None:
        visitor.state.tenant_bind_placeholder = visitor.builder.bind(visitor.tenant_id, hint="tenant")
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
    empty, slash = _guard_bind(visitor, "", "empty"), _guard_bind(visitor, "/", "slash")
    collection = f"FIRST(SPLIT(NOT_NULL({doc}._id, {empty}), {slash}))"
    terms = []
    for (tenant_field, label_field), by_collection in sorted(groups.items(), key=repr):
        condition = f"{collection} IN {_guard_bind(visitor, sorted(by_collection), 'tenant_colls')}"
        if label_field:
            # The collection's own scoped labels, looked up in one bound
            # object: one term per group, however many collections.
            labels_by_collection = {name: sorted(labels) for name, labels in sorted(by_collection.items())}
            condition += (
                f" && LENGTH(INTERSECTION(TO_ARRAY({attribute_ref(doc, label_field)}), TRANSLATE("
                f"{collection}, {_guard_bind(visitor, labels_by_collection, 'tenant_labels')}, "
                f"{_guard_bind(visitor, [], 'none')}))) > 0"
            )
        check = (
            f"{attribute_ref(doc, tenant_field)} == {visitor.state.tenant_bind_placeholder}"
            if visitor.tenant_id is not None
            else "false"
        )
        terms.append(f"({condition} ? {check} : true)")
    return " && ".join(terms)


def _guard_bind(visitor: AlgebraVisitor, value: Any, hint: str) -> str:
    """A bind parameter for the tenant test's constants, made once per
    visitor (one sub-query), so a long path does not mint one per hop.
    Not shared with child visitors: a bind minted in a child that is
    later discarded would be missing, and an unused one is refused."""
    key = (hint, repr(value))
    cached = visitor.state.guard_binds.get(key)
    if cached is None:
        cached = visitor.state.guard_binds[key] = visitor.builder.bind(value, hint=hint)
    return cached


def guard_relationship_endpoints(visitor: AlgebraVisitor, alias: str, classes: list[ResolvedClass]) -> None:
    """A relationship node (D8) read on its own is an edge document:
    both its endpoints are held to the tenant (issue #118). In a union
    with vertex classes, a row with no ``_from`` is not an edge."""
    if not any(c.style == "EDGE" for c in classes) or not visitor.resolver.tenant_scoped_classes():
        return
    tests = [tenant_test(visitor, f"DOCUMENT({alias}.{end})") for end in ("_from", "_to")]
    visitor.builder.filter_raw(f"({alias}._from == null || ({' && '.join(t for t in tests if t)}))")


def enforce_tenant_scope(
    visitor: AlgebraVisitor, alias: str, resolved: ResolvedClass, builder: AqlQueryBuilder | None = None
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
    placeholder = tenant_placeholder(visitor, resolved)
    if placeholder is not None:
        assert resolved.tenant_field is not None  # tenant_placeholder guarantees it
        (builder or visitor.builder).filter_eq(attribute_ref(alias, resolved.tenant_field), placeholder)


def tenant_placeholder(visitor: AlgebraVisitor, resolved: ResolvedClass) -> str | None:
    """Commit the query to *resolved*'s tenant root and return the tenant
    bind placeholder; ``None`` for a class that is not tenant-scoped.

    Raises :class:`CrossTenantJoinError` for a second tenant root, or a
    tenant-scoped class with no tenant context (PRD §6.5.1)."""
    if resolved.tenant_field is None:
        return None
    if resolved.tenant_entity is not None:
        committed = visitor.state.tenant.entity
        if committed is None:
            admitted = visitor.state.tenant.admitted - {resolved.tenant_entity}
            if admitted:
                raise CrossTenantJoinError(
                    f"SPARQL query reads entities under tenant root {resolved.tenant_entity!r} after a "
                    f"read that admitted documents under {', '.join(sorted(admitted))!r} by their tenant "
                    f"id alone; one tenant cannot scope both roots (PRD §6.5.1)"
                )
            visitor.state.tenant.entity = resolved.tenant_entity
        elif committed != resolved.tenant_entity:
            # Not only a join: a UNION of separately rooted arms is refused
            # too, since one tenant cannot scope both roots (#211).
            raise CrossTenantJoinError(
                f"SPARQL query reads entities under two tenant roots, "
                f"{committed!r} and {resolved.tenant_entity!r}, joined or not; "
                f"one tenant cannot scope both, so a query across tenant roots "
                f"is forbidden (PRD §6.5.1)"
            )
    if visitor.tenant_id is None:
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
    if visitor.state.tenant_bind_placeholder is None:
        visitor.state.tenant_bind_placeholder = visitor.builder.bind(visitor.tenant_id, hint="tenant")
    return visitor.state.tenant_bind_placeholder
