"""Cross-validation: joins on terms an AQL value cannot tell apart (#233).

The cases and facts are in :mod:`tests.helpers.term_join_cases`. A refused
case must be refused on every mapping, and pyoxigraph's answer to it is
asserted, since that is what comparing AQL values would get wrong. A boxed
case asserts the same answer, and that its constant is bound boxed. Every
answered case (boxed ones and reads of a boxed column included) runs the
translated AQL through the in-memory interpreter on a triples table, PG
documents and LPG documents built from one Turtle source, and must match
pyoxigraph on the same facts. The live run is
``tests/integration/test_term_joins_live.py``.
"""

from __future__ import annotations

from typing import Any

import pytest

from arango_sparql.api import translate
from arango_sparql.errors import UnsupportedSparqlError
from arango_sparql.translate.resolver import SchemaResolver
from arango_sparql.translate.term_boxes import BOX_TAG
from tests.helpers.aql_interp import run_aql_subset
from tests.helpers.oxi import (
    assert_bindings_equal,
    drop_null_bindings,
    load_store_from_string,
    normalize_oxi_row,
    oxi_bindings,
)
from tests.helpers.term_join_cases import (
    ANSWERED,
    BOXED,
    BOXED_READS,
    DATA,
    EX,
    LIVE_ONLY,
    PEOPLE,
    REFUSED,
    knows_edges,
    lpg_ontology,
    pg_ontology,
    query,
    rpt_ontology,
    triple_rows,
    vertex,
)

oxi = pytest.importorskip("pyoxigraph", reason="pyoxigraph required for cross tests")


def _rpt_docs() -> dict[str, list[dict[str, Any]]]:
    return {"_triples": triple_rows()}


def _pg_docs() -> dict[str, list[dict[str, Any]]]:
    return {"Person": [vertex("Person", k) for k in PEOPLE], "knows": knows_edges("Person")}


def _lpg_docs() -> dict[str, list[dict[str, Any]]]:
    return {
        "vertices": [vertex("vertices", k, type="Person") for k in PEOPLE],
        "edges": knows_edges("vertices", type="knows"),
    }


MODELS = [
    pytest.param(rpt_ontology("_triples"), _rpt_docs, id="rpt"),
    pytest.param(pg_ontology("Person", "knows"), _pg_docs, id="pg_dedicated_edge"),
    pytest.param(lpg_ontology("vertices", "edges"), _lpg_docs, id="lpg_generic_edge"),
]


@pytest.mark.cross
@pytest.mark.parametrize("ontology_ttl,docs_factory", MODELS)
@pytest.mark.parametrize("where,expected", REFUSED)
def test_a_join_on_terms_its_aql_value_cannot_tell_apart_is_refused(
    ontology_ttl: str, docs_factory: Any, where: str, expected: list[str | None]
) -> None:
    sparql = query(where)
    subjects = [normalize_oxi_row(r).get("s") for r in oxi_bindings(load_store_from_string(DATA), sparql)]
    # pyoxigraph's answer, which comparing AQL values would not give.
    assert sorted(subjects, key=str) == sorted((EX + k if k else None for k in expected), key=str)
    with pytest.raises(UnsupportedSparqlError, match="#233") as refused:
        translate(sparql, resolver=SchemaResolver.from_turtle(ontology_ttl))
    assert refused.value.code == "E_SPARQL_UNSUPPORTED"


def _binds_a_box(bind_vars: dict[str, Any]) -> bool:
    """Whether a bind variable holds a boxed constant (a VALUES row's cell)."""

    def boxed(value: Any) -> bool:
        if isinstance(value, list):
            return (bool(value) and value[0] == BOX_TAG) or any(boxed(v) for v in value)
        if isinstance(value, dict):
            return any(boxed(v) for v in value.values())
        return False

    return any(boxed(v) for v in bind_vars.values())


@pytest.mark.cross
@pytest.mark.parametrize("ontology_ttl,docs_factory", MODELS)
@pytest.mark.parametrize("where,expected", BOXED)
def test_a_constant_no_stored_value_can_equal_is_boxed_and_matches_oxigraph(
    ontology_ttl: str, docs_factory: Any, where: str, expected: list[str | None]
) -> None:
    sparql = query(where)
    oxi_rows = [normalize_oxi_row(r) for r in oxi_bindings(load_store_from_string(DATA), sparql)]
    # pyoxigraph's answer, which comparing AQL values would not give.
    assert sorted((r.get("s") for r in oxi_rows), key=str) == sorted(
        (EX + k if k else None for k in expected), key=str
    )
    result = translate(sparql, resolver=SchemaResolver.from_turtle(ontology_ttl))
    assert _binds_a_box(result.bind_vars)
    if any(where == p.values[0] for p in BOXED if p.id in LIVE_ONLY):
        return  # the interpreter cannot run it; the live test does
    actual = [drop_null_bindings(r) for r in run_aql_subset(result.aql, result.bind_vars, docs_factory())]
    assert_bindings_equal(oxi_rows, actual)


@pytest.mark.cross
@pytest.mark.parametrize("ontology_ttl,docs_factory", MODELS)
@pytest.mark.parametrize("where", [p for p in ANSWERED + BOXED_READS if p.id not in LIVE_ONLY])
def test_a_join_whose_equal_values_are_equal_terms_matches_oxigraph(
    ontology_ttl: str, docs_factory: Any, where: str
) -> None:
    sparql = query(where)
    result = translate(sparql, resolver=SchemaResolver.from_turtle(ontology_ttl))
    actual = [drop_null_bindings(r) for r in run_aql_subset(result.aql, result.bind_vars, docs_factory())]
    expected = [normalize_oxi_row(r) for r in oxi_bindings(load_store_from_string(DATA), sparql)]
    assert_bindings_equal(expected, actual)
