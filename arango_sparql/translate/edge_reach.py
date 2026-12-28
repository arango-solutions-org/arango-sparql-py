"""Which document collections an edge collection's edges connect, by the mapping.

:meth:`~.resolver.SchemaResolver.traversal_reach` caches the answer; a traversal
names those collections in its leading ``WITH`` (ERR 1521 on a cluster).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from rdflib import OWL, RDF, RDFS, URIRef

from ..errors import SchemaResolutionError

if TYPE_CHECKING:
    from .resolver import SchemaResolver

#: An edge collection's ``(domain, range)`` document collections; ``None``
#: for an end the mapping leaves open (:meth:`~.resolver.SchemaResolver.traversal_reach`).
EdgeReach = tuple[tuple[str, ...] | None, tuple[str, ...] | None]


def _merge_end(a: tuple[str, ...] | None, b: tuple[str, ...] | None) -> tuple[str, ...] | None:
    return None if a is None or b is None else tuple(sorted({*a, *b}))


def edge_reach(resolver: SchemaResolver) -> dict[str, EdgeReach]:
    """Per edge collection, where its edges' ends are stored
    (:meth:`~.resolver.SchemaResolver.traversal_reach`)."""
    reach: dict[str, EdgeReach] = {}
    for prop_iri in sorted(resolver.ontology.subjects(RDF.type, OWL.ObjectProperty), key=str):
        if not isinstance(prop_iri, URIRef):
            continue
        try:
            prop = resolver.resolve_property(prop_iri)
        except SchemaResolutionError:
            continue
        if not prop.edge_collection:
            continue
        ends = (
            _end_collections(resolver, resolver.class_list(prop_iri, RDFS.domain)),
            _end_collections(resolver, resolver.class_list(prop_iri, RDFS.range)),
        )
        seen = reach.get(prop.edge_collection)
        if seen is not None:
            ends = (_merge_end(seen[0], ends[0]), _merge_end(seen[1], ends[1]))
        reach[prop.edge_collection] = ends
    return reach


def _end_collections(resolver: SchemaResolver, class_iris: tuple[str, ...]) -> tuple[str, ...] | None:
    if not class_iris:
        return None
    out: set[str] = set()
    for iri in _with_subclasses(resolver, class_iris):
        if not resolver.declares_class(iri) or resolver.is_reified_entry(iri):
            return None
        try:
            resolved = resolver.resolve_class(iri)
            members = resolver.supertype_members(iri) if resolved.style == "UNION" else (resolved,)
        except SchemaResolutionError:
            return None
        for member in members:
            if member.style == "RPT" or not member.collection:
                return None
            out.update(member.shard_family or (member.collection,))
    return tuple(sorted(out))


def _with_subclasses(resolver: SchemaResolver, class_iris: tuple[str, ...]) -> list[str]:
    """*class_iris* and every transitive ``rdfs:subClassOf`` descendant, in
    IRI order. A subclass instance is an instance of the class, so a walk
    into the class may reach the subclass's own collection. A cycle in
    the hierarchy is walked once."""
    seen: set[str] = set()
    pending = list(class_iris)
    while pending:
        iri = pending.pop()
        if iri in seen:
            continue
        seen.add(iri)
        pending.extend(
            str(sub)
            for sub in resolver.ontology.subjects(RDFS.subClassOf, URIRef(iri))
            if isinstance(sub, URIRef)
        )
    return sorted(seen)
