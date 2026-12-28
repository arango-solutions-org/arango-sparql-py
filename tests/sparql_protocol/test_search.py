"""``fn:matchesText`` through the service (PRD §6.9.4, WP-EXT-SERVICE).

Every route answers it from the session's schema alone, with the same AQL.
What that AQL finds is tested on ArangoDB, in
``tests/integration/test_search_service_live.py``.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient
from rdflib import Graph, URIRef

from arango_sparql.nl2sparql.client import LLMResponse, ScriptedLLMClient
from arango_sparql.service import app
from arango_sparql.service.protocol.service_description import SD_NAMESPACE
from arango_sparql.service.routes import schema as _schema
from arango_sparql.service.routes.nl import _llm_client_factory
from arango_sparql.service.search import MATCHES_TEXT
from arango_sparql.translate.mapping import MappingBundle, mapping_from_wire_dict

from .conftest import _FakeAql, set_aql_rows
from .test_tenant import _last_call

ONTOLOGY = """
@prefix : <http://ex.org/> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix phys: <http://arangodb.com/schema/physical#> .
:Ticket a owl:Class ; phys:collectionName "tickets" .
:Site   a owl:Class ; phys:collectionName "sites" .
:body   a owl:DatatypeProperty ; phys:attributeName "text_body" .
:name   a owl:DatatypeProperty .
:atSite a owl:ObjectProperty ; phys:edgeCollectionName "at_site" .
"""
PREFIXES = "PREFIX : <http://ex.org/>\nPREFIX fn: <urn:arango-sparql:fn#>\n"
SEARCH = PREFIXES + 'SELECT ?t ?s WHERE { ?t a :Ticket . (?t ?s) fn:matchesText (:body "late" 5) }'
NO_INDEX = PREFIXES + 'SELECT ?x WHERE { ?x a :Site ; fn:matchesText (:name "north") }'
NARROWED = PREFIXES + (
    'SELECT ?t WHERE { ?t a :Ticket ; :name "n" . (?t ?s) fn:matchesText (:body "late" 5) }'
)
RPC = ["/translate", "/explain", "/execute", "/profile", "/nl-translate", "/nl-explain", "/nl-execute"]


def _analysis(*, tenants: bool = False) -> MappingBundle:
    ticket: dict[str, Any] = {
        "style": "COLLECTION",
        "collectionName": "tickets",
        "properties": {"body": {"field": "text_body"}, "name": {}},
        "textIndexes": [{"view": "ticket_texts", "analyzer": "text_de", "fields": ["text_body"]}],
    }
    if tenants:
        ticket["tenantScope"] = {"role": "tenant_scoped", "tenantEntity": "Org", "tenantField": "org_id"}
    site = {"style": "COLLECTION", "collectionName": "sites", "properties": {"name": {}}}
    return mapping_from_wire_dict(
        {
            "physicalMapping": {"entities": {"Ticket": ticket, "Site": site}, "relationships": {}},
            "owl_turtle": ONTOLOGY,
            "source": {"kind": "analyzer"},
        }
    )


@pytest.fixture
def token(session_token: str, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.delenv("ARANGO_SPARQL_DEFAULT_TENANT", raising=False)
    _schema._resolve_schema_cache().put("test_db", _analysis())
    set_aql_rows(session_token, [])
    monkeypatch.setattr(_FakeAql, "explain", lambda self, q, bind_vars=None, **k: {}, raising=False)
    return session_token


@pytest.fixture
def llm():
    """Make the language model answer with a query; returns its scripted client."""

    def answer(sparql: str) -> ScriptedLLMClient:
        reply = LLMResponse(content=sparql, prompt_tokens=1, completion_tokens=1, total_tokens=2)
        scripted = ScriptedLLMClient([reply], latency_ms=0)
        app.dependency_overrides[_llm_client_factory] = lambda: scripted
        return scripted

    yield answer
    app.dependency_overrides.pop(_llm_client_factory, None)


def _post(client: TestClient, route: str, token: str | None, sparql: str, **headers: str) -> Any:
    asked = {"nl": "which tickets are late"} if route.startswith("/nl") else {"sparql": sparql}
    session = {"X-Arango-Session": token} if token else {}
    return client.post(route, json={**asked, "ontology_ttl": ONTOLOGY}, headers={**session, **headers})


def _get(client: TestClient, token: str, sparql: str, **headers: str) -> Any:
    return client.get("/sparql", params={"query": sparql}, headers={"X-Arango-Session": token, **headers})


def test_every_route_searches_through_the_analysed_view_with_the_same_aql(client, token, llm) -> None:
    llm(SEARCH)
    assert _get(client, token, SEARCH).status_code == 200
    aql, bind_vars = _last_call(token)
    assert aql.startswith("FOR doc1 IN @@c1_ticket_texts SEARCH ")
    assert "doc1.text_body" in aql
    assert {"ticket_texts", "text_de", "tickets", "late", 5} <= set(bind_vars.values())
    for route in RPC:
        r = _post(client, route, token, SEARCH)
        assert r.status_code == 200, (route, r.text)
        assert (r.json()["aql"], r.json()["bind_vars"]) == (aql, bind_vars), route


def test_the_tenant_restricts_a_search_before_its_limit_on_every_route(client, token, llm) -> None:
    _schema._resolve_schema_cache().put("test_db", _analysis(tenants=True))
    llm(SEARCH)
    acme = {"X-Tenant-Id": "acme"}
    assert _get(client, token, SEARCH, **acme).status_code == 200
    answers = [_last_call(token)]
    for route in RPC:
        body = _post(client, route, token, SEARCH, **acme).json()
        answers.append((body["aql"], body["bind_vars"]))
    for aql, bind_vars in answers:
        assert 0 < aql.index(".org_id ==") < aql.index("LIMIT")
        assert "acme" in bind_vars.values()


@pytest.mark.parametrize("route", [*RPC, "/sparql"])
def test_a_property_with_no_text_index_is_refused_by_name(client, token, llm, route) -> None:
    llm(NO_INDEX)
    if route == "/sparql":
        r = _get(client, token, NO_INDEX)
        code, message = r.json()["code"], r.json()["error"]
    else:
        r = _post(client, route, token, NO_INDEX)
        code, message = r.json()["detail"]["code"], r.json()["detail"]["error"]
    assert r.status_code == 422
    # The NL routes report every failed generation under one code (PRD §7.3).
    assert code == ("W_NL_TRANSLATION_FAILED" if route.startswith("/nl") else "E_SEARCH_INDEX_MISSING")
    for part in ("Site.name", "searchable here: Ticket.body", "ArangoSearch view"):
        assert part in message


def test_a_search_refusal_sends_the_language_model_no_physical_name(client, token, llm) -> None:
    scripted = llm(NO_INDEX)
    assert _post(client, "/nl-translate", token, "").status_code == 422
    assert len(scripted.calls) > 1  # the refusal went back for a repair
    (feedback,) = [m["content"] for m in scripted.calls[-1] if "no text index is known" in m["content"]][:1]
    for name in ("ticket_texts", "text_de", "text_body"):
        assert name not in feedback.split("no text index is known", 1)[1]


def test_nl_explain_of_a_given_query_reports_the_refusal_beside_the_explanation(client, token, llm) -> None:
    llm("It looks for sites.")
    body = {"sparql": NO_INDEX, "ontology_ttl": ONTOLOGY}
    r = client.post("/nl-explain", json=body, headers={"X-Arango-Session": token})
    assert (r.status_code, r.json()["aql"]) == (200, "")
    assert [w["code"] for w in r.json()["warnings"]] == ["E_SEARCH_INDEX_MISSING"]


def test_without_a_session_the_search_says_what_is_missing(client) -> None:
    r = _post(client, "/translate", None, SEARCH)
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "E_SEARCH_INDEX_MISSING"
    assert "Connect to the database" in r.json()["detail"]["error"]


def test_a_request_cannot_name_a_view_of_its_own(client, token) -> None:
    mapping = {
        "ttl": ONTOLOGY,
        "physicalMapping": {
            "entities": {
                "Site": {
                    "collectionName": "sites",
                    "properties": {"name": {}},
                    "textIndexes": [{"view": "mine", "analyzer": "text_en", "fields": ["name"]}],
                }
            }
        },
    }
    body = {"sparql": NO_INDEX, "mapping": mapping}
    r = client.post("/translate", json=body, headers={"X-Arango-Session": token})
    assert r.json()["detail"]["code"] == "E_SEARCH_INDEX_MISSING"


def test_a_limit_taken_first_is_reported_on_both_protocols(client, token) -> None:
    codes = [w["code"] for w in _post(client, "/execute", token, NARROWED).json()["warnings"]]
    assert "W_SEARCH_LIMIT_FIRST" in codes
    r = _get(client, token, NARROWED)
    assert r.headers["Warning"].startswith('299 - "W_SEARCH_LIMIT_FIRST ')
    assert "Warning" in r.headers["Access-Control-Expose-Headers"]
    assert "Warning" not in _get(client, token, SEARCH).headers


def test_every_warning_about_an_answer_fits_one_header(client, token, monkeypatch) -> None:
    from arango_sparql.service.routes import protocol

    monkeypatch.setattr(protocol, "_MAX_RESULT_DOCS", 1)
    set_aql_rows(token, [{"t": "a"}, {"t": "b"}])
    header = _get(client, token, NARROWED.replace(" WHERE ", " FROM :g WHERE ")).headers["Warning"]
    assert [part.split()[2] for part in header.split(", 2")] == [
        '"W_RESULT_TRUNCATED',
        '"W_DATASET_CLAUSE_IGNORED',
        '"W_SEARCH_LIMIT_FIRST',
    ]


@pytest.mark.parametrize("indexed", [True, False])
def test_the_service_description_lists_only_a_search_that_can_answer(client, token, indexed) -> None:
    bundle = _analysis()
    if not indexed:
        del bundle.physical_mapping["entities"]["Ticket"]["textIndexes"]
    _schema._resolve_schema_cache().put("test_db", bundle)
    r = client.get("/sparql", headers={"X-Arango-Session": token})
    listed = set(
        Graph().parse(data=r.text, format="turtle").objects(None, URIRef(SD_NAMESPACE + "propertyFeature"))
    )
    assert listed == ({URIRef(MATCHES_TEXT)} if indexed else set())


def test_a_projects_mapping_is_asked_with_its_own_indexes(monkeypatch) -> None:
    """Under a control plane the resolver is made on another branch."""
    from types import SimpleNamespace

    from arango_sparql.service.routes import protocol

    monkeypatch.setenv("CONTROL_PLANE_URL", "http://control-plane:8000/api")
    monkeypatch.setattr(protocol, "_schema_without_tenants", lambda session: _analysis())
    resolver = protocol._resolver_for_session(SimpleNamespace(project_mapping=None))  # type: ignore[arg-type]
    assert set(resolver.predicates) == {MATCHES_TEXT}
