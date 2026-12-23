"""``schema_acquisitions_total``, ``schema_cache_size`` and analysis warnings (PRD §9.5)."""

from __future__ import annotations

import dataclasses
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient

from arango_sparql.schema.acquire import W_SCHEMA_HEURISTIC_FALLBACK
from arango_sparql.service import _sessions, metrics, schema_warm
from arango_sparql.service.metrics import SCHEMA_OUTCOMES, ServiceMetrics
from arango_sparql.service.routes import schema as schema_route_mod
from arango_sparql.translate.mapping import MappingBundle, MappingError
from tests.test_service_schema_routes import _bundle_pg

NS = "arango_sparql"


@pytest.fixture
def fresh(monkeypatch: pytest.MonkeyPatch) -> ServiceMetrics:
    m = ServiceMetrics(namespace=NS, tenant_label=False)
    monkeypatch.setattr(metrics, "METRICS", m)
    return m


def _outcomes(m: ServiceMetrics) -> dict[str, float]:
    values = {
        o: m.registry.get_sample_value(f"{NS}_schema_acquisitions_total", {"outcome": o})
        for o in SCHEMA_OUTCOMES
    }
    assert None not in values.values(), "every outcome is exported before it happens"
    return {o: v for o, v in values.items() if v}


def _warning(m: ServiceMetrics, code: str) -> float | None:
    return m.registry.get_sample_value(f"{NS}_warnings_total", {"code": code})


def _with_warnings(*codes: str) -> MappingBundle:
    bundle = _bundle_pg()
    warnings = [{"code": c, "message": "x"} for c in codes]
    return dataclasses.replace(bundle, metadata={**bundle.metadata, "warnings": warnings})


def _introspect(client: TestClient, token: str, query: str = "") -> Any:
    return client.get(f"/schema/introspect{query}", headers={"X-Arango-Session": token})


def test_an_analysis_then_a_cache_hit(
    client: TestClient, session_token: str, stub_acquire: dict[str, Any], fresh: ServiceMetrics
) -> None:
    stub_acquire["bundle"] = _with_warnings("W_ANALYZER_ADVISORY")
    assert _introspect(client, session_token).status_code == 200
    assert _outcomes(fresh) == {"miss": 1.0}
    for _ in range(3):
        assert _introspect(client, session_token).json()["warnings"]
    assert _outcomes(fresh) == {"miss": 1.0, "hit": 3.0}
    assert _warning(fresh, "W_ANALYZER_ADVISORY") == 1.0, "emitted by the analysis, not by each response"


def test_polling_a_running_analysis_counts_nothing(
    client: TestClient,
    session_token: str,
    stub_acquire: dict[str, Any],
    fresh: ServiceMetrics,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pending: list[Callable[[], None]] = []
    monkeypatch.setattr(schema_warm, "_start_thread", lambda target, name: pending.append(target))
    for _ in range(3):
        assert _introspect(client, session_token).json()["status"] == "pending"
    assert _outcomes(fresh) == {}
    assert _warning(fresh, "SCHEMA_PENDING") is None
    pending.pop()()
    assert _outcomes(fresh) == {"miss": 1.0}


def test_an_expired_schema_is_a_hit_and_its_refresh_an_analysis(
    client: TestClient,
    session_token: str,
    stub_acquire: dict[str, Any],
    fresh: ServiceMetrics,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pending: list[Callable[[], None]] = []
    monkeypatch.setattr(schema_warm, "_start_thread", lambda target, name: pending.append(target))
    old = datetime.now(UTC) - timedelta(days=2)
    schema_route_mod._resolve_schema_cache().put("test_db", _bundle_pg(), now=old)
    assert _introspect(client, session_token).json()["cache_hit"] is True
    assert _outcomes(fresh) == {"hit": 1.0}
    pending.pop()()
    assert _outcomes(fresh) == {"hit": 1.0, "miss": 1.0}


def test_a_failed_analysis(
    client: TestClient, session_token: str, stub_acquire: dict[str, Any], fresh: ServiceMetrics
) -> None:
    stub_acquire["raise_exc"] = MappingError("bad bundle")
    assert _introspect(client, session_token).status_code == 422
    assert _outcomes(fresh) == {"fail": 1.0}


def test_the_heuristic_is_a_fallback_only_when_nobody_asked_for_it(
    client: TestClient, session_token: str, stub_acquire: dict[str, Any], fresh: ServiceMetrics
) -> None:
    stub_acquire["bundle"] = _with_warnings(W_SCHEMA_HEURISTIC_FALLBACK)
    assert _introspect(client, session_token).status_code == 200
    assert _outcomes(fresh) == {"fallback_heuristic": 1.0}
    assert _introspect(client, session_token, "?strategy=heuristic&force=true").status_code == 200
    assert _outcomes(fresh) == {"fallback_heuristic": 1.0, "miss": 1.0}


def test_a_project_mapping_is_no_acquisition(
    client: TestClient, session_token: str, stub_acquire: dict[str, Any], fresh: ServiceMetrics
) -> None:
    _sessions[session_token].project_mapping = _bundle_pg()
    assert _introspect(client, session_token).status_code == 200
    assert _outcomes(fresh) == {}


def test_the_cache_size_is_read_when_scraped() -> None:
    """On the process's own registry, whose gauge is bound to the route layer's cache."""

    def size() -> float | None:
        m = metrics.METRICS
        return m.registry.get_sample_value(f"{m.namespace}_schema_cache_size", {"tier": metrics.L1_TIER})

    schema_route_mod._reset_cache()
    assert size() == 0.0
    schema_route_mod._resolve_schema_cache().put("a", _bundle_pg())
    schema_route_mod._resolve_schema_cache().put("b", _bundle_pg())
    assert size() == 2.0
    schema_route_mod._reset_cache()
    assert size() == 0.0
