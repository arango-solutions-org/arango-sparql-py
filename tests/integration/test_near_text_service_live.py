"""Vector search by text through the service, on a real ArangoDB (PRD §6.9.4).

The client connects and asks. The service finds the vector index by analysing
the database, takes from ``EMBEDDING_SPACES`` which text the vectors are of, and
has a provider on localhost embed the question.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterator
from typing import Any, NamedTuple

import pytest
from fastapi.testclient import TestClient
from rdflib import Graph, URIRef

from arango_sparql.schema import analyzer_available
from arango_sparql.service.protocol.service_description import SD_NAMESPACE
from tests.helpers import field_service as fs
from tests.helpers.embedding_server import EmbeddingServer, embedding_server
from tests.integration.conftest import (
    DEFAULT_ARANGO_PASSWORD,
    DEFAULT_ARANGO_USER,
    DEFAULT_VECTOR_URL,
    VECTOR_URL_ENV,
    vector_database,
)
from tests.integration.test_search_service_live import _analysed

pytestmark = pytest.mark.integration

DATA = fs.field_service()
FRUSTRATED = "the customer is frustrated"
QUESTIONS = [q for q in fs.questions() if q["needs"] == ["vector"]]


class Connected(NamedTuple):
    client: TestClient
    db: Any
    headers: dict[str, str]
    layout: fs.Layout
    owl: str
    provider: EmbeddingServer

    def ask(self, route: str, sparql: str, *, ontology: str | None = None, **headers: str) -> Any:
        body = {"sparql": fs.PREFIXES + sparql, "ontology_ttl": ontology or fs.ontology(self.layout)}
        return self.client.post(route, json=body, headers={**self.headers, **headers})


@pytest.fixture(scope="module", params=fs.LAYOUTS, ids=str)
def connected(request: pytest.FixtureRequest) -> Iterator[Connected]:
    if not analyzer_available():
        pytest.skip("arangodb-schema-analyzer not installed")
    from arango_sparql.service import app

    layout: fs.Layout = request.param
    name = f"sparql_near_service_{layout.name}"
    ticket = "Ticket" if layout.labelled else "FieldServiceTicket"
    spaces = {"axes-v1": {"model": "axes", "texts": {name: {f"{ticket}.body": "bodyEmbedding"}}}}
    with (
        vector_database(name) as db,
        embedding_server(DATA.query_embeddings.__getitem__) as provider,
        pytest.MonkeyPatch.context() as env,
    ):
        fs.load(db, DATA, layout, vector_lists=1)
        env.setenv("EMBEDDING_ENABLED", "true")
        env.setenv("EMBEDDING_BASE_URL", provider.url)
        env.setenv("EMBEDDING_SPACES", json.dumps(spaces))
        client = TestClient(app)
        login = {"username": DEFAULT_ARANGO_USER, "password": DEFAULT_ARANGO_PASSWORD}
        url = os.getenv(VECTOR_URL_ENV) or DEFAULT_VECTOR_URL
        r = client.post("/connect", json={"url": url, "database": name, **login})
        assert r.status_code == 200, r.text
        headers = {"X-Arango-Session": r.json()["token"]}
        yield Connected(client, db, headers, layout, _analysed(client, headers), provider)


def _keys(values: Any) -> list[str]:
    return [str(v).removeprefix(fs.EX) for v in values]


@pytest.mark.parametrize("question", QUESTIONS, ids=lambda q: q["id"])
def test_execute_answers_the_vector_questions(connected: Connected, question: dict[str, Any]) -> None:
    r = connected.ask("/execute", question["sparql"])
    assert r.status_code == 200, r.text
    found = _keys(row["x"] for row in r.json()["bindings"])
    assert (found if question.get("ordered") else sorted(found)) == question["answer"]
    assert "W_SEARCH_APPROXIMATE" in [w["code"] for w in r.json()["warnings"]]


def test_sparql_answers_in_the_analysis_own_names(connected: Connected) -> None:
    [question] = [q for q in QUESTIONS if q["id"] == "V1"]
    (namespace,) = re.findall(r"^@prefix : <([^>]+)>", connected.owl, flags=re.MULTILINE)
    ticket = "Ticket" if connected.layout.labelled else "FieldServiceTicket"
    sparql = (fs.PREFIXES + question["sparql"]).replace(fs.EX, namespace).replace(":Ticket", f":{ticket}")
    r = connected.client.get(
        "/sparql",
        params={"query": sparql},
        headers={**connected.headers, "Accept": "application/sparql-results+json"},
    )
    assert r.status_code == 200, r.text
    assert _keys(row["x"]["value"] for row in r.json()["results"]["bindings"]) == question["answer"]
    assert "W_SEARCH_APPROXIMATE" in r.headers["Warning"]


def test_the_provider_learns_the_text_alone(connected: Connected) -> None:
    connected.ask("/translate", f'SELECT ?x WHERE {{ ?x a :Ticket ; fn:nearText (:body "{FRUSTRATED}" 4) }}')
    assert set(connected.provider.texts) == {FRUSTRATED}
    assert {frozenset(r) for r in connected.provider.requests} == {
        frozenset({"model", "input", "path", "authorization"})
    }


def test_the_service_description_lists_both_searches(connected: Connected) -> None:
    r = connected.client.get("/sparql", headers=connected.headers)
    listed = (
        Graph().parse(data=r.text, format="turtle").objects(None, URIRef(SD_NAMESPACE + "propertyFeature"))
    )
    assert {str(iri) for iri in listed} == {f"urn:arango-sparql:fn#{n}" for n in ("matchesText", "nearText")}


def test_k_counts_only_the_tenants_own_nearest(connected: Connected) -> None:
    """The nearest ticket is another tenant's, and does not use up ``k``."""
    nearest = 'SELECT ?x WHERE { ?x a :Ticket ; fn:nearText (:body "' + FRUSTRATED + '" 1) }'
    scoped = fs.ontology(connected.layout) + ':Ticket phys:tenantField "org" ; phys:tenantEntity "Org" .\n'
    connected.db.aql.execute(
        "FOR d IN @@c UPDATE d WITH { org: d._key == 't16' ? 'globex' : 'acme' } IN @@c",
        bind_vars={"@c": connected.layout.classes["Ticket"]},
    )
    answers = {}
    for tenant in ("acme", "globex"):
        r = connected.ask("/execute", nearest, ontology=scoped, **{"X-Tenant-Id": tenant})
        assert r.status_code == 200, r.text
        answers[tenant] = _keys(row["x"] for row in r.json()["bindings"])
    assert answers == {"acme": ["t17"], "globex": ["t16"]}
