"""The ``terms`` map ``translate()`` returns (#233 part 2, phase 2), rule by rule.

A result column has an entry when every binder of it gives one literal
datatype: a declared range, a constant, a copy of either, ``COUNT``. Every
other column is left to the serialiser's reading of each value. The terms
``/sparql`` renders with these are checked against pyoxigraph in
``tests/cross/test_output_terms_cross.py``.
"""

from __future__ import annotations

from typing import Any

import pytest

from arango_sparql.api import translate
from arango_sparql.partition import translate_partition
from arango_sparql.translate.resolver import SchemaResolver
from arango_sparql.translate.term_boxes import BOX_TAG, ColumnTerm, TermPlan, as_box
from tests.translate.test_term_joins import _PREFIX, _TTL

_XSD = "http://www.w3.org/2001/XMLSchema#"
_LANG_STRING = "http://www.w3.org/1999/02/22-rdf-syntax-ns#langString"


def _terms(select: str, **kwargs: Any) -> dict[str, dict[str, str]]:
    return translate(_PREFIX + select, resolver=SchemaResolver.from_turtle(_TTL), **kwargs).terms


@pytest.mark.parametrize(
    "select,expected",
    [
        pytest.param("SELECT ?v WHERE { ?s :dec ?v }", "decimal", id="decimal"),
        pytest.param("SELECT ?v WHERE { ?s :dbl ?v }", "double", id="double"),
        pytest.param("SELECT ?v WHERE { ?s :fl ?v }", "float", id="float"),
        pytest.param("SELECT ?v WHERE { ?s :born ?v }", "date", id="date"),
        pytest.param("SELECT ?v WHERE { ?s :ts ?v }", "dateTime", id="date_time"),
        pytest.param("SELECT ?v WHERE { ?s :code ?v }", "string", id="string"),
        pytest.param("SELECT ?v WHERE { ?s :flag ?v }", "boolean", id="boolean"),
        pytest.param("SELECT ?v WHERE { ?s :age ?v }", "integer", id="integer"),
    ],
)
def test_a_declared_range_is_its_columns_term(select: str, expected: str) -> None:
    assert _terms(select) == {"v": {"datatype": _XSD + expected}}


def test_an_integer_type_is_returned_as_xsd_integer_as_pyoxigraph_returns_it() -> None:
    ttl = _TTL + ":small a owl:DatatypeProperty ; rdfs:domain :Person ; rdfs:range xsd:int .\n"
    result = translate(_PREFIX + "SELECT ?v WHERE { ?s :small ?v }", resolver=SchemaResolver.from_turtle(ttl))
    assert result.terms == {"v": {"datatype": _XSD + "integer"}}


@pytest.mark.parametrize(
    "select",
    [
        pytest.param("SELECT ?s WHERE { ?s :age ?a }", id="a_subject"),
        pytest.param("SELECT ?o WHERE { ?s :knows ?o }", id="an_object_property"),
        pytest.param("SELECT ?v WHERE { ?s :name ?v }", id="no_declared_range"),
        pytest.param("SELECT ?v WHERE { ?s :label ?v }", id="stored_lang_string_has_no_tag"),
        pytest.param("SELECT ?v WHERE { ?s :amount ?v }", id="several_ranges"),
        pytest.param("SELECT ?v WHERE { ?s :any ?v }", id="rdfs_literal"),
        pytest.param("SELECT ?v WHERE { ?s ?p ?v }", id="variable_predicate"),
        pytest.param("SELECT ?v WHERE { { ?s :age ?v } UNION { ?s :dec ?v } }", id="two_ranges"),
        pytest.param("SELECT ?v WHERE { VALUES ?v { 30.0 2 } }", id="two_constant_datatypes"),
        pytest.param('SELECT ?v WHERE { VALUES ?v { "A"@en "B"@fr } }', id="two_languages"),
        pytest.param("SELECT ?v WHERE { VALUES ?v { <http://ex.org/a> } }", id="an_iri_constant"),
        pytest.param("SELECT (SUM(?a) AS ?v) WHERE { ?s :age ?a }", id="sum_is_of_unknown_term"),
        pytest.param("SELECT ?v WHERE { ?s :age ?a BIND(?a * 2 AS ?v) }", id="arithmetic"),
        pytest.param('SELECT ?v WHERE { VALUES ?n { "A"@en } BIND(?n AS ?v) }', id="copy_drops_the_tag"),
    ],
)
def test_a_column_of_no_one_literal_datatype_has_no_entry(select: str) -> None:
    assert _terms(select) == {}


@pytest.mark.parametrize(
    "select,expected",
    [
        pytest.param(
            "SELECT ?v WHERE { VALUES ?v { 30.0 2.50 } }", {"datatype": _XSD + "decimal"}, id="decimals"
        ),
        pytest.param(
            'SELECT ?v WHERE { VALUES ?v { "A" "B" } }', {"datatype": _XSD + "string"}, id="strings"
        ),
        pytest.param(
            'SELECT ?v WHERE { VALUES ?v { "A"@en "B"@EN } }',
            {"datatype": _LANG_STRING, "language": "en"},
            id="one_language_in_any_case",
        ),
        pytest.param(
            "SELECT ?v WHERE { VALUES ?v { 30.0 UNDEF } }", {"datatype": _XSD + "decimal"}, id="undef"
        ),
        pytest.param(
            "SELECT (COUNT(?s) AS ?v) WHERE { ?s :name ?n }", {"datatype": _XSD + "integer"}, id="count"
        ),
        pytest.param("SELECT (MIN(?d) AS ?v) WHERE { ?s :dec ?d }", {"datatype": _XSD + "decimal"}, id="min"),
        pytest.param(
            "SELECT ?v WHERE { ?s :dec ?d BIND(?d AS ?v) }", {"datatype": _XSD + "decimal"}, id="copy"
        ),
        pytest.param(
            "SELECT ?v WHERE { ?s :dec ?v } GROUP BY ?v", {"datatype": _XSD + "decimal"}, id="group_by_key"
        ),
        pytest.param(
            "SELECT ?v WHERE { { SELECT ?v WHERE { ?s :dec ?v } } }",
            {"datatype": _XSD + "decimal"},
            id="subselect_column",
        ),
        pytest.param(
            "SELECT ?v WHERE { ?s :dec ?v OPTIONAL { ?s :name ?n } }",
            {"datatype": _XSD + "decimal"},
            id="beside_an_optional",
        ),
    ],
)
def test_a_column_of_one_literal_datatype_has_it(select: str, expected: dict[str, str]) -> None:
    assert _terms(select) == {"v": expected}


def test_only_projected_columns_have_an_entry() -> None:
    assert _terms("SELECT ?s WHERE { ?s :dec ?v }") == {}
    assert _terms("SELECT * WHERE { ?s :dec ?v }") == {"v": {"datatype": _XSD + "decimal"}}


def test_a_boxed_constant_counts_against_its_column_unless_the_box_is_kept() -> None:
    # 30.0 is boxed (no stored integer is the decimal 30.0); 30 joins plain.
    select = "SELECT ?a WHERE { VALUES ?a { 30.0 30 } OPTIONAL { ?s :age ?a } }"
    # Unboxed, the column holds the decimal 30.0 and integers: no one term.
    assert _terms(select) == {}
    # Kept boxed, the box renders itself; every other value is an integer.
    assert _terms(select, keep_boxes=True) == {"a": {"datatype": _XSD + "integer"}}


def test_kept_boxes_reach_the_result_and_the_aql_is_otherwise_unchanged() -> None:
    resolver = SchemaResolver.from_turtle(_TTL)
    boxed = _PREFIX + "SELECT ?a ?s WHERE { VALUES ?a { 30.0 } OPTIONAL { ?s :age ?a } }"
    plain, kept = translate(boxed, resolver=resolver), translate(boxed, resolver=resolver, keep_boxes=True)
    assert "IS_ARRAY(" in plain.aql.split("RETURN")[-1]  # the result is unboxed
    assert "IS_ARRAY(" not in kept.aql.split("RETURN")[-1]  # the result keeps the box
    # Nothing unboxes a kept box, so the tag the unboxing reads is not bound.
    assert kept.bind_vars == {k: v for k, v in plain.bind_vars.items() if v != BOX_TAG}
    no_box = _PREFIX + "SELECT ?s ?a WHERE { ?s :age ?a FILTER(?a > 3) } ORDER BY ?a"
    assert (
        translate(no_box, resolver=resolver, keep_boxes=True).aql == translate(no_box, resolver=resolver).aql
    )


def test_a_partition_returns_its_terms() -> None:
    result = translate_partition(
        _PREFIX + "SELECT ?s ?v WHERE { ?s :dec ?v }",
        resolver=SchemaResolver.from_turtle(_TTL),
        canonical_keys=["?s"],
    )
    assert result.terms == {"v": {"datatype": _XSD + "decimal"}}


def test_column_terms_require_one_term_and_skip_kept_boxes() -> None:
    decimal, integer = ColumnTerm(_XSD + "decimal"), ColumnTerm(_XSD + "integer")
    plan = TermPlan(
        columns={
            "one": frozenset({(decimal, False)}),
            "two": frozenset({(decimal, False), (integer, False)}),
            "unknown": frozenset({(decimal, False), (None, False)}),
            "boxed": frozenset({(integer, False), (decimal, True)}),
            "only_boxes": frozenset({(decimal, True)}),
        }
    )
    assert plan.column_terms() == {"one": decimal, "only_boxes": decimal}
    assert plan.column_terms(boxes_kept=True) == {"one": decimal, "boxed": integer}


def test_as_box_reads_a_box_and_nothing_else() -> None:
    assert as_box([BOX_TAG, 30, _XSD + "decimal", ""]) == (30, _XSD + "decimal", "")
    assert as_box([BOX_TAG, "A", _LANG_STRING, "en"]) == ("A", _LANG_STRING, "en")
    for value in (
        30,
        "A",
        None,
        [BOX_TAG, 30, _XSD + "decimal"],  # too short
        ["t", 30, _XSD + "decimal", ""],  # another tag
        [BOX_TAG, 30, None, ""],  # no datatype text
        {"0": BOX_TAG},
    ):
        assert as_box(value) is None
