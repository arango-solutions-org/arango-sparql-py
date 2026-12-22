"""The zero-length arm of ``:p*`` / ``:p?`` on ArangoDB (#243).

The cases of ``tests/cross/test_zero_length_path_cross.py`` on a live server,
in a database of their own that is dropped afterwards: every node of the
graph for two free ends (literals, an IRI known only as an object, the class
of the documents), the term itself for a constant end the graph does not
hold, a tenant, a supertype, and named graphs on PG, LPG and RPT. Live also
shows what the interpreter can only model: that the list of nodes is a root
``LET`` ArangoDB computes once, and that a ``LET`` subquery returning scalars
and an object indexed by a missing key behave as the interpreter now reads
them. Gated like the rest of the integration suite (``RUN_INTEGRATION=1``).
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from tests.cross.test_multi_document_iri_cross import EX, Store, translate_case
from tests.cross.test_zero_length_path_cross import EDGE, _cases, _graph_cases, expected_rows
from tests.helpers.oxi import assert_bindings_equal, drop_null_bindings
from tests.integration.conftest import (
    DEFAULT_ARANGO_PASSWORD,
    DEFAULT_ARANGO_URL,
    DEFAULT_ARANGO_USER,
    arangodb_reachable,
    integration_enabled,
    try_boot_arangodb_via_compose,
)

pytestmark = pytest.mark.integration

pytest.importorskip("pyoxigraph", reason="pyoxigraph is the ground truth for these tests")

DATABASE = "sparql_zero_length_path_live"


@pytest.fixture(scope="module")
def db() -> Iterator[Any]:
    if not integration_enabled():
        pytest.skip("set RUN_INTEGRATION=1 to enable integration tests")
    if not arangodb_reachable() and not try_boot_arangodb_via_compose():
        pytest.skip(f"ArangoDB at {DEFAULT_ARANGO_URL} is unreachable and could not be booted")
    from arango import ArangoClient

    client = ArangoClient(hosts=DEFAULT_ARANGO_URL)
    sys_db = client.db("_system", username=DEFAULT_ARANGO_USER, password=DEFAULT_ARANGO_PASSWORD)
    if sys_db.has_database(DATABASE):
        sys_db.delete_database(DATABASE)
    sys_db.create_database(DATABASE)
    try:
        yield client.db(DATABASE, username=DEFAULT_ARANGO_USER, password=DEFAULT_ARANGO_PASSWORD)
    finally:
        sys_db.delete_database(DATABASE, ignore_missing=True)
        client.close()


_LOADED: dict[str, Store | None] = {"store": None}


def load(db: Any, store: Store) -> None:
    """Replace the database's collections with *store*'s documents."""
    if _LOADED["store"] is store:
        return
    for collection in db.collections():
        if not collection["system"]:
            db.delete_collection(collection["name"])
    for name, docs in store.docs.items():
        edge = any("_from" in d for d in docs)
        rows = [
            {**{k: v for k, v in d.items() if k != "_id"}, "_key": d["_id"].split("/", 1)[1]} for d in docs
        ]
        db.create_collection(name, edge=edge).insert_many(rows)
    _LOADED["store"] = store


def run(db: Any, store: Store, query: str) -> list[Any]:
    load(db, store)
    result = translate_case(store, query)
    return list(db.aql.execute(result.aql, bind_vars=result.bind_vars))


@pytest.mark.parametrize("store, query, oracle", [*_cases(), *_graph_cases()])
def test_the_zero_length_arm_agrees_with_the_oracle(db: Any, store: Store, query: str, oracle: str) -> None:
    actual = [drop_null_bindings(r) for r in run(db, store, query)]
    assert_bindings_equal(expected_rows(store, query, oracle), actual)


def test_the_nodes_are_listed_once_per_query(db: Any) -> None:
    # After another pattern (three labelled nodes), the nodes are still a
    # root LET, read once, and every node pairs with every ``?x``.
    load(db, EDGE)
    result = translate_case(EDGE, "SELECT ?x ?s WHERE { ?x :label ?l . ?s :next* ?s }")
    # The walk's WITH comes first (ERR 1521 on a cluster), then the root LET.
    first, rest = result.aql.split("\n", 1)
    assert first.startswith("WITH ")
    assert rest.startswith("LET nodes")
    rows = list(db.aql.execute(result.aql, bind_vars=result.bind_vars))
    nodes = {r["s"] for r in rows}
    assert nodes >= {"L0", "L3", EX + "h", EX + "Node"}
    assert len(rows) == 3 * len(nodes)


@pytest.mark.parametrize(
    "aql, bind_vars, expected",
    [
        # A LET subquery returning scalars is a list of scalars.
        ("LET xs = (FOR x IN [1, 2] RETURN x * 10) RETURN xs", {}, [[10, 20]]),
        # An object indexed by a key it lacks is null.
        ("RETURN @m[@k]", {"m": {"a": 1}, "k": "b"}, [None]),
    ],
)
def test_what_the_interpreter_reads_as_arangodb_does(
    db: Any, aql: str, bind_vars: dict[str, Any], expected: list[Any]
) -> None:
    assert list(db.aql.execute(aql, bind_vars=bind_vars)) == expected
