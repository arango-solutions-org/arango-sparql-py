"""Importing the template library must not boot the service (PR #305).

``arango_sparql.templates`` once imported its Update check from
``arango_sparql.service.protocol``. Any import under ``arango_sparql.service``
runs the service package's ``__init__``: it builds the FastAPI app, runs the
startup guards, and calls ``load_dotenv()``, which copies a ``.env`` from the
working directory into ``os.environ``. A library caller filling a template
would have loaded that file's secrets into its process.

The suite's own process has already imported the service, so the check runs
in a fresh interpreter, in a directory holding a ``.env``.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]

_PROBE = textwrap.dedent(
    """
    import json, os, sys
    import arango_sparql.templates
    print(json.dumps({
        "secret": os.environ.get("TEMPLATES_IMPORT_PROBE_SECRET"),
        "service": sorted(m for m in sys.modules if m.startswith("arango_sparql.service")),
        "fastapi": "fastapi" in sys.modules,
    }))
    """
)


def _import_templates_in(directory: Path) -> dict[str, object]:
    env = {k: v for k, v in os.environ.items() if k != "TEMPLATES_IMPORT_PROBE_SECRET"}
    # The checkout under test first, so a PR worktree is what gets imported.
    env["PYTHONPATH"] = os.pathsep.join(p for p in (str(_REPO), env.get("PYTHONPATH", "")) if p)
    done = subprocess.run(
        [sys.executable, "-c", _PROBE],
        cwd=directory,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=True,
    )
    return json.loads(done.stdout.strip().splitlines()[-1])


def test_importing_templates_does_not_load_dotenv(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("TEMPLATES_IMPORT_PROBE_SECRET=from-dotenv\n")

    seen = _import_templates_in(tmp_path)

    assert seen["secret"] is None


def test_importing_templates_does_not_import_the_service(tmp_path: Path) -> None:
    seen = _import_templates_in(tmp_path)

    assert seen["service"] == []
    assert seen["fastapi"] is False
