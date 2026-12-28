"""``near_text_handler``: vector search by text (``translate.near_text``,
PRD §6.9.4). Whole AQL pinned; what it finds is tested on ArangoDB in
``tests/integration/test_near_text_live.py``."""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from typing import Any

import pytest

from arango_sparql.api import TranslateResult, translate
from arango_sparql.errors import SearchIndexMissingError, SparqlError, UnsupportedSparqlError
from arango_sparql.translate.near_text import VectorIndex, near_text_handler
from arango_sparql.translate.resolver import SchemaResolver

NEAR = "urn:fn#nearText"
_TTL = """
@prefix :     <http://ex.org/> .
@prefix owl:  <http://www.w3.org/2002/07/owl#> .
@prefix phys: <https://arango.solutions/phys#> .
:Ticket a owl:Class ; phys:collectionName "tickets" .
:Site   a owl:Class ; phys:collectionName "sites" .
:body   a owl:DatatypeProperty ; phys:attributeName "text" .
:note   a owl:DatatypeProperty ; phys:attributePath "[\\"n\\", \\"note\\"]" .
:title  a owl:DatatypeProperty .
:about  a owl:ObjectProperty ; phys:edgeCollectionName "about" .
"""
_PREFIX = "PREFIX : <http://ex.org/>\nPREFIX f: <urn:fn#>\n"
_BODY = VectorIndex("text", "vec", "cosine", 2, space="minilm")
_ASK = 'SELECT ?t ?s WHERE { ?t a :Ticket . (?t ?s) f:nearText (:body "late" 5) }'


def _translate(query: str, *indexes: VectorIndex, embed: Any = None, **options: Any) -> TranslateResult:
    handler = near_text_handler(
        {"tickets": indexes or (_BODY,)}, embed or (lambda text, index: [0.6, 0.8]), **options
    )
    return translate(_PREFIX + query, resolver=SchemaResolver.from_turtle(_TTL, predicates={NEAR: handler}))


@pytest.mark.parametrize(
    ("metric", "function", "order"),
    [
        ("cosine", "APPROX_NEAR_COSINE", " DESC"),
        ("l2", "APPROX_NEAR_L2", ""),
        ("innerProduct", "APPROX_NEAR_INNER_PRODUCT", " DESC"),
    ],
)
def test_the_nearest_come_first_by_the_index_s_own_metric(metric: str, function: str, order: str) -> None:
    result = _translate(_ASK, VectorIndex("text", "vec", metric, 2))
    lines = result.aql.splitlines()
    assert lines[:4] == [
        "FOR doc1 IN @@c1_tickets",
        f"LET score2 = {function}(doc1.vec, @_p2_vector, {{ nProbe: @_p1_n_probe }})",
        f"SORT score2{order}",
        "LIMIT @_p3_k",
    ]
    assert result.bind_vars == {
        "@c1_tickets": "tickets",
        "_p1_n_probe": 20,
        "_p2_vector": [0.6, 0.8],
        "_p3_k": 5,
    }


def test_the_score_may_be_left_out() -> None:
    aql = _translate('SELECT ?t WHERE { ?t a :Ticket ; f:nearText (:body "late" 5) }').aql
    assert "SORT APPROX_NEAR_COSINE(doc1.vec, @_p2_vector, { nProbe: @_p1_n_probe }) DESC" in aql


def test_nprobe_can_be_left_to_the_index() -> None:
    aql = _translate(_ASK, VectorIndex("text", "vec", "cosine", 2, n_probe=None)).aql
    assert "APPROX_NEAR_COSINE(doc1.vec, @_p1_vector)" in aql


def test_the_text_is_embedded_once_for_the_index_it_is_searched_in() -> None:
    asked: list[tuple[str, VectorIndex]] = []

    def embed(text: str, index: VectorIndex) -> Sequence[float]:
        asked.append((text, index))
        return (1, 0)

    note = VectorIndex("n.note", "n.vec", "l2", 2, space="other")
    result = _translate(_ASK.replace(":body", ":note"), _BODY, note, embed=embed)
    assert asked == [("late", note)]
    assert "APPROX_NEAR_L2(doc1.n.vec," in result.aql
    assert [1.0, 0.0] in result.bind_vars.values()


@pytest.mark.parametrize(
    ("pattern", "message"),
    [
        ('?t a :Ticket ; f:nearText (:body "x")', 'takes (:property "text" k)'),
        ('?t a :Ticket ; f:nearText (:body "x" 1 2)', 'takes (:property "text" k)'),
        ('?t a :Ticket ; f:nearText ("y" "x" 1)', "must be an IRI"),
        ('?t a :Ticket ; f:nearText (:body "" 1)', "the text must be a non-empty plain string"),
        ("?t a :Ticket ; f:nearText (:body 42 1)", "the text must be a non-empty plain string"),
        ('?t a :Ticket ; f:nearText (:body "x" 0)', "k must be a positive integer"),
        ('?t a :Ticket ; f:nearText (:body "x" "5")', "k must be a positive integer"),
        ('(?t ?s ?u) f:nearText (:body "x" 1) . ?t a :Ticket', "at most a score"),
        ('?t a :Ticket ; f:nearText (:about "x" 1)', "is not a mapped datatype property"),
        ('?t a :Ticket ; f:nearText (:title "x" 1)', "no vector index is known for tickets.title"),
        ('?t a :Site ; f:nearText (:body "x" 1)', "no vector index is known for sites.text"),
    ],
)
def test_a_call_it_cannot_answer_is_refused_before_the_text_is_embedded(pattern: str, message: str) -> None:
    def embed(text: str, index: VectorIndex) -> Sequence[float]:
        raise AssertionError("the text was sent to the model")

    with pytest.raises(UnsupportedSparqlError, match=re.escape(message)) as refused:
        _translate(f"SELECT * WHERE {{ {pattern} }}", embed=embed)
    assert refused.value.code == "E_PREDICATE"


@pytest.mark.parametrize(
    ("vector", "message"),
    [
        ([1.0], "embedded in 1 dimensions, and the stored embeddings have 2"),
        ([], "embedded in 0 dimensions"),
        ([math.nan, 1.0], "not a finite number"),
        ([math.inf, 1.0], "not a finite number"),
        ([0.0, 0.0], "all zeros, which has no cosine similarity"),
    ],
)
def test_an_embedding_that_cannot_be_compared_is_refused(vector: list[float], message: str) -> None:
    with pytest.raises(UnsupportedSparqlError, match=message):
        _translate(_ASK, embed=lambda text, index: vector)


def test_a_zero_vector_is_a_place_for_l2() -> None:
    result = _translate(_ASK, VectorIndex("text", "vec", "l2", 2), embed=lambda text, index: [0, 0])
    assert [0.0, 0.0] in result.bind_vars.values()


def test_what_embed_raises_reaches_the_caller() -> None:
    class ProviderDown(SparqlError):
        code = "E_EMBEDDING_UNAVAILABLE"

    def embed(text: str, index: VectorIndex) -> Sequence[float]:
        raise ProviderDown("timed out")

    with pytest.raises(ProviderDown):
        _translate(_ASK, embed=embed)


def test_a_caller_may_say_what_a_missing_vector_index_means() -> None:
    with pytest.raises(SearchIndexMissingError, match="tickets"):
        _translate(
            _ASK.replace(":body", ":title"), missing=lambda call: SearchIndexMissingError(call.collection)
        )


def test_k_applies_before_the_rest_of_the_pattern_and_says_so() -> None:
    result = _translate(
        'SELECT ?t WHERE { ?t a :Ticket ; :title "open" . (?t ?s) f:nearText (:body "late" 5) }'
    )
    assert result.aql.index("LIMIT") < result.aql.index("doc1.title")
    assert [w["code"] for w in result.warnings] == ["W_SEARCH_LIMIT_FIRST", "W_SEARCH_APPROXIMATE"]


def test_the_answer_says_that_a_near_neighbour_can_be_missed() -> None:
    [warning] = _translate(_ASK).warnings
    assert warning["code"] == "W_SEARCH_APPROXIMATE"
    assert "nearText" in warning["message"]


@pytest.mark.parametrize(
    "bad",
    [{"field": ""}, {"embedding": ""}, {"metric": "euclid"}, {"dimensions": 0}, {"n_probe": 0}],
    ids=str,
)
def test_an_index_that_cannot_serve_a_search_is_an_error(bad: dict[str, Any]) -> None:
    good = {"field": "text", "embedding": "vec", "metric": "cosine", "dimensions": 2}
    with pytest.raises(ValueError):
        VectorIndex(**{**good, **bad})
