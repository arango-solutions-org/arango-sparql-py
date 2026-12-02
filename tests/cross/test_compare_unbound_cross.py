"""Cross-validation: a comparison or boolean operator on an unbound value is an error (#238).

A variable an OPTIONAL, a VALUES ``UNDEF`` or a UNION arm leaves unbound is
AQL ``null`` in that row, and AQL reads ``null`` as a value: ``null != "x"``
and ``null < 1`` are true, ``!(null == "x")`` is true, ``null NOT IN [1]`` is
true. SPARQL reads it as an error, which drops the row in a FILTER and leaves
a BIND's target unbound (§17.2). Each shape runs through the in-memory
interpreter on the stores the neighbouring cross tests build and is compared
with pyoxigraph; ``tests/integration/test_compare_unbound_live.py`` runs the
same shapes on ArangoDB.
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

_EMAIL = "SELECT ?s ?k ?e WHERE {{ ?s :knows ?k OPTIONAL {{ ?k :email ?e }} FILTER({f}) }}"
_AGE = "SELECT ?s ?a WHERE {{ ?s a :Person OPTIONAL {{ ?s :age ?a }} FILTER({f}) }}"
_AGE_EMAIL = (
    "SELECT ?s ?a WHERE {{ ?s a :Person OPTIONAL {{ ?s :age ?a }} OPTIONAL {{ ?s :email ?e }} FILTER({f}) }}"
)

CASES = [
    # The issue's query.
    pytest.param(_EMAIL.format(f='?e != "b@x.org"'), id="issue"),
    pytest.param(_EMAIL.format(f='?e < "z"'), id="less_than"),
    pytest.param(_AGE.format(f="?a <= 45"), id="less_or_equal"),
    pytest.param(_AGE.format(f="?a != 30"), id="not_equal_number"),
    pytest.param(_EMAIL.format(f='!(?e = "b@x.org")'), id="not_equal_by_negation"),
    pytest.param(_AGE.format(f="!(?a > 25)"), id="negated_greater"),
    pytest.param(_EMAIL.format(f='!(?e = "b@x.org" || ?e = "e@x.org")'), id="negated_or"),
    pytest.param(_AGE_EMAIL.format(f='!(?a > 25 && ?e != "x")'), id="negated_and"),
    pytest.param(_AGE_EMAIL.format(f='!(?a > 25 || ?e != "x")'), id="negated_or_two_variables"),
    pytest.param(_AGE.format(f="!(?a > 25 && ?unbound = 1)"), id="negated_and_with_an_error"),
    pytest.param(_AGE.format(f="!(?a > 25 || ?unbound = 1)"), id="negated_or_with_an_error"),
    pytest.param(_EMAIL.format(f='?e != "b@x.org" || true'), id="error_or_true"),
    pytest.param(_EMAIL.format(f='!(?e = "b@x.org" && false)'), id="negated_error_and_false"),
    pytest.param(_AGE.format(f="?a NOT IN (30, 40)"), id="not_in"),
    pytest.param(_AGE.format(f="!(?a IN (30, 40))"), id="negated_in"),
    pytest.param(
        "SELECT ?s ?a WHERE { ?s a :Person ; :age ?a OPTIONAL { ?s :knows ?k . ?k :age ?b } "
        "FILTER(?a NOT IN (?b, 99)) }",
        id="not_in_an_unbound_member",
    ),
    pytest.param(
        "SELECT ?s ?x WHERE { ?s a :Person VALUES ?x { :b UNDEF } FILTER(?x != :b) }", id="values_undef"
    ),
    pytest.param(
        "SELECT ?s ?x WHERE { ?s a :Person VALUES ?x { 1 UNDEF } FILTER(?x < 2) }", id="values_undef_less"
    ),
    pytest.param(
        'SELECT ?s ?v WHERE { { ?s :name ?v } UNION { ?s :knows ?k } FILTER(!(?v = "A")) }', id="union_arm"
    ),
    pytest.param(
        "SELECT ?s ?y WHERE { ?s a :Person OPTIONAL { ?s :age ?a } BIND(?a + 1 AS ?y) FILTER(?y != 31) }",
        id="bind_over_an_unbound_value",
    ),
    pytest.param("SELECT ?s WHERE { ?s :name ?n FILTER(!(?n * 2 > 1)) }", id="arithmetic_error_negated"),
    pytest.param("SELECT ?s WHERE { ?s :name ?n FILTER(?n * 2 < 1) }", id="arithmetic_error_less"),
    # Still answered as before: equality, and a guard that reads BOUND.
    pytest.param(_EMAIL.format(f='?e = "b@x.org"'), id="equal"),
    pytest.param(_EMAIL.format(f='!BOUND(?e) || ?e != "b@x.org"'), id="bound_guard"),
]

#: A BIND of a comparison on an unbound value leaves its target unbound.
BIND_CASES = [
    pytest.param(
        'SELECT ?s ?k ?t WHERE { ?s :knows ?k OPTIONAL { ?k :email ?e } BIND(?e != "b@x.org" AS ?t) }',
        id="bind_not_equal",
    ),
    pytest.param(
        "SELECT ?s ?t WHERE { ?s a :Person OPTIONAL { ?s :age ?a } BIND(!(?a > 25) AS ?t) }",
        id="bind_negation",
    ),
    pytest.param(
        "SELECT ?s ?t WHERE { ?s a :Person OPTIONAL { ?s :age ?a } BIND(?a > 25 || false AS ?t) }",
        id="bind_or",
    ),
]

#: Shapes the interpreter cannot evaluate (a ternary inside a function's
#: arguments), run on ArangoDB only.
LIVE_ONLY = [
    pytest.param(
        'SELECT ?s ?t WHERE { ?s a :Person OPTIONAL { ?s :age ?a } BIND(COALESCE(?a > 25, "none") AS ?t) }',
        id="bind_coalesce",
    ),
]


def _text_booleans(row: dict[str, Any]) -> dict[str, Any]:
    """pyoxigraph's rows hold a boolean as its lexical form."""
    return {k: str(v).lower() if isinstance(v, bool) else v for k, v in row.items()}


def rows(ontology_ttl: str, docs: dict[str, list[dict[str, Any]]], sparql: str, execute: Any = None) -> Any:
    """The translator's rows (interpreted, or run by *execute*) and pyoxigraph's."""
    query = f"PREFIX : <{EX}> " + sparql
    result = translate(query, resolver=SchemaResolver.from_turtle(ontology_ttl))
    raw = execute(result) if execute else run_aql_subset(result.aql, result.bind_vars, docs)
    actual = [_text_booleans(drop_null_bindings(r)) for r in raw]
    expected = [normalize_oxi_row(r) for r in oxi_bindings(load_store_from_string(DATA), query)]
    return expected, actual


@pytest.mark.cross
@pytest.mark.parametrize("ontology_ttl,docs_factory", MODELS)
@pytest.mark.parametrize("sparql", CASES + BIND_CASES)
def test_an_unbound_operand_is_an_error_as_in_oxigraph(
    ontology_ttl: str, docs_factory: Any, sparql: str
) -> None:
    expected, actual = rows(ontology_ttl, docs_factory(), sparql)
    assert_bindings_equal(expected, actual)
