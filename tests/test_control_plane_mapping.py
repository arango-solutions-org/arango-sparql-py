"""Under a control plane a project's tenant-scoped mapping cannot be replaced (PRD §8.7, #299, T4).

A request may bring its own ontology. If the project's mapping keeps a class's
rows to one tenant, that ontology could map another class to the same
collection, without the filter: the project's mapping is used whatever the
request sends, and one that says anything else is refused.
"""

from __future__ import annotations

import types
from typing import Any

import pytest

from arango_sparql.service.mapping import _resolver_from_request
from arango_sparql.service.routes import schema as schema_routes
from arango_sparql.service.security import _sessions
from arango_sparql.translate.owl import turtle_to_mapping
from tests.test_control_plane_mode import (  # noqa: F401 — pytest fixtures
    LIBRARY_MAPPING,
    TENANT,
    _bearer,
    _FakeDb,
    client,
    governed,
)
from tests.test_control_plane_tenant import (  # noqa: F401 — pytest fixtures
    LIB,
    QUERY,
    SCOPED,
    TRANSLATES,
    _post,
    _tenant_bound,
    scoped,
)

# Imported fixtures are requested by name.
# ruff: noqa: F811

PREFIXES = f"""
@prefix : <{LIB}> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix phys: <https://arango.solutions/phys#> .
"""

#: Each reads the members collection without the project's tenant filter.
BYPASSES = {
    "another class on the same collection": (
        ':Zed a owl:Class ; phys:collectionName "members" .',
        f"PREFIX : <{LIB}> SELECT ?z WHERE {{ ?z a :Zed }}",
    ),
    "a class named as the collection": (
        ":members a owl:Class .",
        f"PREFIX : <{LIB}> SELECT ?z WHERE {{ ?z a :members }}",
    ),
    "another tenant field": (
        ':Member a owl:Class ; phys:collectionName "members" ; phys:tenantField "name" .',
        f"PREFIX : <{LIB}> SELECT ?m WHERE {{ ?m a :Member }}",
    ),
    "the project's mapping and one more class": (
        SCOPED + ':Zed a owl:Class ; phys:collectionName "members" .',
        f"PREFIX : <{LIB}> SELECT ?z WHERE {{ ?z a :Zed }}",
    ),
}


@pytest.fixture
def ran(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    queries: list[Any] = []
    monkeypatch.setattr(_FakeDb, "execute", lambda self, *a, **k: queries.append(a) or iter([]))
    return queries


def _with_ontology(client: Any, route: str, sparql: str, **body: Any) -> Any:
    asked = {"nl": "who are the members"} if route.startswith("/nl") else {"sparql": sparql}
    return client.post(route, json={**asked, **body}, headers=_bearer("tok-alice"))


@pytest.mark.parametrize("bypass", BYPASSES)
def test_an_ontology_that_adds_to_the_projects_is_refused(scoped, client, ran, bypass) -> None:
    turtle, sparql = BYPASSES[bypass]
    r = _with_ontology(client, "/execute", sparql, ontology_ttl=PREFIXES + turtle)
    assert r.status_code == 403, r.text
    assert r.json()["detail"]["code"] == "E_ONTOLOGY_NOT_PROJECTS"
    assert ran == []


@pytest.mark.parametrize("route", TRANSLATES)
def test_every_route_that_takes_an_ontology_refuses_it(scoped, client, ran, route) -> None:
    turtle, sparql = BYPASSES["another class on the same collection"]
    r = _with_ontology(client, route, sparql, ontology_ttl=PREFIXES + turtle)
    assert r.status_code == 403, r.text
    assert r.json()["detail"]["code"] == "E_ONTOLOGY_NOT_PROJECTS"
    assert ran == []


def test_the_mapping_field_is_held_to_the_same_rule(scoped, client, ran) -> None:
    turtle, sparql = BYPASSES["another class on the same collection"]
    r = _with_ontology(client, "/execute", sparql, mapping={"ttl": PREFIXES + turtle})
    assert r.status_code == 403, r.text
    assert ran == []


def test_leaving_the_tenant_field_out_does_not_drop_the_filter(scoped, client) -> None:
    """It adds nothing, so it is accepted, and answered in the project's mapping."""
    less = PREFIXES + ':Member a owl:Class ; phys:collectionName "members" .'
    r = _with_ontology(client, "/translate", QUERY, ontology_ttl=less)
    assert r.status_code == 200, r.text
    assert _tenant_bound(r.json()["bind_vars"]) == [TENANT]


def test_the_ontology_the_workbench_was_given_is_accepted(scoped, client) -> None:
    """The page fills its editor from ``/schema/introspect`` and sends it with every query."""
    shown = client.get("/schema/introspect?include_owl=true", headers=_bearer("tok-alice")).json()
    r = _with_ontology(client, "/translate", QUERY, ontology_ttl=shown["mapping"]["owlTurtle"])
    assert r.status_code == 200, r.text
    assert _tenant_bound(r.json()["bind_vars"]) == [TENANT]


def test_blank_nodes_are_not_a_difference(scoped, client) -> None:
    union = SCOPED + ":title rdfs:domain [ a owl:Class ; owl:unionOf ( :Member ) ] ."
    scoped.mappings["library"] = union
    assert _with_ontology(client, "/translate", QUERY, ontology_ttl=union).status_code == 200


def test_a_failed_schema_read_does_not_hand_the_mapping_to_the_request(
    scoped, client, ran, monkeypatch
) -> None:
    def fail(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("graph lookup failed")

    monkeypatch.setattr(schema_routes, "_scoped", fail)
    turtle, sparql = BYPASSES["another class on the same collection"]
    r = _with_ontology(client, "/execute", sparql, ontology_ttl=PREFIXES + turtle)
    assert r.status_code == 403, r.text
    assert ran == []
    assert _tenant_bound(_post(client, "/translate").json()["bind_vars"]) == [TENANT]


@pytest.mark.parametrize("sent", ["nothing", "the mapping without its tenant field"])
def test_binding_a_graph_does_not_drop_the_filter(scoped, client, monkeypatch, sent) -> None:
    """A graph without the members collection takes that class out of the session's
    physical mapping, so nothing there can restore a tenant field the request left out."""
    loans_only = types.SimpleNamespace(vertex_collections=lambda: ["loans"], edge_definitions=lambda: [])
    monkeypatch.setattr(_FakeDb, "graph", lambda self, name: loans_only, raising=False)
    client.get("/graphs", headers=_bearer("tok-alice"))
    (session,) = _sessions.values()
    session.graph_name = "loans-only"
    bundle, _, _ = schema_routes._session_schema(session, strategy="auto")
    assert bundle is not None and bundle.entities() == {}, "the graph really is scoped"
    less = PREFIXES + ':Member a owl:Class ; phys:collectionName "members" .'
    body = {} if sent == "nothing" else {"ontology_ttl": less}
    r = _with_ontology(client, "/translate", f"PREFIX : <{LIB}> SELECT ?m WHERE {{ ?m a :Member }}", **body)
    assert r.status_code == 200, r.text
    assert _tenant_bound(r.json()["bind_vars"]) == [TENANT]


def test_a_project_without_tenant_fields_keeps_ontology_editing(governed, client) -> None:
    governed.mappings["library"] = LIBRARY_MAPPING
    turtle, sparql = BYPASSES["another class on the same collection"]
    r = _with_ontology(client, "/translate", sparql, ontology_ttl=PREFIXES + turtle)
    assert r.status_code == 200, r.text
    assert "members" in r.json()["bind_vars"].values()


def test_a_malformed_ontology_is_still_a_422(scoped, client) -> None:
    r = _with_ontology(client, "/translate", QUERY, ontology_ttl="not turtle")
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "E_SCHEMA_RESOLVE"


@pytest.mark.parametrize("ns", ["http://arangodb.com/schema/physical#", "https://arango.solutions/phys#"])
def test_a_tenant_field_counts_in_either_physical_namespace(ns) -> None:
    project = turtle_to_mapping(SCOPED.replace("https://arango.solutions/phys#", ns), derive_conceptual=True)
    asked = types.SimpleNamespace(
        ontology_ttl=PREFIXES + ':Member a owl:Class ; phys:collectionName "x" .', mapping=None
    )
    with pytest.raises(Exception) as refused:
        _resolver_from_request(asked, analyzer_bundle=project)
    assert getattr(refused.value, "status_code", None) == 403
