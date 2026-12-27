"""A geometry read from a real ArangoDB comes back as an RDF term
(PRD §6.9.3, WP-EXT-GEO-OUT), whatever its storage, in every format.

The field service sites are stored in each encoding a mapping can declare, and
each result is parsed by pyoxigraph or rdflib. Stored as WKT, the terms are
exactly pyoxigraph's. Stored any other way they are ``geo:geoJSONLiteral``s of
the same geometries.
"""

from __future__ import annotations

import csv
import io
import json
from collections import Counter
from collections.abc import Iterator
from typing import Any, NamedTuple

import pyoxigraph
import pytest
from rdflib import Graph, Literal, URIRef

from arango_sparql.api import translate
from arango_sparql.geometry_terms import GEOJSON_LITERAL, JSON_LITERAL, WKT_LITERAL
from arango_sparql.service.protocol.results import render_select
from arango_sparql.service.protocol.results_rdf import render_construct
from arango_sparql.translate.resolver import SchemaResolver
from tests.helpers import field_service as fs
from tests.helpers.oxi import load_store_from_string
from tests.integration.test_geo_functions_live import DATA, db

__all__ = ["db"]  # the fixture

pytestmark = pytest.mark.integration

_NAME = "GeometryResultSites"
_SITES = {fs.EX + r["key"]: r["location"] for r in DATA.records["Site"] if r.get("location")}
_POINTS = {iri: geometry for iri, geometry in _SITES.items() if geometry["type"] == "Point"}
STORE = load_store_from_string(fs.turtle(DATA))

_STORED: dict[str, tuple[dict[str, Any] | None, Any]] = {
    "undeclared": (None, lambda g: {"location": g}),
    "geojson": ({"encoding": "geojson"}, lambda g: {"location": g}),
    "array": ({"encoding": "lonLatArray"}, lambda g: {"location": g["coordinates"]}),
    "pair": (
        {"encoding": "latLonPair", "fields": ["lat", "lon"]},
        lambda g: {"lon": g["coordinates"][0], "lat": g["coordinates"][1]},
    ),
    "wkt": ({"encoding": "wkt"}, lambda g: {"location": fs.wkt(g)}),
    "projected": ({"encoding": "geojson", "srid": 25833}, lambda g: {"location": g}),
}
_DATATYPE = {"wkt": WKT_LITERAL, "projected": JSON_LITERAL}
_FORMATS = {
    "application/sparql-results+json": pyoxigraph.QueryResultsFormat.JSON,
    "application/sparql-results+xml": pyoxigraph.QueryResultsFormat.XML,
    "text/tab-separated-values": pyoxigraph.QueryResultsFormat.TSV,
}
_QUERIES = {
    "plain": "SELECT ?x ?g { ?x a :Site ; :location ?g }",
    "optional": "SELECT ?x ?g { ?x a :Site OPTIONAL { ?x :location ?g } FILTER(BOUND(?g)) }",
    "copied": "SELECT ?x ?g { ?x a :Site ; :location ?l BIND(?l AS ?g) }",
    "union": "SELECT ?x ?g { { ?x a :Site ; :location ?g } UNION { ?x a :Site ; :location ?g } }",
    "grouped, joined": """SELECT ?x ?g { { SELECT ?g { ?y a :Site ; :location ?g } GROUP BY ?g }
                          ?x a :Site ; :location ?g }""",
}


class Stored(NamedTuple):
    encoding: str
    db: Any
    resolver: SchemaResolver
    geometries: dict[str, Any]

    @property
    def datatype(self) -> str:
        return _DATATYPE.get(self.encoding, GEOJSON_LITERAL)

    def value(self, geometry: dict[str, Any]) -> Any:
        return fs.wkt(geometry) if self.encoding == "wkt" else geometry

    def read(self, text: str) -> Any:
        return text if self.encoding == "wkt" else json.loads(text)

    def run(self, query: str, *, keep_boxes: bool = True) -> Any:
        result = translate(fs.PREFIXES + query, resolver=self.resolver, keep_boxes=keep_boxes)
        return result, list(self.db.aql.execute(result.aql, bind_vars=result.bind_vars, max_runtime=20))

    @property
    def geojson(self) -> bool:
        return not self.resolver.holds_projected_geojson()

    def select(self, query: str, media_type: str) -> str:
        result, rows = self.run(query)
        return render_select(
            media_type, rows, explicit_vars=["x", "g"], terms=result.terms, geojson=self.geojson
        )

    def graph(self, query: str) -> Graph:
        _, rows = self.run(query, keep_boxes=False)
        return Graph().parse(data=render_construct("text/turtle", rows, geojson=self.geojson))


@pytest.fixture(scope="module", params=_STORED)
def stored(db: Any, request: pytest.FixtureRequest) -> Iterator[Stored]:
    geometry, document = _STORED[request.param]
    geometries = _POINTS if request.param in ("array", "pair") else _SITES
    declared = f" ; phys:geometry '{json.dumps(geometry)}'" if geometry else ""
    resolver = SchemaResolver.from_turtle(
        f"""@prefix : <{fs.EX}> . @prefix owl: <http://www.w3.org/2002/07/owl#> .
        @prefix phys: <https://arango.solutions/phys#> .
        :Site a owl:Class ; phys:collectionName "{_NAME}" .
        :location a owl:DatatypeProperty{declared} ."""
    )
    db.delete_collection(_NAME, ignore_missing=True)
    try:
        db.create_collection(_NAME).import_bulk(
            [{"_uri": iri, **document(g)} for iri, g in geometries.items()], halt_on_error=True
        )
        yield Stored(request.param, db, resolver, geometries)
    finally:
        db.delete_collection(_NAME, ignore_missing=True)


@pytest.mark.parametrize("media_type", _FORMATS)
@pytest.mark.parametrize("name", _QUERIES)
def test_the_geometry_is_typed(stored: Stored, name: str, media_type: str) -> None:
    body = stored.select(_QUERIES[name], media_type)
    solutions = list(pyoxigraph.parse_query_results(body, _FORMATS[media_type]))
    assert {s["g"].datatype.value for s in solutions} == {stored.datatype}
    assert len(solutions) == len(stored.geometries) * (2 if name == "union" else 1)
    assert all(stored.read(s["g"].value) == stored.value(_SITES[s["x"].value]) for s in solutions)


@pytest.mark.parametrize("stored", ["wkt"], indirect=True)  # as RDF data holds a geometry
@pytest.mark.parametrize("name", _QUERIES)
def test_wkt_gives_the_terms_of_pyoxigraph(stored: Stored, name: str) -> None:
    body = stored.select(_QUERIES[name], "text/tab-separated-values")
    found = pyoxigraph.parse_query_results(body, pyoxigraph.QueryResultsFormat.TSV)
    expected = Counter((s["x"], s["g"]) for s in STORE.query(fs.PREFIXES + _QUERIES[name]))
    assert expected and Counter((s["x"], s["g"]) for s in found) == expected


def test_csv_carries_the_text(stored: Stored) -> None:
    header, *rows = csv.reader(io.StringIO(stored.select(_QUERIES["plain"], "text/csv")))
    assert header == ["x", "g"]
    assert {x: stored.read(g) for x, g in rows} == {x: stored.value(g) for x, g in stored.geometries.items()}


def test_datatype_is_the_one_in_the_results(stored: Stored) -> None:
    _, rows = stored.run("SELECT DISTINCT ?d { ?x a :Site ; :location ?g BIND(DATATYPE(?g) AS ?d) }")
    # Known limit: DATATYPE reads the mapping, which says nothing here.
    assert rows == [{"d": None if stored.encoding == "undeclared" else stored.datatype}]


def test_a_graph_holds_the_geometry(stored: Stored) -> None:
    graph = stored.graph("CONSTRUCT { ?x :at ?g } WHERE { ?x a :Site ; :location ?g }")
    found = {str(x): g for x, g in graph.subject_objects(URIRef(fs.EX + "at"))}
    assert {x: stored.read(str(g)) for x, g in found.items()} == {
        x: stored.value(g) for x, g in stored.geometries.items()
    }
    # A graph's values are typed by their shape, so text stays a plain literal
    # and coordinates that are not WGS 84 are called nothing.
    by_shape = {None} if stored.encoding in ("wkt", "projected") else {URIRef(GEOJSON_LITERAL)}
    assert {g.datatype for g in found.values()} == by_shape


def test_describe_types_geojson_as_it_is_stored(stored: Stored) -> None:
    graph = stored.graph("DESCRIBE ?x WHERE { ?x a :Site }")
    datatypes = {o.datatype for o in graph.objects() if isinstance(o, Literal)}
    assert datatypes
    # DESCRIBE lists raw attributes and does not read the mapping (PRD §6.2).
    assert (URIRef(GEOJSON_LITERAL) in datatypes) is (stored.encoding in ("undeclared", "geojson"))


# A pair refuses a variable predicate (PRD §6.9.5).
@pytest.mark.parametrize("stored", [name for name in _STORED if name != "pair"], indirect=True)
def test_a_variable_predicate_types_it_by_its_shape(stored: Stored) -> None:
    body = stored.select("SELECT ?x ?g { ?x a :Site ; ?p ?g }", "text/tab-separated-values")
    found = [s["g"] for s in pyoxigraph.parse_query_results(body, pyoxigraph.QueryResultsFormat.TSV)]
    typed = [g for g in found if getattr(g, "datatype", None) == pyoxigraph.NamedNode(GEOJSON_LITERAL)]
    expected = [] if stored.encoding in ("wkt", "projected") else list(stored.geometries.values())
    assert sorted(typed_text(g) for g in typed) == sorted(json.dumps(g, sort_keys=True) for g in expected)


def typed_text(term: Any) -> str:
    return json.dumps(json.loads(term.value), sort_keys=True)
