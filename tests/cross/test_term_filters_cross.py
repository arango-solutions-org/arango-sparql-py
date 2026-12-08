"""Cross-validation: FILTER comparisons on RDF terms (#233 part 2, phase 3).

The cases are in :mod:`tests.helpers.term_filter_cases`. Each runs through the
in-memory interpreter on a triples table, PG documents and LPG documents built
from one Turtle source, and must match pyoxigraph on the same facts. For every
decided case pyoxigraph's answer is the one recorded, which comparing AQL
values does not give. The live run is in
``tests/integration/test_term_joins_live.py``.
"""

from __future__ import annotations

from typing import Any

import pytest

from arango_sparql.api import translate
from arango_sparql.errors import UnsupportedSparqlError
from arango_sparql.translate.resolver import SchemaResolver
from tests.cross.test_term_joins_cross import MODELS
from tests.helpers.aql_interp import run_aql_subset
from tests.helpers.oxi import (
    assert_bindings_equal,
    drop_null_bindings,
    load_store_from_string,
    normalize_oxi_row,
    oxi_bindings,
)
from tests.helpers.term_filter_cases import BY_VALUE, DECIDED, REFUSED, TERM_FUNCTIONS
from tests.helpers.term_join_cases import DATA, EX, query

oxi = pytest.importorskip("pyoxigraph", reason="pyoxigraph required for cross tests")


def _oxi_rows(sparql: str) -> list[dict[str, Any]]:
    return [normalize_oxi_row(r) for r in oxi_bindings(load_store_from_string(DATA), sparql)]


def _subjects(rows: list[dict[str, Any]]) -> list[str | None]:
    return sorted((r.get("s") for r in rows), key=str)


@pytest.mark.cross
@pytest.mark.parametrize("ontology_ttl,docs_factory", MODELS)
@pytest.mark.parametrize("select,expected", DECIDED)
def test_a_comparison_decided_on_terms_matches_oxigraph(
    ontology_ttl: str, docs_factory: Any, select: str, expected: list[str | None]
) -> None:
    sparql = query(select)
    expected_rows = _oxi_rows(sparql)
    assert _subjects(expected_rows) == sorted((EX + k if k else None for k in expected), key=str)
    result = translate(sparql, resolver=SchemaResolver.from_turtle(ontology_ttl))
    actual = [drop_null_bindings(r) for r in run_aql_subset(result.aql, result.bind_vars, docs_factory())]
    assert_bindings_equal(expected_rows, actual)


@pytest.mark.cross
@pytest.mark.parametrize("ontology_ttl,docs_factory", MODELS)
@pytest.mark.parametrize("select", BY_VALUE + TERM_FUNCTIONS)
def test_a_comparison_or_term_function_matches_oxigraph(
    ontology_ttl: str, docs_factory: Any, select: str
) -> None:
    sparql = query(select)
    result = translate(sparql, resolver=SchemaResolver.from_turtle(ontology_ttl))
    actual = [drop_null_bindings(r) for r in run_aql_subset(result.aql, result.bind_vars, docs_factory())]
    assert_bindings_equal(_oxi_rows(sparql), actual)


@pytest.mark.cross
@pytest.mark.parametrize("ontology_ttl,docs_factory", MODELS)
@pytest.mark.parametrize("select,expected", REFUSED)
def test_a_same_term_the_translator_cannot_decide_is_refused(
    ontology_ttl: str, docs_factory: Any, select: str, expected: list[str | None]
) -> None:
    sparql = query(select)
    assert _subjects(_oxi_rows(sparql)) == sorted((EX + k if k else None for k in expected), key=str)
    with pytest.raises(UnsupportedSparqlError, match="#233") as refused:
        translate(sparql, resolver=SchemaResolver.from_turtle(ontology_ttl))
    assert refused.value.code == "E_SPARQL_UNSUPPORTED"
