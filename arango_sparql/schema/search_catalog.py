"""Which properties of a mapping can be searched, and through which index
(PRD §6.9.5).

One catalog, so that what the editor and the NL prompt offer is what the
translator accepts. It is read from the bundle alone: the schema analysis has
recorded the database's views and indexes there (``schema.acquire``), and a
hand-written mapping states them. The rules are arango-query-core's, shared
with arango-cypher-py (:mod:`arango_query_core.search_catalog`).

View, index and analyzer names are for the translator only. The editor and the
prompt take :meth:`SearchCatalog.names`, which are conceptual (PRD §17.4).
"""

from __future__ import annotations

from arango_query_core import SearchableProperty, SearchCatalog, read_search_catalog

from arango_sparql.translate.mapping import MappingBundle
from arango_sparql.translate.predicates import TextIndex


def search_catalog(bundle: MappingBundle | None) -> SearchCatalog:
    """The searchable properties of *bundle*'s classes."""
    return read_search_catalog(bundle.physical_mapping if bundle is not None else None)


def text_indexes(catalog: SearchCatalog) -> dict[str, tuple[TextIndex, ...]]:
    """*catalog*'s text properties as
    :func:`~arango_sparql.translate.predicates.text_match_handler` takes them:
    by collection, one per view and analyzer."""
    fields: dict[str, dict[tuple[str, str], set[str]]] = {}
    for prop in catalog.of("text"):
        if prop.index and prop.analyzer:
            by_view = fields.setdefault(prop.collection, {})
            by_view.setdefault((prop.index, prop.analyzer), set()).update(prop.fields)
    return {
        collection: tuple(
            TextIndex(view, analyzer, tuple(sorted(names)))
            for (view, analyzer), names in sorted(by_view.items())
        )
        for collection, by_view in fields.items()
    }


__all__ = ["SearchCatalog", "SearchableProperty", "search_catalog", "text_indexes"]
