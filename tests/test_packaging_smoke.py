"""Cheapest possible smoke test — proves the package imports and
the FastAPI app object exists. Mirror of
``arango-cypher-py/tests/test_packaging_smoke.py``.
"""

from __future__ import annotations

import importlib.metadata
import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

_REPO = Path(__file__).resolve().parents[1]


def test_package_imports() -> None:
    import arango_sparql

    assert arango_sparql.__version__


def test_service_app_constructs() -> None:
    from arango_sparql.service import app

    assert app.title == "Arango SPARQL"


def test_health_route_registered() -> None:
    from fastapi.testclient import TestClient

    from arango_sparql.service import app

    client = TestClient(app)
    resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["version"]


def test_parse_sparql_roundtrip() -> None:
    """Confirm rdflib is wired correctly and our parser wrapper returns
    a :class:`ParsedSparql` with an algebra root carrying a ``.name``
    attribute plus the explicit projection list captured from the
    parse tree."""
    from arango_sparql.translate.parser import parse_sparql

    parsed = parse_sparql("SELECT ?s WHERE { ?s ?p ?o }")
    assert hasattr(parsed.algebra, "name")
    assert parsed.explicit_projection is not None
    assert [str(v) for v in parsed.explicit_projection] == ["s"]


def _modules_outside(requirements: list[str]) -> list[str]:
    """The top-level modules installed here that an install of *requirements*
    alone would not have: those of every distribution they do not reach."""
    reached: set[tuple[str, str]] = set()
    pending = [Requirement(r) for r in requirements]
    while pending:
        requirement = pending.pop()
        name = canonicalize_name(requirement.name)
        # "" evaluates the markers of a requirement that needs no extra.
        for extra in {"", *requirement.extras}:
            if (name, extra) in reached:
                continue
            reached.add((name, extra))
            try:
                needs = importlib.metadata.requires(name) or []
            except importlib.metadata.PackageNotFoundError:
                continue  # for another platform or Python
            for need in map(Requirement, needs):
                if need.marker is None or need.marker.evaluate({"extra": extra}):
                    pending.append(need)
    allowed = {name for name, _ in reached} | {"arango-sparql-py"}
    return sorted(
        module
        for module, owners in importlib.metadata.packages_distributions().items()
        if allowed.isdisjoint(map(canonicalize_name, owners))
    )


def test_a_plain_install_can_translate() -> None:
    """CI installs the extras, so it cannot see a module that the translator
    imports and only an extra declares: ``pip install arango-sparql-py`` could
    translate nothing after #336. Here every module the core dependencies do
    not bring is made unimportable."""
    project = tomllib.loads((_REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    blocked = _modules_outside(project["dependencies"])
    assert "pytest" in blocked and "rdflib" not in blocked  # the split itself works
    code = """
import json, sys
for name in json.loads(sys.argv[1]):
    sys.modules[name] = None
import arango_sparql.partition
from arango_sparql.api import translate
from arango_sparql.translate.resolver import SchemaResolver
resolver = SchemaResolver.from_turtle(sys.argv[2])
print(translate("SELECT ?x WHERE { ?x a <http://ex.org/Site> }", resolver=resolver).aql)
"""
    ontology = """
    @prefix owl:  <http://www.w3.org/2002/07/owl#> .
    @prefix phys: <https://arango.solutions/phys#> .
    <http://ex.org/Site> a owl:Class ; phys:collectionName "sites" .
    """
    # The checkout under test first, so a PR worktree is what gets imported.
    path = os.pathsep.join(p for p in (str(_REPO), os.environ.get("PYTHONPATH", "")) if p)
    proc = subprocess.run(
        [sys.executable, "-c", code, json.dumps(blocked), ontology],
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONPATH": path},
        cwd=_REPO,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "FOR doc1 IN" in proc.stdout
