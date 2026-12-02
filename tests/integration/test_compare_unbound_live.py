"""A comparison or boolean operator on an unbound value is an error, on ArangoDB (#238).

The shapes of ``tests/cross/test_compare_unbound_cross.py``, and the ones its
interpreter cannot run, on a triples table and on PG documents with edge
collections, compared with pyoxigraph on the same facts. Live because what
ArangoDB's ``!=``, ``<``, ``!``, ``NOT IN`` and ``||`` make of ``null`` is the
claim under test. Gated like the rest of the integration suite
(``RUN_INTEGRATION=1``).
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from tests.cross.test_compare_unbound_cross import BIND_CASES, CASES, LIVE_ONLY, rows
from tests.cross.test_nested_optional_scope_cross import (
    EDGES,
    EX,
    PEOPLE,
    PG_ONTOLOGY,
    RPT_ONTOLOGY,
    _rpt_docs,
)
from tests.helpers.oxi import assert_bindings_equal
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

pytest.importorskip("pyoxigraph", reason="pyoxigraph is the ground truth for these tests")

_TRIPLES = "CompareUnboundTriples"
_PEOPLE = "CompareUnboundPerson"
_EDGE = {edge: f"CompareUnbound_{edge}" for edge in EDGES}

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
@pytest.mark.parametrize("sparql", CASES + BIND_CASES + LIVE_ONLY)
def test_an_unbound_operand_is_an_error_as_in_oxigraph(db: Any, mapping: str, sparql: str) -> None:
    def execute(result: Any) -> list[dict[str, Any]]:
        return list(db.aql.execute(result.aql, bind_vars=result.bind_vars))

    expected, actual = rows(_ONTOLOGIES[mapping], {}, sparql, execute)
    assert_bindings_equal(expected, actual)
