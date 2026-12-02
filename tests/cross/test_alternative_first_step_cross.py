"""Cross-validation: an alternative that is not a path's last step joins the next one (#257).

``?s (:p|:q)/:r :c`` is the alternative to an intermediate node, then ``:r``
from that node. The alternative's UNION projected only ``?s`` when the
subject was a variable, so the intermediate the next step joins on was
dropped and every subject of ``:p`` or ``:q`` matched. An arm that can match
with no step (``:q?``) made it worse: every node did. Each shape runs through
the in-memory interpreter on the stores the neighbouring cross tests build
and is compared with pyoxigraph; ``tests/integration/test_alternative_first_step_live.py``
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

#: The collection a zero-length step reads for untyped documents: empty here.
DEFAULT_COLLECTION = "AlternativeFirstStepDocument"

CASES = [
    # The issue's shapes: an arm that can match with no step.
    pytest.param("SELECT * WHERE { ?s (:knows|:age?)/:knows :c }", id="issue"),
    pytest.param("SELECT * WHERE { ?s (:knows?|:age)/:knows :c }", id="empty_first_arm"),
    pytest.param("SELECT * WHERE { ?s (:knows|:knows?)/:knows? :b }", id="empty_arms_both_steps"),
    pytest.param("SELECT * WHERE { ?s (:knows|:likes?)/:knows ?o }", id="variable_object"),
    # No arm empty: the intermediate was dropped all the same.
    pytest.param("SELECT * WHERE { ?s (:knows|:likes)/:knows :c }", id="plain_arms"),
    pytest.param("SELECT * WHERE { ?s (:knows|:likes)/:knows ?o }", id="plain_arms_variable_object"),
    pytest.param("SELECT * WHERE { ?s ^(:knows|:likes)/:knows ?o }", id="inverse_alternative"),
    pytest.param("SELECT * WHERE { ?s (:knows|^:likes)/:email ?o }", id="inverse_arm"),
    # Already right: a constant subject, and the alternative later in the path.
    pytest.param("SELECT * WHERE { :a (:knows|:age?)/:knows ?o }", id="constant_subject"),
    pytest.param("SELECT * WHERE { ?s :knows/(:knows|:likes) ?o }", id="last_step"),
    pytest.param("SELECT * WHERE { ?s :knows/(:knows|:likes)/:knows ?o }", id="middle_step"),
]


def rows(ontology_ttl: str, docs: dict[str, list[dict[str, Any]]], sparql: str, execute: Any = None) -> Any:
    """The translator's rows (interpreted, or run by *execute*) and pyoxigraph's."""
    query = f"PREFIX : <{EX}> " + sparql
    resolver = SchemaResolver.from_turtle(ontology_ttl, default_collection=DEFAULT_COLLECTION)
    result = translate(query, resolver=resolver)
    raw = execute(result) if execute else run_aql_subset(result.aql, result.bind_vars, docs)
    actual = [drop_null_bindings(r) for r in raw]
    expected = [normalize_oxi_row(r) for r in oxi_bindings(load_store_from_string(DATA), query)]
    return expected, actual


@pytest.mark.cross
@pytest.mark.parametrize("ontology_ttl,docs_factory", MODELS)
@pytest.mark.parametrize("sparql", CASES)
def test_an_alternative_joins_the_next_step_as_in_oxigraph(
    ontology_ttl: str, docs_factory: Any, sparql: str
) -> None:
    expected, actual = rows(ontology_ttl, {DEFAULT_COLLECTION: [], **docs_factory()}, sparql)
    assert_bindings_equal(expected, actual)
