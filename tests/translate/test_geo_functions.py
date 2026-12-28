"""GeoSPARQL's functions: the AQL they become, and what is refused (PRD §6.9.2).

What the emitted queries answer, with and without a geo index, is tested on
ArangoDB in ``tests/integration/test_geo_functions_live.py``.
"""

from __future__ import annotations

import re
from typing import Any

import pytest
from rdflib import Literal, URIRef

from arango_sparql.api import TranslateResult, translate
from arango_sparql.errors import UnsupportedSparqlError
from arango_sparql.translate.geo_functions import MAX_POSITIONS, WKT_LITERAL
from arango_sparql.translate.index_records import GeoIndexes, analyze_geo_indexes
from arango_sparql.translate.mapping import MappingBundle, MappingSource
from arango_sparql.translate.resolver import SchemaResolver

_TTL = """
@prefix :     <http://ex.org/> .
@prefix owl:  <http://www.w3.org/2002/07/owl#> .
@prefix phys: <https://arango.solutions/phys#> .
:Site   a owl:Class ; phys:collectionName "sites" .
:Ticket a owl:Class ; phys:collectionName "tickets" .
:atSite a owl:ObjectProperty ; phys:edgeCollectionName "atSite" .
:loc    a owl:DatatypeProperty ; phys:attributeName "loc" .
:place  a owl:DatatypeProperty ; phys:attributePath '["address", "the point"]' .
:site   a owl:DatatypeProperty ; phys:attributeName "site" .
"""
_PREFIX = """
PREFIX : <http://ex.org/>
PREFIX geo: <http://www.opengis.net/ont/geosparql#>
PREFIX geof: <http://www.opengis.net/def/function/geosparql/>
PREFIX uom: <http://www.opengis.net/def/uom/OGC/1.0/>
"""
_POINT = '"POINT(13.4 52.5)"^^geo:wktLiteral'
_BOX = '"POLYGON((0 0, 0 2, 2 2, 2 0, 0 0))"^^geo:wktLiteral'  # clockwise
_LINE = '"LINESTRING(0 0, 1 1)"^^geo:wktLiteral'
_DISTANCE = f"geof:distance(?l, {_POINT}, uom:metre)"

_POINT_JSON = {"type": "Point", "coordinates": [13.4, 52.5]}
_BOX_JSON = {"type": "Polygon", "coordinates": [[[0, 0], [2, 0], [2, 2], [0, 2], [0, 0]]]}


def _translate(query: str, *, ttl: str = _TTL, geo_indexes: GeoIndexes | None = None) -> TranslateResult:
    resolver = SchemaResolver.from_turtle(ttl)
    resolver.geo_indexes = geo_indexes
    return translate(_PREFIX + query, resolver=resolver)


def _site(rest: str) -> str:
    return f"SELECT ?x WHERE {{ ?x a :Site ; :loc ?l . {rest} }}"


def _lines(result: TranslateResult) -> list[str]:
    """The query's lines between its loop and its RETURN, but the presence test."""
    return [
        line
        for line in result.aql.splitlines()
        if not line.startswith(
            ("FOR doc1 IN", "RETURN", "FILTER doc1.loc != null", "FILTER doc1.site != null")
        )
    ]


_D_GUARD = "doc1.loc.type == @_p2_geo_type"
_D = "GEO_DISTANCE(@_p1_geometry, doc1.loc)"


@pytest.mark.parametrize(
    ("condition", "aql"),
    [
        (f"{_DISTANCE} <= 5000", f"({_D_GUARD} && {_D} != null && {_D} <= @_p3)"),
        (f"{_DISTANCE} < 5000.5", f"({_D_GUARD} && {_D} != null && {_D} < @_p3)"),
        (f"5000 >= {_DISTANCE}", f"({_D_GUARD} && {_D} != null && {_D} <= @_p3)"),
        (f"5000 > {_DISTANCE}", f"({_D_GUARD} && {_D} != null && {_D} < @_p3)"),
    ],
)
def test_a_required_distance_limit_is_written_as_the_index_needs_it(condition: str, aql: str) -> None:
    result = _translate(_site(f"FILTER({condition})"))
    assert _lines(result) == [f"FILTER {aql}"]
    assert result.bind_vars["_p1_geometry"] == _POINT_JSON
    assert result.bind_vars["_p2_geo_type"] == "Point"


@pytest.mark.parametrize(
    ("function", "aql_function"), [("sfWithin", "GEO_CONTAINS"), ("sfIntersects", "GEO_INTERSECTS")]
)
def test_a_required_test_is_written_as_the_index_needs_it(function: str, aql_function: str) -> None:
    result = _translate(_site(f"FILTER(geof:{function}(?l, {_BOX}))"))
    assert _lines(result) == [f"FILTER (IS_OBJECT(doc1.loc) && {aql_function}(@_p1_geometry, doc1.loc))"]
    # The clockwise ring the query wrote is turned round (F14).
    assert result.bind_vars["_p1_geometry"] == _BOX_JSON


def test_contains_is_a_value_since_no_index_serves_it() -> None:
    result = _translate(_site(f"FILTER(geof:sfContains(?l, {_LINE}))"))
    assert _lines(result) == [
        "FILTER (doc1.loc.type IN @_p2_geo_types ? GEO_CONTAINS(doc1.loc, @_p1_geometry) : null)"
    ]
    assert result.bind_vars["_p2_geo_types"] == ["Polygon", "MultiPolygon"]


def test_a_distance_bound_and_required_is_filtered_and_sorted_by_the_bare_call() -> None:
    query = f"BIND({_DISTANCE} AS ?d) FILTER(?d <= 5000) }} ORDER BY ?d LIMIT 3 #"
    result = _translate(_site(query))
    assert _lines(result) == [
        f"LET bv2 = ({_D_GUARD} ? {_D} : null)",
        f"FILTER ({_D_GUARD} && {_D} != null && {_D} <= @_p3)",
        f"SORT {_D} ASC",
        "LIMIT 3",
    ]


def test_bound_is_enough_to_sort_by_the_bare_call() -> None:
    result = _translate(_site(f"BIND({_DISTANCE} AS ?d) FILTER(BOUND(?d)) }} ORDER BY ?d #"))
    assert _lines(result)[1:] == [f"FILTER ({_D_GUARD} && {_D} != null)", f"SORT {_D} ASC"]


def test_a_distance_that_can_be_missing_is_sorted_as_a_value() -> None:
    # Rows with no distance come first (SPARQL 1.1 §15.1).
    assert _lines(_translate(_site(f"BIND({_DISTANCE} AS ?d) }} ORDER BY ?d #")))[1:] == ["SORT bv2 ASC"]


@pytest.mark.parametrize(
    "rest",
    [
        f"FILTER(!({_DISTANCE} <= 5000))",
        f"FILTER({_DISTANCE} > 5000)",
        f"FILTER({_DISTANCE} <= 5000 || ?x = :a)",
        f"FILTER({_DISTANCE} / 1000 <= 5)",
        f"FILTER(!geof:sfWithin(?l, {_BOX}))",
        f"FILTER(geof:sfWithin(?l, {_BOX}) = false)",
        f"FILTER(geof:sfWithin(?l, {_BOX}) != true)",
        f"FILTER(COALESCE(geof:sfIntersects(?l, {_BOX}), true))",
        f"BIND(geof:sfWithin(?l, {_BOX}) AS ?in) FILTER(!?in)",
        f"BIND(geof:sfWithin(?l, {_BOX}) AS ?in) FILTER(!BOUND(?in))",
        f"OPTIONAL {{ ?x :site ?s FILTER(geof:sfWithin(?l, {_BOX})) }}",
        f"FILTER NOT EXISTS {{ ?x :loc ?m FILTER(geof:sfWithin(?m, {_BOX})) }}",
        f"MINUS {{ ?x :loc ?m FILTER(geof:distance(?m, {_POINT}, uom:metre) < 5) }}",
        f"{{ ?x :loc ?m FILTER(geof:sfWithin(?m, {_BOX})) }} UNION {{ ?x :site ?t }}",
        f"{{ SELECT ?x ?m WHERE {{ ?x :loc ?m FILTER(geof:sfWithin(?m, {_BOX})) }} }}",
    ],
)
def test_a_geo_call_is_never_bare_where_the_index_would_answer_wrongly(rest: str) -> None:
    # Compared (F23), or read in a subquery that runs once per row (F24).
    aql = _translate(_site(rest)).aql
    calls = re.findall(r"(.{4})GEO_(?:DISTANCE|CONTAINS|INTERSECTS)\(@\w+, [^)]*\)(.{0,8})", aql)
    assert calls and all(before.endswith(" ? ") and after.startswith(" : null)") for before, after in calls)


def test_a_document_joined_after_another_loop_is_read_as_a_value() -> None:
    # The index scan would run again for each ticket (F24).
    query = f"SELECT ?x WHERE {{ {{ ?t a :Ticket }} {{ ?x a :Site ; :loc ?l FILTER(geof:sfWithin(?l, {_BOX})) }} }}"
    assert "(IS_OBJECT(doc2.loc) ? GEO_CONTAINS(@_p1_geometry, doc2.loc) : null)" in _translate(query).aql


def test_a_document_reached_by_a_traversal_is_read_as_a_value() -> None:
    query = f"SELECT ?x WHERE {{ ?t a :Ticket ; :atSite ?x . ?x :loc ?l FILTER(geof:sfWithin(?l, {_BOX})) }}"
    assert re.search(r"IS_OBJECT\(v\d\.loc\) \? GEO_CONTAINS", _translate(query).aql)


def test_the_other_conditions_of_the_filter_are_kept() -> None:
    rest = f"?x :site ?s FILTER(?s = 1 && (geof:sfWithin(?l, {_BOX}) && !(?s = 2))) FILTER({_DISTANCE} < 9)"
    filters = [line for line in _lines(_translate(_site(rest))) if line.startswith("FILTER ")]
    assert [f for f in filters if "GEO_" not in f] == [
        "FILTER (doc1.site == @_p5)",
        "FILTER !((doc1.site == @_p6))",
    ]
    assert len(filters) == 4


def test_a_nested_attribute_is_indexable_and_quoted() -> None:
    query = f"SELECT ?x WHERE {{ ?x a :Site ; :place ?l FILTER(geof:sfWithin(?l, {_BOX})) }}"
    assert "FILTER (IS_OBJECT(doc1.address.`the point`) && GEO_CONTAINS(" in _translate(query).aql


def test_a_constant_used_twice_is_bound_once() -> None:
    result = _translate(_site(f"BIND({_DISTANCE} AS ?d) FILTER({_DISTANCE} < 5)"))
    assert list(result.bind_vars.values()).count(_POINT_JSON) == 1


def test_the_results_have_their_datatype() -> None:
    query = (
        f"SELECT (geof:distance(?l, {_POINT}, uom:metre) AS ?d) (geof:sfWithin(?l, {_BOX}) AS ?in) "
        "WHERE { ?x a :Site ; :loc ?l }"
    )
    assert _translate(query).terms == {
        "d": {"datatype": "http://www.w3.org/2001/XMLSchema#double"},
        "in": {"datatype": "http://www.w3.org/2001/XMLSchema#boolean"},
    }


def test_a_template_may_supply_the_constant() -> None:
    resolver = SchemaResolver.from_turtle(_TTL)
    query = _PREFIX + _site("FILTER(geof:distance(?l, ?from, uom:metre) < 5)")
    point = Literal("POINT(13.4 52.5)", datatype=URIRef(WKT_LITERAL))
    assert translate(query, resolver=resolver, bindings={"from": point}).bind_vars["_p1_geometry"] == (
        _POINT_JSON
    )


# -- refusals ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("call", "says"),
    [
        (f"geof:sfTouches(?l, {_BOX})", "geof:sfTouches: this GeoSPARQL function is not supported; use one"),
        (f"geof:sfwithin(?l, {_BOX})", "not supported"),
        (f"geof:distance(?l, {_POINT})", "wrong number of arguments; write geof:distance(?geometry, "),
        ("geof:sfWithin()", "wrong number of arguments"),
        (f"geof:sfWithin(?l, {_BOX}, uom:metre)", "wrong number of arguments"),
        (f"geof:distance({_POINT}, ?l, uom:metre)", "the stored geometry comes first"),
        (f"geof:sfWithin(COALESCE(?l, ?x), {_BOX})", "the first argument must be a variable"),
        ("geof:sfWithin(?l, ?l)", "the second argument must be a constant in the call, not ?l"),
        ('geof:sfWithin(?l, "POLYGON((0 0, 1 0, 1 1, 0 0))")', "must be a geo:wktLiteral constant"),
        (f"geof:distance(?l, {_POINT}, uom:degree)", "the only supported unit is uom:metre"),
        (f'geof:distance(?l, {_POINT}, "metre")', "the only supported unit is uom:metre"),
        (f"geof:distance(?l, {_BOX}, uom:metre)", "the constant must be a POINT, not a POLYGON"),
        (f"geof:sfWithin(?l, {_POINT})", "must be a POLYGON or MULTIPOLYGON, not a POINT"),
        (f"geof:sfIntersects(?l, {_LINE})", "must be a POLYGON or MULTIPOLYGON, not a LINESTRING"),
        ('geof:sfContains(?l, "POINT(5 91)"^^geo:wktLiteral)', "geof:sfContains: latitude 91"),
        ('geof:sfContains(?l, "nowhere"^^geo:wktLiteral)', "geof:sfContains: "),
    ],
)
def test_a_call_that_cannot_be_answered_is_refused(call: str, says: str) -> None:
    for query in (
        _site(f"FILTER({call})"),
        _site(f"BIND({call} AS ?v)"),
        _site(f"}} ORDER BY {call} #"),
        f"SELECT (MAX({call}) AS ?m) WHERE {{ ?x a :Site ; :loc ?l }}",
        _site(f"FILTER EXISTS {{ ?x :site ?s FILTER({call}) }}"),
        # Even where the variable is unbound and the call could only be an error.
        f"SELECT ?x WHERE {{ ?x a :Site FILTER({call}) }}",
    ):
        with pytest.raises(UnsupportedSparqlError) as refused:
            _translate(query)
        assert refused.value.code == "E_GEO"
        assert says in str(refused.value)


@pytest.mark.parametrize(
    "binding",
    [
        f"BIND({_POINT} AS ?c)",
        f"VALUES ?c {{ {_POINT} }}",
        f"VALUES (?z ?c) {{ (1 {_POINT}) }}",
        f"FILTER EXISTS {{ ?x :site ?s VALUES ?c {{ {_POINT} }} }}",
        f"FILTER EXISTS {{ ?x :site ?s VALUES (?z ?c) {{ (1 {_POINT}) }} }}",
    ],
)
def test_a_constant_is_not_taken_for_a_stored_geometry(binding: str) -> None:
    # It is a string to AQL, so it would silently have no answer.
    with pytest.raises(UnsupportedSparqlError, match=r"\?c is a geometry constant here") as refused:
        _translate(_site(f"{binding} FILTER(geof:sfWithin(?c, {_BOX}))"))
    assert refused.value.code == "E_GEO"


def test_a_query_holds_a_bounded_number_of_positions() -> None:
    def line(start: int) -> str:
        points = ", ".join(f"{(start + i) / 100} {i % 2}" for i in range(MAX_POSITIONS // 2 + 1))
        return f'geof:sfContains(?l, "LINESTRING({points})"^^geo:wktLiteral)'

    assert _translate(_site(f"FILTER({line(0)}) FILTER({line(0)})"))
    with pytest.raises(UnsupportedSparqlError, match="at most 5000 positions together") as refused:
        _translate(_site(f"FILTER({line(0)}) FILTER({line(1)})"))
    assert refused.value.code == "E_GEO"


def test_a_geometry_in_a_triples_table_is_refused() -> None:
    ttl = """
    @prefix :     <http://ex.org/> .
    @prefix owl:  <http://www.w3.org/2002/07/owl#> .
    @prefix phys: <https://arango.solutions/phys#> .
    :Site   a owl:Class ; phys:mappingStyle "RPT" ; phys:collectionName "triples" .
    """
    extra = ':Ticket a owl:Class ; phys:collectionName "tickets" .\n'
    for mapping in (ttl, ttl + extra):  # a pure triple store, and one beside documents
        with pytest.raises(UnsupportedSparqlError, match="triples table") as refused:
            _translate(_site(f"FILTER(geof:sfWithin(?l, {_BOX}))"), ttl=mapping)
        assert refused.value.code == "E_GEO"


# -- the missing-index advisory ------------------------------------------------

_CODE = "W_SCHEMA_GEO_INDEX_MISSING"
_NO_INDEX = GeoIndexes(collections=frozenset({"sites"}))


@pytest.mark.parametrize(
    "rest", [f"FILTER({_DISTANCE} < 5)", f"FILTER(geof:sfWithin(?l, {_BOX})) FILTER({_DISTANCE} < 5)"]
)
def test_a_geo_filter_with_no_index_warns_once(rest: str) -> None:
    [warning] = _translate(_site(rest), geo_indexes=_NO_INDEX).schema_warnings
    assert warning["code"] == _CODE
    assert (warning["collection"], warning["attribute"]) == ("sites", "loc")
    assert "Add a geo index with geoJson: true on 'loc'" in warning["message"]


def test_the_advisory_names_a_nested_attribute_as_an_index_does() -> None:
    query = f"SELECT ?x WHERE {{ ?x a :Site ; :place ?l FILTER(geof:sfWithin(?l, {_BOX})) }}"
    [warning] = _translate(query, geo_indexes=_NO_INDEX).schema_warnings
    assert warning["attribute"] == "address.the point"


@pytest.mark.parametrize(
    ("rest", "indexes"),
    [
        (f"FILTER({_DISTANCE} < 5)", None),
        (f"FILTER({_DISTANCE} < 5)", GeoIndexes(frozenset({"tickets"}))),
        (f"FILTER({_DISTANCE} < 5)", GeoIndexes(frozenset({"sites"}), frozenset({("sites", ("loc",))}))),
        # No index would serve these.
        (f"FILTER({_DISTANCE} > 5)", _NO_INDEX),
        (f"FILTER(!geof:sfWithin(?l, {_BOX}))", _NO_INDEX),
        (f"FILTER(geof:sfContains(?l, {_POINT}))", _NO_INDEX),
    ],
)
def test_nothing_is_said_where_no_index_is_known_to_be_missing(rest: str, indexes: GeoIndexes | None) -> None:
    assert _translate(_site(rest), geo_indexes=indexes).schema_warnings == []


def _bundle(*indexes: Any, kind: str = "analyzer") -> MappingBundle:
    site = {"style": "COLLECTION", "collectionName": "sites", "properties": {}, "indexes": list(indexes)}
    return MappingBundle(
        conceptual_schema={"entities": [], "relationships": []},
        physical_mapping={"entities": {"Site": site}, "relationships": {}},
        source=MappingSource(kind=kind),  # type: ignore[arg-type]
    )


@pytest.mark.parametrize(
    ("index", "found"),
    [
        ({"type": "geo", "fields": ["loc"]}, True),
        ({"type": "geo", "fields": ["lat", "lon"]}, False),  # serves two numbers, not GeoJSON
        ({"type": "persistent", "fields": ["loc"]}, False),
        ({"type": "geo", "fields": []}, False),
        ({"type": "geo"}, False),
        ("geo", False),
    ],
)
def test_the_analysis_is_read_for_geo_indexes(index: Any, found: bool) -> None:
    indexes = analyze_geo_indexes(_bundle(index))
    assert indexes is not None and indexes.missing("sites", ("loc",)) is not found
    assert not indexes.missing("elsewhere", ("loc",))


def test_an_index_that_reads_the_latitude_first_is_told_apart() -> None:
    flag = "geoJson"
    good = analyze_geo_indexes(_bundle({"type": "geo", "fields": ["loc"], flag: True}))
    bad = analyze_geo_indexes(_bundle({"type": "geo", "fields": ["loc"], flag: False}))
    assert good is not None and bad is not None
    assert (good.missing("sites", ("loc",)), good.misreads("sites", "loc")) == (False, False)
    assert (bad.missing("sites", ("loc",)), bad.misreads("sites", "loc")) == (True, True)
    pair = analyze_geo_indexes(_bundle({"type": "geo", "fields": ["lat", "lon"], flag: False}))
    assert pair is not None and not pair.missing("sites", ("lat", "lon"))
    assert pair.missing("sites", ("lon", "lat"))


def test_a_mapping_that_records_no_indexes_is_not_judged() -> None:
    assert analyze_geo_indexes(None) is None
    assert analyze_geo_indexes(_bundle(kind="manual")) is None
    assert SchemaResolver.from_mapping_bundle(_bundle()).geo_indexes == _NO_INDEX
