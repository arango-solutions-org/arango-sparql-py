"""Cross-validation: every string contains, starts and ends with "" (#252).

SPARQL 1.1 §17.4.3 makes ``CONTAINS(s, "")``, ``STRSTARTS(s, "")`` and
``STRENDS(s, "")`` true for every string, ``STRBEFORE(s, "")`` the empty
string and ``STRAFTER(s, "")`` the string itself. ArangoDB's
``CONTAINS(x, "")`` is false, so ``FILTER(CONTAINS(?n, ""))`` returned
nothing. Each shape runs through the in-memory interpreter (whose CONTAINS
now answers "" as ArangoDB does) on the stores the neighbouring cross tests
build and is compared with pyoxigraph;
``tests/integration/test_empty_substring_live.py`` runs them on ArangoDB.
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

CASES = [
    # The issue's query.
    pytest.param('SELECT ?s WHERE { ?s :name ?n FILTER(CONTAINS(?n, "")) }', id="contains"),
    pytest.param('SELECT ?s WHERE { ?s :name ?n FILTER(!CONTAINS(?n, "")) }', id="not_contains"),
    pytest.param('SELECT ?s WHERE { ?s :name ?n FILTER(CONTAINS(?n, "A")) }', id="contains_a_constant"),
    pytest.param('SELECT ?s WHERE { ?s :age ?a FILTER(CONTAINS(?a, "")) }', id="contains_on_a_number"),
    pytest.param(
        'SELECT ?s ?x WHERE { ?s :name ?n VALUES ?x { "" "A" "Z" } FILTER(CONTAINS(?n, ?x)) }',
        id="contains_a_variable_needle",
    ),
    pytest.param('SELECT ?s WHERE { ?s :name ?n FILTER(STRSTARTS(?n, "")) }', id="strstarts"),
    pytest.param('SELECT ?s WHERE { ?s :name ?n FILTER(STRENDS(?n, "")) }', id="strends"),
]

#: Already answered right; the interpreter has no FIND_FIRST or SUBSTRING,
#: so these run on ArangoDB only.
LIVE_ONLY = [
    pytest.param('SELECT ?s ?b WHERE { ?s :name ?n BIND(STRBEFORE(?n, "") AS ?b) }', id="strbefore"),
    pytest.param('SELECT ?s ?b WHERE { ?s :name ?n BIND(STRAFTER(?n, "") AS ?b) }', id="strafter"),
]


def rows(ontology_ttl: str, docs: dict[str, list[dict[str, Any]]], sparql: str, execute: Any = None) -> Any:
    """The translator's rows (interpreted, or run by *execute*) and pyoxigraph's."""
    query = f"PREFIX : <{EX}> " + sparql
    result = translate(query, resolver=SchemaResolver.from_turtle(ontology_ttl))
    raw = execute(result) if execute else run_aql_subset(result.aql, result.bind_vars, docs)
    actual = [drop_null_bindings(r) for r in raw]
    expected = [normalize_oxi_row(r) for r in oxi_bindings(load_store_from_string(DATA), query)]
    return expected, actual


@pytest.mark.cross
@pytest.mark.parametrize("ontology_ttl,docs_factory", MODELS)
@pytest.mark.parametrize("sparql", CASES)
def test_the_empty_substring_matches_oxigraph(ontology_ttl: str, docs_factory: Any, sparql: str) -> None:
    expected, actual = rows(ontology_ttl, docs_factory(), sparql)
    assert_bindings_equal(expected, actual)
