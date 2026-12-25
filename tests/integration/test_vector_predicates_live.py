"""A nearest-neighbour handler behind the predicate seam, against a live
ArangoDB with vector indexes on (``translate.predicates``).

Live because ArangoDB fails a vector query whose *form* its optimizer does not
recognise (ERR 1554), which no golden can tell: the seam used to repeat the
similarity in ``SORT`` and ``RETURN``, pinned by a golden, and every query that
selected its score failed. The handler is the one ``tests/translate/
test_predicates.py`` pins.

Needs its own server: without ``--vector-index`` ArangoDB has no
``APPROX_NEAR_*`` functions. ``docker compose --profile vector up -d
arangodb-vector`` starts one; ``ARANGO_VECTOR_URL`` names another, and then a
server that is unreachable or has no vector indexes is a failure, not a skip,
so CI cannot pass without it.
"""

from __future__ import annotations

import math
import os
from collections.abc import Iterator
from typing import Any

import pytest

from arango_sparql.api import translate
from arango_sparql.translate.resolver import SchemaResolver
from tests.integration.conftest import (
    DEFAULT_ARANGO_PASSWORD,
    DEFAULT_ARANGO_USER,
    integration_enabled,
    refuse_remote_target,
)
from tests.translate.test_predicates import NEAR, near_vector

pytestmark = pytest.mark.integration

_URL = os.getenv("ARANGO_VECTOR_URL")
_DEFAULT_URL = "http://localhost:18532"
_DB = "sparql_vector_predicates"
_CHUNKS = "VectorChunks"
_NOTES = "VectorNotes"
_EX = "http://example.org/"

_TTL = f"""
@prefix :     <{_EX}> .
@prefix owl:  <http://www.w3.org/2002/07/owl#> .
@prefix phys: <https://arango.solutions/phys#> .
:Chunk a owl:Class ; phys:collectionName "{_CHUNKS}" .
:Memo  a owl:Class ; phys:collectionName "{_NOTES}" ; phys:typeField "kind" ; phys:typeValue "memo" .
:embedding a owl:DatatypeProperty ; phys:attributeName "embedding" .
:status    a owl:DatatypeProperty ; phys:attributeName "status" .
"""
_PREFIX = f"PREFIX : <{_EX}>\nPREFIX f: <urn:fn#>\n"


def _at(degrees: float) -> list[float]:
    """A unit vector *degrees* away from the handler's fixed query vector, (0.1, 0.2)."""
    angle = math.atan2(0.2, 0.1) + math.radians(degrees)
    return [math.cos(angle), math.sin(angle)]


# Named by their distance from the query vector.
_CHUNK_DOCS = [
    {"_key": f"c{d}", "embedding": _at(d), "status": "open" if d % 20 else "closed"}
    for d in (0, 10, 20, 30, 90, 180)
]
# The nearest are not memos, or are in no named graph.
_NOTE_DOCS = [
    {"_key": "draft0", "kind": "draft", "_graph": "urn:g", "embedding": _at(0)},
    {"_key": "memo5", "kind": "memo", "embedding": _at(5)},
    {"_key": "memo40", "kind": "memo", "_graph": "urn:g", "embedding": _at(40)},
    {"_key": "memo50", "kind": "memo", "_graph": "urn:g", "embedding": _at(50)},
]


@pytest.fixture(scope="module")
def db() -> Iterator[Any]:
    if not integration_enabled():
        pytest.skip("set RUN_INTEGRATION=1 to enable integration tests")
    from arango import ArangoClient
    from arango.exceptions import ArangoError
    from requests.exceptions import ConnectionError as RequestsConnectionError

    url = _URL or _DEFAULT_URL
    refuse_remote_target(url)
    client = ArangoClient(hosts=url)
    auth = {"username": DEFAULT_ARANGO_USER, "password": DEFAULT_ARANGO_PASSWORD}
    system = client.db("_system", **auth)
    # Asked before anything is written: whatever else listens on the port (a
    # sibling project's ArangoDB) is left alone.
    try:
        system.aql.validate("RETURN APPROX_NEAR_COSINE([1], [1])")
    except (ArangoError, RequestsConnectionError, ConnectionError) as exc:
        if _URL:
            pytest.fail(f"ARANGO_VECTOR_URL {url} is not an ArangoDB with vector indexes: {exc}")
        pytest.skip(
            f"no ArangoDB with vector indexes at {url} ({exc}): "
            "docker compose --profile vector up -d arangodb-vector"
        )
    system.delete_database(_DB, ignore_missing=True)
    system.create_database(_DB)
    try:
        handle = client.db(_DB, **auth)
        for name, docs in ((_CHUNKS, _CHUNK_DOCS), (_NOTES, _NOTE_DOCS)):
            collection = handle.create_collection(name)
            collection.insert_many(docs, raise_on_document_error=True)
            # One list: the index then looks at every vector, so answers are exact.
            collection.add_index(
                {
                    "type": "vector",
                    "fields": ["embedding"],
                    "params": {"metric": "cosine", "dimension": 2, "nLists": 1},
                }
            )
        yield handle
    finally:
        system.delete_database(_DB)


def _ask(db: Any, query: str) -> list[dict[str, Any]]:
    resolver = SchemaResolver.from_turtle(_TTL, predicates={NEAR: near_vector})
    result = translate(_PREFIX + query, resolver=resolver)
    plan = db.aql.explain(result.aql, bind_vars=result.bind_vars)
    assert "EnumerateNearVectorNode" in [node["type"] for node in plan["nodes"]]
    return list(db.aql.execute(result.aql, bind_vars=result.bind_vars))


def _keys(rows: list[dict[str, Any]]) -> list[str]:
    return [row["c"].rsplit("/", 1)[-1] for row in rows]


def test_the_nearest_come_back_with_their_scores(db: Any) -> None:
    rows = _ask(
        db, "SELECT ?c ?sim WHERE { ?c a :Chunk . (?c ?sim) f:nearVector (:embedding 3) } ORDER BY DESC(?sim)"
    )
    assert _keys(rows) == ["c0", "c10", "c20"]
    expected = [math.cos(math.radians(d)) for d in (0, 10, 20)]
    assert [row["sim"] for row in rows] == pytest.approx(expected, abs=1e-5)


def test_the_nearest_come_back_when_the_score_is_not_bound(db: Any) -> None:
    rows = _ask(db, "SELECT ?c WHERE { ?c a :Chunk ; f:nearVector (:embedding 2) }")
    assert sorted(_keys(rows)) == ["c0", "c10"]


def test_the_score_can_be_filtered_and_computed_with(db: Any) -> None:
    rows = _ask(
        db,
        "SELECT ?c (1 - ?sim AS ?far) WHERE { ?c a :Chunk . (?c ?sim) f:nearVector (:embedding 6) "
        "FILTER(?sim > 0.95) }",
    )
    assert sorted(_keys(rows)) == ["c0", "c10"]


def test_the_rest_of_the_pattern_applies_to_the_nearest(db: Any) -> None:
    # The two nearest are taken first, then the open one is kept.
    rows = _ask(
        db, 'SELECT ?c ?sim WHERE { ?c a :Chunk ; :status "open" . (?c ?sim) f:nearVector (:embedding 2) }'
    )
    assert _keys(rows) == ["c10"]


def test_only_the_classs_documents_count_among_the_nearest(db: Any) -> None:
    rows = _ask(db, "SELECT ?c ?sim WHERE { ?c a :Memo . (?c ?sim) f:nearVector (:embedding 2) }")
    assert sorted(_keys(rows)) == ["memo40", "memo5"]


def test_a_class_and_a_graph_are_both_tested_before_the_nearest_are_taken(db: Any) -> None:
    # Two tests on the document: ArangoDB takes them in one FILTER only.
    rows = _ask(
        db, "SELECT ?c ?sim WHERE { GRAPH ?g { ?c a :Memo . (?c ?sim) f:nearVector (:embedding 2) } }"
    )
    assert sorted(_keys(rows)) == ["memo40", "memo50"]
