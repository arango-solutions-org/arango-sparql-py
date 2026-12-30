"""``GET /sample-queries`` (PRD §10.7): the offered queries are ones this request may run."""

from __future__ import annotations

from typing import Any

import pytest
from arango.exceptions import AQLQueryExecuteError
from fastapi.testclient import TestClient

from arango_sparql.service import _sessions
from arango_sparql.service.routes import schema as _schema
from arango_sparql.translate.mapping import MappingBundle, mapping_from_wire_dict
from tests.helpers.fake_arango import server_error

from .conftest import set_aql_rows

ONTOLOGY = """
@prefix : <http://ex.org/> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix phys: <http://arangodb.com/schema/physical#> .
:Ticket a owl:Class ; phys:collectionName "secret_tickets" .
:Site   a owl:Class ; phys:collectionName "secret_sites" .
:Region a owl:Class ; phys:collectionName "secret_regions" .
:name   a owl:DatatypeProperty .
:atSite a owl:ObjectProperty ; phys:edgeCollectionName "at_site" ; rdfs:domain :Ticket ; rdfs:range :Site .
:inRegion a owl:ObjectProperty ; phys:edgeCollectionName "in_region" ; rdfs:domain :Site ; rdfs:range :Region .
"""


def _analysis(*, tenants: bool = False) -> MappingBundle:
    entities: dict[str, Any] = {
        cls: {"style": "COLLECTION", "collectionName": f"secret_{cls.lower()}s", "properties": {"name": {}}}
        for cls in ("Ticket", "Site", "Region")
    }
    if tenants:
        for entity in entities.values():
            entity["tenantScope"] = {
                "role": "tenant_scoped",
                "tenantEntity": "Org",
                "tenantField": "org_id",
            }
    relationships = {
        "atSite": {"style": "DEDICATED_COLLECTION", "edgeCollectionName": "at_site"},
        "inRegion": {"style": "DEDICATED_COLLECTION", "edgeCollectionName": "in_region"},
    }
    return mapping_from_wire_dict(
        {
            "conceptualSchema": {
                "entities": [{"name": c, "properties": [{"name": "name"}]} for c in entities],
                "relationships": [
                    {"type": "atSite", "fromEntity": "Ticket", "toEntity": "Site"},
                    {"type": "inRegion", "fromEntity": "Site", "toEntity": "Region"},
                ],
            },
            "physicalMapping": {"entities": entities, "relationships": relationships},
            "owl_turtle": ONTOLOGY,
            "source": {"kind": "analyzer"},
        }
    )


@pytest.fixture
def token(session_token: str, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.delenv("ARANGO_SPARQL_DEFAULT_TENANT", raising=False)
    _schema._resolve_schema_cache().put("test_db", _analysis())
    set_aql_rows(session_token, [{"item": 1}])
    return session_token


def _get(client: TestClient, token: str, **headers: str) -> dict[str, Any]:
    r = client.get("/sample-queries", headers={"X-Arango-Session": token, **headers})
    assert r.status_code == 200, r.text
    return r.json()


def test_every_sample_is_accepted_by_translate(client: TestClient, token: str) -> None:
    body = _get(client, token)
    assert body["status"] == "ready"
    assert [q["id"] for q in body["queries"]] == [
        "list", "count", "filter", "link", "optional", "link-count", "two-links",
    ]  # fmt: skip
    for query in body["queries"]:
        r = client.post(
            "/translate",
            json={"sparql": query["sparql"], "ontology_ttl": ONTOLOGY},
            headers={"X-Arango-Session": token},
        )
        assert r.status_code == 200, (query["id"], r.text)


def test_only_the_names_of_the_ontology_are_sent(client: TestClient, token: str) -> None:
    assert "secret_" not in str(_get(client, token)["queries"])


def test_only_two_relationships_in_a_row_are_run_for_a_second(client: TestClient, token: str) -> None:
    _get(client, token)
    [(aql, bind_vars, kwargs)] = _sessions[token].db.aql.calls
    assert kwargs["max_runtime"] == 1.0
    assert {"at_site", "in_region"} <= set(bind_vars.values())


@pytest.mark.parametrize("why", ["no rows", "refused by the database", "stopped at the limit"])
def test_two_relationships_that_do_not_answer_are_not_offered(
    client: TestClient, token: str, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    set_aql_rows(token, [])
    if why != "no rows":
        code, num = (410, 1500) if why.startswith("stopped") else (404, 1203)

        def fail(*_: Any, **__: Any) -> Any:
            raise server_error(AQLQueryExecuteError, code, num, "secret_sites is not there")

        monkeypatch.setattr(_sessions[token].db.aql, "execute", fail)
    ids = [q["id"] for q in _get(client, token)["queries"]]
    assert "two-links" not in ids and "link" in ids


def test_a_database_not_analysed_yet_is_pending(
    client: TestClient, session_token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from arango_sparql.service.routes import examples

    monkeypatch.setattr(examples, "_session_schema", lambda *a, **k: (None, False, True))
    assert _get(client, session_token) == {"status": "pending", "queries": []}


def test_a_database_of_tenants_is_tried_within_the_tenant(client: TestClient, token: str) -> None:
    _schema._resolve_schema_cache().put("test_db", _analysis(tenants=True))
    assert _get(client, token, **{"X-Tenant-Id": "acme"})["queries"]
    [(aql, bind_vars, _)] = _sessions[token].db.aql.calls
    assert "acme" in bind_vars.values()
    assert "org_id" in aql or "org_id" in bind_vars.values()


def test_a_session_is_needed(client: TestClient) -> None:
    assert client.get("/sample-queries").status_code == 401
