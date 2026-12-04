"""Cross-validation: an aggregate over a value that errors is unbound (#237).

SPARQL 1.1 §18.5.1: Sum, Avg, Min and Max over a group with an error in it
(an unbound value, ``1/0``, a value that is not a number) are an error, and
the aggregate projects as unbound. The translator counted only an unbound
*variable*, so an argument expression that errors (``IF(…, 1, 1/0)``) was
skipped and the sum came back bound. AQL's SUM / AVG are null over a value
that is not a number, but an ungrouped SUM read that null as 0, and a
comparison on it read null as a value. Each shape runs through the
in-memory interpreter on the stores the neighbouring cross tests build and
is compared with pyoxigraph; ``tests/integration/test_aggregate_errors_live.py``
runs them on ArangoDB.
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

_ERRING = "IF(?k = :c, 1, 1/0)"

CASES = [
    # The issue's shape, and the same argument under AVG and MIN.
    pytest.param(
        f"SELECT ?s (SUM({_ERRING}) AS ?t) WHERE {{ ?s :knows ?k }} GROUP BY ?s", id="sum_of_an_error"
    ),
    pytest.param(
        f"SELECT ?s (AVG({_ERRING}) AS ?t) WHERE {{ ?s :knows ?k }} GROUP BY ?s", id="avg_of_an_error"
    ),
    pytest.param(
        f"SELECT ?s (MIN({_ERRING}) AS ?t) WHERE {{ ?s :knows ?k }} GROUP BY ?s", id="min_of_an_error"
    ),
    # A SUM over strings: unbound, and no longer 0 when ungrouped.
    pytest.param("SELECT ?s (SUM(?n) AS ?t) WHERE { ?s :name ?n } GROUP BY ?s", id="grouped_sum_of_strings"),
    pytest.param("SELECT (SUM(?n) AS ?t) WHERE { ?s :name ?n }", id="ungrouped_sum_of_strings"),
    pytest.param(
        "SELECT ?s (SUM(?n) AS ?t) WHERE { ?s :name ?n } GROUP BY ?s HAVING(!(SUM(?n) > 25))",
        id="negated_having_on_a_sum_of_strings",
    ),
    # Still answered as before.
    pytest.param("SELECT (SUM(?a) AS ?t) WHERE { ?s :age ?a }", id="ungrouped_sum"),
    pytest.param(
        "SELECT (SUM(?a) AS ?t) WHERE { ?s :age ?a FILTER(?a > 100) }", id="ungrouped_sum_of_no_rows"
    ),
    pytest.param(
        "SELECT (AVG(?a) AS ?t) WHERE { ?s :age ?a FILTER(?a > 100) }", id="ungrouped_avg_of_no_rows"
    ),
    pytest.param(
        "SELECT ?s (SUM(?a) AS ?t) WHERE { ?s :age ?a } GROUP BY ?s HAVING(SUM(?a) > 25)",
        id="having_on_a_sum",
    ),
    pytest.param(
        "SELECT ?s (SUM(COALESCE(?a, 0)) AS ?t) WHERE { ?s a :Person OPTIONAL { ?s :age ?a } } GROUP BY ?s",
        id="sum_of_a_coalesce",
    ),
    pytest.param(
        "SELECT ?s (SUM(?a) AS ?t) WHERE { ?s a :Person OPTIONAL { ?s :age ?a } } GROUP BY ?s",
        id="sum_of_an_optional_value",
    ),
    pytest.param("SELECT ?s (SUM(?a * 2) AS ?t) WHERE { ?s :age ?a } GROUP BY ?s", id="sum_of_arithmetic"),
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
def test_an_aggregate_over_an_error_is_unbound_as_in_oxigraph(
    ontology_ttl: str, docs_factory: Any, sparql: str
) -> None:
    expected, actual = rows(ontology_ttl, docs_factory(), sparql)
    assert_bindings_equal(expected, actual)
