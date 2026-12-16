"""``GET /examples``: verified mined examples served from the session's database.

Ported from arango-cypher-py's ``tests/test_examples_endpoint.py``.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from arango.exceptions import AQLQueryExecuteError
from fastapi.testclient import TestClient

from arango_sparql.query_mining.store import DEFAULT_COLLECTION
from arango_sparql.service import _sessions, app
from arango_sparql.service.security import _Session
from tests.helpers.fake_arango import FakeDb, server_error

_TOKEN = "test-examples-token"


class _Client:
    """``ArangoClient.close()`` — all a session's client is asked for here."""

    def close(self) -> None:
        pass


def _open_session(db: FakeDb, graph: str | None = None) -> dict[str, str]:
    _sessions[_TOKEN] = _Session(token=_TOKEN, db=db, client=_Client(), graph_name=graph)  # type: ignore[arg-type]
    return {"X-Arango-Session": _TOKEN}


@pytest.fixture
def client() -> Iterator[TestClient]:
    yield TestClient(app)
    _sessions.pop(_TOKEN, None)


EXAMPLE = {
    "_key": "mined-1",
    "kind": "mined",
    "question": "Which roles trust each other?",
    "sparql": "SELECT ?a ?b WHERE { ?a :CAN_ASSUME ?b }",
    "graph": "IAM_DEMO",
}


def test_lists_the_sessions_examples_scoped_to_its_graph(client: TestClient) -> None:
    seen: list[dict[str, Any]] = []

    def handler(q: str, b: dict[str, Any]) -> list[Any]:
        seen.append(b)
        return [EXAMPLE]

    headers = _open_session(FakeDb({DEFAULT_COLLECTION: []}, handler=handler), graph="IAM_DEMO")
    resp = client.get("/examples?limit=20", headers=headers)
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"examples": [EXAMPLE], "prompts": []}
    assert seen == [{"@c": DEFAULT_COLLECTION, "scope": "IAM_DEMO", "limit": 20}]


def test_a_database_never_mined_has_none(client: TestClient) -> None:
    headers = _open_session(FakeDb({}))
    assert client.get("/examples", headers=headers).json() == {"examples": [], "prompts": []}


def test_prompts_offer_saved_query_words_and_not_the_query(client: TestClient) -> None:
    db = FakeDb(
        {
            "_queries": [
                {
                    "_key": "q6",
                    "name": "Blast radius: reachable EC2s",
                    "description": "EC2 instances reachable from arn:aws:iam::1:role/secret-role",
                    "queryText": "FOR r IN aws_iam_role FILTER r.external_id == @roleArn RETURN r",
                    "bindVariables": {"roleArn": "arn:aws:iam::1:role/secret-role"},
                    "graphId": "IAM_DEMO",
                },
                {
                    "_key": "builtin",
                    "name": "Fetch edges of type @@edgeType (default)",
                    "description": "",
                    "queryText": "RETURN 1",
                    "bindVariables": {},
                    "graphId": "IAM_DEMO",
                },
            ]
        }
    )
    headers = _open_session(db)
    body = client.get("/examples", headers=headers).json()
    assert body["examples"] == []
    assert body["prompts"] == [{"text": "Blast radius: reachable EC2s", "graph": "IAM_DEMO"}]
    rendered = str(body)
    assert "secret-role" not in rendered
    assert "external_id" not in rendered
    assert "roleArn" not in rendered


def test_prompts_include_other_graphs_when_the_session_is_scoped(client: TestClient) -> None:
    db = FakeDb(
        {
            "_queries": [
                {
                    "_key": "q6",
                    "name": "Blast radius: reachable EC2s",
                    "description": "",
                    "queryText": "RETURN 1",
                    "bindVariables": {},
                    "graphId": "IAM_DEMO",
                },
                {
                    "_key": "docs",
                    "name": "Security document types",
                    "description": "",
                    "queryText": "FOR d IN docs RETURN d",
                    "bindVariables": {},
                    "graphId": "CorpusGraph",
                },
            ]
        }
    )
    headers = _open_session(db, graph="IAM_DEMO")
    prompts = client.get("/examples", headers=headers).json()["prompts"]
    assert {p["text"] for p in prompts} == {
        "Blast radius: reachable EC2s",
        "Security document types",
    }


def test_requires_a_session(client: TestClient) -> None:
    assert client.get("/examples").status_code == 401


def test_the_limit_is_bounded(client: TestClient) -> None:
    headers = _open_session(FakeDb({}))
    assert client.get("/examples?limit=0", headers=headers).status_code == 422
    assert client.get("/examples?limit=201", headers=headers).status_code == 422


def test_a_read_failure_is_a_502_naming_the_collection(client: TestClient) -> None:
    def handler(q: str, b: dict[str, Any]) -> list[Any]:
        raise server_error(AQLQueryExecuteError, 403, 11, "not authorized to execute this request")

    headers = _open_session(FakeDb({DEFAULT_COLLECTION: []}, handler=handler))
    resp = client.get("/examples", headers=headers)
    assert resp.status_code == 502
    assert resp.json()["detail"]["code"] == "E_EXAMPLES_UNAVAILABLE"
    assert DEFAULT_COLLECTION in resp.json()["detail"]["error"]
