"""ArangoDB template check path (ADR-0018 D4/D5 / #304)."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from arango_sparql.templates import (
    TemplateToCheck,
    check_arango_template,
    check_arango_templates,
)
from arango_sparql.translate.resolver import SchemaResolver

_TTL = """
@prefix : <http://ex.org/> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix phys: <https://arango.solutions/phys#> .

:Person a owl:Class ; phys:collectionName "Person" .
"""

_PREFIX = "PREFIX : <http://ex.org/>\n"


@pytest.fixture
def resolver() -> SchemaResolver:
    return SchemaResolver.from_turtle(_TTL)


def test_translate_only_ok(resolver: SchemaResolver) -> None:
    item = TemplateToCheck(
        template_id="ex:byName",
        sparql=_PREFIX + "SELECT ?s WHERE { ?s a :Person ; :name $name }",
        sample_bindings={"name": "Alice"},
    )
    out = check_arango_template(item, resolver=resolver, layout_version="layout-1")
    assert out.ok
    assert out.reason is None
    assert out.layout_version == "layout-1"
    assert out.aql is not None
    assert "Alice" not in out.aql
    assert out.bind_vars is not None
    assert "Alice" in out.bind_vars.values()
    assert out.rows is None


def test_update_refused(resolver: SchemaResolver) -> None:
    item = TemplateToCheck(
        template_id="ex:bad",
        sparql="INSERT DATA { <http://ex.org/a> <http://ex.org/p> 1 }",
    )
    out = check_arango_template(item, resolver=resolver)
    assert not out.ok
    assert out.reason is not None
    assert "read-only" in out.reason


def test_translate_failure_skipped(resolver: SchemaResolver) -> None:
    item = TemplateToCheck(
        template_id="ex:broken",
        sparql="SELECT ?s WHERE { ?s a }",  # incomplete — parse error
    )
    out = check_arango_template(item, resolver=resolver)
    assert not out.ok
    assert out.reason is not None
    assert "translate failed" in out.reason


def test_sample_run_ok(resolver: SchemaResolver) -> None:
    item = TemplateToCheck(
        template_id="ex:byName",
        sparql=_PREFIX + "SELECT ?s WHERE { ?s a :Person ; :name $name }",
        sample_bindings={"name": "Alice"},
    )
    db = MagicMock()
    db.aql.explain.return_value = {"nodes": [{"type": "EnumerateCollectionNode"}]}
    cursor = MagicMock()
    cursor.__iter__ = lambda self: iter([{"s": "Person/1"}])
    cursor.close = MagicMock()
    db.aql.execute.return_value = cursor

    out = check_arango_template(item, resolver=resolver, db=db, layout_version="v2")
    assert out.ok
    assert out.rows == 1
    assert out.layout_version == "v2"
    db.aql.execute.assert_called_once()
    _, kwargs = db.aql.execute.call_args
    assert "Alice" in kwargs["bind_vars"].values()
    assert "Alice" not in kwargs.get("query", out.aql or "")


def test_sample_run_write_skipped(resolver: SchemaResolver) -> None:
    item = TemplateToCheck(
        template_id="ex:byName",
        sparql=_PREFIX + "SELECT ?s WHERE { ?s a :Person }",
    )
    db = MagicMock()
    db.aql.explain.return_value = {"nodes": [{"type": "RemoveNode"}]}

    out = check_arango_template(item, resolver=resolver, db=db)
    assert not out.ok
    assert out.reason is not None
    assert "sample run failed" in out.reason


def test_batch_preserves_order(resolver: SchemaResolver) -> None:
    items = [
        TemplateToCheck("a", "INSERT DATA { <a> <b> 1 }"),
        TemplateToCheck(
            "b",
            _PREFIX + "SELECT ?s WHERE { ?s a :Person }",
        ),
    ]
    outs = check_arango_templates(items, resolver=resolver, layout_version="L")
    assert [o.template_id for o in outs] == ["a", "b"]
    assert outs[0].ok is False
    assert outs[1].ok is True
    assert all(o.layout_version == "L" for o in outs)


def test_a_blank_the_query_does_not_use_fails_the_check(resolver: SchemaResolver) -> None:
    # A misspelled sample blank used to leave the query unfiltered, and the
    # check still reported it ok.
    item = TemplateToCheck(
        template_id="ex:misspelled",
        sparql=_PREFIX + "SELECT ?s WHERE { ?s a :Person ; :name $name }",
        sample_bindings={"nmae": "Alice"},
    )
    out = check_arango_template(item, resolver=resolver)
    assert not out.ok
    assert out.reason is not None
    assert "$nmae" in out.reason


def test_a_sub_query_that_hides_a_blank_fails_the_check(resolver: SchemaResolver) -> None:
    item = TemplateToCheck(
        template_id="ex:hidden",
        sparql=_PREFIX + "SELECT ?s WHERE { { SELECT ?s WHERE { ?s a :Person ; :name $name } } }",
        sample_bindings={"name": "Alice"},
    )
    out = check_arango_template(item, resolver=resolver)
    assert not out.ok
    assert out.reason is not None
    assert "sub-query" in out.reason
