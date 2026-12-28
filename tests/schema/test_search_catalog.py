"""The catalog of searchable properties (``schema.search_catalog``, PRD §6.9.5).

The rules are arango-query-core's and tested there. Here: that the translator
reads the same facts the same way, and that the catalog survives the ways this
service stores a mapping. Against a server: ``tests/integration/
test_search_catalog_live.py``.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from arango_sparql.schema import SearchCatalog, search_catalog, text_indexes, vector_indexes
from arango_sparql.schema.persistent_cache import _PRODUCER_MODULES, bundle_from_doc, bundle_to_doc
from arango_sparql.translate.index_records import analyze_geo_indexes
from arango_sparql.translate.mapping import MappingBundle, MappingSource, property_geometry
from arango_sparql.translate.near_text import VectorIndex
from arango_sparql.translate.predicates import TextIndex


def _bundle(entities: dict[str, Any]) -> MappingBundle:
    return MappingBundle(
        physical_mapping={"entities": entities, "relationships": {}}, source=MappingSource(kind="analyzer")
    )


def _entity(properties: dict[str, Any], collection: str = "tickets", **spec: Any) -> dict[str, Any]:
    return {"style": "COLLECTION", "collectionName": collection, "properties": properties, **spec}


def _text(view: str, analyzer: str, *fields: str) -> dict[str, Any]:
    return {"view": view, "analyzer": analyzer, "fields": list(fields)}


_SHARED = [_text("a", "text_en", "body"), _text("b", "text_de", "body", "title")]
_BUNDLE = _bundle(
    {
        "Ticket": _entity(
            {"body": {"field": "body"}, "title": {"field": "title"}, "at": {"field": "at"}, "e": {}},
            textIndexes=_SHARED,
            indexes=[
                {"type": "geo", "name": "g", "fields": ["at"], "geoJson": True},
                {"type": "vector", "name": "x", "fields": ["e"], "params": {"metric": "l2", "dimension": 8}},
            ],
        ),
        "Note": _entity({"text": {"path": ["n", "text"]}}, textIndexes=[_text("a", "text_en", "n.text")]),
        "Customer": _entity({"name": {"field": "name"}}, "customers"),
    }
)


def test_the_catalog_of_a_bundle() -> None:
    catalog = search_catalog(_BUNDLE)
    assert catalog.names("text") == ("Note.text", "Ticket.body", "Ticket.title")
    assert catalog.names("geo") == ("Ticket.at",)
    assert catalog.names("vector") == ("Ticket.e",)


def test_no_bundle_has_an_empty_catalog() -> None:
    assert search_catalog(None) == search_catalog(_bundle({})) == SearchCatalog()
    assert text_indexes(SearchCatalog()) == {}


def test_the_text_handler_gets_one_index_per_view_and_analyzer() -> None:
    # Ticket and Note share a collection, and so the entry for their view.
    # ``body`` is in both views: the catalog's choice, the first, is the only one.
    assert text_indexes(search_catalog(_BUNDLE)) == {
        "tickets": (TextIndex("a", "text_en", ("body", "n.text")), TextIndex("b", "text_de", ("title",)))
    }


def test_the_catalog_survives_the_persistent_cache() -> None:
    stored = json.loads(json.dumps(bundle_to_doc(_BUNDLE)))
    assert search_catalog(bundle_from_doc(stored)) == search_catalog(_BUNDLE)


def test_a_release_that_changes_the_recording_retires_cached_bundles() -> None:
    assert "arango_query_core.search_catalog" in _PRODUCER_MODULES


_GEO = {"type": "geo", "name": "g"}


@pytest.mark.parametrize(
    "index",
    [
        None,
        {**_GEO, "fields": ["at"], "geoJson": True},
        {**_GEO, "fields": ["at"], "geoJson": False},
        {**_GEO, "fields": ["at"]},
        {**_GEO, "fields": ["lat", "lon"], "geoJson": False},
        {**_GEO, "fields": ["lon", "lat"], "geoJson": False},
    ],
    ids=str,
)
@pytest.mark.parametrize(
    "geometry",
    [
        {"encoding": "geojson"},
        {"encoding": "lonLatArray"},
        {"encoding": "latLonPair", "fields": ["lat", "lon"]},
        {"encoding": "wkt"},
        {"encoding": "geojson", "model": "planar"},
        {"encoding": "lonLatArray", "model": "geography", "srid": 25833},
        {"encoding": "latLonPair", "fields": ["lat", "lon"], "srid": 4326},
    ],
    ids=str,
)
def test_the_catalog_and_the_translator_agree_on_geometries(
    geometry: dict[str, Any], index: dict[str, Any] | None
) -> None:
    """What a ``geof:`` function refuses is not offered, and an index the
    catalog names is one the translator does not warn about."""
    spec = {"geometry": geometry} if "fields" in geometry else {"field": "at", "geometry": geometry}
    bundle = _bundle({"Site": _entity({"at": spec}, indexes=[index] if index else [])})
    declared = property_geometry("at", spec)
    assert declared is not None
    found = search_catalog(bundle).get("Site", "at", "geo")
    assert (found is not None) == (declared.unanswerable is None)
    if found is not None:
        stored = tuple(".".join(path) for path in declared.fields) or ("at",)
        geo_indexes = analyze_geo_indexes(bundle)
        assert geo_indexes is not None
        assert found.fields == stored
        assert found.indexed is not geo_indexes.missing("tickets", stored)


def _embedded(**embedding: Any) -> dict[str, Any]:
    params = {"metric": "l2", "dimension": 8}
    return _entity(
        {"body": {"field": "text"}, "vector": {"path": ["n", "v"], "embedding": embedding}},
        indexes=[{"type": "vector", "name": "x", "fields": ["n.v"], "params": params}],
    )


def test_the_vector_handler_gets_the_texts_with_embeddings() -> None:
    catalog = search_catalog(_bundle({"Ticket": _embedded(of="body", space="minilm")}))
    assert catalog.names("vector") == ("Ticket.body",)
    assert vector_indexes(catalog) == {"tickets": (VectorIndex("text", "n.v", "l2", 8, space="minilm"),)}


def test_an_embedding_the_handler_could_not_use_is_left_out() -> None:
    unlinked = _embedded(space="minilm")
    unmeasured = _embedded(of="body")
    del unmeasured["indexes"][0]["params"]
    for entity in (unlinked, unmeasured):
        assert vector_indexes(search_catalog(_bundle({"Ticket": entity}))) == {}


def test_two_classes_that_share_a_collection_share_its_vector_index() -> None:
    entity = _embedded(of="body")
    found = vector_indexes(search_catalog(_bundle({"Ticket": entity, "Note": entity})))
    assert [i.field for i in found["tickets"]] == ["text"]
