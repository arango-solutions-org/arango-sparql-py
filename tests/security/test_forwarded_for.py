"""``X-Forwarded-For`` is believed only from a proxy the operator names (PRD §8.3).

A request without a live session counts against its client address. Every
launcher used to run uvicorn with ``forwarded_allow_ips="*"``, so uvicorn took
that address from the first ``X-Forwarded-For`` entry, which the client writes:
a new made-up value with each request bought a fresh budget, LLM calls on
``/nl-translate`` included. The launchers now leave the setting to uvicorn's
``FORWARDED_ALLOW_IPS`` (default ``127.0.0.1``).
"""

from __future__ import annotations

import importlib.util
import os
import runpy
from importlib.machinery import SourceFileLoader
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from fastapi.testclient import TestClient
from typer.testing import CliRunner

import arango_sparql.arango_admin as arango_admin
import arango_sparql.service as svc
from arango_sparql.cli import app as cli_app
from arango_sparql.service import security

pytestmark = pytest.mark.security

_REPO = Path(__file__).resolve().parents[2]
_VALIDATE = {"sparql": "ASK { ?s ?p ?o }"}


def _serve_kwargs(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    captured: dict[str, Any] = {}
    monkeypatch.setattr(uvicorn, "run", lambda target, **kwargs: captured.update(kwargs, target=target))
    result = CliRunner().invoke(cli_app, ["serve", "--port", "9123", "--host", "127.0.0.1"])
    assert result.exit_code == 0, result.output
    return captured


def test_serve_leaves_the_trusted_proxies_to_forwarded_allow_ips(monkeypatch) -> None:
    kwargs = _serve_kwargs(monkeypatch)
    assert kwargs["proxy_headers"] is True
    assert "forwarded_allow_ips" not in kwargs


def test_main_leaves_the_trusted_proxies_to_forwarded_allow_ips(monkeypatch) -> None:
    captured: dict[str, Any] = {}
    monkeypatch.setattr(uvicorn, "run", lambda target, **kwargs: captured.update(kwargs))
    monkeypatch.setattr(arango_admin, "maybe_bootstrap_configured_database", lambda: None)
    runpy.run_path(str(_REPO / "main.py"), run_name="__main__")
    assert captured["proxy_headers"] is True
    assert "forwarded_allow_ips" not in captured


def test_the_byoc_entrypoint_leaves_the_trusted_proxies_to_forwarded_allow_ips(monkeypatch) -> None:
    loader = SourceFileLoader("byoc_entrypoint_forwarded", str(_REPO / "entrypoint"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec
    ep = importlib.util.module_from_spec(spec)
    loader.exec_module(ep)

    argv: list[str] = []
    monkeypatch.setattr(os, "chdir", lambda path: None)
    monkeypatch.setattr(os, "execvp", lambda file, args: argv.extend(args))
    monkeypatch.setattr(ep, "_ensure_dependencies", lambda root: None)
    monkeypatch.setattr(ep, "_load_baked_env", lambda path: None)
    monkeypatch.setenv("PYTHONPATH", "")
    monkeypatch.setenv("ARANGO_SPARQL_UI_DIR", "unused")
    monkeypatch.setenv("ARANGO_URL", "https://db.example:8529")
    ep.main()

    assert "--proxy-headers" in argv
    assert "--forwarded-allow-ips" not in argv


def _as_served(monkeypatch: pytest.MonkeyPatch, trusted: str | None) -> TestClient:
    """The app as ``serve`` hands it to uvicorn, with ``FORWARDED_ALLOW_IPS`` set
    to ``trusted`` (unset when ``None``). The test client's peer is ``testclient``."""
    if trusted is None:
        monkeypatch.delenv("FORWARDED_ALLOW_IPS", raising=False)
    else:
        monkeypatch.setenv("FORWARDED_ALLOW_IPS", trusted)
    kwargs = _serve_kwargs(monkeypatch)
    config = uvicorn.Config(kwargs.pop("target"), **kwargs, log_config=None)
    config.load()
    monkeypatch.setattr(svc, "_compute_bucket", security._TokenBucket(1))
    return TestClient(config.loaded_app)


def _validate(client: TestClient, forwarded_for: str) -> int:
    return client.post("/validate", json=_VALIDATE, headers={"X-Forwarded-For": forwarded_for}).status_code


def test_a_made_up_forwarded_for_from_an_untrusted_peer_does_not_buy_a_new_budget(monkeypatch) -> None:
    client = _as_served(monkeypatch, trusted=None)
    assert [_validate(client, f"203.0.113.{n}") for n in range(1, 4)] == [200, 429, 429]


def test_a_named_proxy_s_forwarded_for_is_believed(monkeypatch) -> None:
    """Behind a proxy the operator names, each client it forwards has its own budget."""
    client = _as_served(monkeypatch, trusted="testclient")
    assert _validate(client, "203.0.113.1") == 200
    assert _validate(client, "203.0.113.2") == 200
    assert _validate(client, "203.0.113.1") == 429


def test_trusting_every_peer_is_what_let_the_header_buy_budgets(monkeypatch) -> None:
    """The setting the launchers used to pass, for contrast: every made-up value is a new client."""
    client = _as_served(monkeypatch, trusted="*")
    assert [_validate(client, f"203.0.113.{n}") for n in range(1, 4)] == [200, 200, 200]
