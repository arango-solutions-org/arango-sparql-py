"""``/sparql`` counts its translations and truncated results (PRD §9.5)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from arango_sparql.service import metrics
from arango_sparql.service.metrics import ServiceMetrics
from arango_sparql.service.routes import protocol

from .conftest import SELECT_QUERY, set_aql_rows


def test_a_protocol_query_is_counted(
    client: TestClient, session_token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    fresh = ServiceMetrics(namespace="svc", tenant_label=False)
    monkeypatch.setattr(metrics, "METRICS", fresh)
    monkeypatch.setattr(protocol, "_MAX_RESULT_DOCS", 1)
    set_aql_rows(session_token, [{"x": "http://ex.org/1"}, {"x": "http://ex.org/2"}])
    resp = client.get("/sparql", params={"query": SELECT_QUERY}, headers={"X-Arango-Session": session_token})
    assert resp.status_code == 200, resp.text
    value = fresh.registry.get_sample_value
    assert value("svc_translate_aql_size_bytes_count", {"feature_set": "BGP"}) == 1.0
    assert value("svc_warnings_total", {"code": "W_RESULT_TRUNCATED"}) == 1.0
    assert value("svc_schema_acquisitions_total", {"outcome": "hit"}) == 1.0
