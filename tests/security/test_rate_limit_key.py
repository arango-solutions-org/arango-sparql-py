"""The rate limits count a client, not whatever ``Authorization`` it sends (PRD §8.3, §8.6 T8, T10).

The key used to be the raw ``Authorization`` header, else the address. A client
could send a new made-up header with every request and get a fresh budget each
time; on ``/nl-translate``, which needs no session, every such request reached
the LLM. Only a live session this service issued now earns its own bucket; any
other request counts against its address. Under a control plane the key is the
verified user (``tests/test_control_plane_mode.py``).
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

import arango_sparql.service as svc
from arango_sparql.nl2sparql import ScriptedLLMClient
from arango_sparql.service import _sessions, app, security
from arango_sparql.service.routes.nl import _llm_client_factory
from arango_sparql.service.security import _Session
from tests.helpers.fake_arango import FakeDb
from tests.test_service_nl_routes import GOOD_SPARQL, ONTOLOGY_TTL, _llm, _wrap

pytestmark = pytest.mark.security

_VALIDATE = {"sparql": "ASK { ?s ?p ?o }"}
_ALICE = "rate-key-session-alice"
_BOB = "rate-key-session-bob"


class _Client:
    """``ArangoClient.close()``, all a session's client is asked for here."""

    def close(self) -> None:
        pass


@pytest.fixture
def client() -> Iterator[TestClient]:
    for token in (_ALICE, _BOB):
        _sessions[token] = _Session(token=token, db=FakeDb(), client=_Client())  # type: ignore[arg-type]
    yield TestClient(app)
    for token in (_ALICE, _BOB):
        _sessions.pop(token, None)
    app.dependency_overrides.pop(_llm_client_factory, None)


@pytest.fixture
def one_per_minute(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(svc, "_compute_bucket", security._TokenBucket(1))
    monkeypatch.setattr(svc, "_nl_bucket", security._TokenBucket(1))


def _validate(client: TestClient, headers: dict[str, str]) -> int:
    return client.post("/validate", json=_VALIDATE, headers=headers).status_code


def test_a_new_made_up_authorization_header_does_not_buy_a_new_budget(client, one_per_minute) -> None:
    assert _validate(client, {"Authorization": "Bearer made-up-1"}) == 200
    assert _validate(client, {"Authorization": "Bearer made-up-2"}) == 429
    assert _validate(client, {"Authorization": "Basic bm90OnJlYWw="}) == 429
    assert _validate(client, {}) == 429  # the same address


def test_made_up_headers_cannot_buy_llm_calls_on_nl_translate(client, one_per_minute) -> None:
    llm = ScriptedLLMClient([_llm(_wrap(GOOD_SPARQL))] * 3, latency_ms=0)
    app.dependency_overrides[_llm_client_factory] = lambda: llm
    body: dict[str, Any] = {"nl": "people", "ontology_ttl": ONTOLOGY_TTL}
    answers = [
        client.post("/nl-translate", json=body, headers={"Authorization": f"Bearer made-up-{n}"}).status_code
        for n in range(3)
    ]
    assert answers == [200, 429, 429]
    assert len(llm.calls) == 1


def test_each_live_session_has_its_own_budget(client, one_per_minute) -> None:
    assert _validate(client, {"X-Arango-Session": _ALICE}) == 200
    assert _validate(client, {"X-Arango-Session": _ALICE}) == 429
    assert _validate(client, {"Authorization": f"Bearer {_BOB}"}) == 200
    assert _validate(client, {}) == 200  # the address has its own budget, untouched by the sessions


def test_a_session_keeps_its_budget_whatever_authorization_rides_along(client, one_per_minute) -> None:
    """Under the platform the page sends its session and a JWT that rotates; the
    session, not the JWT, is the client."""
    assert _validate(client, {"X-Arango-Session": _ALICE, "Authorization": "Bearer jwt-1"}) == 200
    assert _validate(client, {"X-Arango-Session": _ALICE, "Authorization": "Bearer jwt-2"}) == 429


def test_an_expired_session_counts_against_its_address(client, one_per_minute) -> None:
    _sessions[_ALICE].last_used = time.time() - 10 * security._ttl_seconds()
    assert _validate(client, {}) == 200
    assert _validate(client, {"X-Arango-Session": _ALICE}) == 429


def test_the_buckets_hold_no_credential(client) -> None:
    _validate(client, {"X-Arango-Session": _ALICE})
    _validate(client, {"Authorization": "Bearer made-up-secret"})
    keys = list(security._compute_bucket._tokens)
    assert keys, "the requests should have been counted"
    assert not any(_ALICE in k or "made-up-secret" in k for k in keys)
    assert {k.split(":", 1)[0] for k in keys} == {"session", "address"}
