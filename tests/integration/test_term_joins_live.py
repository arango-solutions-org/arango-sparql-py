"""Joins on terms an AQL value cannot tell apart, on ArangoDB (#233).

The cases and facts are in :mod:`tests.helpers.term_join_cases`. Every
answered case runs on a triples table and on PG documents with an edge
collection and must match pyoxigraph on the same facts, including the ones
the in-memory interpreter cannot run (a sub-select column joined to a stored
value, MINUS over VALUES with ``UNDEF``). So does every boxed case and every
read of a boxed column. Every refused case is refused on both. Live because
whether ArangoDB's ``==`` on a stored number and a bound one agrees with the
term rule is the claim under test (``30`` stored, ``30`` bound; ``2.5`` stored
as a double, ``2.00`` bound), as is that a boxed constant equals no stored
value and its own box only. The terms ``/sparql`` renders the rows as (phase
2, :mod:`tests.helpers.output_term_cases`) are checked here too, on the JSON
values ArangoDB returns (a stored ``2.0`` comes back as ``2``). So are the FILTER
comparisons decided on terms (phase 3, :mod:`tests.helpers.term_filter_cases`):
a folded comparison, an ``IN`` with a member dropped, a boxed column read with
its boxes, and ``sameTerm``. Gated like the rest of the integration suite
(``RUN_INTEGRATION=1``).
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import pytest

from arango_sparql.api import translate
from arango_sparql.errors import UnsupportedSparqlError
from arango_sparql.translate.resolver import SchemaResolver
from tests.helpers.output_term_cases import EXACT, assert_same_terms, oxi_terms, rendered_terms
from tests.helpers.oxi import drop_null_bindings, normalize_oxi_row, oxi_bindings
from tests.helpers.term_filter_cases import BY_VALUE, DECIDED, TERM_FUNCTIONS
from tests.helpers.term_filter_cases import REFUSED as FILTER_REFUSED
from tests.helpers.term_join_cases import (
    ANSWERED,
    BOXED,
    BOXED_READS,
    DATA,
    EX,
    PEOPLE,
    REFUSED,
    knows_edges,
    pg_ontology,
    query,
    rpt_ontology,
    triple_rows,
    vertex,
)
from tests.integration.conftest import (
    DEFAULT_ARANGO_DB,
    DEFAULT_ARANGO_PASSWORD,
    DEFAULT_ARANGO_URL,
    DEFAULT_ARANGO_USER,
    arangodb_reachable,
    ensure_test_database,
    integration_enabled,
    try_boot_arangodb_via_compose,
)

pytestmark = pytest.mark.integration

oxi = pytest.importorskip("pyoxigraph", reason="pyoxigraph is the ground truth for these tests")

_TRIPLES = "TermJoinTriples"
_PEOPLE = "TermJoinPerson"
_KNOWS = "TermJoinKnows"

_ONTOLOGIES = {"rpt": rpt_ontology(_TRIPLES), "pg_edge": pg_ontology(_PEOPLE, _KNOWS)}


def _collections() -> dict[str, tuple[list[dict[str, Any]], bool]]:
    people = [{k: v for k, v in vertex(_PEOPLE, key).items() if k != "_id"} for key in PEOPLE]
    return {
        _TRIPLES: (triple_rows(), False),
        _PEOPLE: (people, False),
        _KNOWS: (knows_edges(_PEOPLE), True),
    }


@pytest.fixture(scope="module")
def db() -> Iterator[Any]:
    if not integration_enabled():
        pytest.skip("set RUN_INTEGRATION=1 to enable integration tests")
    if not arangodb_reachable() and not try_boot_arangodb_via_compose():
        pytest.skip(f"ArangoDB at {DEFAULT_ARANGO_URL} is unreachable and could not be booted")
    from arango import ArangoClient

    ensure_test_database()
    handle = ArangoClient(hosts=DEFAULT_ARANGO_URL).db(
        DEFAULT_ARANGO_DB, username=DEFAULT_ARANGO_USER, password=DEFAULT_ARANGO_PASSWORD
    )
    for name, (docs, is_edge) in _collections().items():
        if handle.has_collection(name):
            handle.delete_collection(name)
        handle.create_collection(name, edge=is_edge).insert_many(docs)
    yield handle
    for name in _collections():
        handle.delete_collection(name)


@pytest.fixture(scope="module")
def oxi_store() -> Any:
    store = oxi.Store()
    store.load(DATA.encode("utf-8"), oxi.RdfFormat.TURTLE)
    return store


def _multiset(rows: list[dict[str, Any]]) -> list[str]:
    return sorted(json.dumps(r, sort_keys=True) for r in rows)


@pytest.mark.parametrize("mapping", sorted(_ONTOLOGIES))
@pytest.mark.parametrize(
    "where", ANSWERED + BOXED_READS + [pytest.param(p.values[0], id=p.id) for p in BOXED]
)
def test_a_join_whose_equal_values_are_equal_terms_matches_oxigraph(
    db: Any, oxi_store: Any, mapping: str, where: str
) -> None:
    sparql = query(where)
    res = translate(sparql, resolver=SchemaResolver.from_turtle(_ONTOLOGIES[mapping]))
    db.aql.validate(res.aql)
    actual = [drop_null_bindings(r) for r in db.aql.execute(res.aql, bind_vars=res.bind_vars)]
    expected = [normalize_oxi_row(r) for r in oxi_bindings(oxi_store, sparql)]
    assert _multiset(actual) == _multiset(expected)


@pytest.mark.parametrize("mapping", sorted(_ONTOLOGIES))
@pytest.mark.parametrize("where,expected", REFUSED)
def test_a_join_on_terms_its_aql_value_cannot_tell_apart_is_refused(
    db: Any, oxi_store: Any, mapping: str, where: str, expected: list[str | None]
) -> None:
    sparql = query(where)
    subjects = [normalize_oxi_row(r).get("s") for r in oxi_bindings(oxi_store, sparql)]
    assert sorted(subjects, key=str) == sorted((EX + k if k else None for k in expected), key=str)
    with pytest.raises(UnsupportedSparqlError, match="#233"):
        translate(sparql, resolver=SchemaResolver.from_turtle(_ONTOLOGIES[mapping]))


@pytest.mark.parametrize("mapping", sorted(_ONTOLOGIES))
@pytest.mark.parametrize("select", EXACT)
def test_sparql_results_carry_the_terms_oxigraph_returns(
    db: Any, oxi_store: Any, mapping: str, select: str
) -> None:
    sparql = query(select)
    variables, expected = oxi_terms(oxi_store, sparql)
    res = translate(sparql, resolver=SchemaResolver.from_turtle(_ONTOLOGIES[mapping]), keep_boxes=True)
    rows = list(db.aql.execute(res.aql, bind_vars=res.bind_vars))
    assert_same_terms(expected, rendered_terms(rows, variables, res.terms))


@pytest.mark.parametrize("mapping", sorted(_ONTOLOGIES))
@pytest.mark.parametrize(
    "select", [pytest.param(p.values[0], id=p.id) for p in DECIDED] + BY_VALUE + TERM_FUNCTIONS
)
def test_a_filter_comparison_matches_oxigraph(db: Any, oxi_store: Any, mapping: str, select: str) -> None:
    sparql = query(select)
    res = translate(sparql, resolver=SchemaResolver.from_turtle(_ONTOLOGIES[mapping]))
    db.aql.validate(res.aql)
    actual = [drop_null_bindings(r) for r in db.aql.execute(res.aql, bind_vars=res.bind_vars)]
    expected = [normalize_oxi_row(r) for r in oxi_bindings(oxi_store, sparql)]
    assert _multiset(actual) == _multiset(expected)


@pytest.mark.parametrize("mapping", sorted(_ONTOLOGIES))
@pytest.mark.parametrize("select,expected", FILTER_REFUSED)
def test_a_same_term_the_translator_cannot_decide_is_refused(
    db: Any, oxi_store: Any, mapping: str, select: str, expected: list[str | None]
) -> None:
    sparql = query(select)
    subjects = [normalize_oxi_row(r).get("s") for r in oxi_bindings(oxi_store, sparql)]
    assert sorted(subjects, key=str) == sorted((EX + k if k else None for k in expected), key=str)
    with pytest.raises(UnsupportedSparqlError, match="#233"):
        translate(sparql, resolver=SchemaResolver.from_turtle(_ONTOLOGIES[mapping]))
