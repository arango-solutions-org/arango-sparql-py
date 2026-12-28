"""Platform sessions — connect as the user the ArangoDB platform signed in.

On the platform the gateway forwards the browser's platform JWT as
``Authorization: Bearer`` and the operator injects the coordinator as
``ARANGO_DEPLOYMENT_ENDPOINT``; the Workbench opens a session from those two
instead of showing a login form (``arango_sparql/service/platform_auth.py``).

Ported from ``arango-cypher-py``'s ``tests/test_platform_session.py`` with the
standard ``ARANGO_CYPHER_*`` → ``ARANGO_SPARQL_*`` env renames and this repo's
monkeypatch posture (``monkeypatch.setattr(svc, "ArangoClient", …)`` +
``TestClient(app)``, the same shape as ``tests/test_service_graph_routes.py``).

The fakes mirror python-arango's real signatures — ``ArangoClient(hosts=…,
verify_override=…)`` and ``ArangoClient.db(name, username, password, verify,
auth_method, user_token, superuser_token)`` — and the failures are real
python-arango exception objects, so a driver change breaks these tests rather
than passing them against an imagined API.
"""

from __future__ import annotations

import sys
import time
from typing import Any

import jwt
import pytest
import requests
from arango import ArangoClient
from arango.exceptions import ServerVersionError
from arango.request import Request
from arango.response import Response
from fastapi.testclient import TestClient

import arango_sparql.service as svc
from arango_sparql.service import _sessions, app, platform_auth, security

ENDPOINT = "http://coordinator.cluster.svc:8529"
MOUNT = "/_service/uds/_db/IAM/arango-sparql-py"


def _platform_jwt(user: str, *, ttl: int = 3600, issuer: str = "arangodb") -> str:
    """A token shaped like the ones ArangoDB issues (``iss``/``iat``/``exp``).

    The signing secret is irrelevant: python-arango decodes without
    verifying, and the coordinator — faked here — is what checks it.
    """
    now = int(time.time())
    claims = {"iss": issuer, "iat": now - 10, "exp": now + ttl, "preferred_username": user}
    return jwt.encode(claims, "test-only-secret-padded-to-32-bytes!", algorithm="HS256")


JWT_A = _platform_jwt("alice")
JWT_B = _platform_jwt("alice-rotated")


def _server_error(status: int, error_num: int, message: str) -> ServerVersionError:
    body = f'{{"error":true,"code":{status},"errorNum":{error_num},"errorMessage":"{message}"}}'
    resp = Response("get", f"{ENDPOINT}/_api/version", {}, status, message, body)
    return ServerVersionError(resp, Request("get", "/_api/version"))


class _FakeDb:
    """The slice of ``StandardDatabase`` the platform path and ``/graphs`` touch."""

    def __init__(self, name: str, *, fail: BaseException | None, accessible: list[str]):
        self._name = name
        self._fail = fail
        self._accessible = accessible

    @property
    def name(self) -> str:
        return self._name

    def version(self) -> str:
        if self._fail is not None:
            raise self._fail
        return "3.12.4"

    def databases_accessible_to_user(self) -> list[str]:
        return list(self._accessible)

    def graphs(self) -> list[dict[str, Any]]:
        return []


class _Recorder:
    """Every client built and every ``db()`` opened, in order."""

    def __init__(self, *, fail: BaseException | None = None, accessible: list[str] | None = None):
        self.fail = fail
        self.accessible = accessible if accessible is not None else ["IAM", "_system", "FinReflectKG"]
        self.clients: list[Any] = []
        self.opened: list[dict[str, Any]] = []

    def factory(self) -> type:
        recorder = self

        class _FakeClient:
            # Mirrors ArangoClient.__init__: hosts first, verify_override among
            # the keyword options (True, False, or a CA bundle path).
            def __init__(
                self,
                hosts: str | list[str] = "http://127.0.0.1:8529",
                verify_override: bool | str | None = None,
                **_kwargs: Any,
            ):
                self.hosts = hosts
                self.verify_override = verify_override
                self.closed = False
                recorder.clients.append(self)

            def db(
                self,
                name: str = "_system",
                username: str = "root",
                password: str = "",
                verify: bool = False,
                auth_method: str = "basic",
                user_token: str | None = None,
                superuser_token: str | None = None,
            ) -> _FakeDb:
                if auth_method == "jwt":
                    # The real client's local token check — decode only, no
                    # request — so a malformed or expired token fails here
                    # exactly as it does in production.
                    ArangoClient(hosts="http://127.0.0.1:9").db(
                        name, auth_method="jwt", user_token=user_token
                    )
                recorder.opened.append(
                    {
                        "name": name,
                        "username": username,
                        "password": password,
                        "auth_method": auth_method,
                        "user_token": user_token,
                    }
                )
                return _FakeDb(name, fail=recorder.fail, accessible=recorder.accessible)

            def close(self) -> None:
                self.closed = True

        return _FakeClient


@pytest.fixture(autouse=True)
def _isolate_sessions():
    _sessions.clear()
    yield
    for s in list(_sessions.values()):
        try:
            s.client.close()
        except Exception:
            pass
    _sessions.clear()


@pytest.fixture
def platform_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ARANGO_DEPLOYMENT_ENDPOINT", ENDPOINT + "/")
    monkeypatch.setenv("ROOT_PATH", MOUNT)
    monkeypatch.delenv("ARANGO_SPARQL_PLATFORM_AUTH", raising=False)


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _patch_client(monkeypatch: pytest.MonkeyPatch, rec: _Recorder) -> None:
    """Swap the service-level ArangoClient for the recorder's fake.

    ``security._arango_client_class()`` scans the live
    ``arango_sparql.service`` objects for an override that is not the real
    ``arango.ArangoClient`` (see ``security._service_pkg_candidates``), so a
    plain ``setattr`` on the package is enough.
    """
    monkeypatch.setattr(svc, "ArangoClient", rec.factory())


# ---------------------------------------------------------------------------
# platform_auth helpers
# ---------------------------------------------------------------------------


class TestPlatformEndpoint:
    def test_operator_endpoint_wins_over_arango_url(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ARANGO_DEPLOYMENT_ENDPOINT", ENDPOINT + "/")
        monkeypatch.setenv("ARANGO_URL", "https://public.example:8529")
        assert platform_auth.platform_endpoint() == ENDPOINT

    def test_falls_back_to_arango_url(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ARANGO_DEPLOYMENT_ENDPOINT", raising=False)
        monkeypatch.setenv("ARANGO_URL", "https://public.example:8529/")
        assert platform_auth.platform_endpoint() == "https://public.example:8529"

    def test_none_when_unconfigured(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ARANGO_DEPLOYMENT_ENDPOINT", raising=False)
        monkeypatch.setenv("ARANGO_URL", "   ")
        assert platform_auth.platform_endpoint() is None

    @pytest.mark.parametrize("value", ["off", "OFF", "0", "false", "no"])
    def test_switch_disables_it(self, monkeypatch: pytest.MonkeyPatch, value: str) -> None:
        monkeypatch.setenv("ARANGO_DEPLOYMENT_ENDPOINT", ENDPOINT)
        monkeypatch.setenv("ARANGO_SPARQL_PLATFORM_AUTH", value)
        assert platform_auth.platform_endpoint() is None


class TestPlatformTls:
    @pytest.fixture(autouse=True)
    def _clean(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for name in ("ARANGO_SPARQL_PLATFORM_CA_BUNDLE", "ARANGO_SPARQL_PLATFORM_VERIFY_TLS"):
            monkeypatch.delenv(name, raising=False)

    def test_operator_endpoint_is_not_verified_by_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ARANGO_DEPLOYMENT_ENDPOINT", ENDPOINT)
        assert platform_auth.platform_tls_verify() is False

    def test_an_explicit_arango_url_is_verified_by_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ARANGO_DEPLOYMENT_ENDPOINT", raising=False)
        monkeypatch.setenv("ARANGO_URL", "https://public.example:8529")
        assert platform_auth.platform_tls_verify() is True

    def test_a_ca_bundle_wins(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ARANGO_DEPLOYMENT_ENDPOINT", ENDPOINT)
        monkeypatch.setenv("ARANGO_SPARQL_PLATFORM_VERIFY_TLS", "off")
        monkeypatch.setenv("ARANGO_SPARQL_PLATFORM_CA_BUNDLE", "/etc/arango/ca.pem")
        assert platform_auth.platform_tls_verify() == "/etc/arango/ca.pem"

    @pytest.mark.parametrize(
        ("mode", "expected"), [("on", True), ("TRUE", True), ("off", False), ("0", False)]
    )
    def test_the_switch_overrides_auto(
        self, monkeypatch: pytest.MonkeyPatch, mode: str, expected: bool
    ) -> None:
        monkeypatch.setenv("ARANGO_DEPLOYMENT_ENDPOINT", ENDPOINT)
        monkeypatch.setenv("ARANGO_SPARQL_PLATFORM_VERIFY_TLS", mode)
        assert platform_auth.platform_tls_verify() is expected

    def test_describe_endpoint_keeps_scheme_host_and_port(self) -> None:
        assert (
            platform_auth.describe_endpoint("https://arangodb.ns.svc:8529/") == "https://arangodb.ns.svc:8529"
        )
        assert platform_auth.describe_endpoint("arangodb:8529") == "http://arangodb:8529"


class TestProbeEndpoint:
    def test_names_a_refused_connection(self) -> None:
        # A real closed port: nothing listens on 127.0.0.1:1.
        found = platform_auth.probe_endpoint("http://127.0.0.1:1", JWT_A, True)
        assert found.startswith("connection failed")
        assert JWT_A not in found

    def test_names_a_tls_failure_and_the_fix(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _get(url: str, **kwargs: Any) -> requests.Response:
            raise requests.exceptions.SSLError("certificate verify failed: self-signed certificate in chain")

        monkeypatch.setattr(platform_auth.requests, "get", _get)
        found = platform_auth.probe_endpoint("https://arangodb:8529", JWT_A, True)
        assert "TLS verification failed" in found
        assert "ARANGO_SPARQL_PLATFORM_CA_BUNDLE" in found

    def test_names_a_timeout(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _get(url: str, **kwargs: Any) -> requests.Response:
            raise requests.exceptions.ConnectTimeout("timed out")

        monkeypatch.setattr(platform_auth.requests, "get", _get)
        assert "no answer within" in platform_auth.probe_endpoint("https://arangodb:8529", JWT_A, False)

    def test_never_echoes_the_token(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _get(url: str, **kwargs: Any) -> requests.Response:
            raise requests.exceptions.ConnectionError(
                f"refused while sending bearer {kwargs['headers']['Authorization']}"
            )

        monkeypatch.setattr(platform_auth.requests, "get", _get)
        found = platform_auth.probe_endpoint("https://arangodb:8529", JWT_A, False)
        assert JWT_A not in found
        assert "<token>" in found

    def test_reports_when_a_direct_request_succeeds(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _get(url: str, **kwargs: Any) -> requests.Response:
            resp = requests.Response()
            resp.status_code = 401
            return resp

        monkeypatch.setattr(platform_auth.requests, "get", _get)
        assert "HTTP 401" in platform_auth.probe_endpoint("https://arangodb:8529", JWT_A, False)


class TestMountDatabase:
    @pytest.mark.parametrize(
        ("root_path", "expected"),
        [
            ("/_service/uds/_db/IAM/arango-sparql-py", "IAM"),
            ("/_service/uds/_db/IAM", "IAM"),
            ("/_service/uds/_db/my%20db/app/", "my db"),
            ("/_service/uds/_global/arango-sparql-py", None),
            ("", None),
            ("/somewhere/_service/uds/_db/IAM/app", None),
        ],
    )
    def test_parses_the_mount(self, root_path: str, expected: str | None) -> None:
        assert platform_auth.mount_database(root_path) == expected

    def test_mount_database_wins_then_arango_db_then_system(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ROOT_PATH", MOUNT)
        monkeypatch.setenv("ARANGO_DB", "Other")
        assert platform_auth.default_database() == "IAM"
        monkeypatch.setenv("ROOT_PATH", "/_service/uds/_global/app")
        assert platform_auth.default_database() == "Other"
        monkeypatch.delenv("ARANGO_DB")
        assert platform_auth.default_database() == "_system"


class TestChooseDatabase:
    @pytest.mark.parametrize(
        ("accessible", "expected"),
        [
            (None, "IAM"),  # listing failed: nothing better is known
            (["IAM", "_system"], "IAM"),
            (["AIM", "_system"], "_system"),
            (["AIM", "JLR"], "AIM"),
            ([], "IAM"),
        ],
    )
    def test_prefers_the_mount_database_the_user_can_open(
        self, monkeypatch: pytest.MonkeyPatch, accessible: list[str] | None, expected: str
    ) -> None:
        monkeypatch.setenv("ROOT_PATH", MOUNT)
        assert platform_auth.choose_database(accessible) == expected


# ---------------------------------------------------------------------------
# GET /connect/platform
# ---------------------------------------------------------------------------


class TestPlatformStatus:
    def test_available_behind_the_gateway(self, client: TestClient, platform_env: None) -> None:
        body = client.get("/connect/platform", headers=_bearer(JWT_A)).json()
        assert body == {"available": True, "database": "IAM", "reason": None}

    def test_discloses_neither_endpoint_nor_token(self, client: TestClient, platform_env: None) -> None:
        text = client.get("/connect/platform", headers=_bearer(JWT_A)).text
        assert "coordinator" not in text
        assert JWT_A not in text

    def test_unavailable_without_a_forwarded_login(self, client: TestClient, platform_env: None) -> None:
        body = client.get("/connect/platform").json()
        assert body["available"] is False
        assert "no platform login" in body["reason"]

    def test_unavailable_without_an_endpoint(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("ARANGO_DEPLOYMENT_ENDPOINT", raising=False)
        monkeypatch.delenv("ARANGO_URL", raising=False)
        body = client.get("/connect/platform", headers=_bearer(JWT_A)).json()
        assert body["available"] is False
        assert "ARANGO_DEPLOYMENT_ENDPOINT" in body["reason"]

    def test_unavailable_when_switched_off(
        self, client: TestClient, platform_env: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ARANGO_SPARQL_PLATFORM_AUTH", "off")
        body = client.get("/connect/platform", headers=_bearer(JWT_A)).json()
        assert body["available"] is False
        assert "disabled" in body["reason"]


# ---------------------------------------------------------------------------
# POST /connect/platform
# ---------------------------------------------------------------------------


class TestPlatformConnect:
    def test_opens_the_mount_database_as_the_forwarded_user(
        self, client: TestClient, platform_env: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        rec = _Recorder()
        _patch_client(monkeypatch, rec)
        resp = client.post("/connect/platform", json={}, headers=_bearer(JWT_A))
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert rec.clients[0].hosts == ENDPOINT
        # The user's databases are listed from _system first, then the chosen
        # one is opened — every handle authenticated with the forwarded JWT.
        assert rec.opened == [
            {
                "name": "_system",
                "username": "root",
                "password": "",
                "auth_method": "jwt",
                "user_token": JWT_A,
            },
            {"name": "IAM", "username": "root", "password": "", "auth_method": "jwt", "user_token": JWT_A},
        ]
        # The user's own database list, sorted — not _system.databases().
        assert body["databases"] == ["FinReflectKG", "IAM", "_system"]
        assert body["database"] == "IAM"
        session = _sessions[body["token"]]
        assert session.platform_token == JWT_A
        assert session.db.name == "IAM"

    def test_a_mount_database_the_user_cannot_open_falls_back_to_system(
        self, client: TestClient, platform_env: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Seen on prod.demo: the instance is mounted in a database that does
        # not exist, so opening it would fail the session outright.
        rec = _Recorder(accessible=["AIM", "_system"])
        _patch_client(monkeypatch, rec)
        resp = client.post("/connect/platform", json={}, headers=_bearer(JWT_A))
        assert resp.status_code == 200, resp.text
        assert resp.json()["database"] == "_system"
        assert rec.opened[-1]["name"] == "_system"

    def test_without_system_access_the_first_database_is_opened(
        self, client: TestClient, platform_env: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        rec = _Recorder(accessible=["AIM", "JLR"])
        _patch_client(monkeypatch, rec)
        resp = client.post("/connect/platform", json={}, headers=_bearer(JWT_A))
        assert resp.json()["database"] == "AIM"

    def test_a_named_database_is_opened_as_is(
        self, client: TestClient, platform_env: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # No fallback for an explicit choice: the user asked for that one.
        rec = _Recorder(accessible=["AIM"])
        _patch_client(monkeypatch, rec)
        resp = client.post("/connect/platform", json={"database": "JLR"}, headers=_bearer(JWT_A))
        assert resp.json()["database"] == "JLR"
        assert [o["name"] for o in rec.opened] == ["JLR"]

    def test_current_database_is_listed_even_if_the_listing_omits_it(
        self, client: TestClient, platform_env: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        rec = _Recorder(accessible=[])
        _patch_client(monkeypatch, rec)
        resp = client.post("/connect/platform", json={}, headers=_bearer(JWT_A))
        assert resp.json()["databases"] == ["IAM"]

    def test_refused_without_a_forwarded_login(
        self, client: TestClient, platform_env: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        rec = _Recorder()
        _patch_client(monkeypatch, rec)
        resp = client.post("/connect/platform", json={})
        assert resp.status_code == 404
        assert resp.json()["detail"]["error"] == "platform_session_unavailable"
        assert rec.clients == []

    def test_rejected_login_is_a_401_and_leaves_no_session(
        self, client: TestClient, platform_env: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        rec = _Recorder(fail=_server_error(401, 11, "not authorized to execute this request"))
        _patch_client(monkeypatch, rec)
        before = set(_sessions)
        resp = client.post("/connect/platform", json={}, headers=_bearer(JWT_A))
        assert resp.status_code == 401
        assert set(_sessions) == before
        assert rec.clients[0].closed is True

    @pytest.mark.parametrize(
        ("token", "reason"),
        [
            ("forged.token.value", "not a usable ArangoDB token"),
            (_platform_jwt("alice", ttl=-60), "expired"),
        ],
        ids=["malformed", "expired"],
    )
    def test_unusable_token_is_a_401_not_a_crash(
        self,
        client: TestClient,
        platform_env: None,
        monkeypatch: pytest.MonkeyPatch,
        token: str,
        reason: str,
    ) -> None:
        # Found live in the sister project: a forged bearer made python-arango's
        # local decode raise outside the handler — an unhandled 500.
        rec = _Recorder()
        _patch_client(monkeypatch, rec)
        before = set(_sessions)
        resp = client.post("/connect/platform", json={}, headers=_bearer(token))
        assert resp.status_code == 401, resp.text
        detail = resp.json()["detail"]
        assert detail["error"] == "platform_login_rejected"
        assert reason in detail["message"]
        assert token not in resp.text
        assert set(_sessions) == before
        assert rec.clients[0].closed is True

    def test_a_foreign_issuer_is_left_to_the_coordinator(
        self, client: TestClient, platform_env: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # python-arango decodes without verifying the signature, and PyJWT
        # then skips the issuer check too: whether the platform's token is
        # acceptable is the coordinator's call (its version() here), not ours.
        rec = _Recorder()
        _patch_client(monkeypatch, rec)
        resp = client.post(
            "/connect/platform", json={}, headers=_bearer(_platform_jwt("alice", issuer="platform"))
        )
        assert resp.status_code == 200, resp.text

    def test_unknown_database_is_a_404(
        self, client: TestClient, platform_env: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        rec = _Recorder(fail=_server_error(404, 1228, "database not found"))
        _patch_client(monkeypatch, rec)
        resp = client.post("/connect/platform", json={"database": "Nope"}, headers=_bearer(JWT_A))
        assert resp.status_code == 404
        assert resp.json()["detail"]["error"] == "unknown_database"
        assert "Nope" in resp.json()["detail"]["message"]

    def test_unreachable_cluster_is_a_502_that_names_the_cause(
        self, client: TestClient, platform_env: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cause = requests.exceptions.ConnectionError("Name or service not known")
        failure = ConnectionAbortedError("Can't connect to host(s) within limit (3)")
        failure.__cause__ = cause
        rec = _Recorder(fail=failure)

        def _probe(endpoint: str, token: str, verify: bool | str) -> str:
            return (
                "TLS verification failed (SSLError); set ARANGO_SPARQL_PLATFORM_CA_BUNDLE to the cluster CA"
            )

        monkeypatch.setattr(sys.modules["arango_sparql.service.routes.connect"], "probe_endpoint", _probe)
        _patch_client(monkeypatch, rec)
        resp = client.post("/connect/platform", json={}, headers=_bearer(JWT_A))
        assert resp.status_code == 502
        detail = resp.json()["detail"]
        assert detail["error"] == "cluster_unreachable"
        assert "Name or service not known" in detail["message"]
        # The probe's finding and the endpoint (never the token) reach the user.
        assert "TLS verification failed" in detail["message"]
        assert "http://coordinator.cluster.svc:8529" in detail["message"]
        assert JWT_A not in resp.text

    def test_the_operator_endpoint_is_opened_without_tls_verification(
        self, client: TestClient, platform_env: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        rec = _Recorder()
        _patch_client(monkeypatch, rec)
        client.post("/connect/platform", json={}, headers=_bearer(JWT_A))
        assert rec.clients[0].verify_override is False

    def test_a_ca_bundle_is_used_when_configured(
        self, client: TestClient, platform_env: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ARANGO_SPARQL_PLATFORM_CA_BUNDLE", "/etc/arango/ca.pem")
        rec = _Recorder()
        _patch_client(monkeypatch, rec)
        client.post("/connect/platform", json={}, headers=_bearer(JWT_A))
        assert rec.clients[0].verify_override == "/etc/arango/ca.pem"


# ---------------------------------------------------------------------------
# A platform session follows the caller's current JWT (via /graphs)
# ---------------------------------------------------------------------------


class TestPlatformIdentity:
    def _connect(self, client: TestClient) -> str:
        resp = client.post("/connect/platform", json={}, headers=_bearer(JWT_A))
        assert resp.status_code == 200, resp.text
        return resp.json()["token"]

    def test_rebinds_to_a_rotated_jwt(
        self, client: TestClient, platform_env: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        rec = _Recorder()
        _patch_client(monkeypatch, rec)
        token = self._connect(client)
        resp = client.get("/graphs", headers={"X-Arango-Session": token, **_bearer(JWT_B)})
        assert resp.status_code == 200, resp.text
        assert rec.opened[-1] == {
            "name": "IAM",
            "username": "root",
            "password": "",
            "auth_method": "jwt",
            "user_token": JWT_B,
        }
        assert _sessions[token].platform_token == JWT_B

    def test_same_jwt_reuses_the_handle(
        self, client: TestClient, platform_env: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        rec = _Recorder()
        _patch_client(monkeypatch, rec)
        token = self._connect(client)
        opened_at_connect = len(rec.opened)
        client.get("/graphs", headers={"X-Arango-Session": token, **_bearer(JWT_A)})
        assert len(rec.opened) == opened_at_connect

    def test_request_without_the_jwt_is_refused(
        self, client: TestClient, platform_env: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        rec = _Recorder()
        _patch_client(monkeypatch, rec)
        token = self._connect(client)
        resp = client.get("/graphs", headers={"X-Arango-Session": token})
        assert resp.status_code == 401
        assert resp.json()["detail"] == security.PLATFORM_TOKEN_MISSING

    def test_an_unusable_rotated_token_is_refused_and_not_adopted(
        self, client: TestClient, platform_env: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        rec = _Recorder()
        _patch_client(monkeypatch, rec)
        expired = _platform_jwt("alice", ttl=-60)
        token = self._connect(client)
        resp = client.get("/graphs", headers={"X-Arango-Session": token, **_bearer(expired)})
        assert resp.status_code == 401
        assert "expired" in resp.json()["detail"]
        assert _sessions[token].platform_token == JWT_A

    def test_session_token_as_bearer_leaves_no_room_for_the_jwt(
        self, client: TestClient, platform_env: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        rec = _Recorder()
        _patch_client(monkeypatch, rec)
        token = self._connect(client)
        resp = client.get("/graphs", headers=_bearer(token))
        assert resp.status_code == 401

    def test_password_sessions_are_unaffected(
        self, client: TestClient, platform_env: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        rec = _Recorder()
        _patch_client(monkeypatch, rec)
        monkeypatch.setenv("ARANGO_SPARQL_CONNECT_ALLOWED_HOSTS", "127.0.0.1")
        resp = client.post(
            "/connect",
            json={"url": "http://127.0.0.1:8529", "database": "IAM", "username": "u", "password": "p"},
        )
        assert resp.status_code == 200, resp.text
        token = resp.json()["token"]
        graphs = client.get("/graphs", headers={"X-Arango-Session": token})
        assert graphs.status_code == 200
        assert _sessions[token].platform_token is None
