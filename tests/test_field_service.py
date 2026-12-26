"""The field service data says what its questions claim, without a database.

The answers in ``questions.yml`` are stated by hand and later search work is
judged by them, so they are checked here against something that is not this
project's translator: pyoxigraph for geo and plain SPARQL, exact cosine
similarity for vectors. Text answers are ArangoSearch's to decide, so they are
checked live (``tests/integration/test_field_service_live.py``).
"""

from __future__ import annotations

from collections import Counter
from typing import Any

import pytest
from rdflib.plugins.sparql.algebra import translateQuery
from rdflib.plugins.sparql.parser import parseQuery

from tests.helpers import field_service as fs
from tests.helpers.oxi import load_store_from_string, normalize_oxi_row, oxi_bindings

DATA = fs.field_service()
BY_ID = {q["id"]: q for q in fs.questions()}
SEARCH = {"text", "vector"}


@pytest.fixture(scope="module")
def store() -> Any:
    return load_store_from_string(fs.turtle(DATA))


def _keys(rows: list[dict[str, Any]]) -> list[str]:
    return [row["x"].removeprefix(fs.EX) for row in rows]


@pytest.mark.parametrize("question", BY_ID.values(), ids=BY_ID)
def test_a_question_is_well_formed(question: dict[str, Any]) -> None:
    translateQuery(parseQuery(fs.PREFIXES + question["sparql"]))
    assert len({"answer", "counts", "refused"} & question.keys()) == 1
    assert set(question["needs"]) <= {"text", "geo", "vector"}
    keys = {r["key"] for rows in DATA.records.values() for r in rows}
    named = [*question.get("answer", ()), *question.get("undecided", ()), *question.get("counts", ())]
    assert set(named) <= keys and len(named) == len(set(named))


@pytest.mark.parametrize(
    "question",
    [q for q in BY_ID.values() if not SEARCH & set(q["needs"]) and "refused" not in q],
    ids=lambda q: q["id"],
)
def test_pyoxigraph_gives_the_stated_answer(store: Any, question: dict[str, Any]) -> None:
    rows = [normalize_oxi_row(r) for r in oxi_bindings(store, fs.PREFIXES + question["sparql"])]
    found = [key for key in _keys(rows) if key not in question.get("undecided", ())]
    if question.get("ordered"):
        assert found == question["answer"]
    else:
        assert sorted(found) == sorted(question["answer"])


@pytest.mark.parametrize("question_id", ["V1", "V2", "X2"])
def test_exact_similarity_gives_the_stated_answer(question_id: str) -> None:
    nearest = fs.nearest(DATA, "Ticket", DATA.query_embeddings["the customer is frustrated"], 4)
    inside = BY_ID["G3"]["answer"]
    kept = {
        "V1": lambda ticket: True,
        "V2": lambda ticket: ticket["status"] == "open",
        "X2": lambda ticket: ticket["site"] in inside,
    }[question_id]
    assert [k for k in nearest if kept(DATA.record(k))] == BY_ID[question_id]["answer"]


def test_the_nearest_neighbours_are_not_close_calls() -> None:
    # An approximate index and a rounded score must not be able to swap them.
    query = DATA.query_embeddings["the customer is frustrated"]
    scores = [fs.cosine(query, DATA.record(k)["bodyEmbedding"]) for k in fs.nearest(DATA, "Ticket", query, 5)]
    assert all(a - b > 0.004 for a, b in zip(scores, scores[1:], strict=False)), scores


def test_a_combined_question_agrees_with_its_parts() -> None:
    near = BY_ID["G1"]["answer"]
    late = BY_ID["T1"]["answer"]
    assert [k for k in late if DATA.record(k)["site"] in near] == BY_ID["X1"]["answer"]
    assert {DATA.record(k)["customer"] for k in late} == set(BY_ID["T3"]["answer"])


def test_the_words_of_the_frustrated_tickets_are_not_the_questions() -> None:
    for key in ("t16", "t17", "t19"):
        assert "frustrat" not in DATA.record(key)["body"].lower()


def test_a_note_would_win_each_ticket_search_if_it_were_let_in() -> None:
    query = DATA.query_embeddings["the customer is frustrated"]
    ticket = DATA.record(fs.nearest(DATA, "Ticket", query, 1)[0])
    note = DATA.record(fs.nearest(DATA, "Note", query, 1)[0])
    assert fs.cosine(query, note["bodyEmbedding"]) > fs.cosine(query, ticket["bodyEmbedding"])
    assert "Late delivery" in DATA.record("n1")["body"]


@pytest.mark.parametrize("layout", fs.LAYOUTS, ids=str)
def test_a_layout_holds_every_record_and_relationship(layout: fs.Layout) -> None:
    docs = [d for rows in fs.documents(DATA, layout).values() for d in rows]
    assert len(docs) == len({d["_key"] for d in docs}) == sum(map(len, DATA.records.values())) == 65
    ids = {f"{name}/{d['_key']}" for name, rows in fs.documents(DATA, layout).items() for d in rows}
    links = [e for rows in fs.edges(DATA, layout).values() for e in rows]
    assert len(links) == 2 * len(DATA.records["Ticket"])
    assert {e[end] for e in links for end in ("_from", "_to")} <= ids


def test_null_and_missing_stay_apart_in_the_documents_and_are_no_triple(store: Any) -> None:
    docs = {d["_key"]: d for rows in fs.documents(DATA, fs.COLLECTIONS).values() for d in rows}
    assert docs["unsurveyed"]["location"] is None and "location" not in docs["unplaced"]
    assert docs["t39"]["body"] is None and "body" not in docs["t38"]
    located = _keys(
        [
            normalize_oxi_row(r)
            for r in oxi_bindings(store, fs.PREFIXES + "SELECT ?x WHERE { ?x :location ?l }")
        ]
    )
    assert len(located) == 10 and not {"unsurveyed", "unplaced"} & set(located)


def test_the_scale_set_is_reproducible_and_has_the_same_shape() -> None:
    small = fs.scale_set(tickets=200, sites=20)
    assert small == fs.scale_set(tickets=200, sites=20)
    assert small != fs.scale_set(tickets=200, sites=20, seed=1)
    assert {len(t["bodyEmbedding"]) for t in small.records["Ticket"]} == {fs.DIMENSIONS}
    assert min(Counter(t["status"] for t in small.records["Ticket"]).values()) > 50
    for layout in fs.LAYOUTS:
        assert sum(map(len, fs.edges(small, layout).values())) == 400
