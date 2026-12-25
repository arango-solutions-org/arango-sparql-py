"""``errors_total`` counts every error response by its stable code (PRD §9.5).

:class:`arango_sparql.service.metrics.MetricsMiddleware` reads the ``code`` of
an error response's JSON body, never a successful one's. What a scrape may
reveal is asserted in ``tests/security/test_metrics.py``; the LLM metrics in
``tests/test_service_nl_routes.py``.
"""

from __future__ import annotations

import json
from collections.abc import Iterator

import pytest
from fastapi import HTTPException
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from arango_sparql.service import app, metrics
from arango_sparql.service.metrics import MAX_ERROR_BODY_BYTES, ServiceMetrics, error_code

NS = "arango_sparql"


@pytest.fixture
def fresh(monkeypatch: pytest.MonkeyPatch) -> ServiceMetrics:
    m = ServiceMetrics(namespace=NS, tenant_label=False)
    monkeypatch.setattr(metrics, "METRICS", m)
    return m


@pytest.fixture
def temp_routes() -> Iterator[list[str]]:
    added: list[str] = []
    yield added
    app.router.routes[:] = [r for r in app.router.routes if getattr(r, "path", "") not in added]


def _errors(m: ServiceMetrics, code: str, route: str) -> float | None:
    return m.registry.get_sample_value(f"{NS}_errors_total", {"code": code, "route": route})


def _error_series(m: ServiceMetrics) -> list[dict[str, str]]:
    return [
        s.labels
        for family in m.registry.collect()
        if family.name == f"{NS}_errors"
        for s in family.samples
        if s.name.endswith("_total")
    ]


# ---------------------------------------------------------------------------
# error_code
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ({"detail": {"error": "x", "code": "E_SPARQL_PARSE"}}, "E_SPARQL_PARSE"),
        ({"code": "E_TIMEOUT", "message": "x"}, "E_TIMEOUT"),
        ({"detail": {"code": "E_AQL_1203"}}, "E_AQL_1203"),
        ({"detail": "Not Found"}, "HTTP_404"),
        ({"detail": [{"loc": ["body"], "msg": "field required"}]}, "HTTP_404"),
        ({"detail": {"code": "W_RESULT_TRUNCATED"}}, "other"),
        ({"detail": {"code": "E_" + "X" * 65}}, "other"),
        ({"detail": {"code": "e_lowercase"}}, "other"),
        ({"detail": {"code": 1500}}, "other"),
        ([1, 2], "HTTP_404"),
    ],
)
def test_error_code_reads_the_stable_code(body: object, expected: str) -> None:
    assert error_code(404, json.dumps(body).encode()) == expected


@pytest.mark.parametrize("body", [None, b"", b"not json", b"\xff\xfe"])
def test_error_code_without_a_readable_body(body: bytes | None) -> None:
    assert error_code(503, body) == "HTTP_503"


# ---------------------------------------------------------------------------
# The middleware
# ---------------------------------------------------------------------------


def test_a_route_error_is_counted_by_its_code(fresh: ServiceMetrics) -> None:
    resp = TestClient(app).post("/translate", json={"sparql": "SELECT WHERE { broken"})
    assert resp.status_code == 422
    assert _errors(fresh, "E_SPARQL_PARSE", "/translate") == 1.0


def test_a_request_validation_error_has_no_code(fresh: ServiceMetrics) -> None:
    resp = TestClient(app).post("/translate", json={})
    assert resp.status_code == 422
    assert _errors(fresh, "HTTP_422", "/translate") == 1.0


def test_an_unknown_path_is_counted(fresh: ServiceMetrics) -> None:
    assert TestClient(app).get("/no-such-route").status_code == 404
    assert _errors(fresh, "HTTP_404", "unmatched") == 1.0


def test_a_success_is_not_an_error(fresh: ServiceMetrics) -> None:
    assert TestClient(app).get("/health").status_code == 200
    assert _error_series(fresh) == []


def test_the_protocol_flat_error_body_is_read(fresh: ServiceMetrics) -> None:
    resp = TestClient(app).get("/sparql", params={"query": "SELECT WHERE { broken"})
    assert resp.status_code >= 400
    [series] = _error_series(fresh)
    assert series["route"] == "/sparql"
    assert series["code"].startswith("E_"), series


def test_an_oversized_error_body_is_not_read(fresh: ServiceMetrics, temp_routes: list[str]) -> None:
    @app.get("/__metrics_test_big_error")
    def _big() -> JSONResponse:
        return JSONResponse({"code": "E_BIG", "pad": "x" * MAX_ERROR_BODY_BYTES}, status_code=500)

    temp_routes.append("/__metrics_test_big_error")
    assert TestClient(app).get("/__metrics_test_big_error").status_code == 500
    assert _errors(fresh, "HTTP_500", "/__metrics_test_big_error") == 1.0


def test_an_http_exception_with_a_code_is_counted(fresh: ServiceMetrics, temp_routes: list[str]) -> None:
    @app.get("/__metrics_test_coded")
    def _coded() -> None:
        raise HTTPException(status_code=409, detail={"error": "taken", "code": "E_CONFLICT"})

    temp_routes.append("/__metrics_test_coded")
    assert TestClient(app).get("/__metrics_test_coded").status_code == 409
    assert _errors(fresh, "E_CONFLICT", "/__metrics_test_coded") == 1.0


def test_a_handler_that_raises_is_counted(fresh: ServiceMetrics, temp_routes: list[str]) -> None:
    @app.get("/__metrics_test_raises")
    def _raises() -> None:
        raise RuntimeError("boom")

    temp_routes.append("/__metrics_test_raises")
    assert TestClient(app, raise_server_exceptions=False).get("/__metrics_test_raises").status_code == 500
    assert _errors(fresh, "HTTP_500", "/__metrics_test_raises") == 1.0
