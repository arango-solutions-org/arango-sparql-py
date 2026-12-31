"""Smoke tests for the Typer CLI (:mod:`arango_sparql.cli`).

Exercises the two commands end-to-end in-process via Typer's ``CliRunner``
so the CLI wiring (argument parsing, file I/O, the translate call, and the
serve dispatch) is covered without a subprocess or a live server. Skips
cleanly when the optional ``[cli]`` extra (typer) is not installed.
"""

from __future__ import annotations

import json
import subprocess
import sys

import pytest

pytest.importorskip("typer")
from typer.testing import CliRunner  # noqa: E402

from arango_sparql.cli import app  # noqa: E402
from tests.helpers.cli import translate  # noqa: E402

runner = CliRunner()

_ONTOLOGY = """
@prefix : <http://ex.org/> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix phys: <https://arango.solutions/phys#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .

:Person a owl:Class ; phys:collectionName "Person" .
:name a owl:DatatypeProperty ; rdfs:domain :Person ; rdfs:range xsd:string .
:age a owl:DatatypeProperty ; rdfs:domain :Person ; rdfs:range xsd:integer .
"""


def _write(tmp_path, name: str, text: str):
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return p


def test_no_args_shows_help():
    # app is built with no_args_is_help=True — invoking with no command
    # prints the help listing both subcommands rather than erroring.
    result = runner.invoke(app, [])
    assert "translate" in result.output
    assert "serve" in result.output


def test_translate_prints_aql(tmp_path):
    sparql = _write(
        tmp_path,
        "q.rq",
        "PREFIX : <http://ex.org/> SELECT ?n WHERE { ?s a :Person ; :name ?n }",
    )
    onto = _write(tmp_path, "schema.ttl", _ONTOLOGY)
    result = runner.invoke(app, ["translate", str(sparql), "--ontology", str(onto)])
    assert result.exit_code == 0, result.output
    assert "FOR " in result.output
    assert "Person" in result.output


def test_translate_emits_bind_vars(tmp_path):
    sparql = _write(
        tmp_path,
        "q.rq",
        "PREFIX : <http://ex.org/> SELECT ?n WHERE { ?s a :Person ; :name ?n ; :age ?a . FILTER(?a > 30) }",
    )
    onto = _write(tmp_path, "schema.ttl", _ONTOLOGY)
    result = runner.invoke(app, ["translate", str(sparql), "--ontology", str(onto)])
    assert result.exit_code == 0, result.output
    assert "--- bind vars ---" in result.output


def test_translate_missing_file_errors():
    # exists=True on the argument → Typer rejects a nonexistent path before
    # the command body runs (non-zero exit, no traceback).
    result = runner.invoke(app, ["translate", "/no/such/file.rq"])
    assert result.exit_code != 0


def test_serve_dispatches_to_uvicorn(monkeypatch):
    # Cover the serve command body without starting a server: stub uvicorn.run
    # and assert it is handed the ASGI target + host/port from the options.
    captured: dict = {}

    def fake_run(target, **kwargs):
        captured["target"] = target
        captured["kwargs"] = kwargs

    monkeypatch.setattr("uvicorn.run", fake_run)
    result = runner.invoke(app, ["serve", "--port", "9123", "--host", "127.0.0.1"])
    assert result.exit_code == 0, result.output
    assert captured["target"] == "arango_sparql.service:app"
    assert captured["kwargs"]["port"] == 9123
    assert captured["kwargs"]["host"] == "127.0.0.1"


# ---------------------------------------------------------------------------
# translate --mapping-file
# ---------------------------------------------------------------------------

_PREFIXES = "PREFIX : <urn:arango-sparql:concept#>\nPREFIX fn: <urn:arango-sparql:fn#>\n"
_SEARCH = _PREFIXES + 'SELECT ?t WHERE { ?t a :Ticket ; fn:matchesText (:body "late") }'
_NARROWED = _PREFIXES + (
    'SELECT ?t WHERE { ?t a :Ticket ; :status "open" . (?t ?s) fn:matchesText (:body "late" 5) }'
)


def _mapping(**ticket) -> dict:
    """A mapping whose tickets have a text index, as ``/schema/introspect`` gives it."""
    entity = {
        "style": "COLLECTION",
        "collectionName": "tickets",
        "properties": {"body": {"field": "text_body"}, "status": {}, "org": {"field": "org_id"}},
        "textIndexes": [{"view": "ticket_texts", "analyzer": "text_en", "fields": ["text_body"]}],
        **ticket,
    }
    return {"physicalMapping": {"entities": {"Ticket": entity}, "relationships": {}}}


@pytest.mark.parametrize("wrapped", [False, True], ids=["mapping", "introspect answer"])
def test_a_text_query_translates_offline_with_a_mapping_file(tmp_path, wrapped):
    mapping = {"status": "ready", "mapping": _mapping()} if wrapped else _mapping()
    result = translate(tmp_path, _SEARCH, mapping=mapping)
    assert result.exit_code == 0, result.output
    assert result.stdout.startswith("FOR doc1 IN @@c1_ticket_texts SEARCH ")
    assert "doc1.text_body" in result.stdout
    assert "= 'text_en'" in result.stdout
    assert result.stderr == ""


def test_an_ontology_names_the_classes_and_the_mapping_file_the_indexes(tmp_path):
    ontology = """
        @prefix : <http://ex.org/> .
        @prefix owl: <http://www.w3.org/2002/07/owl#> .
        @prefix phys: <https://arango.solutions/phys#> .
        :Ticket a owl:Class .
        :body a owl:DatatypeProperty ; phys:attributeName "text_body" .
    """
    onto = _write(tmp_path, "schema.ttl", ontology)
    query = _SEARCH.replace("urn:arango-sparql:concept#", "http://ex.org/")
    result = translate(tmp_path, query, "--ontology", str(onto), mapping=_mapping())
    assert result.exit_code == 0, result.output
    assert "= 'ticket_texts'" in result.stdout
    assert "= 'tickets'" in result.stdout


def test_advisories_go_to_standard_error(tmp_path):
    result = translate(tmp_path, _NARROWED, mapping=_mapping())
    assert result.exit_code == 0, result.output
    assert result.stderr.startswith("W_SEARCH_LIMIT_FIRST: ")
    assert "W_SEARCH_LIMIT_FIRST" not in result.stdout


@pytest.mark.parametrize(
    ("sparql", "code"),
    [
        (_SEARCH.replace(":body", ":status"), "E_SEARCH_INDEX_MISSING"),
        (_SEARCH.replace("matchesText", "matchesTxt"), "E_PREDICATE"),
        # A mapping file describes a real database, so an unknown class is refused.
        (_SEARCH.replace(":Ticket", ":Nope"), "E_SCHEMA_RESOLVE"),
        ("SELECT ?x WHERE {", "E_SPARQL_PARSE"),
    ],
    ids=lambda v: v if v.startswith("E_") else "",
)
def test_a_refusal_is_one_message_and_no_traceback(tmp_path, sparql, code):
    result = translate(tmp_path, sparql, mapping=_mapping())
    assert (result.exit_code, result.stdout) == (1, "")
    assert result.stderr.startswith(f"{code}: ")
    assert "Traceback" not in result.stderr
    assert "--mapping-file" not in result.stderr


def test_a_search_without_a_mapping_file_says_what_to_pass(tmp_path):
    result = translate(tmp_path, _SEARCH)
    assert (result.exit_code, result.stdout) == (1, "")
    assert result.stderr.startswith("E_PREDICATE: ")
    assert "--mapping-file" in result.stderr


@pytest.mark.parametrize(
    ("content", "why"),
    [
        ({"status": "pending", "mapping": {}}, "still running"),
        ({}, "holds no mapping"),
        ([1], "must be a dict"),
        ({"physicalMapping": []}, "physicalMapping"),
    ],
)
def test_an_unusable_mapping_file_is_reported(tmp_path, content, why):
    result = translate(tmp_path, _SEARCH, mapping=content)
    assert (result.exit_code, result.stdout) == (1, "")
    assert result.stderr.startswith("Failed to load the schema: ")
    assert why in result.stderr


def test_a_tenant_restricts_the_rows_and_none_is_said_to(tmp_path):
    scope = {"role": "tenant_scoped", "tenantEntity": "Org", "tenantField": "org_id"}
    mapping = _mapping(tenantScope=scope)
    scoped = translate(tmp_path, _SEARCH, "--tenant", "acme", mapping=mapping)
    assert scoped.exit_code == 0, scoped.output
    assert ".org_id ==" in scoped.stdout and "'acme'" in scoped.stdout
    assert scoped.stderr == ""
    unscoped = translate(tmp_path, _SEARCH, mapping=mapping)
    assert "org_id" not in unscoped.stdout
    assert "not filtered" in unscoped.stderr


_RUN = "from arango_sparql.cli import app; app()"


def test_only_the_translation_is_on_standard_output(tmp_path):
    """In a process of its own: the service logs to standard output when it is imported."""
    query = _write(tmp_path, "q.rq", _SEARCH)
    mapping = _write(tmp_path, "m.json", json.dumps(_mapping()))
    run = subprocess.run(
        [sys.executable, "-c", _RUN, "translate", str(query), "--mapping-file", str(mapping)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert run.returncode == 0, run.stderr
    assert run.stdout.startswith("FOR doc1 IN @@c1_ticket_texts SEARCH ")
