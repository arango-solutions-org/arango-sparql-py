"""Text search through the service, on a real ArangoDB (PRD §6.9.4).

The client only connects and asks: the service analyses the field service
database, finds its view, and answers the text questions with it. A query over
``/translate``, ``/execute`` and ``/sparql`` is the same AQL.
"""

from __future__ import annotations

import re
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, NamedTuple

import pytest
from fastapi.testclient import TestClient
from rdflib import Graph, URIRef

from arango_sparql.schema import analyzer_available
from arango_sparql.service.protocol.service_description import SD_NAMESPACE
from tests.helpers import cli
from tests.helpers import field_service as fs
from tests.integration.conftest import (
    DEFAULT_ARANGO_PASSWORD,
    DEFAULT_ARANGO_URL,
    DEFAULT_ARANGO_USER,
    arangodb_reachable,
    integration_enabled,
    refuse_remote_target,
    try_boot_arangodb_via_compose,
)

pytestmark = pytest.mark.integration

DATA = fs.field_service()
_DB = "sparql_search_service"
#: Every text question. T6 is refused; the library calls that ``E_PREDICATE``.
QUESTIONS = fs.questions(needs=["text"])


class Connected(NamedTuple):
    client: TestClient
    db: Any
    headers: dict[str, str]
    layout: fs.Layout
    owl: str
    """The ontology the analysis wrote, which ``/sparql`` translates with."""

    def post(self, route: str, sparql: str, *, ontology: str, **headers: str) -> Any:
        body = {"sparql": sparql, "ontology_ttl": ontology}
        return self.client.post(route, json=body, headers={**self.headers, **headers})


def _analysed(client: TestClient, headers: dict[str, str]) -> str:
    """Wait for the background analysis ``/connect`` started."""
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        r = client.get("/schema/introspect", params={"include_owl": True}, headers=headers)
        assert r.status_code == 200, r.text
        if r.json()["status"] == "ready":
            return str(r.json()["mapping"]["owlTurtle"])
        time.sleep(0.3)
    raise TimeoutError("the schema analysis did not finish in 90 s")


@pytest.fixture(scope="module", params=fs.LAYOUTS, ids=str)
def connected(request: pytest.FixtureRequest) -> Iterator[Connected]:
    if not integration_enabled():
        pytest.skip("set RUN_INTEGRATION=1 to enable integration tests")
    if not analyzer_available():
        pytest.skip("arangodb-schema-analyzer not installed")
    if not arangodb_reachable() and not try_boot_arangodb_via_compose():
        pytest.skip(f"ArangoDB at {DEFAULT_ARANGO_URL} is unreachable and could not be booted")
    from arango import ArangoClient

    from arango_sparql.service import app

    refuse_remote_target(DEFAULT_ARANGO_URL)
    layout: fs.Layout = request.param
    name = f"{_DB}_{layout.name}"
    login = {"username": DEFAULT_ARANGO_USER, "password": DEFAULT_ARANGO_PASSWORD}
    server = ArangoClient(hosts=DEFAULT_ARANGO_URL)
    system = server.db("_system", **login)
    system.delete_database(name, ignore_missing=True)
    system.create_database(name)
    try:
        db = server.db(name, **login)
        fs.load(db, DATA, layout)
        client = TestClient(app)
        r = client.post("/connect", json={"url": DEFAULT_ARANGO_URL, "database": name, **login})
        assert r.status_code == 200, r.text
        headers = {"X-Arango-Session": r.json()["token"]}
        yield Connected(client, db, headers, layout, _analysed(client, headers))
    finally:
        system.delete_database(name)


def _keys(values: Any) -> list[str]:
    return [str(v).removeprefix(fs.EX) for v in values]


@pytest.mark.parametrize("question", QUESTIONS, ids=lambda q: q["id"])
def test_execute_answers_the_text_questions(connected: Connected, question: dict[str, Any]) -> None:
    r = connected.post("/execute", fs.PREFIXES + question["sparql"], ontology=fs.ontology(connected.layout))
    if "refused" in question:
        assert (r.status_code, r.json()["detail"]["code"]) == (422, "E_SEARCH_INDEX_MISSING")
        return
    assert r.status_code == 200, r.text
    rows = r.json()["bindings"]
    if "counts" in question:
        assert {_keys([row["x"]])[0]: row["n"] for row in rows} == question["counts"]
        return
    found = _keys(row["x"] for row in rows)
    if question.get("ordered"):
        assert found == question["answer"]
    else:
        assert sorted(found) == sorted(question["answer"])


@pytest.mark.parametrize("question", [q for q in QUESTIONS if q["id"] in ("T1", "T2")], ids=lambda q: q["id"])
def test_sparql_translate_and_execute_agree(connected: Connected, question: dict[str, Any]) -> None:
    """Asked in the analysis' own names, which ``/sparql`` translates with."""
    (namespace,) = re.findall(r"^@prefix : <([^>]+)>", connected.owl, flags=re.MULTILINE)
    ticket = "Ticket" if connected.layout.labelled else "FieldServiceTicket"
    sparql = (fs.PREFIXES + question["sparql"]).replace(fs.EX, namespace).replace(":Ticket", f":{ticket}")
    translated = connected.post("/translate", sparql, ontology=connected.owl).json()
    executed = connected.post("/execute", sparql, ontology=connected.owl).json()
    assert translated["aql"].startswith("FOR doc1 IN @@") and " SEARCH " in translated["aql"]
    assert (executed["aql"], executed["bind_vars"]) == (translated["aql"], translated["bind_vars"])

    r = connected.client.get(
        "/sparql",
        params={"query": sparql},
        headers={**connected.headers, "Accept": "application/sparql-results+json"},
    )
    assert r.status_code == 200, r.text
    found = _keys(row["x"]["value"] for row in r.json()["results"]["bindings"])
    assert sorted(found) == sorted(question["answer"])
    assert sorted(_keys(row["x"] for row in executed["bindings"])) == sorted(found)


def test_the_command_line_finds_the_same_from_the_saved_schema(connected: Connected, tmp_path: Path) -> None:
    """Translated with no session, from the analysis alone; without its OWL,
    which ``/schema/introspect`` leaves out unless asked."""
    saved = connected.client.get("/schema/introspect", headers=connected.headers).json()
    ontology = tmp_path / "ontology.ttl"
    ontology.write_text(fs.ontology(connected.layout), encoding="utf-8")
    (question,) = [q for q in QUESTIONS if q["id"] == "T1"]
    sparql = fs.PREFIXES + question["sparql"]
    result = cli.translate(tmp_path, sparql, "--ontology", str(ontology), mapping=saved)
    assert result.exit_code == 0, result.output
    asked = connected.post("/execute", sparql, ontology=ontology.read_text(encoding="utf-8")).json()
    assert result.stdout == cli.printed(asked["aql"], asked["bind_vars"])
    assert sorted(_keys(row["x"] for row in asked["bindings"])) == sorted(question["answer"])


def test_the_service_description_lists_the_search(connected: Connected) -> None:
    r = connected.client.get("/sparql", headers=connected.headers)
    listed = (
        Graph().parse(data=r.text, format="turtle").objects(None, URIRef(SD_NAMESPACE + "propertyFeature"))
    )
    assert [str(iri) for iri in listed] == ["urn:arango-sparql:fn#matchesText"]


def test_a_limit_counts_only_the_tenants_own_matches(connected: Connected) -> None:
    """The best match belongs to another tenant, and does not use up the limit."""
    collection = connected.layout.classes["Ticket"]
    best = 'SELECT ?x ?s WHERE { ?x a :Ticket . (?x ?s) fn:matchesText (:body "renewal price" 1) }'
    scoped = fs.ontology(connected.layout) + ':Ticket phys:tenantField "org" ; phys:tenantEntity "Org" .\n'
    connected.db.aql.execute(
        "FOR d IN @@c UPDATE d WITH { org: d._key == 't08' ? 'globex' : 'acme' } IN @@c",
        bind_vars={"@c": collection},
    )
    connected.db.aql.execute(
        "FOR d IN @@v SEARCH true OPTIONS { waitForSync: true } LIMIT 1 RETURN 1",
        bind_vars={"@v": connected.layout.view},
    )
    answers = {}
    for tenant in ("acme", "globex"):
        r = connected.post("/execute", fs.PREFIXES + best, ontology=scoped, **{"X-Tenant-Id": tenant})
        assert r.status_code == 200, r.text
        answers[tenant] = _keys(row["x"] for row in r.json()["bindings"])
    assert answers == {"acme": ["t07"], "globex": ["t08"]}


def test_every_sample_query_has_rows(connected: Connected) -> None:
    """``GET /sample-queries`` (PRD §10.7), on the same analysed databases."""
    r = connected.client.get("/sample-queries", headers=connected.headers)
    assert r.status_code == 200, r.text
    samples = {q["id"]: q["sparql"] for q in r.json()["queries"]}
    assert {"list", "count", "link", "optional", "link-count"} <= set(samples)
    for name, sparql in samples.items():
        answer = connected.post("/execute", sparql, ontology=connected.owl)
        assert answer.status_code == 200, (name, answer.text)
        assert answer.json()["bindings"], f"{name} found nothing:\n{sparql}"
