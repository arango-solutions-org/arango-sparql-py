"""Run ``arango-sparql-py translate`` in process."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from typer.testing import CliRunner, Result

from arango_sparql.cli import app


def translate(folder: Path, sparql: str, *options: str, mapping: Any = None) -> Result:
    """``translate`` on files written to *folder*; *mapping* is saved as the mapping file."""
    query = folder / "query.rq"
    query.write_text(sparql, encoding="utf-8")
    if mapping is not None:
        saved = folder / "mapping.json"
        saved.write_text(json.dumps(mapping), encoding="utf-8")
        options = ("--mapping-file", str(saved), *options)
    return CliRunner().invoke(app, ["translate", str(query), *options])


def printed(aql: str, bind_vars: dict[str, Any]) -> str:
    """What the command prints for a translation."""
    lines = [aql, *(["--- bind vars ---"] if bind_vars else [])]
    return "\n".join([*lines, *(f"  {k} = {v!r}" for k, v in bind_vars.items())]) + "\n"
