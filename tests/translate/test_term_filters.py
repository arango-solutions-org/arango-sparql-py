"""FILTER comparisons decided on RDF terms (#233 part 2, phase 3), rule by rule.

:mod:`arango_sparql.translate.term_filters` folds an ``=`` / ``!=`` / ``IN``
member whose operands can never be equal, reads a boxed column with its boxes
kept where every box is unequal to the constant, and decides ``sameTerm`` by
the join rules. Results against pyoxigraph are in
``tests/cross/test_term_filters_cross.py``.
"""

from __future__ import annotations

import pytest

from arango_sparql.api import translate
from arango_sparql.errors import UnsupportedSparqlError
from arango_sparql.translate.resolver import SchemaResolver
from arango_sparql.translate.term_boxes import BOX_TAG
from tests.translate.test_term_joins import _PREFIX, _TTL

_XSD = "http://www.w3.org/2001/XMLSchema#"


def _aql(select: str) -> tuple[str, dict[str, object]]:
    result = translate(_PREFIX + select, resolver=SchemaResolver.from_turtle(_TTL))
    return result.aql, result.bind_vars


@pytest.mark.parametrize(
    "condition",
    [
        pytest.param('?c = "A"@en', id="declared_string_and_tagged"),
        pytest.param('?l = "A"', id="declared_tagged_and_plain"),
        pytest.param('?b = "2000-01-01"', id="declared_date_and_string"),
        pytest.param("?c = <http://ex.org/a>", id="declared_string_and_iri"),
        pytest.param('?o = "http://ex.org/a"', id="stored_iri_and_string"),
        pytest.param('?n = "A"@en', id="undeclared_and_tagged"),
        pytest.param('?n = "http://ex.org/a"', id="undeclared_and_string_of_iri_shape"),
        pytest.param("?n = <urn:x>", id="undeclared_and_iri_of_no_iri_shape"),
        pytest.param('?n = "2000-01-01"^^xsd:date', id="undeclared_and_date"),
        pytest.param('?t = "x"', id="declared_date_time_and_string"),
        pytest.param('?f = "true"', id="declared_boolean_and_string"),
        pytest.param('"A" = "A"@en', id="two_constants"),
        pytest.param('?o = "A"@en', id="stored_iri_and_tagged"),
    ],
)
def test_operands_that_are_never_equal_fold_equality_to_false_and_inequality_to_true(condition: str) -> None:
    where = "?s :code ?c ; :label ?l ; :born ?b ; :name ?n ; :ts ?t ; :flag ?f ; :knows ?o"
    aql, _ = _aql(f"PREFIX xsd: <{_XSD}> SELECT ?s WHERE {{ {where} FILTER({condition}) }}")
    assert "FILTER (false)" in aql
    negated = condition.replace(" = ", " != ", 1)
    aql, _ = _aql(f"PREFIX xsd: <{_XSD}> SELECT ?s WHERE {{ {where} FILTER({negated}) }}")
    assert "FILTER (true)" in aql


@pytest.mark.parametrize(
    "where",
    [
        pytest.param("?s :age ?a FILTER(?a = 30.0)", id="numbers"),
        pytest.param('?s :name ?n FILTER(?n = "A")', id="strings"),
        pytest.param("?s :name ?n FILTER(?n = <http://ex.org/a>)", id="undeclared_and_iri_of_iri_shape"),
        pytest.param(
            '?s :born ?b FILTER(?b = "2000-01-01T00:00:00"^^<http://www.w3.org/2001/XMLSchema#dateTime>)',
            id="date_and_date_time",
        ),
        pytest.param('?s :label ?l FILTER(?l = "A"@en)', id="stored_tag_unknown"),
        pytest.param('?s :any ?x FILTER(?x = "A"@en)', id="rdfs_literal"),
        pytest.param('?s :amount ?x FILTER(?x = "A")', id="several_ranges"),
        pytest.param("?s :code ?c . ?t :born ?b FILTER(?c = ?b)", id="two_stored_values"),
        pytest.param(
            '{ ?s :code ?x } UNION { ?s :label ?x } FILTER(?x = "A"@en)', id="a_column_of_two_kinds"
        ),
        pytest.param('?s :name ?n FILTER(STR(?n) = "A"@en)', id="computed_value"),
        pytest.param('?s :code ?c FILTER(?c = "A"^^<http://ex.org/dt>)', id="unknown_datatype"),
    ],
)
def test_operands_that_can_be_equal_compare_their_values_as_before(where: str) -> None:
    aql, _ = _aql(f"SELECT ?s WHERE {{ {where} }}")
    assert "FILTER (false)" not in aql
    assert "==" in aql.split("FILTER")[-1]


def test_a_fold_is_an_error_where_an_operand_is_unbound() -> None:
    aql, _ = _aql('SELECT ?s WHERE { ?s :name ?n OPTIONAL { ?s :code ?c } FILTER(?c = "A"@en) }')
    assert "== null ? null : false" in aql


def test_an_in_member_never_equal_is_dropped() -> None:
    aql, bind_vars = _aql('SELECT ?s WHERE { ?s :code ?c FILTER(?c IN ("A"@en, "B", <http://ex.org/a>)) }')
    assert "IN [@" in aql
    assert sorted(v for v in bind_vars.values() if isinstance(v, str) and v != "Person") == ["B"]
    aql, _ = _aql('SELECT ?s WHERE { ?s :code ?c FILTER(?c NOT IN ("A"@en)) }')
    assert "NOT IN []" in aql


def test_a_boxed_column_is_read_with_its_boxes_where_each_box_is_unequal() -> None:
    # "A"@en is boxed (no stored name is tagged), and never equal to "A".
    aql, _ = _aql('SELECT ?s WHERE { VALUES ?n { "A"@en "B" } OPTIONAL { ?s :name ?n } FILTER(?n != "A") }')
    filter_line = next(line for line in aql.splitlines() if line.startswith("FILTER (row"))
    assert "IS_ARRAY" not in filter_line
    # 30.0 is boxed against the integer ages, and = 30 by value: read unboxed.
    aql, _ = _aql("SELECT ?s WHERE { VALUES ?a { 30.0 } OPTIONAL { ?s :age ?a } FILTER(?a = 30) }")
    filter_line = next(line for line in aql.splitlines() if line.startswith("FILTER (") and "row" in line)
    assert "IS_ARRAY" in filter_line


@pytest.mark.parametrize(
    "where",
    [
        pytest.param('BIND(?c = "A"@en AS ?x)', id="bind"),
        pytest.param('FILTER EXISTS { ?s :code ?d FILTER(?d = "A"@en) }', id="inside_exists"),
        pytest.param('FILTER(IF(?c = "A"@en, true, false))', id="nested"),
    ],
)
def test_a_comparison_is_decided_wherever_it_is_read(where: str) -> None:
    aql, _ = _aql(f"SELECT ?s WHERE {{ ?s :code ?c {where} }}")
    assert "(false)" in aql


def test_a_comparison_in_an_aggregate_is_decided() -> None:
    aql, _ = _aql('SELECT (SUM(IF(?c = "A"@en, 1, 0)) AS ?n) WHERE { ?s :code ?c }')
    assert "(false)" in aql


@pytest.mark.parametrize(
    "where,expected",
    [
        pytest.param("?s :age ?a FILTER(sameTerm(?a, 30))", "==", id="integer"),
        pytest.param("?s :age ?a FILTER(sameTerm(?a, 30.0))", "false", id="decimal_of_integer"),
        pytest.param("?s :dec ?x FILTER(sameTerm(?x, 2.50))", "==", id="decimal"),
        pytest.param("?s :dec ?x FILTER(sameTerm(?x, 2.5e0))", "false", id="double_of_decimal"),
        pytest.param('?s :name ?n FILTER(sameTerm(?n, "A"))', "==", id="undeclared_and_string"),
        pytest.param('?s :name ?n FILTER(sameTerm(?n, "A"@en))', "false", id="undeclared_and_tagged"),
        pytest.param("?s :knows ?o FILTER(sameTerm(?o, :b))", "==", id="iris"),
        pytest.param('?s :knows ?o FILTER(sameTerm(?o, "http://ex.org/b"))', "false", id="iri_and_string"),
        pytest.param("?s :age ?a . ?t :age ?b FILTER(sameTerm(?a, ?b))", "==", id="two_stored_values"),
        pytest.param("FILTER(sameTerm(30, 30.0))", "false", id="two_constants"),
    ],
)
def test_same_term_compares_values_where_equal_values_are_one_term(where: str, expected: str) -> None:
    aql, _ = _aql(f"SELECT * WHERE {{ {where} }}")
    last = aql.split("RETURN")[-2] if "RETURN" in aql else aql
    assert expected in last


def test_same_term_binds_a_boxed_constant_as_its_box() -> None:
    aql, bind_vars = _aql(
        "SELECT ?s WHERE { VALUES ?a { 30.0 } OPTIONAL { ?s :age ?a } FILTER(sameTerm(?a, 30.00)) }"
    )
    assert [BOX_TAG, 30.0, _XSD + "decimal", ""] in bind_vars.values()
    filter_line = next(line for line in aql.splitlines() if "term_box" in line and line.startswith("FILTER"))
    assert "IS_ARRAY" not in filter_line  # the variable is read with its box


@pytest.mark.parametrize(
    "where",
    [
        pytest.param("{ ?s :age ?a } UNION { ?s :dec ?a } FILTER(sameTerm(?a, 30.0))", id="two_datatypes"),
        pytest.param('?s :label ?l FILTER(sameTerm(?l, "A"@en))', id="stored_tag_unknown"),
        pytest.param('?s :name ?n FILTER(sameTerm(STR(?n), "A"))', id="computed_value"),
    ],
)
def test_same_term_the_translator_cannot_decide_is_refused(where: str) -> None:
    with pytest.raises(UnsupportedSparqlError, match=r"sameTerm.*#233") as refused:
        _aql(f"SELECT ?s WHERE {{ {where} }}")
    assert refused.value.code == "E_SPARQL_UNSUPPORTED"


def test_same_term_of_an_unbound_variable_is_an_error() -> None:
    aql, _ = _aql("SELECT ?s WHERE { ?s :age ?a FILTER(sameTerm(?zz, 30)) }")
    assert "FILTER null" in aql or "FILTER (null)" in aql


@pytest.mark.parametrize(
    "select,expected",
    [
        pytest.param(
            "SELECT (DATATYPE(?x) AS ?d) WHERE { ?s :dec ?x }", _XSD + "decimal", id="declared_decimal"
        ),
        pytest.param("SELECT (DATATYPE(?x) AS ?d) WHERE { ?s :born ?x }", _XSD + "date", id="declared_date"),
        pytest.param(
            "SELECT (DATATYPE(?x) AS ?d) WHERE { ?s :code ?x }", _XSD + "string", id="declared_string"
        ),
        pytest.param('SELECT (LANG(?x) AS ?d) WHERE { VALUES ?x { "A"@EN } }', "en", id="tagged_constant"),
        pytest.param("SELECT (LANG(?x) AS ?d) WHERE { ?s :dec ?x }", "", id="lang_of_a_declared_decimal"),
        pytest.param("SELECT (DATATYPE(COUNT(?s)) AS ?d) WHERE { ?s :age ?a }", _XSD + "integer", id="count"),
    ],
)
def test_a_term_function_of_a_known_term_is_that_term(select: str, expected: str) -> None:
    aql, bind_vars = _aql(select)
    assert expected in bind_vars.values()
    assert "IS_NUMBER" not in aql


@pytest.mark.parametrize(
    "select",
    [
        pytest.param("SELECT (DATATYPE(?x) AS ?d) WHERE { ?s :name ?x }", id="no_declared_range"),
        pytest.param("SELECT (DATATYPE(?x) AS ?d) WHERE { ?s :amount ?x }", id="several_ranges"),
        pytest.param(
            "SELECT (DATATYPE(?x) AS ?d) WHERE { { ?s :dec ?x } UNION { ?s :age ?x } }", id="two_datatypes"
        ),
        pytest.param("SELECT (DATATYPE(?x * 2) AS ?d) WHERE { ?s :dec ?x }", id="computed_value"),
    ],
)
def test_a_term_function_of_an_unknown_term_reads_the_value_as_before(select: str) -> None:
    aql, _ = _aql(select)
    assert "IS_NUMBER" in aql


def test_lang_of_a_stored_lang_string_is_not_known() -> None:
    # The store keeps no tag: LANG reads as before ("").
    aql, bind_vars = _aql("SELECT (LANG(?x) AS ?d) WHERE { ?s :label ?x }")
    assert '""' in aql and "en" not in bind_vars.values()


def test_a_term_function_of_an_iri_is_an_error() -> None:
    aql, _ = _aql("SELECT (DATATYPE(?o) AS ?d) WHERE { ?s :knows ?o }")
    assert any(line.startswith("LET ") and line.endswith(" = null") for line in aql.splitlines())


def test_a_term_function_reads_a_box_its_own_term() -> None:
    aql, _ = _aql(
        "SELECT (DATATYPE(?a) AS ?d) (LANG(?a) AS ?l) WHERE { VALUES ?a { 30.0 } OPTIONAL { ?t :age ?a } }"
    )
    assert '[2] == "" ? null : row1.a[2]' in aql
    assert '[2] == "" ? null : row1.a[3]' in aql
