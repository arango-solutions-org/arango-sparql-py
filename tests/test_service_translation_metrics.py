"""``translate_aql_size_bytes`` and ``warnings_total`` on the query routes (PRD §9.5).

The other metrics are asserted beside the routes that record them: requests and
errors in ``tests/test_service_metrics.py``, the NL routes in
``tests/test_service_nl_routes.py``, ``/sparql`` in
``tests/sparql_protocol/test_metrics.py``, the schema routes in
``tests/service/test_schema_metrics.py``.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient

from arango_sparql.service import metrics
from arango_sparql.service.metrics import ServiceMetrics
from tests.test_service_sparql_routes import (  # noqa: F401 — pytest fixtures
    _connect_session,
    _FakeArangoClient,
    _isolate_sessions,
    _seed_fake_db_rows,
    client,
    fake_client_factory,
)

# Imported fixtures are requested by name.
# ruff: noqa: F811

NS = "arango_sparql"
TTL = """
@prefix : <http://example.org/> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix phys: <https://arango.solutions/phys#> .
:Person a owl:Class ; phys:collectionName "Person" .
"""
# :unmapped is no property of the ontology: one schema warning.
QUERY = "PREFIX : <http://example.org/> SELECT ?n WHERE { ?p a :Person ; :unmapped ?n }"
UNMAPPED = "W_SCHEMA_UNMAPPED_IRI"
TRUNCATED = "W_RESULT_TRUNCATED"


@pytest.fixture
def fresh(monkeypatch: pytest.MonkeyPatch) -> ServiceMetrics:
    m = ServiceMetrics(namespace=NS, tenant_label=False)
    monkeypatch.setattr(metrics, "METRICS", m)
    return m


def _warnings(m: ServiceMetrics) -> dict[str, float]:
    return {
        s.labels["code"]: s.value
        for family in m.registry.collect()
        if family.name == f"{NS}_warnings"
        for s in family.samples
        if s.name.endswith("_total")
    }


def _sizes(m: ServiceMetrics) -> dict[str, tuple[float, float]]:
    """``feature_set`` → (translations, total bytes)."""
    name = f"{NS}_translate_aql_size_bytes"
    value = m.registry.get_sample_value
    sets = {
        s.labels["feature_set"]
        for family in m.registry.collect()
        if family.name == name
        for s in family.samples
    }
    return {
        f: (value(f"{name}_count", {"feature_set": f}) or 0, value(f"{name}_sum", {"feature_set": f}) or 0)
        for f in sets
    }


def test_translate_observes_its_aql_and_warnings(client: TestClient, fresh: ServiceMetrics) -> None:
    body = client.post("/translate", json={"sparql": QUERY, "ontology_ttl": TTL}).json()
    assert [w["code"] for w in body["warnings"]] == [UNMAPPED]
    assert [w["code"] for w in body["schema_warnings"]] == [UNMAPPED]
    assert _sizes(fresh) == {"BGP": (1.0, float(len(body["aql"].encode())))}
    assert _warnings(fresh) == {UNMAPPED: 1.0}, "in both lists, but emitted once"


def test_a_query_with_none_of_the_features(client: TestClient, fresh: ServiceMetrics) -> None:
    resp = client.post("/translate", json={"sparql": "SELECT * { VALUES ?x { 1 } }", "ontology_ttl": TTL})
    assert resp.status_code == 200, resp.text
    assert set(_sizes(fresh)) == {"none"}


def test_a_refused_query_is_not_a_translation(client: TestClient, fresh: ServiceMetrics) -> None:
    resp = client.post("/translate", json={"sparql": "SELECT WHERE {", "ontology_ttl": TTL})
    assert resp.status_code == 422
    assert _sizes(fresh) == {}
    assert _warnings(fresh) == {}


@pytest.mark.parametrize(
    ("route", "expected"),
    [
        ("/execute", {UNMAPPED: 1.0, TRUNCATED: 1.0}),
        ("/profile", {UNMAPPED: 1.0, TRUNCATED: 1.0}),
        ("/explain", {UNMAPPED: 1.0}),  # runs nothing, so truncates nothing
        ("/execute-aql", {TRUNCATED: 1.0}),  # translates nothing
    ],
)
def test_each_database_route(
    client: TestClient,
    fake_client_factory: type[_FakeArangoClient],
    monkeypatch: pytest.MonkeyPatch,
    fresh: ServiceMetrics,
    route: str,
    expected: dict[str, float],
) -> None:
    monkeypatch.setattr("arango_sparql.service.routes.sparql._MAX_RESULT_DOCS", 2)
    # No analyzed schema is merged in, so the ontology above is the whole mapping.
    monkeypatch.setattr("arango_sparql.service.routes.sparql._analyzer_bundle_for_session", lambda s: None)
    _seed_fake_db_rows(monkeypatch, fake_client_factory, [{"n": i} for i in range(5)])
    token = _connect_session(client)
    payload: dict[str, Any] = (
        {"aql": "RETURN 1"} if route == "/execute-aql" else {"sparql": QUERY, "ontology_ttl": TTL}
    )
    resp = client.post(route, json=payload, headers={"X-Arango-Session": token})
    assert resp.status_code == 200, resp.text
    assert _warnings(fresh) == expected
    assert {f: n for f, (n, _) in _sizes(fresh).items()} == ({} if route == "/execute-aql" else {"BGP": 1.0})


@pytest.mark.parametrize(
    ("warning", "expected"),
    [
        ({"code": "W_ANYTHING_9"}, {"W_ANYTHING_9": 1.0}),
        ({"code": "ANALYZER_NOTE"}, {"ANALYZER_NOTE": 1.0}),
        ({"code": "ANALYZER_NOTE", "severity": "info"}, {}),
        ({"code": "not a code"}, {"other": 1.0}),
        ({"code": "W_" + "X" * 80}, {"other": 1.0}),
        ({"message": "no code"}, {"other": 1.0}),
        ("a bare string", {}),
    ],
)
def test_only_a_stable_code_becomes_a_label(
    fresh: ServiceMetrics, warning: Any, expected: dict[str, float]
) -> None:
    fresh.observe_warnings([warning])
    assert _warnings(fresh) == expected
