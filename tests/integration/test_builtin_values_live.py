"""SUBSTR and ENCODE_FOR_URI over bound values answer as pyoxigraph does, on ArangoDB (#255).

AQL's SUBSTRING read a start of 0 or below from the end and took any number,
so ``SUBSTR("abcd", 0, 2)`` was ``"d"`` where XPath's fn:substring, which
SPARQL's SUBSTR is, gives ``"a"``; a start or length that is not an integer,
and a source that is not a string, gave values where pyoxigraph (this repo's
reference) gives none. pyoxigraph before 0.5.13 left a start below 1 and a
negative length unbound too, so these need 0.5.13 or later. AQL's
ENCODE_URI_COMPONENT left ``!'()*`` as they are, which SPARQL encodes. The
interpreter has no SUBSTRING, so these run on ArangoDB only, on a triples
table and on PG documents with edge collections. Gated like the rest of the
integration suite (``RUN_INTEGRATION=1``).
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from arango_sparql.api import translate
from arango_sparql.translate.resolver import SchemaResolver
from tests.cross.test_nested_optional_scope_cross import (
    DATA,
    EDGES,
    EX,
    PEOPLE,
    PG_ONTOLOGY,
    RPT_ONTOLOGY,
    _rpt_docs,
)
from tests.helpers.oxi import drop_null_bindings, load_store_from_string, normalize_oxi_row, oxi_bindings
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

pytest.importorskip(
    "pyoxigraph", minversion="0.5.13", reason="pyoxigraph is the ground truth for these tests"
)

_QUERY = "SELECT ?s ?x WHERE {{ ?s :email ?k OPTIONAL {{ ?s :age ?a }} BIND({call} AS ?x) }}"

CASES = [
    pytest.param(_QUERY.format(call=call), id=call)
    for call in (
        "SUBSTR(?k, 0, 2)",
        "SUBSTR(?k, -1, 3)",
        "SUBSTR(?k, 0)",
        "SUBSTR(?k, 1.5)",
        "SUBSTR(?k, 2.0)",
        'SUBSTR(?k, "2")',
        "SUBSTR(?k, 2, 1.5)",
        "SUBSTR(?k, 2, -1)",
        "SUBSTR(?a, 1, 1)",
        "SUBSTR(?k, ?a)",
        "SUBSTR(?k, 1, ?a)",
        # A start below 1 or a negative length at run time.
        "SUBSTR(?k, 1 - ?a, ?a + 2)",
        "SUBSTR(?k, 1 - ?a)",
        "SUBSTR(?k, 2, 0 - ?a)",
        # Already right, and still.
        "SUBSTR(?k, 2)",
        "SUBSTR(?k, 2, 0)",
        "SUBSTR(?k, 3, 10)",
        "SUBSTR(?k, 20, 1)",
        "ENCODE_FOR_URI(?k)",
        'ENCODE_FOR_URI(CONCAT(?k, "(x)!*\'~"))',
    )
]


def rows(ontology_ttl: str, sparql: str, execute: Any) -> Any:
    """The translator's rows, run by *execute*, and pyoxigraph's."""
    query = f"PREFIX : <{EX}> " + sparql
    result = translate(query, resolver=SchemaResolver.from_turtle(ontology_ttl))
    actual = [drop_null_bindings(r) for r in execute(result)]
    expected = [normalize_oxi_row(r) for r in oxi_bindings(load_store_from_string(DATA), query)]
    return expected, actual


_TRIPLES = "BuiltinValuesTriples"
_PEOPLE = "BuiltinValuesPerson"
_EDGE = {edge: f"BuiltinValues_{edge}" for edge in EDGES}

_ONTOLOGIES = {
    "rpt": RPT_ONTOLOGY.replace('"_triples"', f'"{_TRIPLES}"'),
    "pg_edge": PG_ONTOLOGY.replace('phys:collectionName "Person"', f'phys:collectionName "{_PEOPLE}"')
    .replace('phys:edgeCollectionName "knows"', f'phys:edgeCollectionName "{_EDGE["knows"]}"')
    .replace('phys:edgeCollectionName "likes"', f'phys:edgeCollectionName "{_EDGE["likes"]}"'),
}


def _collections() -> dict[str, tuple[list[dict[str, Any]], bool]]:
    people = [
        {"_key": key, "_uri": EX + key, **{p: v for p, v in props.items() if p not in EDGES}}
        for key, props in PEOPLE.items()
    ]
    edges = {
        _EDGE[edge]: (
            [
                {"_from": f"{_PEOPLE}/{key}", "_to": f"{_PEOPLE}/{target}"}
                for key, props in PEOPLE.items()
                for target in props.get(edge, [])
            ],
            True,
        )
        for edge in EDGES
    }
    return {_TRIPLES: (_rpt_docs()["_triples"], False), _PEOPLE: (people, False), **edges}


@pytest.fixture(scope="module")
def db() -> Iterator[Any]:
    if not integration_enabled():
        pytest.skip("set RUN_INTEGRATION=1 to enable integration tests")
    if not arangodb_reachable() and not try_boot_arangodb_via_compose():
        pytest.skip(f"ArangoDB at {DEFAULT_ARANGO_URL} is unreachable and could not be booted")
    from arango import ArangoClient

    ensure_test_database()
    handle = ArangoClient(hosts=DEFAULT_ARANGO_URL).db(
        DEFAULT_ARANGO_DB, username=DEFAULT_ARANGO_USER, password=DEFAULT_ARANGO_PASSWORD
    )
    for name, (docs, is_edge) in _collections().items():
        if handle.has_collection(name):
            handle.delete_collection(name)
        handle.create_collection(name, edge=is_edge).insert_many(docs)
    yield handle
    for name in _collections():
        handle.delete_collection(name)


@pytest.mark.parametrize("mapping", sorted(_ONTOLOGIES))
@pytest.mark.parametrize("sparql", CASES)
def test_a_builtin_over_a_bound_value_matches_oxigraph(db: Any, mapping: str, sparql: str) -> None:
    def execute(result: Any) -> list[dict[str, Any]]:
        return list(db.aql.execute(result.aql, bind_vars=result.bind_vars))

    expected, actual = rows(_ONTOLOGIES[mapping], sparql, execute)
    assert sorted(map(str, actual)) == sorted(map(str, expected))
