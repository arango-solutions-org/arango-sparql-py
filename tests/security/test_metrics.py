"""Metrics are served on their own port and name no tenant by default: PRD §9.5, §17.2, §8.6 T14.

:mod:`arango_sparql.service.metrics` counts and times every request. These
tests pin what a scrape can reveal: the ``tenant`` label is off unless
``METRICS_LABEL_TENANT`` is on, and then holds at most
``MAX_TENANT_LABEL_VALUES`` client-supplied values; no metric names a session;
``route`` is the route template, never the raw path; and the API port does not
serve ``/metrics``.
"""

from __future__ import annotations

import logging
import socket
import urllib.request
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from arango_sparql import __version__
from arango_sparql.service import _sessions, app, metrics
from arango_sparql.service.metrics import (
    DEFAULT_NAMESPACE,
    MAX_TENANT_LABEL_VALUES,
    OTHER_TENANT,
    ServiceMetrics,
    label_tenant,
    metrics_enabled,
    metrics_namespace,
    metrics_port,
    start_metrics_server,
)

pytestmark = pytest.mark.security

NS = DEFAULT_NAMESPACE


def _fresh(monkeypatch: pytest.MonkeyPatch, *, tenant_label: bool = False) -> ServiceMetrics:
    fresh = ServiceMetrics(namespace=NS, tenant_label=tenant_label)
    fresh.active_sessions.set_function(lambda: len(_sessions))
    monkeypatch.setattr(metrics, "METRICS", fresh)
    return fresh


@pytest.fixture
def client() -> Iterator[TestClient]:
    before = set(_sessions)
    yield TestClient(app)
    for token in set(_sessions) - before:
        _sessions.pop(token, None)


def _requests(m: ServiceMetrics, **labels: str) -> float | None:
    return m.registry.get_sample_value(f"{NS}_requests_total", labels)


def _label_names(m: ServiceMetrics) -> set[str]:
    return {name for family in m.registry.collect() for sample in family.samples for name in sample.labels}


# ---------------------------------------------------------------------------
# Settings (Appendix A.7)
# ---------------------------------------------------------------------------


def test_the_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("METRICS_ENABLED", "METRICS_PORT", "METRICS_NAMESPACE", "METRICS_LABEL_TENANT"):
        monkeypatch.delenv(name, raising=False)
    assert metrics_enabled() is True
    assert metrics_port() == 9090
    assert metrics_namespace() == "arango_sparql"
    assert label_tenant() is False


@pytest.mark.parametrize(("raw", "expected"), [("true", True), ("1", True), ("false", False), ("0", False)])
def test_label_tenant_reads_its_variable(monkeypatch: pytest.MonkeyPatch, raw: str, expected: bool) -> None:
    monkeypatch.setenv("METRICS_LABEL_TENANT", raw)
    assert label_tenant() is expected


def test_a_value_that_is_not_a_boolean_keeps_the_tenant_label_off(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("METRICS_LABEL_TENANT", "maybe")
    with caplog.at_level(logging.WARNING, logger="arango_sparql.service.metrics"):
        assert label_tenant() is False
    assert any("METRICS_LABEL_TENANT" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize(("raw", "expected"), [("9100", 9100), ("0", 9090), ("70000", 9090), ("http", 9090)])
def test_metrics_port(monkeypatch: pytest.MonkeyPatch, raw: str, expected: int) -> None:
    monkeypatch.setenv("METRICS_PORT", raw)
    assert metrics_port() == expected


@pytest.mark.parametrize(("raw", "expected"), [("sparql_svc", "sparql_svc"), ("bad-name", NS), ("9x", NS)])
def test_metrics_namespace(monkeypatch: pytest.MonkeyPatch, raw: str, expected: str) -> None:
    monkeypatch.setenv("METRICS_NAMESPACE", raw)
    assert metrics_namespace() == expected


def test_the_namespace_prefixes_every_metric() -> None:
    names = {family.name for family in ServiceMetrics(namespace="svc", tenant_label=False).registry.collect()}
    assert names == {
        "svc_requests",
        "svc_request_duration_seconds",
        "svc_active_sessions",
        "svc_build_info",
        "svc_embedding_calls",
        "svc_errors",
        "svc_llm_calls",
        "svc_llm_cost_usd",
        "svc_llm_hourly_budget_usd",
        "svc_translate_aql_size_bytes",
        "svc_warnings",
        "svc_schema_acquisitions",
        "svc_schema_cache_size",
    }


# ---------------------------------------------------------------------------
# What a request records
# ---------------------------------------------------------------------------


def test_a_request_is_counted_and_timed_by_route_and_status(client: TestClient, monkeypatch) -> None:
    m = _fresh(monkeypatch)
    assert client.get("/health").status_code == 200
    assert _requests(m, route="/health", status_code="200") == 1.0
    count = m.registry.get_sample_value(
        f"{NS}_request_duration_seconds_count", {"route": "/health", "status_code": "200"}
    )
    assert count == 1.0


@pytest.fixture
def temp_routes() -> Iterator[list[str]]:
    """Paths of routes a test adds to the app; removed afterwards."""
    added: list[str] = []
    yield added
    app.router.routes[:] = [r for r in app.router.routes if getattr(r, "path", "") not in added]


def test_route_is_the_template_never_the_raw_path(client: TestClient, monkeypatch, temp_routes) -> None:
    m = _fresh(monkeypatch)
    template = "/__metrics_test/{name}"

    @app.get(template)
    def _named(name: str) -> dict[str, str]:
        return {"name": name}

    temp_routes.append(template)
    for name in ("secret-tenant-name", "another"):
        assert client.get(f"/__metrics_test/{name}").status_code == 200
    assert {labels["route"] for labels in _all_request_labels(m)} == {template}
    assert _requests(m, route=template, status_code="200") == 2.0


def test_an_unknown_path_is_one_series(client: TestClient, monkeypatch) -> None:
    m = _fresh(monkeypatch)
    for path in ("/nope", "/wp-admin", "/.env", "/a/b/c"):
        assert client.get(path).status_code == 404
    assert {labels["route"] for labels in _all_request_labels(m)} == {"unmatched"}
    assert _requests(m, route="unmatched", status_code="404") == 4.0


def _all_request_labels(m: ServiceMetrics) -> list[dict[str, str]]:
    return [
        sample.labels
        for family in m.registry.collect()
        if family.name == f"{NS}_requests"
        for sample in family.samples
        if sample.name.endswith("_total")
    ]


def test_no_tenant_label_by_default(client: TestClient, monkeypatch) -> None:
    m = _fresh(monkeypatch)
    client.get("/health", headers={"X-Tenant-Id": "acme-bank"})
    assert "tenant" not in _label_names(m)
    assert _requests(m, route="/health", status_code="200") == 1.0


def test_the_tenant_label_when_opted_in(client: TestClient, monkeypatch) -> None:
    m = _fresh(monkeypatch, tenant_label=True)
    client.get("/health", headers={"X-Tenant-Id": "acme-bank"})
    client.get("/health")
    assert _requests(m, route="/health", status_code="200", tenant="acme-bank") == 1.0
    assert _requests(m, route="/health", status_code="200", tenant="") == 1.0


def test_client_supplied_tenants_cannot_mint_unbounded_series(client: TestClient, monkeypatch) -> None:
    m = _fresh(monkeypatch, tenant_label=True)
    for i in range(MAX_TENANT_LABEL_VALUES + 25):
        client.get("/health", headers={"X-Tenant-Id": f"t{i}"})
    tenants = {labels["tenant"] for labels in _all_request_labels(m)}
    assert len(tenants) == MAX_TENANT_LABEL_VALUES + 1
    assert _requests(m, route="/health", status_code="200", tenant=OTHER_TENANT) == 25.0


def test_no_metric_names_a_session(client: TestClient, monkeypatch) -> None:
    m = _fresh(monkeypatch, tenant_label=True)
    client.get("/health", headers={"X-Arango-Session": "a" * 43, "Authorization": "Bearer " + "b" * 43})
    for family in m.registry.collect():
        for sample in family.samples:
            assert not {"session", "session_id", "token"} & set(sample.labels)
            assert not any(v.startswith(("a" * 10, "b" * 10)) for v in sample.labels.values())


def test_active_sessions_is_read_when_scraped(monkeypatch) -> None:
    m = _fresh(monkeypatch)
    before = m.registry.get_sample_value(f"{NS}_active_sessions")
    monkeypatch.setitem(_sessions, "metrics-test-token", object())  # type: ignore[arg-type]
    assert m.registry.get_sample_value(f"{NS}_active_sessions") == (before or 0) + 1


def test_build_info_names_the_release(monkeypatch) -> None:
    m = _fresh(monkeypatch)
    [sample] = [
        s for family in m.registry.collect() if family.name == f"{NS}_build_info" for s in family.samples
    ]
    assert sample.value == 1.0
    assert sample.labels["version"] == __version__
    assert sample.labels["git_sha"] == "unknown"


def test_a_request_that_raises_counts_as_500(monkeypatch, temp_routes) -> None:
    m = _fresh(monkeypatch)

    @app.get("/__metrics_test_boom")
    def _boom() -> None:
        raise RuntimeError("boom")

    temp_routes.append("/__metrics_test_boom")
    response = TestClient(app, raise_server_exceptions=False).get("/__metrics_test_boom")
    assert response.status_code == 500
    assert _requests(m, route="/__metrics_test_boom", status_code="500") == 1.0


def test_a_request_the_control_plane_gate_refuses_is_counted(monkeypatch, temp_routes) -> None:
    """The metrics middleware is outermost, so refusals show in the error rate."""
    m = _fresh(monkeypatch)

    @app.get("/__metrics_test_unclassified")
    def _unclassified() -> dict[str, str]:
        return {}

    temp_routes.append("/__metrics_test_unclassified")
    monkeypatch.setenv("CONTROL_PLANE_URL", "http://control-plane.invalid")
    response = TestClient(app).get("/__metrics_test_unclassified")
    assert response.status_code == 403
    assert _requests(m, route="unmatched", status_code="403") == 1.0


# ---------------------------------------------------------------------------
# The listener
# ---------------------------------------------------------------------------


def test_the_api_port_does_not_serve_metrics(client: TestClient) -> None:
    response = client.get("/metrics")
    assert f"{NS}_requests_total" not in response.text


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_the_listener_serves_metrics_once_per_process(monkeypatch) -> None:
    monkeypatch.setattr(metrics, "_server_started", False)
    port = _free_port()
    monkeypatch.setenv("METRICS_PORT", str(port))
    monkeypatch.delenv("METRICS_ENABLED", raising=False)
    assert start_metrics_server() is True
    assert start_metrics_server() is True, "a second start is a no-op"
    body = urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=5).read().decode()
    assert f"{NS}_build_info" in body


def test_a_busy_port_does_not_stop_the_service(monkeypatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setattr(metrics, "_server_started", False)
    with socket.socket() as busy:
        busy.bind(("0.0.0.0", 0))
        busy.listen()
        monkeypatch.setenv("METRICS_PORT", str(busy.getsockname()[1]))
        with caplog.at_level(logging.WARNING, logger="arango_sparql.service.metrics"):
            assert start_metrics_server() is False
    assert any("metrics listener not started" in r.getMessage() for r in caplog.records)


def test_disabled_metrics_open_no_listener(monkeypatch) -> None:
    monkeypatch.setattr(metrics, "_server_started", False)
    monkeypatch.setenv("METRICS_ENABLED", "false")
    assert start_metrics_server() is False
