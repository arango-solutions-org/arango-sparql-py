"""The RDF term of a stored geometry, as the translator sees it (PRD §6.9.3
and §6.9.5, WP-EXT-GEO-OUT): the ``terms`` map, ``DATATYPE``, joins, and
constants that cannot be compared.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from arango_sparql.api import TranslateResult, translate
from arango_sparql.errors import SchemaResolutionError, UnsupportedSparqlError
from arango_sparql.geometry_terms import GEOJSON_LITERAL, JSON_LITERAL, WKT_LITERAL, XSD_STRING
from arango_sparql.partition import translate_partition
from arango_sparql.translate.resolver import SchemaResolver
from arango_sparql.translate.term_boxes import BOX_TAG

_PREFIX = """
PREFIX : <http://ex.org/>
PREFIX geo: <http://www.opengis.net/ont/geosparql#>
PREFIX rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#>
"""
_POINT = json.dumps('{"type":"Point","coordinates":[1,2]}')
_GEOJSON = f"{_POINT}^^geo:geoJSONLiteral"
_ENCODINGS: list[tuple[dict[str, Any], str]] = [
    ({"encoding": "geojson"}, GEOJSON_LITERAL),
    ({"encoding": "lonLatArray"}, GEOJSON_LITERAL),
    ({"encoding": "latLonPair", "fields": ["lat", "lon"]}, GEOJSON_LITERAL),
    ({"encoding": "wkt"}, WKT_LITERAL),
    ({"encoding": "geojson", "model": "planar"}, JSON_LITERAL),
    ({"encoding": "geojson", "srid": 25833}, JSON_LITERAL),
    ({"encoding": "lonLatArray", "srid": 25833}, JSON_LITERAL),
    ({"encoding": "wkt", "srid": 25833}, XSD_STRING),
]


def _resolver(geometry: dict[str, Any] | None = None, style: str = "COLLECTION") -> SchemaResolver:
    declared = f" ; phys:geometry '{json.dumps(geometry)}'" if geometry else ""
    return SchemaResolver.from_turtle(
        f"""@prefix : <http://ex.org/> . @prefix owl: <http://www.w3.org/2002/07/owl#> .
        @prefix phys: <https://arango.solutions/phys#> .
        @prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
        :Site a owl:Class ; phys:collectionName "Site" ; phys:mappingStyle "{style}" .
        :loc a owl:DatatypeProperty ; rdfs:domain :Site{declared} .
        :other a owl:DatatypeProperty ; rdfs:domain :Site .
        :name a owl:DatatypeProperty ; rdfs:domain :Site ."""
    )


def _translate(
    query: str, geometry: dict[str, Any] | None = None, style: str = "COLLECTION"
) -> TranslateResult:
    return translate(_PREFIX + query, resolver=_resolver(geometry, style))


@pytest.mark.parametrize(("geometry", "datatype"), _ENCODINGS)
@pytest.mark.parametrize(
    "query",
    [
        "SELECT ?g { ?s a :Site ; :loc ?g }",
        "SELECT ?g { ?s a :Site ; :loc ?l BIND(?l AS ?g) }",
        "SELECT ?g { { SELECT ?g { ?s a :Site ; :loc ?g } GROUP BY ?g } }",
        "SELECT ?g { ?s a :Site OPTIONAL { ?s :loc ?g } }",
    ],
)
def test_a_declared_geometry_is_its_columns_term(query: str, geometry: Any, datatype: str) -> None:
    assert _translate(query, geometry).terms == {"g": {"datatype": datatype}}


def test_a_partition_gives_the_same_term() -> None:
    result = translate_partition(
        _PREFIX + "SELECT ?s ?g { ?s a :Site ; :loc ?g }",
        resolver=_resolver({"encoding": "geojson"}),
        canonical_keys=["s"],
        source="sites",
    )
    assert result.terms["g"] == {"datatype": GEOJSON_LITERAL}


def test_a_column_that_may_hold_something_else_has_no_term() -> None:
    query = "SELECT ?g { { ?s a :Site ; :loc ?g } UNION { ?s a :Site ; :name ?g } }"
    assert _translate(query, {"encoding": "geojson"}).terms == {}
    assert _translate("SELECT ?g { ?s a :Site ; :loc ?g }").terms == {}  # nothing declared


@pytest.mark.parametrize(("geometry", "datatype"), _ENCODINGS)
def test_the_datatype_function_agrees(geometry: Any, datatype: str) -> None:
    result = _translate("SELECT ?d { ?s a :Site ; :loc ?g BIND(DATATYPE(?g) AS ?d) }", geometry)
    assert datatype in result.bind_vars.values() or datatype in result.aql


@pytest.mark.parametrize(("geometry", "_datatype"), _ENCODINGS)
@pytest.mark.parametrize(
    "query",
    [
        "SELECT ?s ?t { ?s a :Site ; :loc ?g . ?t a :Site ; :loc ?g }",
        "SELECT ?t { { SELECT ?g { ?s a :Site ; :loc ?g } GROUP BY ?g } ?t a :Site ; :loc ?g }",
        "SELECT ?t { { SELECT (SAMPLE(?l) AS ?g) { ?s a :Site ; :loc ?l } } ?t a :Site ; :loc ?g }",
    ],
)
def test_a_declaration_refuses_no_join_it_allowed_before(query: str, geometry: Any, _datatype: str) -> None:
    assert _translate(query, geometry).aql


@pytest.mark.parametrize(
    "geometry", [g for g, _ in _ENCODINGS if g["encoding"] in ("geojson", "lonLatArray")]
)
def test_a_number_joins_a_variable_predicate_beside_a_geometry(geometry: Any) -> None:
    values = _translate("SELECT ?s ?p { ?s a :Site ; ?p ?v VALUES ?v { 30 } }", geometry).bind_vars.values()
    assert [30] in values


def test_a_constant_of_another_datatype_never_joins_a_geometry() -> None:
    wkt = '"POINT(1 2)"^^geo:wktLiteral'
    query = f"SELECT ?s {{ ?s a :Site ; :loc ?g VALUES ?g {{ {wkt} }} }}"

    def rows(geometry: dict[str, Any] | None) -> Any:
        (found,) = (v for v in _translate(query, geometry).bind_vars.values() if isinstance(v, list))
        return [str(cell) if isinstance(cell, str) else cell for cell in found]

    assert rows(None)[0][0] == BOX_TAG  # the property may hold that text as a string
    assert rows({"encoding": "geojson"}) == ["POINT(1 2)"]  # an object equals no string
    assert rows({"encoding": "wkt"}) == ["POINT(1 2)"]  # the same term, compared as text


_COMPARED = [
    f"SELECT ?s {{ ?s a :Site ; :loc {_GEOJSON} }}",
    f"SELECT ?s {{ ?s a :Site ; :loc {_POINT}^^rdf:JSON }}",
    f"SELECT ?s {{ ?s a :Site ; (:loc|:other) {_GEOJSON} }}",
    f"SELECT ?s {{ {_GEOJSON} ^:loc ?s }}",
    f"SELECT ?s {{ ?s a :Site ; :loc ?g FILTER(?g = {_GEOJSON}) }}",
    f"SELECT ?s {{ ?s a :Site ; :loc ?g FILTER({_GEOJSON} != ?g) }}",
    f"SELECT ?s {{ ?s a :Site ; :loc ?g FILTER(?g IN (1, {_GEOJSON})) }}",
    f"SELECT ?s {{ ?s a :Site ; :loc ?g FILTER(sameTerm(?g, {_GEOJSON})) }}",
    f"SELECT ?x {{ ?s a :Site ; :loc ?g BIND(IF(?g = {_GEOJSON}, 1, 2) AS ?x) }}",
    f"SELECT ?s {{ ?s a :Site FILTER NOT EXISTS {{ ?s :loc {_GEOJSON} }} }}",
    f"SELECT ?s {{ ?s a :Site FILTER EXISTS {{ ?s :loc ?g FILTER(?g = {_GEOJSON}) }} }}",
    f"ASK {{ ?s a :Site MINUS {{ ?s :loc {_GEOJSON} }} }}",
]


@pytest.mark.parametrize("geometry", [None, {"encoding": "geojson"}])
@pytest.mark.parametrize("query", _COMPARED)
def test_a_geojson_constant_is_not_compared_with_stored_data(query: str, geometry: Any) -> None:
    """ArangoDB holds an object; the constant's text would match none."""
    with pytest.raises(UnsupportedSparqlError, match="cannot be compared with a stored geometry") as caught:
        _translate(query, geometry)
    assert caught.value.code == "E_GEO"


@pytest.mark.parametrize("geometry", [None, {"encoding": "geojson"}])
def test_nor_joined_from_values(geometry: Any) -> None:
    with pytest.raises(UnsupportedSparqlError, match="geoJSONLiteral"):
        _translate(f"SELECT ?s {{ ?s a :Site ; :loc ?g VALUES ?g {{ {_GEOJSON} }} }}", geometry)


@pytest.mark.parametrize(
    "query",
    [
        f"SELECT ?s ?g {{ ?s a :Site VALUES ?g {{ {_GEOJSON} }} }}",
        f"SELECT ?s ?g {{ ?s a :Site BIND({_GEOJSON} AS ?g) }}",
    ],
)
def test_one_that_is_only_passed_through_keeps_its_datatype(query: str) -> None:
    assert _translate(query).terms == {"g": {"datatype": GEOJSON_LITERAL}}


def test_a_construct_template_may_write_one() -> None:
    assert _translate(f"CONSTRUCT {{ ?s :loc {_GEOJSON} }} {{ ?s a :Site }}").aql


def test_a_triples_table_holds_the_text() -> None:
    assert _translate(f"SELECT ?s {{ ?s :loc {_GEOJSON} }}", style="RPT").aql


@pytest.mark.parametrize(
    ("geometry", "projected"),
    [(None, False), *((g, d == JSON_LITERAL) for g, d in _ENCODINGS)],
)
def test_projected_geojson_is_known_to_the_serialisers(geometry: Any, projected: bool) -> None:
    assert _resolver(geometry).holds_projected_geojson() is projected


def test_a_declaration_nothing_can_read_claims_nothing() -> None:
    resolver = _resolver({"encoding": "nonsense"})
    assert resolver.holds_projected_geojson() is True
    # It is refused where it is used, and nowhere else.
    assert translate(_PREFIX + "SELECT ?n { ?s a :Site ; :name ?n }", resolver=resolver).aql
    with pytest.raises(SchemaResolutionError):
        translate(_PREFIX + "SELECT ?g { ?s a :Site ; :loc ?g }", resolver=resolver)
