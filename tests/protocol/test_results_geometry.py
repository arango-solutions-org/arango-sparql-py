"""A geometry in the results is a ``geo:geoJSONLiteral`` (PRD §6.9.3,
WP-EXT-GEO-OUT), read back from every format by a parser that is not ours.

The same on ArangoDB, with every stored encoding, is in
``tests/integration/test_geometry_results_live.py``.
"""

from __future__ import annotations

import csv
import io
import json
from typing import Any

import pyoxigraph
import pytest
from rdflib import Graph, Literal, URIRef

from arango_sparql.geometry_terms import GEOJSON_LITERAL, JSON_LITERAL, WKT_LITERAL, is_geojson_geometry
from arango_sparql.service.protocol.results import render_select
from arango_sparql.service.protocol.results_rdf import render_construct

_POINT = {"type": "Point", "coordinates": [13.4, 52.5]}
_GEOMETRIES: dict[str, dict[str, Any]] = {
    "point": _POINT,
    "point with a height": {"type": "Point", "coordinates": [13.4, 52.5, 34]},
    "line": {"type": "LineString", "coordinates": [[0, 0], [1, 1]]},
    "points": {"type": "MultiPoint", "coordinates": [[0, 0], [1, 1]]},
    "polygon with a hole": {
        "type": "Polygon",
        "coordinates": [[[0, 0], [9, 0], [9, 9], [0, 0]], [[2, 1], [3, 2], [3, 1], [2, 1]]],
    },
    "lines": {"type": "MultiLineString", "coordinates": [[[0, 0], [1, 1]]]},
    "polygons": {"type": "MultiPolygon", "coordinates": [[[[0, 0], [9, 0], [9, 9], [0, 0]]]]},
    "collection": {"type": "GeometryCollection", "geometries": [_POINT]},
    "extra members": {**_POINT, "bbox": [1, 2, 3, 4], "note": 'a "quoted", <tagged>\tnäme'},
}
_NOT_GEOMETRIES: dict[str, Any] = {
    "feature": {"type": "Feature", "geometry": _POINT, "properties": {}},
    "another type": {"type": "Office", "coordinates": [1, 2]},
    "a type that is no string": {"type": ["Point"], "coordinates": [1, 2]},
    "no coordinates": {"type": "Point"},
    "one number": {"type": "Point", "coordinates": [1]},
    "text": {"type": "Point", "coordinates": ["13.4", "52.5"]},
    "booleans": {"type": "Point", "coordinates": [True, False]},
    "nulls": {"type": "Point", "coordinates": [None, None]},
    "too shallow": {"type": "Polygon", "coordinates": [[0, 0], [1, 1]]},
    "too deep": {"type": "Point", "coordinates": [[0, 0]]},
    "a part that is none": {"type": "GeometryCollection", "geometries": [_POINT, {}]},
    # What PostGIS writes for coordinates that are not WGS 84.
    "its own crs": {**_POINT, "crs": {"type": "name", "properties": {"name": "EPSG:25833"}}},
    "array": [13.4, 52.5],
    "address": {"street": "Hauptstr."},
}
_SELECT = {
    "application/sparql-results+json": pyoxigraph.QueryResultsFormat.JSON,
    "application/sparql-results+xml": pyoxigraph.QueryResultsFormat.XML,
    "text/tab-separated-values": pyoxigraph.QueryResultsFormat.TSV,
}
_RDF = {"text/turtle": "turtle", "application/n-triples": "nt", "application/rdf+xml": "xml"}
_RDF["application/ld+json"] = "json-ld"


def _parsed(media_type: str, value: Any, **kwargs: Any) -> Any:
    body = render_select(media_type, [{"g": value}], explicit_vars=["g"], **kwargs)
    (solution,) = pyoxigraph.parse_query_results(body, _SELECT[media_type])
    return solution["g"]


@pytest.mark.parametrize("geometry", _GEOMETRIES.values(), ids=_GEOMETRIES)
@pytest.mark.parametrize("media_type", _SELECT)
@pytest.mark.parametrize("declared", [False, True], ids=["by-shape", "declared"])
def test_a_geometry_survives_select(media_type: str, geometry: dict[str, Any], declared: bool) -> None:
    terms = {"g": {"datatype": GEOJSON_LITERAL}} if declared else None
    term = _parsed(media_type, geometry, terms=terms)
    assert term.datatype.value == GEOJSON_LITERAL
    assert json.loads(term.value) == geometry


@pytest.mark.parametrize("geometry", _GEOMETRIES.values(), ids=_GEOMETRIES)
def test_csv_carries_the_text_alone(geometry: dict[str, Any]) -> None:
    body = render_select("text/csv", [{"g": geometry, "n": 1}], explicit_vars=["g", "n"])
    header, row = csv.reader(io.StringIO(body))
    assert header == ["g", "n"]
    assert json.loads(row[0]) == geometry and row[1] == "1"


@pytest.mark.parametrize("geometry", _GEOMETRIES.values(), ids=_GEOMETRIES)
@pytest.mark.parametrize("media_type", _RDF)
def test_a_geometry_survives_construct(media_type: str, geometry: dict[str, Any]) -> None:
    triple = {"subject": "http://ex.org/s", "predicate": "http://ex.org/p", "object": geometry}
    graph = Graph().parse(data=render_construct(media_type, [[triple]]), format=_RDF[media_type])
    (term,) = graph.objects()
    assert isinstance(term, Literal) and term.datatype == URIRef(GEOJSON_LITERAL)
    assert json.loads(str(term)) == geometry


@pytest.mark.parametrize("value", _NOT_GEOMETRIES.values(), ids=_NOT_GEOMETRIES)
def test_anything_else_stays_plain_text(value: Any) -> None:
    assert not is_geojson_geometry(value)
    for terms in (None, {"g": {"datatype": GEOJSON_LITERAL}}):
        term = _parsed("application/sparql-results+json", value, terms=terms)
        assert term.datatype.value.endswith("#string")
        assert json.loads(term.value) == value


def test_a_document_is_still_its_iri() -> None:
    assert _parsed("application/sparql-results+json", {**_POINT, "_id": "arango://Site/1"}).value == (
        "arango://Site/1"
    )


def test_the_order_of_the_members_makes_no_second_term() -> None:
    # ArangoDB joins the two, so they are one term.
    turned = {"coordinates": [13.4, 52.5], "type": "Point"}
    media_type = "application/sparql-results+json"
    assert _parsed(media_type, turned) == _parsed(media_type, _POINT)


def test_other_coordinates_are_not_called_geojson() -> None:
    """``geo:geoJSONLiteral`` means longitude and latitude."""
    planar = {"type": "Point", "coordinates": [391000, 5820000]}
    media_type = "application/sparql-results+json"
    for value in (planar, [391000, 5820000]):
        term = _parsed(media_type, value, terms={"g": {"datatype": JSON_LITERAL}}, geojson=False)
        assert (term.datatype.value, json.loads(term.value)) == (JSON_LITERAL, value)
    # In a column no declaration covers, and in a graph.
    assert _parsed(media_type, planar, geojson=False).datatype.value.endswith("#string")
    triple = {"subject": "http://ex.org/s", "predicate": "http://ex.org/p", "object": planar}
    graph = Graph().parse(data=render_construct("text/turtle", [triple], geojson=False), format="turtle")
    assert [term.datatype for term in graph.objects()] == [None]


def test_wkt_keeps_its_datatype() -> None:
    term = _parsed("text/tab-separated-values", "POINT(1 2)", terms={"g": {"datatype": WKT_LITERAL}})
    assert (term.value, term.datatype.value) == ("POINT(1 2)", WKT_LITERAL)
