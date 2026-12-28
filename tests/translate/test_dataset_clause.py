"""``FROM`` / ``FROM NAMED`` are not applied, so every translation that has one says so (PRD §11.2)."""

from __future__ import annotations

import pytest

from arango_sparql.api import translate, translate_partition
from arango_sparql.translate.dataset_clause import W_DATASET_CLAUSE_IGNORED
from arango_sparql.translate.resolver import SchemaResolver

_TTL = """
@prefix owl:  <http://www.w3.org/2002/07/owl#> .
@prefix phys: <https://arango.solutions/phys#> .
@prefix ex:   <http://ex.org/> .
ex:Person a owl:Class ; phys:collectionName "Person" ; phys:mappingStyle "COLLECTION" .
"""
_WHERE = "WHERE { ?x a <http://ex.org/Person> }"


@pytest.fixture
def resolver() -> SchemaResolver:
    return SchemaResolver.from_turtle(_TTL)


def _dataset_warnings(result) -> list[dict]:
    return [w for w in result.warnings if w["code"] == W_DATASET_CLAUSE_IGNORED]


@pytest.mark.parametrize(
    ("clause", "used", "default", "named"),
    [
        ("FROM <http://g/a>", "FROM is", ["http://g/a"], []),
        ("FROM NAMED <http://g/b>", "FROM NAMED is", [], ["http://g/b"]),
        (
            "FROM <http://g/a> FROM <http://g/c> FROM NAMED <http://g/b>",
            "FROM and FROM NAMED are",
            ["http://g/a", "http://g/c"],
            ["http://g/b"],
        ),
    ],
)
def test_a_dataset_clause_is_reported_once(
    resolver: SchemaResolver, clause: str, used: str, default: list[str], named: list[str]
) -> None:
    result = translate(f"SELECT ?x {clause} {_WHERE}", resolver=resolver)
    [warning] = _dataset_warnings(result)
    assert warning["message"].startswith(used)
    assert warning["default_graphs"] == default
    assert warning["named_graphs"] == named
    assert result.schema_warnings == []


@pytest.mark.parametrize(
    "query",
    [
        f"ASK FROM <http://g/a> {_WHERE}",
        f"CONSTRUCT {{ ?x a <http://ex.org/Person> }} FROM <http://g/a> {_WHERE}",
        f"DESCRIBE ?x FROM <http://g/a> {_WHERE}",
    ],
)
def test_every_query_form_reports_it(resolver: SchemaResolver, query: str) -> None:
    assert len(_dataset_warnings(translate(query, resolver=resolver))) == 1


def test_a_federation_partition_reports_it(resolver: SchemaResolver) -> None:
    result = translate_partition(f"SELECT ?x FROM <http://g/a> {_WHERE}", resolver=resolver)
    assert len(_dataset_warnings(result)) == 1


def test_the_clause_changes_only_the_warnings(resolver: SchemaResolver) -> None:
    plain = translate(f"SELECT ?x {_WHERE}", resolver=resolver)
    clause = translate(f"SELECT ?x FROM <http://g/a> {_WHERE}", resolver=resolver)
    assert _dataset_warnings(plain) == []
    assert (clause.aql, clause.bind_vars) == (plain.aql, plain.bind_vars)
