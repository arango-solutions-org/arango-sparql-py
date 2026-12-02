"""Cross-validation: a lone FILTER on a false constant drops every row (#225).

rdflib builds a group's ``Filter`` only when the collected expression is
truthy, and a lone constant is an rdflib ``Literal`` whose truth value is its
Python value, so ``FILTER(false)``, ``FILTER(0)`` and ``FILTER("")`` used to
vanish and keep every row (RDFLib/rdflib#3381). ``parse_sparql`` now keeps
them. Each shape runs through the in-memory interpreter on the stores the
neighbouring cross tests build, and is compared with pyoxigraph. The
interpreter does not run sub-selects; ``tests/translate/test_parser.py`` checks
that position on the algebra.
"""

from __future__ import annotations

from typing import Any

import pytest

from arango_sparql.api import translate
from arango_sparql.translate.resolver import SchemaResolver
from tests.cross.test_nested_optional_scope_cross import DATA, EX, MODELS
from tests.helpers.aql_interp import run_aql_subset
from tests.helpers.oxi import (
    assert_bindings_equal,
    drop_null_bindings,
    load_store_from_string,
    normalize_oxi_row,
    oxi_bindings,
)

pytest.importorskip("pyoxigraph", reason="pyoxigraph required for cross tests")

PREFIXES = f"PREFIX : <{EX}> PREFIX xsd: <http://www.w3.org/2001/XMLSchema#> "

#: Constants whose effective boolean value is false (SPARQL 1.1 §17.2.2).
FALSE_CONSTANTS = ["false", "0", "0.0", "0e0", '""', '""@en', "(false)", '"false"^^xsd:boolean']

POSITIONS = [
    pytest.param("SELECT ?s ?n WHERE {{ ?s :name ?n FILTER({c}) }}", id="after_triples"),
    pytest.param("SELECT ?s ?n WHERE {{ FILTER({c}) ?s :name ?n }}", id="before_triples"),
    pytest.param("SELECT ?s ?n WHERE {{ ?s a :Person {{ ?s :name ?n FILTER({c}) }} }}", id="nested_group"),
    pytest.param("SELECT ?s ?a WHERE {{ ?s :name ?n OPTIONAL {{ ?s :age ?a FILTER({c}) }} }}", id="optional"),
    pytest.param("SELECT ?s ?v WHERE {{ {{ ?s :name ?v FILTER({c}) }} UNION {{ ?s :age ?v }} }}", id="union"),
    pytest.param("SELECT ?s ?n WHERE {{ ?s :name ?n MINUS {{ ?s :age ?a FILTER({c}) }} }}", id="minus"),
    pytest.param(
        "SELECT ?s ?n WHERE {{ ?s :name ?n FILTER EXISTS {{ ?s :age ?a FILTER({c}) }} }}", id="exists"
    ),
    pytest.param(
        "SELECT ?s ?n WHERE {{ ?s :name ?n FILTER NOT EXISTS {{ ?s :age ?a FILTER({c}) }} }}", id="not_exists"
    ),
]


def _rows(ontology_ttl: str, docs_factory: Any, query: str) -> tuple[list[Any], list[Any]]:
    result = translate(query, resolver=SchemaResolver.from_turtle(ontology_ttl))
    actual = [drop_null_bindings(r) for r in run_aql_subset(result.aql, result.bind_vars, docs_factory())]
    expected = [normalize_oxi_row(r) for r in oxi_bindings(load_store_from_string(DATA), query)]
    return expected, actual


@pytest.mark.cross
@pytest.mark.parametrize("ontology_ttl,docs_factory", MODELS)
@pytest.mark.parametrize("constant", FALSE_CONSTANTS)
def test_false_constant_filter_drops_every_row(ontology_ttl: str, docs_factory: Any, constant: str) -> None:
    query = PREFIXES + f"SELECT ?s ?n WHERE {{ ?s :name ?n FILTER({constant}) }}"
    expected, actual = _rows(ontology_ttl, docs_factory, query)
    assert expected == [], "pyoxigraph drops every row on a false constant"
    assert actual == []


@pytest.mark.cross
@pytest.mark.parametrize("ontology_ttl,docs_factory", MODELS)
@pytest.mark.parametrize("position", POSITIONS)
def test_false_constant_filter_matches_oxigraph_in_every_position(
    ontology_ttl: str, docs_factory: Any, position: str
) -> None:
    query = PREFIXES + position.format(c="false")
    expected, actual = _rows(ontology_ttl, docs_factory, query)
    assert_bindings_equal(expected, actual)


@pytest.mark.cross
@pytest.mark.parametrize("ontology_ttl,docs_factory", MODELS)
@pytest.mark.parametrize("constant", ["true", "1"])
def test_true_constant_filter_keeps_every_row(ontology_ttl: str, docs_factory: Any, constant: str) -> None:
    query = PREFIXES + f"SELECT ?s ?n WHERE {{ ?s :name ?n FILTER({constant}) }}"
    expected, actual = _rows(ontology_ttl, docs_factory, query)
    assert expected, "pyoxigraph keeps every named person; an empty answer would not discriminate"
    assert_bindings_equal(expected, actual)


@pytest.mark.cross
@pytest.mark.parametrize("ontology_ttl,docs_factory", MODELS)
@pytest.mark.parametrize("constant", ["false", "true"])
def test_ask_on_a_constant_filter_matches_oxigraph(
    ontology_ttl: str, docs_factory: Any, constant: str
) -> None:
    query = PREFIXES + f"ASK {{ ?s :name ?n FILTER({constant}) }}"
    result = translate(query, resolver=SchemaResolver.from_turtle(ontology_ttl))
    lines = result.aql.strip().splitlines()
    assert lines[0] == "RETURN LENGTH(" and lines[-1] == ") > 0", result.aql
    actual = bool(run_aql_subset("\n".join(lines[1:-1]), result.bind_vars, docs_factory()))
    assert actual is bool(load_store_from_string(DATA).query(query))
