"""Session tokens are unguessable and short-lived: PRD §8.2, §8.6 T1.

T1 lists four mitigations. Two are asserted here:

* the token ``/connect`` returns is opaque and high-entropy
  (``secrets.token_urlsafe(32)``: 256 bits), and new for every connection;
* a session lives ``SESSION_TTL_SECONDS`` after its last use: an expired token
  is refused (401) and dropped, its database client closed, and every other
  expired session is pruned on the next request.

The other two are asserted elsewhere: tokens never reach a log
(``tests/security/test_no_body_in_logs.py``, ``tests/test_log_envelope.py``),
and ``X-Arango-Session`` is preferred over ``Authorization``
(``tests/test_platform_session.py``).
"""

from __future__ import annotations

import re
import time
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request

import arango_sparql.service as svc
from arango_sparql.service import _sessions, app, security

pytestmark = pytest.mark.security


class _Db:
    def version(self) -> str:
        return "3.12.0"

    def databases(self) -> list[str]:
        return ["_system"]


class _Client:
    """``ArangoClient`` that logs in, and records whether it was closed."""

    closed: list[_Client] = []

    def __init__(self, hosts: str = "", **_: Any) -> None:
        self.hosts = hosts

    def db(self, *_: Any, **__: Any) -> _Db:
        return _Db()

    def close(self) -> None:
        _Client.closed.append(self)


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setattr(svc, "ArangoClient", _Client)
    monkeypatch.setenv("ARANGO_SPARQL_CONNECT_ALLOWED_HOSTS", "db.test")
    _Client.closed = []
    before = set(_sessions)
    yield TestClient(app)
    for token in set(_sessions) - before:
        _sessions.pop(token, None)


def _connect(client: TestClient) -> str:
    response = client.post("/connect", json={"url": "http://db.test:8529", "database": "_system"})
    assert response.status_code == 200, response.text
    return str(response.json()["token"])


def _expire(token: str) -> None:
    _sessions[token].last_used = time.time() - security._ttl_seconds() - 1


def test_a_token_is_opaque_high_entropy_and_new_per_connection(client) -> None:
    tokens = [_connect(client) for _ in range(20)]
    assert len(set(tokens)) == 20
    for token in tokens:
        # token_urlsafe(32): 32 random bytes, 43 URL-safe base64 characters.
        assert re.fullmatch(r"[A-Za-z0-9_-]{43}", token), token
        assert "db.test" not in token and "_system" not in token


def test_an_expired_token_is_refused_dropped_and_its_client_closed(client) -> None:
    token = _connect(client)
    session_client = _sessions[token].client
    _expire(token)

    response = client.post("/disconnect", headers={"X-Arango-Session": token})

    assert response.status_code == 401
    assert token not in _sessions
    assert session_client in _Client.closed


def test_every_expired_session_is_pruned_on_the_next_request(client) -> None:
    stale = [_connect(client) for _ in range(3)]
    live = _connect(client)
    for token in stale:
        _expire(token)

    assert client.post("/disconnect", headers={"X-Arango-Session": live}).status_code == 200

    assert not set(stale) & set(_sessions)
    assert len(_Client.closed) >= 3


def test_use_extends_a_session_and_idleness_ends_it(client, monkeypatch: pytest.MonkeyPatch) -> None:
    """The TTL runs from the last use, not from the connection."""
    monkeypatch.setattr(svc, "SESSION_TTL_SECONDS", 60)
    token = _connect(client)
    scope = {"type": "http", "method": "GET", "path": "/", "headers": [(b"x-arango-session", token.encode())]}

    _sessions[token].last_used = time.time() - 50  # 10 s left
    security._get_session(Request(scope))
    assert time.time() - _sessions[token].last_used < 5  # used: a full TTL again

    _sessions[token].last_used = time.time() - 61
    with pytest.raises(HTTPException) as refused:
        security._get_session(Request(scope))
    assert refused.value.status_code == 401


def test_a_token_that_was_never_issued_is_refused(client) -> None:
    for headers in ({"X-Arango-Session": "never-issued"}, {"Authorization": "Bearer never-issued"}, {}):
        assert client.post("/disconnect", headers=headers).status_code == 401
