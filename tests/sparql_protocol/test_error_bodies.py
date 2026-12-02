"""The exact error bodies ``/sparql`` returns, pinned before its refactor.

``routes/protocol.py`` builds its own flat ``{error, code, …}`` envelope
(``_error_response``), not FastAPI's ``{"detail": …}``. These tests pin, body
for body, the translate refusals (which kinds carry ``query_form`` and which
code each reports) and the POST body-extraction errors, so that collapsing
the repeated branches into helpers changes nothing a client or a log scan
sees.
"""

from __future__ import annotations

import logging
from typing import Any

import pytest
from fastapi.testclient import TestClient

from arango_sparql.errors import (
    AqlEmitError,
    CrossTenantJoinError,
    SchemaResolutionError,
    SparqlError,
    UnsupportedSparqlError,
)
from arango_sparql.service import _sessions
from arango_sparql.service.routes import protocol as _protocol
from tests.helpers.http import assert_varies_on_accept

from .conftest import SELECT_QUERY
from .test_errors import _TimeoutAql


def _refuse_with(monkeypatch: pytest.MonkeyPatch, error: SparqlError) -> None:
    """Make the protocol route's translation raise *error*."""

    def refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise error

    monkeypatch.setattr(_protocol, "_translate", refuse)


def _sparql_timing_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [
        r
        for r in caplog.records
        if r.name == "arango_sparql.service.endpoint" and getattr(r, "endpoint", None) == "/sparql"
    ]


@pytest.mark.parametrize(
    "error,code,with_form",
    [
        # The visitor's typed refusals carry the query form; an unsupported
        # construct reports the protocol's own code, not the library's.
        (CrossTenantJoinError("tenant scope"), "E_TRANSLATE_CROSS_TENANT_JOIN", True),
        (UnsupportedSparqlError("no AQL for this"), "E_TRANSLATE_UNSUPPORTED_ALGEBRA", True),
        # Schema and any other typed error: their own code, no form.
        (SchemaResolutionError("no such class"), "E_SCHEMA_RESOLVE", False),
        (AqlEmitError("could not emit"), AqlEmitError.code, False),
    ],
    ids=["cross_tenant", "unsupported", "schema_resolution", "other_sparql_error"],
)
def test_a_translate_refusal_is_a_422_with_its_body_and_timing_line(
    client: TestClient,
    session_token: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    error: SparqlError,
    code: str,
    with_form: bool,
) -> None:
    _refuse_with(monkeypatch, error)
    with caplog.at_level(logging.INFO, logger="arango_sparql.service.endpoint"):
        resp = client.get(
            "/sparql", params={"query": SELECT_QUERY}, headers={"X-Arango-Session": session_token}
        )
    assert resp.status_code == 422, resp.text
    body = resp.json()
    expected_keys = {"error", "code", "query_form"} if with_form else {"error", "code"}
    assert set(body) == expected_keys
    assert body["code"] == code
    assert body["error"] == str(error)
    if with_form:
        assert body["query_form"] == "SELECT"
    assert_varies_on_accept(resp)

    (record,) = _sparql_timing_records(caplog)
    assert record.status == "error"
    assert record.code == code
    assert record.method == "GET"
    assert (getattr(record, "form", None) == "SELECT") is with_form


@pytest.mark.parametrize(
    "content_type,content,message",
    [
        (
            "application/sparql-query",
            b"\xff\xfe SELECT",
            "Body must be UTF-8 for application/sparql-query.",
        ),
        ("application/x-www-form-urlencoded", b"query=\xff", "Form body must be UTF-8."),
        (
            "application/x-www-form-urlencoded",
            b"other=1",
            "POST application/x-www-form-urlencoded requires a non-empty 'query' field.",
        ),
        (
            None,
            b"",
            "POST /sparql requires a body. Set Content-Type to 'application/sparql-query' "
            "or post a 'application/x-www-form-urlencoded' form with a 'query=' field.",
        ),
        (None, b"\xff\xfe", "Body must be UTF-8."),
    ],
    ids=["query_not_utf8", "form_not_utf8", "form_without_query", "no_body", "raw_not_utf8"],
)
def test_a_malformed_post_body_is_a_400_e_sparql_parse(
    client: TestClient,
    session_token: str,
    content_type: str | None,
    content: bytes,
    message: str,
) -> None:
    headers = {"X-Arango-Session": session_token}
    if content_type:
        headers["Content-Type"] = content_type
    resp = client.post("/sparql", content=content, headers=headers)
    assert resp.status_code == 400, resp.text
    assert resp.json() == {"error": message, "code": "E_SPARQL_PARSE"}
    assert_varies_on_accept(resp)


def test_an_oversized_post_body_is_a_413_with_its_message(
    client: TestClient, session_token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SPARQL_PROTOCOL_MAX_BODY_BYTES", "100")
    resp = client.post(
        "/sparql",
        content=b"SELECT * WHERE { ?s ?p ?o }" + b" " * 200,
        headers={"Content-Type": "application/sparql-query", "X-Arango-Session": session_token},
    )
    assert resp.status_code == 413
    assert resp.json() == {
        "error": "Request body exceeds 100 bytes (SPARQL_PROTOCOL_MAX_BODY_BYTES).",
        "code": "E_REQUEST_TOO_LARGE",
    }


def _one_timing_record(caplog: pytest.LogCaptureFixture) -> logging.LogRecord:
    (record,) = _sparql_timing_records(caplog)
    assert isinstance(record.elapsed_ms, float)
    return record


def test_an_update_logs_rejected_update(
    client: TestClient, session_token: str, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger="arango_sparql.service.endpoint"):
        resp = client.get(
            "/sparql",
            params={"query": "INSERT DATA { <http://ex.org/a> <http://ex.org/p> 1 }"},
            headers={"X-Arango-Session": session_token},
        )
    assert resp.status_code == 405
    record = _one_timing_record(caplog)
    assert (record.status, record.method) == ("rejected_update", "GET")
    assert getattr(record, "code", None) is None


def test_a_parse_error_logs_its_code(
    client: TestClient, session_token: str, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger="arango_sparql.service.endpoint"):
        resp = client.get(
            "/sparql",
            params={"query": "SELECT * WHERE { broken"},
            headers={"X-Arango-Session": session_token},
        )
    assert resp.status_code == 400
    record = _one_timing_record(caplog)
    assert (record.status, record.code, record.method) == ("error", "E_SPARQL_PARSE", "GET")
    assert getattr(record, "form", None) is None


def test_an_unacceptable_accept_logs_the_form(
    client: TestClient, session_token: str, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger="arango_sparql.service.endpoint"):
        resp = client.get(
            "/sparql",
            params={"query": SELECT_QUERY},
            headers={"X-Arango-Session": session_token, "Accept": "image/png"},
        )
    assert resp.status_code == 406
    record = _one_timing_record(caplog)
    assert (record.status, record.form, record.method) == ("not_acceptable", "SELECT", "GET")


def test_a_timeout_logs_timeout(
    client: TestClient, session_token: str, caplog: pytest.LogCaptureFixture
) -> None:
    _sessions[session_token].db.aql = _TimeoutAql()
    with caplog.at_level(logging.INFO, logger="arango_sparql.service.endpoint"):
        resp = client.get(
            "/sparql", params={"query": SELECT_QUERY}, headers={"X-Arango-Session": session_token}
        )
    assert resp.status_code == 504
    record = _one_timing_record(caplog)
    assert (record.status, record.method) == ("timeout", "GET")
