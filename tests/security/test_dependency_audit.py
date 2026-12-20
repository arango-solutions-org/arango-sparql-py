"""The dependency audit checks what ships: PRD §8.6 T17.

``scripts/audit_dependencies.sh`` runs pip-audit over the Python packages the
Docker image installs and over ``uv.lock``, and ``npm audit`` over the
workbench's production dependencies; ``.github/workflows/dependency-audit.yml``
runs it on every change and weekly. The audit itself needs the network, so CI
runs it, not this suite. These tests keep its three parts in step: the extras
it audits are the Dockerfile's, and the workflow runs every check.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.security

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "audit_dependencies.sh"
WORKFLOW = ROOT / ".github" / "workflows" / "dependency-audit.yml"
DOCKERFILE = ROOT / "Dockerfile"


def _extras(text: str, pattern: str) -> set[str]:
    match = re.search(pattern, text)
    assert match, f"no match for {pattern!r}"
    return {name.strip() for name in match.group(1).split(",")}


def test_the_audit_covers_the_extras_the_docker_image_installs() -> None:
    shipped = _extras(DOCKERFILE.read_text(), r'pip install [^\n]*"\.\[([a-z,]+)\]"')
    audited = _extras(SCRIPT.read_text(), r'(?m)^EXTRAS="([a-z,]+)"$')
    assert audited == shipped


def test_the_workflow_runs_every_check_on_changes_and_weekly() -> None:
    workflow = WORKFLOW.read_text()
    runs = re.findall(r"run: scripts/audit_dependencies\.sh ([a-z ]+)", workflow)
    assert sorted(check for run in runs for check in run.split()) == ["lock", "shipped", "ui"]
    for trigger in ("pull_request:", "push:", "schedule:", "- cron:"):
        assert trigger in workflow
    assert re.search(r'"pip-audit==[0-9.]+"', workflow), "pip-audit is pinned"
    assert re.search(r'"uv==[0-9.]+"', workflow), "uv is pinned"


def test_the_ui_check_audits_production_dependencies_only() -> None:
    assert "npm audit --omit=dev" in SCRIPT.read_text()


def test_the_script_refuses_an_unknown_check() -> None:
    result = subprocess.run(["bash", str(SCRIPT), "everything"], capture_output=True, text=True, check=False)
    assert result.returncode == 2
    assert "unknown check: everything" in result.stderr
