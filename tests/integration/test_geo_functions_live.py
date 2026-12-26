"""GeoSPARQL's functions on a real ArangoDB (PRD §6.9.2), judged by pyoxigraph.

Every query runs on the field service sites with and without a geo index, in
both layouts, because an index changes how ArangoDB plans a geo test and has
two faults that change the rows (F23 and F24 in
``docs/architecture/search_extensions_plan.md``). pyoxigraph evaluates the same
functions, so it says what the rows should be.

Two sites are left out. ``boundary`` lies on the district's edge, where either
answer is accepted (ADR-0004). ``unsurveyed`` stores ``location: null``, which
is no triple in RDF and a row to this translator, for any property.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from dataclasses import replace
from typing import Any, NamedTuple

import pytest

from arango_sparql.api import translate
from arango_sparql.translate.resolver import SchemaResolver
from tests.helpers import field_service as fs
from tests.helpers.oxi import load_store_from_string, normalize_oxi_row, oxi_bindings
from tests.integration.conftest import (
    DEFAULT_ARANGO_DB,
    DEFAULT_ARANGO_PASSWORD,
    DEFAULT_ARANGO_URL,
    DEFAULT_ARANGO_USER,
    arangodb_reachable,
    ensure_test_database,
    integration_enabled,
    try_boot_arangodb_via_compose,
)

pytestmark = pytest.mark.integration

_LEFT_OUT = {"boundary", "unsurveyed"}
_ALL = fs.field_service()
DATA = replace(
    _ALL,
    records={
        cls: [r for r in rows if r["key"] not in _LEFT_OUT and r.get("site") not in _LEFT_OUT]
        for cls, rows in _ALL.records.items()
    },
)
STORE = load_store_from_string(fs.turtle(DATA))

_DEPOT = '"POINT(13.40 52.50)"^^geo:wktLiteral'
_BOX = "(13.42 52.48, 13.47 52.48, 13.47 52.52, 13.42 52.52, 13.42 52.48)"
_DISTRICT = f'"POLYGON({_BOX})"^^geo:wktLiteral'
_D = f"geof:distance(?loc, {_DEPOT}, uom:metre)"
_TESTS = {
    "near": f"{_D} <= 5000",
    "near, turned round": f"5000 >= {_D}",
    "far": f"{_D} > 5000",
    "within": f"geof:sfWithin(?loc, {_DISTRICT})",
    "intersects": f"geof:sfIntersects(?loc, {_DISTRICT})",
}
_SITE = "?x a :Site ; :location ?loc . "
_MAYBE = "?x a :Site OPTIONAL { ?x :location ?loc } "
#: ``@`` stands for each of the tests above.
_SHAPES = {
    "required": f"SELECT ?x WHERE {{ {_SITE} FILTER(@) }}",
    "of an optional": f"SELECT ?x WHERE {{ {_MAYBE} FILTER(@) }}",
    "not": f"SELECT ?x WHERE {{ {_SITE} FILTER(!(@)) }}",
    "not of an optional": f"SELECT ?x WHERE {{ {_MAYBE} FILTER(!(@)) }}",
    "= false": f"SELECT ?x WHERE {{ {_SITE} FILTER((@) = false) }}",
    "!= true": f"SELECT ?x WHERE {{ {_SITE} FILTER((@) != true) }}",
    "or": f"SELECT ?x WHERE {{ {_SITE} FILTER(@ || ?x = :fiji-west) }}",
    "with another": f"SELECT ?x WHERE {{ {_SITE} FILTER(@ && ?x != :east) }}",
    "bound value": f"SELECT ?x ?t WHERE {{ {_MAYBE} BIND((@) AS ?t) }}",
    "bound, required": f"SELECT ?x WHERE {{ {_SITE} BIND((@) AS ?t) FILTER(?t) }}",
    "bound, not": f"SELECT ?x WHERE {{ {_SITE} BIND((@) AS ?t) FILTER(!?t) }}",
    "unbound": f"SELECT ?x WHERE {{ {_MAYBE} BIND((@) AS ?t) FILTER(!BOUND(?t)) }}",
    "coalesce": f"SELECT ?x WHERE {{ {_MAYBE} FILTER(COALESCE(@, true)) }}",
    "in optional": "SELECT ?x (BOUND(?loc) AS ?t) WHERE { ?x a :Site OPTIONAL { ?x :location ?loc FILTER(@) } }",
    "exists": f"SELECT ?x WHERE {{ {_SITE} FILTER EXISTS {{ ?x a :Site FILTER(@) }} }}",
    "not exists": "SELECT ?x WHERE { ?x a :Site FILTER NOT EXISTS { ?x :location ?loc FILTER(@) } }",
    "minus": "SELECT ?x WHERE { ?x a :Site MINUS { ?x :location ?loc FILTER(@) } }",
    "union": f"SELECT ?x WHERE {{ {{ {_SITE} FILTER(@) }} UNION {{ {_SITE} FILTER(!(@)) }} }}",
    "sub-select": f"SELECT ?x WHERE {{ {{ SELECT ?x ?loc WHERE {{ {_SITE} }} }} FILTER(@) }}",
    "in a sub-select": f"SELECT ?x WHERE {{ ?x a :Site {{ SELECT ?x WHERE {{ {_SITE} FILTER(@) }} }} }}",
    "counted": f"SELECT ?t (COUNT(?x) AS ?n) WHERE {{ {_SITE} BIND((@) AS ?t) }} GROUP BY ?t",
    "joined": f"SELECT ?t ?x WHERE {{ ?t a :Ticket ; :atSite ?x . {_SITE} FILTER(@) }}",
    "beside another loop": f"SELECT ?c ?x WHERE {{ {{ ?c a :Customer }} {{ {_SITE} FILTER(@) }} }}",
}


class Placed(NamedTuple):
    db: Any
    resolver: SchemaResolver
    indexed: bool


@pytest.fixture(scope="module")
def db() -> Any:
    if not integration_enabled():
        pytest.skip("set RUN_INTEGRATION=1 to enable integration tests")
    if not arangodb_reachable() and not try_boot_arangodb_via_compose():
        pytest.skip(f"ArangoDB at {DEFAULT_ARANGO_URL} is unreachable and could not be booted")
    from arango import ArangoClient

    ensure_test_database()
    return ArangoClient(hosts=DEFAULT_ARANGO_URL).db(
        DEFAULT_ARANGO_DB, username=DEFAULT_ARANGO_USER, password=DEFAULT_ARANGO_PASSWORD
    )


@pytest.fixture(
    scope="module",
    params=[(layout, indexed) for layout in fs.LAYOUTS for indexed in (True, False)],
    ids=lambda p: f"{p[0]}-{'indexed' if p[1] else 'no-index'}",
)
def placed(db: Any, request: pytest.FixtureRequest) -> Iterator[Placed]:
    layout, indexed = request.param
    try:
        fs.load(db, DATA, layout)
        sites = db.collection(layout.classes["Site"])
        if not indexed:
            for index in sites.indexes():
                if index["type"] == "geo":
                    sites.delete_index(index["id"])
        yield Placed(db, SchemaResolver.from_turtle(fs.ontology(layout)), indexed)
    finally:
        fs.drop(db, layout)


def _run(placed: Placed, query: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The query's rows, and the nodes of its plan."""
    result = translate(fs.PREFIXES + query, resolver=placed.resolver)
    rows = list(placed.db.aql.execute(result.aql, bind_vars=result.bind_vars, max_runtime=20))
    return rows, placed.db.aql.explain(result.aql, bind_vars=result.bind_vars)["nodes"]


def _expected(query: str) -> list[dict[str, Any]]:
    return [normalize_oxi_row(row) for row in oxi_bindings(STORE, fs.PREFIXES + query)]


def _counted(rows: list[dict[str, Any]]) -> Counter[frozenset[tuple[str, str]]]:
    return Counter(frozenset((k, str(v).lower()) for k, v in row.items() if v is not None) for row in rows)


def _uses_geo_index(nodes: list[dict[str, Any]]) -> bool:
    return any(i["type"] == "geo" for n in nodes if n["type"] == "IndexNode" for i in n["indexes"])


@pytest.mark.parametrize("test", _TESTS)
@pytest.mark.parametrize("shape", _SHAPES)
def test_the_rows_are_those_of_pyoxigraph(placed: Placed, shape: str, test: str) -> None:
    query = _SHAPES[shape].replace("@", _TESTS[test])
    expected = _expected(query)
    assert expected, "the query must have an answer to compare"
    rows, _ = _run(placed, query)
    assert _counted(rows) == _counted(expected)


@pytest.mark.parametrize("test", ["near", "near, turned round", "within", "intersects"])
@pytest.mark.parametrize("shape", ["required", "with another", "bound, required"])
def test_a_required_test_is_served_from_the_index(placed: Placed, shape: str, test: str) -> None:
    if shape == "bound, required" and test.startswith("near"):
        query = f"SELECT ?x WHERE {{ {_SITE} BIND({_D} AS ?d) FILTER(?d <= 5000) }}"
    else:
        query = _SHAPES[shape].replace("@", _TESTS[test])
    rows, nodes = _run(placed, query)
    assert _counted(rows) == _counted(_expected(query))
    assert _uses_geo_index(nodes) is placed.indexed


@pytest.mark.parametrize(
    "query",
    [
        f"SELECT ?x WHERE {{ {_SITE} BIND({_D} AS ?d) FILTER(BOUND(?d)) }} ORDER BY ?d LIMIT 3",
        f"SELECT ?x WHERE {{ {_SITE} FILTER({_D} < 1e7) }} ORDER BY {_D} LIMIT 4",
        f"SELECT ?x WHERE {{ {_SITE} FILTER({_D} < 1e7 && ?x != :mitte) }} ORDER BY {_D} LIMIT 2",
        f"SELECT ?x WHERE {{ {_SITE} FILTER({_D} < 1e7) }} ORDER BY {_D} LIMIT 2 OFFSET 2",
        f"SELECT ?x WHERE {{ {_SITE} FILTER({_D} < 1e9) }} ORDER BY DESC({_D}) LIMIT 3",
    ],
)
def test_the_nearest_come_first_from_the_index(placed: Placed, query: str) -> None:
    rows, nodes = _run(placed, query)
    assert [r["x"] for r in rows] == [r["x"] for r in _expected(query)]
    assert _uses_geo_index(nodes) is placed.indexed
    if placed.indexed and "DESC" not in query:
        assert "SortNode" not in [node["type"] for node in nodes]


def test_a_site_with_no_distance_sorts_first(placed: Placed) -> None:
    rows, _ = _run(placed, f"SELECT ?x ?d WHERE {{ {_SITE} BIND({_D} AS ?d) }} ORDER BY ?d")
    no_distance = {row["x"].removeprefix(fs.EX) for row in rows if row["d"] is None}
    assert no_distance == {"yard", "canal"}  # a polygon and a line
    assert [row["d"] is None for row in rows] == [True, True] + [False] * (len(rows) - 2)


def test_a_distance_is_that_of_the_ellipsoid_to_half_a_percent(placed: Placed) -> None:
    query = f"SELECT ?x ?d WHERE {{ {_SITE} BIND({_D} AS ?d) FILTER(BOUND(?d)) }}"
    found = {row["x"]: row["d"] for row in _run(placed, query)[0]}
    expected = {row["x"]: float(row["d"]) for row in _expected(query)}
    assert found == pytest.approx(expected, rel=0.006)


@pytest.mark.parametrize(
    ("constant", "contained"),
    [
        (_DEPOT, True),
        ('"POINT(13.45 52.50)"^^geo:wktLiteral', False),
        ('"LINESTRING(13.395 52.50, 13.405 52.50)"^^geo:wktLiteral', True),
        ('"LINESTRING(13.395 52.50, 13.45 52.50)"^^geo:wktLiteral', False),
        ('"POLYGON((13.395 52.495, 13.405 52.495, 13.40 52.505, 13.395 52.495))"^^geo:wktLiteral', True),
        (_DISTRICT, False),
    ],
)
def test_only_a_stored_polygon_can_contain(placed: Placed, constant: str, contained: bool) -> None:
    # The yard is a square round the depot. pyoxigraph answers false for a
    # stored point or line, where PRD §6.9.2 says no value, so the answers are
    # stated here.
    query = (
        f"SELECT ?x ?t WHERE {{ {_SITE} BIND(geof:sfContains(?loc, {constant}) AS ?t) FILTER(BOUND(?t)) }}"
    )
    rows, _ = _run(placed, query)
    assert [(row["x"].removeprefix(fs.EX), row["t"]) for row in rows] == [("yard", contained)]


@pytest.mark.parametrize("test", _TESTS)
def test_a_value_that_is_no_geometry_has_no_answer(db: Any, test: str) -> None:
    name = "GeoFunctionsOddSites"
    db.delete_collection(name, ignore_missing=True)
    odd = {
        "number": 5,
        "text": "POINT(13.45 52.50)",
        "pair": [13.45, 52.50],  # which of them is the longitude?
        "object": {"a": 1},
        "malformed": {"type": "Point", "coordinates": ["x"]},
        "unknown-type": {"type": "Circle", "coordinates": [13.45, 52.50]},
        "crossed": {"type": "Polygon", "coordinates": [[[0, 0], [2, 2], [2, 0], [0, 2], [0, 0]]]},
    }
    ttl = f"""@prefix : <{fs.EX}> . @prefix owl: <http://www.w3.org/2002/07/owl#> .
        @prefix phys: <https://arango.solutions/phys#> .
        :Site a owl:Class ; phys:collectionName "{name}" ."""
    placed = Placed(db, SchemaResolver.from_turtle(ttl), True)
    try:
        sites = db.create_collection(name)
        sites.import_bulk([{"_key": key, "_uri": key, "location": value} for key, value in odd.items()])
        for indexed in (False, True):
            if indexed:
                sites.add_index({"type": "geo", "fields": ["location"], "geoJson": True})
            for shape in ("required", "not", "= false", "!= true", "bound, not"):
                rows, _ = _run(placed, _SHAPES[shape].replace("@", _TESTS[test]))
                assert rows == [], (shape, indexed)
            rows, _ = _run(placed, _SHAPES["unbound"].replace("@", _TESTS[test]))
            assert {row["x"] for row in rows} == set(odd)
    finally:
        db.delete_collection(name, ignore_missing=True)
