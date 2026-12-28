"""What a schema analysis records about a database's indexes.

Split out of :mod:`resolver` (over its size cap). The translator uses these
only to warn that a query scans where an index would serve it
(``W_SCHEMA_URI_INDEX_MISSING``, ``W_SCHEMA_GEO_INDEX_MISSING``); the query it
emits is the same either way.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .mapping import MappingBundle

#: Index types an equality FILTER on their first field is served by. A sparse
#: one serves it too: the copy check also filters ``_uri != null``.
_EQUALITY_INDEX_TYPES = frozenset({"persistent", "hash", "skiplist"})


@dataclass(frozen=True)
class UriIndexes:
    """What a schema analysis records about ``_uri`` and its indexes, by
    collection (:attr:`SchemaResolver.uri_indexes`, :func:`analyze_uri_indexes`).

    ``collections`` are the collections the analysis describes; ``carrying``
    those whose documents hold ``_uri``; ``indexed`` those with an equality
    index whose first field is ``_uri``."""

    collections: frozenset[str] = frozenset()
    carrying: frozenset[str] = frozenset()
    indexed: frozenset[str] = frozenset()

    def scanned(self, earlier: str, later: Iterable[str]) -> bool:
        """Whether the copy check that looks in *earlier* for the rows of the
        *later* members scans it: the analysis knows *earlier*, finds no
        usable index on it, and a later member's documents carry ``_uri``
        (only such a row starts the lookup). A collection the analysis does
        not describe is not judged."""
        return (
            earlier in self.collections
            and earlier not in self.indexed
            and any(c in self.carrying for c in later)
        )


def _records_indexes(bundle: MappingBundle) -> bool:
    """Whether *bundle* comes from a schema analysis of the database, which
    lists every non-primary index (so a collection without ``indexes`` has
    none): the service's own analysis, or a CSI the schema analyzer wrote in
    reverse. A hand-written or forward-produced mapping records no indexes."""
    if bundle.source is not None and bundle.source.kind == "analyzer":
        return True
    provenance = bundle.metadata.get("csiProvenance") if isinstance(bundle.metadata, dict) else None
    return (
        isinstance(provenance, dict)
        and provenance.get("producer") == "arango-schema-analyzer"
        and provenance.get("direction") == "reverse"
    )


def _entities(bundle: MappingBundle) -> list[tuple[str, dict[str, Any]]]:
    """``(collection, entity)`` of each entity *bundle* maps to a collection."""
    entities = bundle.physical_mapping.get("entities") if bundle.physical_mapping else None
    if not isinstance(entities, dict):
        return []
    return [
        (entity["collectionName"], entity)
        for entity in entities.values()
        if isinstance(entity, dict)
        and isinstance(entity.get("collectionName"), str)
        and entity["collectionName"]
    ]


def analyze_uri_indexes(bundle: MappingBundle | None) -> UriIndexes | None:
    """What *bundle*'s physical mapping records about ``_uri`` and its
    indexes, or ``None`` when it records no indexes (:func:`_records_indexes`).

    A collection carries ``_uri`` when an entity mapped to it maps a property
    to the ``_uri`` field (the schema analyzer lists every observed field).
    It is indexed when an entity on it lists an index of an equality type
    whose first field is ``_uri``. The analyzer writes ``indexes`` only for a
    collection that has a non-primary index, so an entity without the key
    has none. Malformed entries are skipped, as :func:`.bundle_graph.project_shard_families`
    skips them.
    """
    if bundle is None or not _records_indexes(bundle):
        return None
    collections: set[str] = set()
    carrying: set[str] = set()
    indexed: set[str] = set()
    for collection, entity in _entities(bundle):
        collections.add(collection)
        properties = entity.get("properties")
        if isinstance(properties, dict) and any(
            isinstance(p, dict) and p.get("field") == "_uri" for p in properties.values()
        ):
            carrying.add(collection)
        for index in entity.get("indexes") or []:
            if not isinstance(index, dict) or index.get("type") not in _EQUALITY_INDEX_TYPES:
                continue
            fields = index.get("fields")
            if isinstance(fields, list) and fields and fields[0] == "_uri":
                indexed.add(collection)
    return UriIndexes(frozenset(collections), frozenset(carrying), frozenset(indexed))


@dataclass(frozen=True)
class GeoIndexes:
    """The geo indexes a schema analysis records
    (:attr:`SchemaResolver.geo_indexes`, :func:`analyze_geo_indexes`):
    ``collections`` are those it describes.

    ``indexed`` holds ``(collection, attribute paths)`` of each index that can
    serve a query: one path for GeoJSON and ``[longitude, latitude]`` arrays, a
    latitude's and a longitude's for a pair. ``latitude_first`` holds
    ``(collection, attribute path)`` of each one-field index made without
    ``geoJson: true``, which reads ``[latitude, longitude]`` arrays."""

    collections: frozenset[str] = frozenset()
    indexed: frozenset[tuple[str, tuple[str, ...]]] = frozenset()
    latitude_first: frozenset[tuple[str, str]] = frozenset()

    def missing(self, collection: str, attributes: tuple[str, ...]) -> bool:
        """Whether the analysis knows *collection* and finds no geo index that
        serves *attributes*. One it does not describe is not judged."""
        return collection in self.collections and (collection, attributes) not in self.indexed

    def misreads(self, collection: str, attribute: str) -> bool:
        """Whether a geo index would answer a test on *attribute* wrongly.
        ArangoDB uses a ``latitude_first`` index for a GeoJSON attribute too,
        and it finds none of its documents (F25 in
        ``docs/architecture/search_extensions_plan.md``)."""
        return (collection, attribute) in self.latitude_first


def analyze_geo_indexes(bundle: MappingBundle | None) -> GeoIndexes | None:
    """The geo indexes *bundle* records, or ``None`` when it records no indexes.

    ``geoJson`` is ArangoDB's name for the flag. The analyzer leaves it out, so
    the service adds it to its own analysis (``schema.acquire``). An index on
    one field whose record lacks it, as in a CSI the analyzer wrote, is taken to
    serve it.
    """
    if bundle is None or not _records_indexes(bundle):
        return None
    collections: set[str] = set()
    indexed: set[tuple[str, tuple[str, ...]]] = set()
    latitude_first: set[tuple[str, str]] = set()
    for collection, entity in _entities(bundle):
        collections.add(collection)
        for index in entity.get("indexes") or []:
            if not isinstance(index, dict) or index.get("type") != "geo":
                continue
            fields = index.get("fields")
            if not isinstance(fields, list) or not all(isinstance(f, str) for f in fields):
                continue
            if len(fields) == 1 and index.get("geoJson") is False:
                latitude_first.add((collection, fields[0]))
            elif len(fields) in (1, 2):
                indexed.add((collection, tuple(fields)))
    return GeoIndexes(frozenset(collections), frozenset(indexed), frozenset(latitude_first))


__all__ = [
    "GeoIndexes",
    "UriIndexes",
    "analyze_geo_indexes",
    "analyze_uri_indexes",
]
