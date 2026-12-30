"""Shared infrastructure for tests that need a live ArangoDB.

Hosts a tiny set of helper functions that boot ArangoDB on demand via
``docker compose up -d arangodb``. Both the existing
``tests/integration/test_execute_endpoint.py`` integration suite and
the W3C live-execution harness (``tests/w3c/test_w3c_live_execution.py``)
depend on the same ``docker compose`` workflow, so the helpers live in
one place to keep the boot policy consistent.

The helpers are intentionally exposed as plain functions rather than
pytest fixtures: pytest auto-loads ``conftest.py`` only for tests under
the same directory, but Python imports the module just fine from
anywhere — so callers under ``tests/w3c/`` simply ``from
tests.integration.conftest import ...`` and reuse the same boot logic.

No state is owned here. All bootstrap is best-effort and ``False`` is
returned (rather than raising) when Docker is unavailable so callers
can ``pytest.skip(...)`` cleanly.
"""

from __future__ import annotations

import ipaddress
import os
import socket
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

DEFAULT_ARANGO_HOST = os.getenv("ARANGO_HOST", "localhost")
# Default host port is 8532, not the canonical 8529, so this
# project's test ArangoDB never collides with sibling-project
# containers that may already be bound to 8529. Mirrors the
# host-side mapping in ``docker-compose.yml``; override via
# ``ARANGO_PORT`` (or the full ``ARANGO_URL``) when pointing at
# an externally-managed ArangoDB.
DEFAULT_ARANGO_PORT = int(os.getenv("ARANGO_PORT", "8532"))
DEFAULT_ARANGO_URL = os.getenv("ARANGO_URL", f"http://{DEFAULT_ARANGO_HOST}:{DEFAULT_ARANGO_PORT}")
DEFAULT_ARANGO_USER = os.getenv("ARANGO_USER", "root")
DEFAULT_ARANGO_PASSWORD = os.getenv("ARANGO_PASSWORD", "rootpw")
# Prefer an explicit test-DB override, then the service's configured
# ``ARANGO_DB``, then a dedicated ``sparql-to-aql`` default — anything
# but ``_system`` so the suite never drops/recreates collections in the
# ArangoDB catalogue database. The DB is auto-provisioned by the
# fixtures (``ensure_test_database``) since it may not exist yet.
_resolved_arango_db = os.getenv("ARANGO_TEST_DB") or os.getenv("ARANGO_DB") or "sparql-to-aql"
if _resolved_arango_db == "_system":
    # Never trust an ambient ``_system`` resolution regardless of which
    # env var it came from — this repo's own dev ``.env`` sets
    # ``ARANGO_DB=_system``, and an import-order race can leak that
    # value into this module's resolution before a test-only override
    # is in effect (see 04-07-PLAN.md's hardening fix). A report-only
    # perf row or test fixture must never run against the ArangoDB
    # catalogue database, full stop.
    _resolved_arango_db = "sparql-to-aql"
DEFAULT_ARANGO_DB = _resolved_arango_db


def is_loopback_host(host: str | None) -> bool:
    """Whether *host* names this machine: ``localhost`` (any case, with or
    without the trailing dot) or a loopback IP literal (all of
    ``127.0.0.0/8``, ``::1`` in any spelling)."""
    if not host:
        return False
    if host.rstrip(".").lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


#: Set to ``1`` to let an integration run use a non-loopback ArangoDB.
ALLOW_REMOTE_ENV = "ARANGO_TEST_ALLOW_REMOTE"


#: ``ARANGO_DB`` as it was when this module was imported, before anything
#: imported the service app (whose ``load_dotenv()`` can set it).
_ARANGO_DB_AT_IMPORT = os.environ.get("ARANGO_DB")


def pinned_target_env() -> dict[str, str | None]:
    """The ArangoDB target this run resolved, as environment variables
    (``None``: unset).

    For code that reads the target from ``os.environ`` while tests run (a
    nested pytest, the service app serving a real socket): by then
    importing the app may have loaded a developer's ``.env`` into the
    environment (see :func:`refuse_remote_target`). The URL and credentials
    decide where data goes, so they are pinned. ``ARANGO_DB`` (the service's
    own database, which its background schema warm reads) goes back to its
    value before any ``.env`` was loaded rather than to the test database:
    pinning it there let a warm started by an earlier test replace the
    schema mid-test in CI (``test_sparqlwrapper_ask_returns_boolean``).
    """
    return {
        "ARANGO_URL": DEFAULT_ARANGO_URL,
        "ARANGO_TEST_DB": DEFAULT_ARANGO_DB,
        "ARANGO_USER": DEFAULT_ARANGO_USER,
        "ARANGO_PASSWORD": DEFAULT_ARANGO_PASSWORD,
        "ARANGO_DB": _ARANGO_DB_AT_IMPORT,
    }


class RemoteTestTargetError(RuntimeError):
    """An integration run resolved a non-loopback ArangoDB without opt-in."""


def refuse_remote_target(url: str) -> None:
    """Refuse to run integration tests against a non-loopback ArangoDB.

    The tests create and drop collections. ``arango_sparql.service.app``
    calls ``load_dotenv()`` on import, which searches upward from the
    package and finds a developer's ``.env`` — whose ``ARANGO_URL`` can be a
    shared cluster. A nested pytest run (the W3C live coverage gate)
    inherited that and loaded W3C collections into prod.demo (2026-10-28).
    A remote target now needs ``ARANGO_TEST_ALLOW_REMOTE=1``.
    """
    host = urlsplit(url).hostname
    if is_loopback_host(host) or os.getenv(ALLOW_REMOTE_ENV, "").lower() in ("1", "true", "yes"):
        return
    raise RemoteTestTargetError(
        f"integration tests resolved ARANGO_URL host {host!r}, which is not local; they create and "
        f"drop collections there. Point ARANGO_URL at a local ArangoDB, or set {ALLOW_REMOTE_ENV}=1 "
        f"if writing to {host!r} is intended (check for a .env the service loaded)."
    )


def ensure_test_database() -> None:
    """Best-effort: create :data:`DEFAULT_ARANGO_DB` if it is missing.

    Integration / W3C-live fixtures call this before opening the database
    so a fresh ``sparql-to-aql`` (or operator-chosen ``ARANGO_DB``) works
    without a manual provisioning step. ``_system`` is skipped — it
    always exists. Failures propagate to the caller's connection attempt,
    which already surfaces a clear skip/error.
    """
    if DEFAULT_ARANGO_DB == "_system":
        return
    from arango import ArangoClient

    from arango_sparql.arango_admin import ensure_database

    client = ArangoClient(hosts=DEFAULT_ARANGO_URL.rstrip("/"))
    try:
        ensure_database(
            client,
            DEFAULT_ARANGO_DB,
            username=DEFAULT_ARANGO_USER,
            password=DEFAULT_ARANGO_PASSWORD,
        )
    finally:
        client.close()


def integration_enabled() -> bool:
    """Return ``True`` iff ``RUN_INTEGRATION`` is set to a truthy value.

    Exposed as a function (not a constant) so tests can import it after
    setting the env var inside a single test session, e.g. via
    ``monkeypatch``. Mirrors the gate that
    ``tests/integration/test_execute_endpoint.py`` already uses; lifting
    it here keeps both suites in lockstep on what "integration mode"
    means.
    """
    if os.getenv("RUN_INTEGRATION", "").lower() not in ("1", "true", "yes"):
        return False
    refuse_remote_target(DEFAULT_ARANGO_URL)
    return True


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup() -> None:
    """Gate every test in this folder, before any of its fixtures run.

    Each module used to be trusted to call :func:`integration_enabled`
    itself. One test did not, so it ran with live tests switched off and
    created and dropped a database on whatever ``ARANGO_URL`` named, without
    the :func:`refuse_remote_target` check.
    """
    if not integration_enabled():
        pytest.skip("set RUN_INTEGRATION=1 to enable integration tests")


def arangodb_reachable(
    host: str = DEFAULT_ARANGO_HOST,
    port: int = DEFAULT_ARANGO_PORT,
    *,
    timeout_s: float = 1.0,
) -> bool:
    """Cheap TCP probe — returns ``True`` iff a TCP connect to
    ``host:port`` succeeds within ``timeout_s`` seconds.

    Used as a pre-flight before paying the ``python-arango`` client
    cost: if nothing is listening, the caller can fall back to
    :func:`try_boot_arangodb_via_compose` instead of hitting an
    auth-handshake timeout.
    """
    try:
        with socket.create_connection((host, port), timeout=timeout_s):
            return True
    except OSError:
        return False


def _repo_root() -> Path:
    """Resolve the repo root from this file's location.

    ``tests/integration/conftest.py`` → up two levels. We don't rely on
    ``cwd`` because pytest may be invoked from anywhere.
    """
    return Path(__file__).resolve().parents[2]


def try_boot_arangodb_via_compose(
    *,
    timeout_s: float = 60.0,
    compose_file: Path | None = None,
) -> bool:
    """Best-effort ``docker compose up -d arangodb`` then poll the
    container until TCP becomes reachable.

    Returns ``False`` (rather than raising) when:

    * ``docker-compose.yml`` is missing,
    * the ``docker`` binary isn't on ``PATH``,
    * ``docker compose`` fails (no daemon, image pull errors, …),
    * the boot exceeds ``timeout_s``.

    Callers translate a ``False`` return into a ``pytest.skip(...)`` so
    a developer without Docker still gets a clean test run.
    """
    repo_root = _repo_root()
    compose_yml = compose_file or (repo_root / "docker-compose.yml")
    if not compose_yml.is_file():
        return False
    try:
        subprocess.run(
            ["docker", "compose", "-f", str(compose_yml), "up", "-d", "arangodb"],
            check=True,
            capture_output=True,
            timeout=30.0,
        )
    except (FileNotFoundError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return False

    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if arangodb_reachable():
            # ArangoDB accepts TCP before it accepts authenticated
            # requests; a brief pause lets the auth subsystem warm up
            # so the very first request after boot doesn't 401.
            time.sleep(2.0)
            return True
        time.sleep(1.0)
    return False


#: An ArangoDB started with ``--vector-index``. Without that option the server
#: has no ``APPROX_NEAR_*`` functions, so these tests need one of their own.
VECTOR_URL_ENV = "ARANGO_VECTOR_URL"
DEFAULT_VECTOR_URL = "http://localhost:18532"


@contextmanager
def vector_database(name: str) -> Iterator[Any]:
    """A new database *name* on the ArangoDB with vector indexes, dropped after.

    ``docker compose --profile vector up -d arangodb-vector`` starts one;
    ``ARANGO_VECTOR_URL`` names another, and then a server that is unreachable
    or has no vector indexes is a failure, not a skip, so CI cannot pass
    without it.
    """
    if not integration_enabled():
        pytest.skip("set RUN_INTEGRATION=1 to enable integration tests")
    from arango import ArangoClient
    from arango.exceptions import ArangoError
    from requests.exceptions import ConnectionError as RequestsConnectionError

    named = os.getenv(VECTOR_URL_ENV)
    url = named or DEFAULT_VECTOR_URL
    refuse_remote_target(url)
    client = ArangoClient(hosts=url)
    auth = {"username": DEFAULT_ARANGO_USER, "password": DEFAULT_ARANGO_PASSWORD}
    system = client.db("_system", **auth)
    # Asked before anything is written: whatever else listens on the port (a
    # sibling project's ArangoDB) is left alone.
    try:
        system.aql.validate("RETURN APPROX_NEAR_COSINE([1], [1])")
    except (ArangoError, RequestsConnectionError, ConnectionError) as exc:
        if named:
            pytest.fail(f"{VECTOR_URL_ENV} {url} is not an ArangoDB with vector indexes: {exc}")
        pytest.skip(
            f"no ArangoDB with vector indexes at {url} ({exc}): "
            "docker compose --profile vector up -d arangodb-vector"
        )
    system.delete_database(name, ignore_missing=True)
    system.create_database(name)
    try:
        yield client.db(name, **auth)
    finally:
        system.delete_database(name)
