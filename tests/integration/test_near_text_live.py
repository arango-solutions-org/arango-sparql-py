"""Vector search by text on a real ArangoDB (``translate.near_text``, PRD §6.9.4).

ArangoDB fails a vector query whose form its optimizer does not take, and a
golden cannot tell which it takes, so each metric runs here. On the fixture the
index has one list and is exact; the answers are compared with the ones worked
out from the same vectors. On the large set it has 100, and the share of the
true nearest it finds (recall) is measured at the default ``nProbe``.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterator, Sequence
from typing import Any

import pytest

from arango_sparql.api import TranslateResult, translate
from arango_sparql.schema import acquire_mapping_bundle, analyzer_available, search_catalog, vector_indexes
from arango_sparql.translate.near_text import VectorIndex, near_text_handler
from arango_sparql.translate.resolver import SchemaResolver
from tests.helpers import field_service as fs
from tests.integration.conftest import vector_database

pytestmark = pytest.mark.integration

DATA = fs.field_service()
NEAR_TEXT = "urn:arango-sparql:fn#nearText"
FRUSTRATED = "the customer is frustrated"
QUESTIONS = [q for q in fs.questions() if "vector" in q["needs"]]

Vector = Sequence[float]
#: Metric → how far apart two vectors are, nearest first, and the score.
METRICS: dict[str, tuple[Callable[[Vector, Vector], float], Callable[[float], float]]] = {
    "cosine": (lambda a, b: -fs.cosine(list(a), list(b)), lambda far: -far),
    "l2": (math.dist, lambda far: far),
    "innerProduct": (lambda a, b: -sum(x * y for x, y in zip(a, b, strict=True)), lambda far: -far),
}


def _embed(text: str, index: VectorIndex) -> list[float]:
    return DATA.query_embeddings[text]


def _translate(query: str, layout: fs.Layout, indexes: Any, embed: Any = _embed) -> TranslateResult:
    handler = near_text_handler(indexes, embed)
    resolver = SchemaResolver.from_turtle(fs.ontology(layout), predicates={NEAR_TEXT: handler})
    return translate(fs.PREFIXES + query, resolver=resolver)


def _run(db: Any, result: TranslateResult) -> list[dict[str, Any]]:
    plan = db.aql.explain(result.aql, bind_vars=result.bind_vars)
    assert "EnumerateNearVectorNode" in [node["type"] for node in plan["nodes"]]
    return list(db.aql.execute(result.aql, bind_vars=result.bind_vars))


def _keys(rows: list[dict[str, Any]]) -> list[str]:
    return [row["x"].removeprefix(fs.EX) for row in rows]


@pytest.fixture(scope="module")
def db() -> Iterator[Any]:
    with vector_database("sparql_near_text") as handle:
        yield handle


@pytest.fixture(scope="module", params=fs.LAYOUTS, ids=str)
def layout(db: Any, request: pytest.FixtureRequest) -> fs.Layout:
    fs.load(db, DATA, request.param, vector_lists=1)
    return request.param


@pytest.mark.parametrize("question", QUESTIONS, ids=lambda q: q["id"])
def test_the_vector_questions_have_the_stated_answers(
    db: Any, layout: fs.Layout, question: dict[str, Any]
) -> None:
    found = _keys(_run(db, _translate(question["sparql"], layout, fs.vector_indexes(layout))))
    assert (found if question.get("ordered") else sorted(found)) == question["answer"]


def test_a_text_is_found_through_the_analysed_index(db: Any, layout: fs.Layout) -> None:
    """The mapping says which text the vectors are of; the rest is read from the database."""
    if not analyzer_available():
        pytest.skip("arangodb-schema-analyzer not installed")
    bundle = acquire_mapping_bundle(db, strategy="analyzer")
    for spec in bundle.entities().values():
        if "bodyEmbedding" in spec.get("properties", {}):
            spec["properties"]["bodyEmbedding"]["embedding"] = {"of": "body", "space": "axes"}
    indexes = vector_indexes(search_catalog(bundle))
    index = VectorIndex("body", "bodyEmbedding", "cosine", fs.DIMENSIONS, space="axes")
    assert indexes[layout.classes["Ticket"]] == (index,)
    [question] = [q for q in QUESTIONS if q["id"] == "V1"]
    assert _keys(_run(db, _translate(question["sparql"], layout, indexes))) == question["answer"]


@pytest.mark.parametrize("metric", METRICS)
def test_each_metric_gives_the_exact_nearest_and_their_scores(metric: str) -> None:
    """In the labelled layout, where the class is tested before the nearest are taken."""
    far, score = METRICS[metric]
    query = DATA.query_embeddings[FRUSTRATED]
    exact = sorted(
        (far(query, r["bodyEmbedding"]), r["key"]) for r in DATA.records["Ticket"] if r.get("bodyEmbedding")
    )[:6]
    with vector_database(f"sparql_near_text_{metric.lower()}") as db:
        fs.load(db, DATA, fs.LABELLED, vector_lists=1, metric=metric)
        ask = f'SELECT ?x ?s WHERE {{ ?x a :Ticket . (?x ?s) fn:nearText (:body "{FRUSTRATED}" 6) }}'
        rows = _run(db, _translate(ask, fs.LABELLED, fs.vector_indexes(fs.LABELLED, metric=metric)))
    assert [row["s"] for row in rows] == pytest.approx([score(d) for d, _ in exact], abs=1e-4)
    assert sorted(_keys(rows)) == sorted(key for _, key in exact)


def test_the_default_nprobe_finds_nine_of_the_ten_nearest() -> None:
    data = fs.scale_set()
    # Every 750th ticket's own vector, so that each topic is asked about.
    asked = {r["key"]: r["bodyEmbedding"] for r in data.records["Ticket"][::750]}
    layout = fs.COLLECTIONS

    def recall(**options: Any) -> float:
        hits = 0
        for key in asked:
            query = f'SELECT ?x WHERE {{ ?x a :Ticket ; fn:nearText (:body "{key}" 10) }}'
            result = _translate(
                query, layout, fs.vector_indexes(layout, **options), lambda text, index: asked[text]
            )
            hits += len(set(_keys(_run(db, result))) & set(nearest[key]))
        return hits / (10 * len(asked))

    nearest = {key: fs.nearest(data, "Ticket", vector, 10) for key, vector in asked.items()}
    with vector_database("sparql_near_text_scale") as db:
        fs.load(db, data, layout, vector_lists=100)
        found, worst = recall(), recall(n_probe=1)
    assert found >= 0.9
    assert worst < found, "the set cannot tell a good nProbe from a poor one"
