"""Under a control plane the server decides which tenant's rows a query reads (PRD §8.7, #299).

Every user there reads with the deployment's own database credential, so the
row-level tenant filter (§6.5.1) may be all that separates one tenant's rows
from another's. Its value is the deployment's tenant, on every route that
translates, and a header naming another tenant is refused.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

from arango_sparql.nl2sparql.client import LLMResponse, ScriptedLLMClient
from arango_sparql.service import app
from arango_sparql.service.observability import _tenant_from_headers
from arango_sparql.service.routes.nl import _llm_client_factory
from tests.test_control_plane_mode import (  # noqa: F401 — pytest fixtures
    TENANT,
    _bearer,
    _FakeDb,
    client,
    governed,
)

# Imported fixtures are requested by name.
# ruff: noqa: F811

LIB = "https://library.example/onto#"
SCOPED = f"""
@prefix : <{LIB}> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix phys: <https://arango.solutions/phys#> .
:Member a owl:Class ; phys:collectionName "members" ; phys:tenantField "org" .
:fullName a owl:DatatypeProperty ; rdfs:domain :Member ; phys:attributeName "name" .
"""
QUERY = f"PREFIX : <{LIB}> SELECT ?n WHERE {{ ?m a :Member ; :fullName ?n }}"

TRANSLATES = ["/translate", "/explain", "/execute", "/profile", "/nl-translate", "/nl-explain", "/nl-execute"]


@pytest.fixture
def scoped(governed: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """A project whose members are tenant-scoped, a model that answers with
    :data:`QUERY`, and an ``explain`` on the fake database."""
    governed.mappings["library"] = SCOPED
    monkeypatch.delenv("ARANGO_SPARQL_ROW_TENANT", raising=False)
    monkeypatch.setenv("ARANGO_SPARQL_DEFAULT_TENANT", "from-the-default")
    monkeypatch.setattr(_FakeDb, "explain", lambda self, q, bind_vars=None, **k: {}, raising=False)
    answer = LLMResponse(content=QUERY, prompt_tokens=1, completion_tokens=1, total_tokens=2)
    llm = ScriptedLLMClient([answer, answer], latency_ms=0)
    app.dependency_overrides[_llm_client_factory] = lambda: llm
    yield governed
    app.dependency_overrides.pop(_llm_client_factory, None)


def _post(client: TestClient, route: str, **headers: str) -> Any:
    body = {"nl": "who are the members"} if route.startswith("/nl") else {"sparql": QUERY}
    return client.post(route, json=body, headers={**_bearer("tok-alice"), **headers})


def _tenant_bound(bind_vars: dict[str, Any]) -> list[Any]:
    return [v for k, v in bind_vars.items() if "tenant" in k]


@pytest.mark.parametrize("route", TRANSLATES)
def test_the_filter_takes_the_deployments_tenant(scoped, client, route) -> None:
    r = _post(client, route)
    assert r.status_code == 200, r.text
    assert ".org ==" in r.json()["aql"]
    assert _tenant_bound(r.json()["bind_vars"]) == [TENANT]


@pytest.mark.parametrize("route", TRANSLATES)
def test_a_header_naming_another_tenant_is_refused(scoped, client, route, monkeypatch) -> None:
    ran: list[Any] = []
    monkeypatch.setattr(_FakeDb, "execute", lambda self, *a, **k: ran.append(a) or iter([]))
    r = _post(client, route, **{"X-Tenant-Id": "globex"})
    assert r.status_code == 403, r.text
    assert r.json()["detail"]["code"] == "E_TENANT_MISMATCH"
    assert "globex" not in r.text and TENANT not in r.text
    assert ran == []


@pytest.mark.parametrize("sent", [TENANT, f" {TENANT} ", "", "  "])
def test_a_header_that_agrees_or_is_blank_changes_nothing(scoped, client, sent) -> None:
    r = _post(client, "/translate", **{"X-Tenant-Id": sent})
    assert r.status_code == 200, r.text
    assert _tenant_bound(r.json()["bind_vars"]) == [TENANT]


def test_every_copy_of_a_repeated_header_must_agree(scoped, client) -> None:
    headers = [*_bearer("tok-alice").items(), ("X-Tenant-Id", TENANT), ("X-Tenant-Id", "globex")]
    r = client.post("/translate", json={"sparql": QUERY}, headers=headers)
    assert r.status_code == 403, r.text


def test_the_protocol_endpoint(scoped, client, monkeypatch) -> None:
    ran: list[Any] = []
    monkeypatch.setattr(
        _FakeDb, "execute", lambda self, aql, bind_vars=None, **k: ran.append(bind_vars) or iter([])
    )
    r = client.get(
        "/sparql", params={"query": QUERY}, headers={**_bearer("tok-alice"), "X-Tenant-Id": "globex"}
    )
    assert r.status_code == 403, r.text
    assert r.json()["code"] == "E_TENANT_MISMATCH", "the protocol's flat error body"
    assert ran == []
    r = client.get("/sparql", params={"query": QUERY}, headers=_bearer("tok-alice"))
    assert r.status_code == 200, r.text
    assert _tenant_bound(ran[0]) == [TENANT]


def test_rows_may_carry_another_id_for_the_tenant(scoped, client, monkeypatch) -> None:
    monkeypatch.setenv("ARANGO_SPARQL_ROW_TENANT", "org-42")
    r = _post(client, "/translate")
    assert _tenant_bound(r.json()["bind_vars"]) == ["org-42"]
    assert _post(client, "/translate", **{"X-Tenant-Id": "org-42"}).status_code == 200
    assert _post(client, "/translate", **{"X-Tenant-Id": TENANT}).status_code == 403


def test_the_log_context_names_the_same_tenant(governed, monkeypatch) -> None:
    monkeypatch.delenv("ARANGO_SPARQL_ROW_TENANT", raising=False)
    assert _tenant_from_headers({b"x-tenant-id": b"globex"}) == TENANT


def test_without_a_control_plane_nl_queries_take_the_request_tenant(client, monkeypatch) -> None:
    """The NL routes passed no tenant, so they refused every tenant-scoped class."""
    monkeypatch.delenv("CONTROL_PLANE_URL", raising=False)
    answer = LLMResponse(content=QUERY, prompt_tokens=1, completion_tokens=1, total_tokens=2)
    llm = ScriptedLLMClient([answer], latency_ms=0)
    app.dependency_overrides[_llm_client_factory] = lambda: llm
    try:
        r = client.post(
            "/nl-translate",
            json={"nl": "who are the members", "ontology_ttl": SCOPED, "max_repairs": 0},
            headers={"X-Tenant-Id": "globex"},
        )
    finally:
        app.dependency_overrides.pop(_llm_client_factory, None)
    assert r.status_code == 200, r.text
    assert json.dumps("globex") in json.dumps(r.json()["bind_vars"])
