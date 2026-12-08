"""Cross-validation: the RDF terms ``/sparql`` returns (#233 part 2, phase 2).

The queries and the comparison are in :mod:`tests.helpers.output_term_cases`.
Each runs through the in-memory interpreter on a triples table, PG documents
and LPG documents built from one Turtle source, translated with
``keep_boxes`` as the protocol route translates a SELECT; its rows are
rendered by the SPARQL Results JSON serialiser with the translation's
``terms`` map, and every binding must be pyoxigraph's term on the same facts:
a declared ``xsd:decimal`` 2.0 is ``"2"^^xsd:decimal``, not an
``xsd:integer``, and a boxed ``30.0`` is a decimal, a boxed ``"A"@en``
keeps its tag. The live run is in ``tests/integration/test_term_joins_live.py``.
"""

from __future__ import annotations

from typing import Any

import pytest

from arango_sparql.api import translate
from arango_sparql.translate.resolver import SchemaResolver
from tests.cross.test_term_joins_cross import MODELS
from tests.helpers.aql_interp import run_aql_subset
from tests.helpers.output_term_cases import EXACT, LIVE_ONLY, assert_same_terms, oxi_terms, rendered_terms
from tests.helpers.oxi import load_store_from_string
from tests.helpers.term_join_cases import DATA, query

oxi = pytest.importorskip("pyoxigraph", reason="pyoxigraph required for cross tests")


@pytest.mark.cross
@pytest.mark.parametrize("ontology_ttl,docs_factory", MODELS)
@pytest.mark.parametrize("select", [p for p in EXACT if p.id not in LIVE_ONLY])
def test_sparql_results_carry_the_terms_oxigraph_returns(
    ontology_ttl: str, docs_factory: Any, select: str
) -> None:
    sparql = query(select)
    variables, expected = oxi_terms(load_store_from_string(DATA), sparql)
    result = translate(sparql, resolver=SchemaResolver.from_turtle(ontology_ttl), keep_boxes=True)
    rows = run_aql_subset(result.aql, result.bind_vars, docs_factory())
    assert_same_terms(expected, rendered_terms(rows, variables, result.terms))
