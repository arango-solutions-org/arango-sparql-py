"""Integration runs never write to a remote ArangoDB by accident.

``arango_sparql.service.app`` loads a developer's ``.env`` on import (its
``load_dotenv()`` searches upward), and a nested pytest run inherited its
``ARANGO_URL`` and loaded W3C collections into a shared cluster
(2026-10-28). These pin the guard and the nested run's environment.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from tests.integration import conftest as integration
from tests.w3c import analyze_coverage


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost:8532",
        "http://LOCALHOST:8532",
        "http://localhost.:8532",
        "http://127.0.0.1:28529",
        "http://127.0.0.2:8529",
        "http://[::1]:8529",
        "http://[0:0:0:0:0:0:0:1]:8529",
    ],
)
def test_a_loopback_target_is_allowed(url: str) -> None:
    integration.refuse_remote_target(url)


@pytest.mark.parametrize(
    "url",
    ["http://10.0.0.5:8529", "http://localhost.example.com:8529", "http://[2001:db8::1]:8529", "http://"],
)
def test_a_non_loopback_target_is_refused(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    monkeypatch.delenv(integration.ALLOW_REMOTE_ENV, raising=False)
    with pytest.raises(integration.RemoteTestTargetError):
        integration.refuse_remote_target(url)


def test_a_remote_target_is_refused_with_how_to_fix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(integration.ALLOW_REMOTE_ENV, raising=False)
    with pytest.raises(integration.RemoteTestTargetError) as caught:
        integration.refuse_remote_target("https://prod.demo.pilot.arango.ai")
    message = str(caught.value)
    assert "'prod.demo.pilot.arango.ai'" in message
    assert integration.ALLOW_REMOTE_ENV in message


def test_a_remote_target_needs_an_explicit_opt_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(integration.ALLOW_REMOTE_ENV, "1")
    integration.refuse_remote_target("https://cluster.example:8529")


def test_integration_mode_checks_the_resolved_target(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RUN_INTEGRATION", "1")
    monkeypatch.delenv(integration.ALLOW_REMOTE_ENV, raising=False)
    monkeypatch.setattr(integration, "DEFAULT_ARANGO_URL", "https://cluster.example:8529")
    with pytest.raises(integration.RemoteTestTargetError):
        integration.integration_enabled()


def test_integration_mode_off_checks_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RUN_INTEGRATION", raising=False)
    monkeypatch.setattr(integration, "DEFAULT_ARANGO_URL", "https://cluster.example:8529")
    assert integration.integration_enabled() is False


#: A live test that takes no fixture and has no gate of its own.
_UNGATED = (
    "tests/integration/test_label_arrays_live.py"
    "::test_the_analyzer_and_the_translator_read_label_arrays_end_to_end"
)


@pytest.mark.parametrize(
    ("run_integration", "outcome", "why"),
    [(None, "1 skipped", "set RUN_INTEGRATION=1"), ("1", "1 error", "RemoteTestTargetError")],
)
def test_a_live_test_without_its_own_gate_is_still_gated(
    run_integration: str | None, outcome: str, why: str
) -> None:
    env = {k: v for k, v in os.environ.items() if k not in ("RUN_INTEGRATION", integration.ALLOW_REMOTE_ENV)}
    env["ARANGO_URL"] = "http://cluster.invalid:8529"  # reserved name: never resolves
    if run_integration:
        env["RUN_INTEGRATION"] = run_integration
    run = subprocess.run(
        [sys.executable, "-m", "pytest", _UNGATED, "-q", "-rs", "-p", "no:cacheprovider"],
        cwd=Path(__file__).resolve().parent.parent,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert outcome in run.stdout, run.stdout + run.stderr
    assert why in run.stdout


def test_the_nested_live_run_gets_this_runs_target_not_a_loaded_env(monkeypatch: pytest.MonkeyPatch) -> None:
    # The process environment says prod.demo (as after the app loaded a
    # .env); the nested run must still get the target this run resolved.
    monkeypatch.setenv("RUN_INTEGRATION", "1")
    monkeypatch.setenv("ARANGO_URL", "https://prod.demo.pilot.arango.ai")
    monkeypatch.setenv("ARANGO_DB", "IAM")
    seen: dict[str, Any] = {}

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.update(kwargs["env"])
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="stopped by the test")

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(RuntimeError, match="stopped by the test"):
        analyze_coverage.analyze_live()
    assert seen["ARANGO_URL"] == integration.DEFAULT_ARANGO_URL
    assert seen["ARANGO_TEST_DB"] == integration.DEFAULT_ARANGO_DB
    assert seen["RUN_INTEGRATION"] == "1"


def test_the_nested_run_env_pins_the_target(monkeypatch: pytest.MonkeyPatch) -> None:
    # Needs no W3C corpus, so it runs in every CI job (the end-to-end test
    # above skips where the corpus is absent).
    monkeypatch.setenv("ARANGO_URL", "https://prod.demo.pilot.arango.ai")
    monkeypatch.setenv("ARANGO_TEST_DB", "IAM")
    monkeypatch.setenv("ARANGO_PASSWORD", "from-a-dotenv")
    env = analyze_coverage._nested_run_env()
    assert env["ARANGO_URL"] == integration.DEFAULT_ARANGO_URL
    assert env["ARANGO_TEST_DB"] == integration.DEFAULT_ARANGO_DB
    assert env["ARANGO_PASSWORD"] == integration.DEFAULT_ARANGO_PASSWORD
    # ARANGO_DB goes back to its value before any .env was loaded, not to
    # the test database (the service's background schema warm reads it).
    assert env.get("ARANGO_DB") == integration._ARANGO_DB_AT_IMPORT
