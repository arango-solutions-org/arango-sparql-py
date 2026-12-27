"""Points stored as bare numbers, on a real ArangoDB (PRD §6.9.5), judged by
pyoxigraph.

The field service sites that are points, stored in each encoding a mapping can
declare, answer the same queries as the GeoJSON ones do
(``test_geo_functions_live.py``), with and without the index that serves the
encoding, and beside one ArangoDB would answer wrongly from (F25 in
``docs/architecture/search_extensions_plan.md``).
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import pytest
from arango_query_core import record_search_indexes
from rdflib import Graph

from arango_sparql.translate.index_records import analyze_geo_indexes
from arango_sparql.translate.mapping import MappingBundle, MappingSource
from arango_sparql.translate.resolver import SchemaResolver
from tests.helpers import field_service as fs
from tests.helpers.oxi import load_store_from_string, normalize_oxi_row, oxi_bindings
from tests.integration.test_geo_functions_live import (
    _D,
    _SHAPES,
    _SITE,
    _TESTS,
    DATA,
    Placed,
    _counted,
    _run,
    _uses_geo_index,
    db,
)

__all__ = ["db"]  # the fixture

pytestmark = pytest.mark.integration

_NAME = "StoredGeometrySites"
_SITES = [r for r in DATA.records["Site"] if (r.get("location") or {}).get("type") in ("Point", None)]
_LEFT_OUT = {r["key"] for r in DATA.records["Site"]} - {r["key"] for r in _SITES}
#: The shapes that read only sites. ``:east`` is the only point in the district.
_SITE_SHAPES = {
    k: q.replace("?x != :east", "?x != :mitte")
    for k, q in _SHAPES.items()
    if ":Ticket" not in q and ":Customer" not in q
}


def _store() -> Any:
    graph = Graph().parse(data=fs.turtle(DATA), format="turtle")
    for key in _LEFT_OUT:
        graph.remove((next(s for s in graph.subjects() if str(s) == fs.EX + key), None, None))
    return load_store_from_string(graph.serialize(format="turtle"))


STORE = _store()

_ENCODINGS: dict[str, dict[str, Any]] = {
    "pair": {"encoding": "latLonPair", "fields": ["lat", "lon"]},
    "nested pair": {"encoding": "latLonPair", "fields": [["at", "lat"], ["at", "the lon"]]},
    "array": {"encoding": "lonLatArray"},
}
_GOOD = {
    "pair": {"fields": ["lat", "lon"]},
    "nested pair": {"fields": ["at.lat", "at.the lon"]},
    "array": {"fields": ["location"], "geoJson": True},
}
#: Indexes ArangoDB must not answer from: it reads the axes the other way round.
_BAD = {
    "pair": {"fields": ["lon", "lat"]},
    "nested pair": {"fields": ["at.the lon", "at.lat"]},
    "array": {"fields": ["location"], "geoJson": False},
}


def _stored(encoding: str, location: dict[str, Any]) -> dict[str, Any]:
    longitude, latitude = location["coordinates"]
    if encoding == "pair":
        return {"lat": latitude, "lon": longitude}
    if encoding == "nested pair":
        return {"at": {"lat": latitude, "the lon": longitude}}
    return {"location": [longitude, latitude]}


def _resolver(geometry: dict[str, Any] | None) -> SchemaResolver:
    declared = f" ; phys:geometry '{json.dumps(geometry)}'" if geometry else ""
    return SchemaResolver.from_turtle(
        f"""@prefix : <{fs.EX}> . @prefix owl: <http://www.w3.org/2002/07/owl#> .
        @prefix phys: <https://arango.solutions/phys#> .
        :Site a owl:Class ; phys:collectionName "{_NAME}" .
        :location a owl:DatatypeProperty{declared} ."""
    )


def _expected(query: str) -> list[dict[str, Any]]:
    return [normalize_oxi_row(row) for row in oxi_bindings(STORE, fs.PREFIXES + query)]


def _sites(db: Any, encoding: str, index: str) -> Iterator[Placed]:
    db.delete_collection(_NAME, ignore_missing=True)
    try:
        sites = db.create_collection(_NAME)
        for definition, wanted in ((_BAD, ("misleading index", "both")), (_GOOD, ("indexed", "both"))):
            if index in wanted:
                sites.add_index({"type": "geo", **definition[encoding]})
        docs = [
            {
                "_key": r["key"],
                "_uri": fs.EX + r["key"],
                **(_stored(encoding, r["location"]) if r.get("location") else {}),
            }
            for r in _SITES
        ]
        sites.import_bulk(docs, halt_on_error=True)
        yield Placed(db, _resolver(_ENCODINGS[encoding]), index in ("indexed", "both"))
    finally:
        db.delete_collection(_NAME, ignore_missing=True)


def _name(param: tuple[str, str]) -> str:
    return "-".join(param).replace(" ", "-")


@pytest.fixture(
    scope="module", params=[(e, i) for e in _ENCODINGS for i in ("indexed", "no index")], ids=_name
)
def encoded(db: Any, request: pytest.FixtureRequest) -> Iterator[Placed]:
    yield from _sites(db, *request.param)


@pytest.fixture(
    scope="module", params=[(e, i) for e in _ENCODINGS for i in ("misleading index", "both")], ids=_name
)
def misled(db: Any, request: pytest.FixtureRequest) -> Iterator[Placed]:
    yield from _sites(db, *request.param)


@pytest.mark.parametrize("test", _TESTS)
@pytest.mark.parametrize("shape", _SITE_SHAPES)
def test_the_rows_are_those_of_pyoxigraph(encoded: Placed, shape: str, test: str) -> None:
    query = _SITE_SHAPES[shape].replace("@", _TESTS[test])
    expected = _expected(query)
    rows, nodes = _run(encoded, query)
    assert expected and _counted(rows) == _counted(expected)
    if shape == "required" and test != "far":
        assert _uses_geo_index(nodes) is encoded.indexed


@pytest.mark.parametrize("test", _TESTS)
def test_an_index_that_turns_the_axes_round_is_not_used(misled: Placed, test: str) -> None:
    for shape in ("required", "bound, required", "not", "not exists"):
        query = _SITE_SHAPES[shape].replace("@", _TESTS[test])
        rows, nodes = _run(misled, query)
        assert _counted(rows) == _counted(_expected(query)), shape
        if shape == "required" and test != "far":
            assert _uses_geo_index(nodes) is misled.indexed
    test_the_nearest_come_first_from_the_index(misled)


def test_the_nearest_come_first_from_the_index(encoded: Placed) -> None:
    query = f"SELECT ?x WHERE {{ {_SITE} FILTER({_D} < 1e7) }} ORDER BY {_D} LIMIT 4"
    rows, nodes = _run(encoded, query)
    assert [r["x"] for r in rows] == [r["x"] for r in _expected(query)]
    assert ("SortNode" not in [node["type"] for node in nodes]) is encoded.indexed


def test_the_value_is_geojson(encoded: Placed) -> None:
    rows, _ = _run(encoded, f"SELECT ?x ?loc WHERE {{ {_SITE} }}")
    assert {r["x"].removeprefix(fs.EX): r["loc"] for r in rows} == {
        r["key"]: r["location"] for r in _SITES if r.get("location")
    }


def test_a_point_contains_nothing(encoded: Placed) -> None:
    call = 'geof:sfContains(?loc, "POINT(13.40 52.50)"^^geo:wktLiteral)'
    for test in (call, f"!{call}"):
        assert _run(encoded, f"SELECT ?x WHERE {{ {_SITE} FILTER({test}) }}")[0] == []


_ODD: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {
    # what the document holds: as a pair, as an array
    "missing": ({}, {}),
    "null": ({"lat": None, "lon": 13.45}, {"location": None}),
    "one": ({"lat": 52.5}, {"location": [13.45]}),
    "text": ({"lat": "52.5", "lon": "13.45"}, {"location": ["13.45", "52.5"]}),
    "three": ({"lat": [52.5], "lon": 13.45}, {"location": [13.45, 52.5, 30]}),
    "geojson": ({"lat": {}, "lon": {}}, {"location": {"type": "Point", "coordinates": [13.45, 52.5]}}),
}


@pytest.mark.parametrize("indexed", [False, True], ids=["no-index", "indexed"])
@pytest.mark.parametrize("encoding", ["pair", "array"])
def test_a_document_that_does_not_hold_one_has_no_value(db: Any, encoding: str, indexed: bool) -> None:
    db.delete_collection(_NAME, ignore_missing=True)
    placed = Placed(db, _resolver(_ENCODINGS[encoding]), indexed)
    try:
        sites = db.create_collection(_NAME)
        if indexed:
            sites.add_index({"type": "geo", **_GOOD[encoding]})
        held = {key: docs[encoding == "array"] for key, docs in _ODD.items()}
        sites.import_bulk([{"_key": k, "_uri": k, **doc} for k, doc in held.items()], halt_on_error=True)
        assert _run(placed, f"SELECT ?x WHERE {{ {_SITE} }}")[0] == []
        for test in _TESTS.values():
            for shape in ("required", "not of an optional", "in a sub-select"):
                assert _run(placed, _SHAPES[shape].replace("@", test))[0] == [], (shape, test)
            rows, _ = _run(placed, _SHAPES["unbound"].replace("@", test))
            assert {row["x"] for row in rows} == set(_ODD)
    finally:
        db.delete_collection(_NAME, ignore_missing=True)


def test_an_array_in_a_scan_of_every_attribute_is_the_same_point(db: Any) -> None:
    db.delete_collection(_NAME, ignore_missing=True)
    placed = Placed(db, _resolver(_ENCODINGS["array"]), False)
    try:
        db.create_collection(_NAME).import_bulk(
            [{"_uri": "a", "location": [13.4, 52.5]}, {"_uri": "b", "location": [1, 2, 3]}]
        )
        for query in ("?x a :Site ; ?p ?l", "?x a :Site ; !:other ?l", "?x a :Site ; :location ?l ; ?p ?l"):
            rows, _ = _run(placed, f"SELECT ?x ?l WHERE {{ {query} }}")
            assert rows == [{"x": "a", "l": {"type": "Point", "coordinates": [13.4, 52.5]}}], query
    finally:
        db.delete_collection(_NAME, ignore_missing=True)


@pytest.mark.parametrize("beside_a_good_one", [False, True])
def test_a_geojson_property_survives_an_index_made_without_the_flag(db: Any, beside_a_good_one: bool) -> None:
    # ``geoJson`` is false unless asked for, and ArangoDB answers from such an
    # index with no rows at all. The analyzer's entries do not
    # say so; the service reads the flag from the database.
    db.delete_collection(_NAME, ignore_missing=True)
    try:
        sites = db.create_collection(_NAME)
        sites.add_index({"type": "geo", "fields": ["location"]})
        if beside_a_good_one:
            sites.add_index({"type": "geo", "fields": ["location"], "geoJson": True})
        sites.import_bulk(
            [
                {"_uri": fs.EX + r["key"], **({"location": r["location"]} if r.get("location") else {})}
                for r in _SITES
            ]
        )
        resolver = _resolver(None)
        entries = [
            {k: i[k] for k in ("type", "fields", "name")} for i in sites.indexes() if i["type"] == "geo"
        ]
        entity = {"style": "COLLECTION", "collectionName": _NAME, "indexes": entries}
        bundle = MappingBundle(
            physical_mapping={"entities": {"Site": entity}, "relationships": {}},
            source=MappingSource(kind="analyzer"),
        )
        record_search_indexes(db, bundle.physical_mapping)
        resolver.geo_indexes = analyze_geo_indexes(bundle)
        for test in _TESTS.values():
            query = _SHAPES["required"].replace("@", test)
            assert _counted(_run(Placed(db, resolver, False), query)[0]) == _counted(_expected(query)), test
        nearest = f"SELECT ?x WHERE {{ {_SITE} FILTER({_D} < 1e7) }} ORDER BY {_D} LIMIT 4"
        rows, _ = _run(Placed(db, resolver, False), nearest)
        assert [r["x"] for r in rows] == [r["x"] for r in _expected(nearest)]
    finally:
        db.delete_collection(_NAME, ignore_missing=True)
