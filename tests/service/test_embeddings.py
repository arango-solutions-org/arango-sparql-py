"""The embedding provider behind ``fn:nearText`` (PRD §6.9.4, §17.4)."""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Iterator
from typing import Any

import pytest

from arango_sparql.errors import EmbeddingUnavailableError
from arango_sparql.service import embeddings
from arango_sparql.service.embeddings import embedding_provider, with_links
from arango_sparql.translate.mapping import MappingBundle, mapping_from_wire_dict
from arango_sparql.translate.near_text import VectorIndex
from tests.helpers.embedding_server import EmbeddingServer, embedding_server

TEXT = "the customer is frustrated"
INDEX = VectorIndex("body", "vec", "cosine", 3, space="tickets-v1")
SPACES: dict[str, Any] = {
    "tickets-v1": {"model": "small-model", "texts": {"support": {"Ticket.body": "bodyEmbedding"}}}
}


@pytest.fixture
def server() -> Iterator[EmbeddingServer]:
    with embedding_server(lambda text: [1.0, 0.5, len(text)]) as running:
        yield running


@pytest.fixture(autouse=True)
def configured(server: EmbeddingServer, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in ("API_KEY", "TIMEOUT_SECONDS", "CACHE_SIZE"):
        monkeypatch.delenv(f"EMBEDDING_{name}", raising=False)
    monkeypatch.setenv("EMBEDDING_ENABLED", "true")
    monkeypatch.setenv("EMBEDDING_BASE_URL", server.url + "/")
    monkeypatch.setenv("EMBEDDING_SPACES", json.dumps(SPACES))
    embeddings._configured.cache_clear()
    embeddings._warn_unknown.cache_clear()
    yield
    embeddings._configured.cache_clear()


def _refusal(text: str = TEXT, index: VectorIndex = INDEX) -> str:
    with pytest.raises(EmbeddingUnavailableError) as caught:
        embedding_provider().embed(text, index)
    assert caught.value.code == "E_EMBEDDING_UNAVAILABLE"
    return str(caught.value)


# --- the request -----------------------------------------------------------


def test_only_the_text_and_the_model_are_sent(server: EmbeddingServer) -> None:
    assert list(embedding_provider().embed(TEXT, INDEX)) == [1.0, 0.5, len(TEXT)]
    assert server.requests == [
        {"model": "small-model", "input": TEXT, "path": "/v1/embeddings", "authorization": None}
    ]


def test_the_key_is_its_own_and_never_the_language_models(
    server: EmbeddingServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("OPENAI_API_KEY", "NL2SPARQL_API_KEY"):
        monkeypatch.setenv(name, "for-the-language-model")
    embedding_provider().embed(TEXT, INDEX)
    monkeypatch.setenv("EMBEDDING_API_KEY", "for-embeddings")
    embedding_provider().embed(TEXT, INDEX)
    assert [r["authorization"] for r in server.requests] == [None, "Bearer for-embeddings"]
    assert "for-embeddings" not in repr(embedding_provider())


def test_a_space_can_ask_for_shortened_embeddings(
    server: EmbeddingServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("EMBEDDING_SPACES", '{"tickets-v1": {"model": "large", "dimensions": 3}}')
    embedding_provider().embed(TEXT, INDEX)
    assert server.requests[0]["dimensions"] == 3


def test_a_text_is_embedded_once_and_a_failure_is_not_remembered(server: EmbeddingServer) -> None:
    server.status = 500
    _refusal()
    server.status = 200
    for text in (TEXT, "another", TEXT):
        embedding_provider().embed(text, INDEX)
    assert server.texts == [TEXT, TEXT, "another"]


def test_the_cache_can_be_turned_off(server: EmbeddingServer, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EMBEDDING_CACHE_SIZE", "0")
    for _ in range(2):
        embedding_provider().embed(TEXT, INDEX)
    assert len(server.requests) == 2


# --- a provider that fails -------------------------------------------------


def test_a_provider_that_does_not_answer_is_given_up_on(
    server: EmbeddingServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    server.held = threading.Event()
    monkeypatch.setenv("EMBEDDING_TIMEOUT_SECONDS", "0.1")
    assert "did not answer within 0.1 s" in _refusal()


def test_a_provider_that_is_not_there(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EMBEDDING_BASE_URL", "http://127.0.0.1:1/v1")
    assert "could not be reached" in _refusal()


@pytest.mark.parametrize("status", [400, 401, 429, 500])
def test_a_provider_that_refuses(server: EmbeddingServer, status: int) -> None:
    server.status, server.body = status, f'{{"error": "about {TEXT}"}}'.encode()
    message = _refusal()
    assert f"HTTP {status}" in message
    assert TEXT not in message


@pytest.mark.parametrize("status", [302, 307, 308])
def test_the_text_does_not_follow_a_redirect(server: EmbeddingServer, status: int) -> None:
    with embedding_server(lambda text: [1.0, 0.0, 0.0]) as elsewhere:
        server.status, server.headers = status, {"Location": elsewhere.url + "/embeddings"}
        assert f"HTTP {status}" in _refusal()
        assert elsewhere.requests == []


@pytest.mark.parametrize(
    "body",
    [
        "not json",
        "[]",
        "{}",
        '{"data": []}',
        '{"data": [{"embedding": "AACAPw=="}]}',
        '{"data": [{"embedding": [1, null, 2]}]}',
        '{"data": [{"embedding": [[1, 2, 3]]}]}',
        '{"data": [{"embedding": [1, 2, 1' + "0" * 400 + "]}]}",
    ],
    ids=lambda body: body[:36],
)
def test_an_answer_that_is_no_embedding(server: EmbeddingServer, body: str) -> None:
    server.body = body.encode()
    assert "not an embedding" in _refusal()


def test_a_model_of_another_size_is_not_the_one(server: EmbeddingServer) -> None:
    message = _refusal(index=VectorIndex("body", "vec", "cosine", 4, space="tickets-v1"))
    assert "'tickets-v1' gives 3 dimensions, and the stored embeddings have 4" in message


@pytest.mark.parametrize("space", [None, "unknown"])
def test_embeddings_of_a_space_with_no_model_are_not_guessed_at(
    server: EmbeddingServer, space: str | None
) -> None:
    assert "no model is configured" in _refusal(index=VectorIndex("body", "vec", "cosine", 3, space=space))
    assert server.requests == []


# --- settings --------------------------------------------------------------


@pytest.mark.parametrize("value", [None, "", "false", "0", "maybe"])
def test_it_is_off_unless_turned_on(
    server: EmbeddingServer, monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    if value is None:
        monkeypatch.delenv("EMBEDDING_ENABLED")
    else:
        monkeypatch.setenv("EMBEDDING_ENABLED", value)
    assert "turned off" in _refusal()
    assert server.requests == []


def _space(**spec: Any) -> str:
    return json.dumps({"s": {"model": "m", **spec}})


@pytest.mark.parametrize(
    ("name", "value", "why"),
    [
        ("BASE_URL", "", "http or https address"),
        ("BASE_URL", "ollama:11434/v1", "http or https address"),
        ("BASE_URL", "file:///etc/passwd", "http or https address"),
        ("SPACES", "", "at least one space"),
        ("SPACES", "{'s': 1}", "not JSON"),
        ("SPACES", '["s"]', "at least one space"),
        ("SPACES", '{"s": "small-model"}', "must be an object"),
        ("SPACES", _space(modle="m"), "must be an object with only"),
        ("SPACES", _space(model=" "), "needs a 'model'"),
        ("SPACES", _space(dimensions="3"), "positive integer"),
        ("SPACES", _space(dimensions=True), "positive integer"),
        ("SPACES", _space(texts=["Ticket.body"]), "'texts' must be"),
        ("SPACES", _space(texts={"Ticket.body": "vec"}), "'texts' must be"),
        ("SPACES", _space(texts={"db": {"body": "vec"}}), "'texts' must be"),
        ("SPACES", _space(texts={"db": {"Ticket.body": ["vec"]}}), "'texts' must be"),
        ("SPACES", _space(texts={"db": {"Ticket.body": "body"}}), "to itself"),
        ("SPACES", _space(texts={"db": {"Ticket.body": "v", "Ticket.title": "v"}}), "a second time"),
        (
            "SPACES",
            json.dumps(
                {
                    "a": {"model": "m", "texts": {"db": {"T.x": "v"}}},
                    "b": {"model": "n", "texts": {"db": {"T.x": "w"}}},
                }
            ),
            "a second time",
        ),
    ],
)
def test_a_mistake_in_the_settings_turns_it_off_and_only_the_log_says_which(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, name: str, value: str, why: str
) -> None:
    monkeypatch.setenv(f"EMBEDDING_{name}", value)
    with caplog.at_level(logging.ERROR, logger="arango_sparql.service.embeddings"):
        messages = {_refusal(), _refusal()}
    [message] = messages
    assert "not set up correctly" in message and why not in message
    [record] = [r for r in caplog.records if r.name == "arango_sparql.service.embeddings"]
    assert why in record.getMessage()


@pytest.mark.parametrize("raw", ["0", "-1", "soon", "inf"])
def test_a_bad_timeout_does_not_mean_no_timeout(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    monkeypatch.setenv("EMBEDDING_TIMEOUT_SECONDS", raw)
    assert embedding_provider().timeout == embeddings.DEFAULT_TIMEOUT_S


# --- links from a text to its embeddings -------------------------------------


def _bundle(**embedding: Any) -> MappingBundle:
    ticket = {
        "style": "COLLECTION",
        "collectionName": "tickets",
        "properties": {"body": {}, "bodyEmbedding": embedding and {"embedding": embedding}},
    }
    return mapping_from_wire_dict({"physicalMapping": {"entities": {"Ticket": ticket}, "relationships": {}}})


def _embedding(bundle: MappingBundle) -> Any:
    return bundle.entities()["Ticket"]["properties"]["bodyEmbedding"].get("embedding")


def test_a_link_is_added_to_a_copy_of_the_cached_schema() -> None:
    cached = _bundle()
    assert _embedding(with_links(cached, "support")) == {"of": "body", "space": "tickets-v1"}
    assert _embedding(cached) is None


def test_a_link_keeps_what_the_mapping_states() -> None:
    linked = with_links(_bundle(metric="l2", dimensions=3, index="i"), "support")
    assert _embedding(linked) == {
        "metric": "l2",
        "dimensions": 3,
        "index": "i",
        "of": "body",
        "space": "tickets-v1",
    }


def test_a_link_is_for_its_own_database_only() -> None:
    """Two databases can both have a Ticket, embedded by different models."""
    bundle = _bundle()
    assert with_links(bundle, "other") is bundle


def test_a_link_to_what_the_analysis_did_not_find_is_logged_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    texts = {"support": {"Ticket.body": "bodyVector"}}
    monkeypatch.setenv("EMBEDDING_SPACES", json.dumps({"s": {"model": "m", "texts": texts}}))
    bundle = _bundle()
    for _ in range(2):
        assert with_links(bundle, "support") is bundle
    [record] = [r for r in caplog.records if "did not find" in r.getMessage()]
    assert "Ticket.body to bodyVector" in record.getMessage()


def test_nothing_is_linked_while_it_is_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EMBEDDING_ENABLED")
    bundle = _bundle()
    assert with_links(bundle, "support") is bundle
