"""A lone FILTER on a false constant drops every row, on ArangoDB (#225).

rdflib used to drop the ``Filter`` for ``FILTER(false)``, ``FILTER(0)`` or
``FILTER("")`` (RDFLib/rdflib#3381), so the group kept every row. The shapes
run on a triples table and on PG documents with edge collections and must
match pyoxigraph on the same facts, including a sub-select, which the
in-memory interpreter of ``tests/cross/test_constant_false_filter_cross.py``
cannot run. Gated like the rest of the integration suite
(``RUN_INTEGRATION=1``).
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import pytest

from arango_sparql.api import translate
from arango_sparql.translate.resolver import SchemaResolver
from tests.cross.test_constant_false_filter_cross import POSITIONS, PREFIXES
from tests.cross.test_nested_optional_scope_cross import (
    DATA,
    EDGES,
    EX,
    PEOPLE,
    PG_ONTOLOGY,
    RPT_ONTOLOGY,
    _rpt_docs,
)
from tests.helpers.oxi import drop_null_bindings, normalize_oxi_row, oxi_bindings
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

oxi = pytest.importorskip("pyoxigraph", reason="pyoxigraph is the ground truth for these tests")

_TRIPLES = "FalseFilterTriples"
_PEOPLE = "FalseFilterPerson"
_EDGE = {edge: f"FalseFilter_{edge}" for edge in EDGES}

_ONTOLOGIES = {
    "rpt": RPT_ONTOLOGY.replace('"_triples"', f'"{_TRIPLES}"'),
    "pg_edge": PG_ONTOLOGY.replace('phys:collectionName "Person"', f'phys:collectionName "{_PEOPLE}"')
    .replace('phys:edgeCollectionName "knows"', f'phys:edgeCollectionName "{_EDGE["knows"]}"')
    .replace('phys:edgeCollectionName "likes"', f'phys:edgeCollectionName "{_EDGE["likes"]}"'),
}

SUB_SELECT = "SELECT ?s ?n WHERE {{ ?s a :Person {{ SELECT ?s ?n WHERE {{ ?s :name ?n FILTER({c}) }} }} }}"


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


@pytest.fixture(scope="module")
def oxi_store() -> Any:
    store = oxi.Store()
    store.load(DATA.encode("utf-8"), oxi.RdfFormat.TURTLE)
    return store


def _multiset(rows: list[dict[str, Any]]) -> list[str]:
    return sorted(json.dumps(r, sort_keys=True) for r in rows)


@pytest.mark.parametrize("mapping", sorted(_ONTOLOGIES))
@pytest.mark.parametrize("position", [*POSITIONS, pytest.param(SUB_SELECT, id="sub_select")])
@pytest.mark.parametrize("constant", ["false", "0", '""', "true"])
def test_a_constant_filter_matches_oxigraph(
    db: Any, oxi_store: Any, mapping: str, position: str, constant: str
) -> None:
    sparql = PREFIXES + position.format(c=constant)
    res = translate(sparql, resolver=SchemaResolver.from_turtle(_ONTOLOGIES[mapping]))
    actual = [drop_null_bindings(r) for r in db.aql.execute(res.aql, bind_vars=res.bind_vars)]
    expected = [normalize_oxi_row(r) for r in oxi_bindings(oxi_store, sparql)]
    assert _multiset(actual) == _multiset(expected)
