"""Error text reaching a client carries no address or credential: PRD §8.5, §8.6 T6.

``_sanitize_error`` (``service/security.py``) replaces URLs, IPv4 addresses
with or without a port, ``key=value`` credentials (``password``, ``passwd``,
``token``, ``secret``, ``api_key``) and ``Authorization: <scheme> <value>``.
Every client-facing error path runs through it. This file asserts the patterns
themselves, then two routes end to end: a ``/connect`` failure whose driver
message names the server and the password, and a request-validation 422, whose
pydantic body echoes what the caller sent.

What it does **not** redact, and so what this file does not claim: a host name
with a port but no scheme (``db.internal:8529``) and IPv6 addresses outside a
URL. ``_sanitize_error`` is the whole of the T6 mitigation as built; the
row's public-mode generic messages are not built (PRD §8.6).
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

import arango_sparql.service as svc
from arango_sparql.service import app
from arango_sparql.service.security import _redact_value, _sanitize_error, _sanitize_pydantic_errors

pytestmark = pytest.mark.security

#: The secret parts of each message; none may survive redaction.
CASES: list[tuple[str, list[str], str]] = [
    ("cannot reach http://admin:pw1@db.internal:8529/_db/x", ["admin:pw1", "db.internal"], "<redacted-url>"),
    ("cannot reach HTTPS://Db.Internal:8530", ["Db.Internal"], "<redacted-url>"),
    ("connect to 10.1.2.3:8529 refused", ["10.1.2.3"], "<redacted-host>"),
    ("peer 192.168.0.7 reset", ["192.168.0.7"], "<redacted-host>"),
    ("login failed: password=hunter2", ["hunter2"], "<redacted-credential>"),
    ("PASSWD: hunter3 rejected", ["hunter3"], "<redacted-credential>"),
    ("api_key=sk-live-abc123 expired", ["sk-live-abc123"], "<redacted-credential>"),
    ("api-key: sk-live-def456", ["sk-live-def456"], "<redacted-credential>"),
    ("secret=s3cr3t token=t0k3n", ["s3cr3t", "t0k3n"], "<redacted-credential>"),
    (
        "header Authorization: Bearer eyJhbGciOi.payload.sig",
        ["eyJhbGciOi.payload.sig"],
        "<redacted-credential>",
    ),
    ("authorization=Basic dXNlcjpwYXNz", ["dXNlcjpwYXNz"], "<redacted-credential>"),
]


@pytest.mark.parametrize(("message", "secrets", "marker"), CASES, ids=[c[0][:30] for c in CASES])
def test_each_pattern_is_redacted(message: str, secrets: list[str], marker: str) -> None:
    redacted = _sanitize_error(message)
    assert marker in redacted
    for secret in secrets:
        assert secret not in redacted


def test_text_around_the_secrets_survives() -> None:
    """Redaction keeps the message useful: only the matched parts go."""
    redacted = _sanitize_error("E_SCHEMA_RESOLVE: class :Person unknown (password=hunter2)")
    assert redacted.startswith("E_SCHEMA_RESOLVE: class :Person unknown (")
    assert "hunter2" not in redacted


def test_nested_values_are_redacted_and_other_types_kept() -> None:
    value = {"a": ["ok", {"b": "token=abc"}], "n": 3, "none": None, "url": "see http://10.0.0.1:8529"}
    assert _redact_value(value) == {
        "a": ["ok", {"b": "<redacted-credential>"}],
        "n": 3,
        "none": None,
        "url": "see <redacted-url>",
    }


def test_pydantic_errors_redact_input_and_message_and_stringify_exceptions() -> None:
    errors = [
        {
            "loc": ("body", "url"),
            "msg": "bad url password=hunter2",
            "input": {"url": "http://admin:pw@db:8529", "password": "x"},
            "ctx": {"error": ValueError("api_key=sk-1")},
        }
    ]
    [cleaned] = _sanitize_pydantic_errors(errors)
    flat = repr(cleaned)
    for secret in ("hunter2", "admin:pw"):
        assert secret not in flat
    assert cleaned["ctx"]["error"] == "api_key=sk-1"  # stringified, so the 422 can be encoded


class _FailingClient:
    """``ArangoClient`` whose login fails with a driver-style message naming the
    server and the credentials, the way a transport error can."""

    def __init__(self, hosts: str, **_: Any) -> None:
        self.hosts = hosts

    def db(self, *_: Any, **__: Any) -> Any:
        raise ConnectionError(
            f"Failed to connect to {self.hosts} as root with password=hunter2 via 10.9.8.7:8529"
        )

    def close(self) -> None:
        pass


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setattr(svc, "ArangoClient", _FailingClient)
    monkeypatch.setenv("ARANGO_SPARQL_CONNECT_ALLOWED_HOSTS", "db.internal")
    yield TestClient(app)


def test_a_connect_failure_names_neither_the_server_nor_the_password(client) -> None:
    response = client.post(
        "/connect",
        json={"url": "http://db.internal:8529", "database": "_system", "username": "root", "password": "pw"},
    )
    assert response.status_code == 400
    detail = response.json()["detail"]
    assert detail.startswith("Connection failed")
    for secret in ("db.internal", "hunter2", "10.9.8.7"):
        assert secret not in detail


def test_a_validation_422_does_not_echo_a_credential(client) -> None:
    response = client.post(
        "/connect",
        json={"url": "ftp://db password=hunter2 http://10.0.0.1:8529", "database": "_system"},
    )
    assert response.status_code == 422
    body = repr(response.json())
    for secret in ("hunter2", "10.0.0.1"):
        assert secret not in body
