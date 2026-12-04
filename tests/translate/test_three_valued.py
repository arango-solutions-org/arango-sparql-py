"""The AQL for a comparison or boolean operator whose operand can be null (#238)."""

from __future__ import annotations

import pytest

from arango_sparql.api import translate
from arango_sparql.translate.builder import AqlQueryBuilder
from arango_sparql.translate.resolver import SchemaResolver
from arango_sparql.translate.three_valued import compare, connective, membership, negate
from tests.cross.test_nested_optional_scope_cross import PG_ONTOLOGY


def test_nothing_nullable_keeps_the_plain_aql() -> None:
    builder = AqlQueryBuilder()
    assert compare(builder, "doc1.age", "!=", "@_p1", (False, False)) == "(doc1.age != @_p1)"
    assert negate(builder, "(doc1.age == @_p1)", False) == "!((doc1.age == @_p1))"
    assert membership(builder, "doc1.age", ["@_p1"], True, (False, [False])) == "(doc1.age NOT IN [@_p1])"
    assert connective(builder, ["(a)", "(b)"], [False, False], is_and=False) == "((a) || (b))"


def test_a_nullable_operand_makes_the_result_null() -> None:
    builder = AqlQueryBuilder()
    assert (
        compare(builder, "v2.email", "!=", "@_p1", (True, False))
        == "(v2.email == null ? null : (v2.email != @_p1))"
    )
    # An operand costly to repeat is read once.
    assert (
        negate(builder, "(v2.email == @_p1)", True)
        == "(FOR tv1 IN [(v2.email == @_p1)] RETURN tv1 == null ? null : !(tv1))[0]"
    )
    assert membership(builder, "v2.age", ["@_p1", "@_p2"], True, (True, [False, False])) == (
        "(v2.age == null ? null : (v2.age NOT IN [@_p1, @_p2]))"
    )


def test_a_nullable_member_makes_a_miss_null() -> None:
    builder = AqlQueryBuilder()
    assert membership(builder, "doc1.age", ["v2.age", "@_p1"], True, (False, [True, False])) == (
        "(doc1.age IN [v2.age, @_p1] ? false : (v2.age == null ? null : true))"
    )


@pytest.mark.parametrize(
    "is_and,expected",
    [
        (True, "((a != null && !(a)) || !(b) ? false : (a == null ? null : true))"),
        (False, "((a || b) ? true : (a == null ? null : false))"),
    ],
)
def test_and_or_follow_sparqls_error_rules(is_and: bool, expected: str) -> None:
    assert connective(AqlQueryBuilder(), ["a", "b"], [True, False], is_and) == expected


def test_the_issues_filter_drops_an_unbound_email() -> None:
    sparql = (
        "PREFIX : <http://ex.org/> SELECT ?s ?k ?e WHERE "
        '{ ?s :knows ?k OPTIONAL { ?k :email ?e } FILTER(?e != "b@x.org") }'
    )
    aql = translate(sparql, resolver=SchemaResolver.from_turtle(PG_ONTOLOGY)).aql
    assert "FILTER (v2.email == null ? null : (v2.email != @_p1))" in aql


def test_a_required_value_keeps_the_plain_comparison() -> None:
    sparql = 'PREFIX : <http://ex.org/> SELECT ?s WHERE { ?s :email ?e FILTER(?e != "b@x.org") }'
    aql = translate(sparql, resolver=SchemaResolver.from_turtle(PG_ONTOLOGY)).aql
    assert "== null ? null" not in aql


def _aql(where: str) -> str:
    sparql = f"PREFIX : <http://ex.org/> SELECT * WHERE {{ {where} }}"
    return translate(sparql, resolver=SchemaResolver.from_turtle(PG_ONTOLOGY)).aql


def test_a_builtin_over_a_value_that_can_be_unbound_is_null_when_it_is() -> None:
    # SPARQL's LCASE of an unbound value is an error; AQL's LOWER(null) is "" (#255).
    aql = _aql("?s a :Person OPTIONAL { ?s :email ?e } BIND(LCASE(?e) AS ?x)")
    assert "LET bv2 = (doc1.email == null ? null : LOWER(doc1.email))" in aql


def test_a_builtin_over_a_required_value_keeps_its_plain_aql() -> None:
    aql = _aql("?s :email ?e BIND(LCASE(?e) AS ?x)")
    assert "LOWER(" in aql and "== null ? null" not in aql


def test_a_costly_argument_is_read_once() -> None:
    # STRLEN of a CONCAT names the CONCAT with FOR and reads the name twice.
    aql = _aql('?s a :Person OPTIONAL { ?s :email ?e } BIND(STRLEN(CONCAT(?e, "!")) AS ?x)')
    assert aql.count("CONCAT(") == 1, aql
    assert "FOR tv" in aql


@pytest.mark.parametrize("call", ['COALESCE(?e, "none")', "BOUND(?e)"])
def test_a_builtin_that_reads_an_unbound_value_is_not_guarded(call: str) -> None:
    aql = _aql(f"?s a :Person OPTIONAL {{ ?s :email ?e }} BIND({call} AS ?x)")
    assert "== null ? null" not in aql
