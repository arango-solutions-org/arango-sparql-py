"""The field service data on a real ArangoDB, in both layouts (PRD §6.9).

It loads completely, reads back through the translator with the same counts as
in pyoxigraph, and answers the questions the library can answer today: plain
SPARQL and text. What a text match means is ArangoSearch's to decide, so those
answers are checked only here. A geo or vector question is still refused by
the translator; its answer is checked in ``tests/test_field_service.py``, and
here that ArangoDB's own index gives it from the documents as loaded.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from arango_sparql.api import translate
from arango_sparql.errors import UnsupportedSparqlError
from arango_sparql.translate.predicates import text_match_handler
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
    vector_database,
)

pytestmark = pytest.mark.integration

DATA = fs.field_service()
MATCHES_TEXT = "urn:arango-sparql:fn#matchesText"
ANSWERED_TODAY = [*fs.questions(needs=[]), *fs.questions(needs=["text"])]

_COUNTS = [f"SELECT (COUNT(?x) AS ?n) WHERE {{ ?x a :{cls} }}" for cls in fs.PROPERTIES]
_COUNTS += [f"SELECT (COUNT(?x) AS ?n) WHERE {{ ?x a :Ticket ; :{rel} ?y }}" for rel in fs.RELATIONS]
_COUNTS += ["SELECT (COUNT(?b) AS ?n) WHERE { ?x a :Ticket ; :body ?b }"]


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


@pytest.fixture(scope="module", params=fs.LAYOUTS, ids=str)
def layout(db: Any, request: pytest.FixtureRequest) -> Iterator[fs.Layout]:
    try:
        fs.load(db, DATA, request.param)
        yield request.param
    finally:
        fs.drop(db, request.param)


def _ask(db: Any, layout: fs.Layout, query: str) -> list[dict[str, Any]]:
    handler = text_match_handler(fs.text_indexes(layout))
    resolver = SchemaResolver.from_turtle(fs.ontology(layout), predicates={MATCHES_TEXT: handler})
    result = translate(fs.PREFIXES + query, resolver=resolver)
    return list(db.aql.execute(result.aql, bind_vars=result.bind_vars))


def _keys(rows: list[dict[str, Any]]) -> list[str]:
    return [row["x"].removeprefix(fs.EX) for row in rows]


@pytest.mark.parametrize("query", _COUNTS)
def test_the_counts_are_those_of_the_rdf(db: Any, layout: fs.Layout, query: str) -> None:
    store = load_store_from_string(fs.turtle(DATA))
    [expected] = [normalize_oxi_row(r) for r in oxi_bindings(store, fs.PREFIXES + query)]
    assert _ask(db, layout, query) == [expected]
    assert expected["n"] > 0


@pytest.mark.parametrize("question", ANSWERED_TODAY, ids=lambda q: q["id"])
def test_a_question_has_the_stated_answer(db: Any, layout: fs.Layout, question: dict[str, Any]) -> None:
    if "refused" in question:
        with pytest.raises(UnsupportedSparqlError) as refusal:
            _ask(db, layout, question["sparql"])
        assert refusal.value.code == question["refused"]
        return
    rows = _ask(db, layout, question["sparql"])
    if "counts" in question:
        assert {row["x"].removeprefix(fs.EX): row["n"] for row in rows} == question["counts"]
    elif question.get("ordered"):
        assert _keys(rows) == question["answer"]
    else:
        assert sorted(_keys(rows)) == sorted(question["answer"])


def test_the_geo_index_finds_the_sites_near_the_depot(db: Any, layout: fs.Layout) -> None:
    query = (
        "FOR d IN @@sites FILTER d.location.type == 'Point' "
        "AND GEO_DISTANCE(@depot, d.location) <= 5000 RETURN d._key"
    )
    depot = {"type": "Point", "coordinates": [13.40, 52.50]}
    bind_vars = {"@sites": layout.classes["Site"], "depot": depot}
    nodes = [node["type"] for node in db.aql.explain(query, bind_vars=bind_vars)["nodes"]]
    assert "IndexNode" in nodes and "EnumerateCollectionNode" not in nodes
    [near] = [q["answer"] for q in fs.questions() if q["id"] == "G1"]
    assert sorted(db.aql.execute(query, bind_vars=bind_vars)) == sorted(near)


@pytest.fixture(scope="module")
def vector_db() -> Iterator[Any]:
    with vector_database("sparql_field_service") as handle:
        yield handle


@pytest.mark.parametrize("layout_", fs.LAYOUTS, ids=str)
def test_the_vector_index_finds_the_frustrated_tickets(vector_db: Any, layout_: fs.Layout) -> None:
    fs.load(vector_db, DATA, layout_, vector_lists=1)
    # In the labelled layout a note is nearer than any ticket.
    only_tickets = "FILTER d.kind == 'Ticket' " if layout_.labelled else ""
    query = (
        f"FOR d IN @@tickets {only_tickets}LET s = APPROX_NEAR_COSINE(d.bodyEmbedding, @q) "
        "SORT s DESC LIMIT 4 RETURN d._key"
    )
    bind_vars = {
        "@tickets": layout_.classes["Ticket"],
        "q": DATA.query_embeddings["the customer is frustrated"],
    }
    nodes = [node["type"] for node in vector_db.aql.explain(query, bind_vars=bind_vars)["nodes"]]
    assert "EnumerateNearVectorNode" in nodes
    [nearest] = [q["answer"] for q in fs.questions() if q["id"] == "V1"]
    assert list(vector_db.aql.execute(query, bind_vars=bind_vars)) == nearest
