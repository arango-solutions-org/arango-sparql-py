"""SUBSTR's constant arguments, ENCODE_FOR_URI and REGEX / REPLACE flags (#255)."""

from __future__ import annotations

import pytest

from arango_sparql.api import translate
from arango_sparql.errors import UnsupportedSparqlError
from arango_sparql.translate.resolver import SchemaResolver
from tests.cross.test_nested_optional_scope_cross import PG_ONTOLOGY

_RESOLVER = SchemaResolver.from_turtle(PG_ONTOLOGY)


def _aql(where: str) -> str:
    return translate(f"PREFIX : <http://ex.org/> SELECT * WHERE {{ {where} }}", resolver=_RESOLVER).aql


@pytest.mark.parametrize(
    "call",
    [
        "SUBSTR(?n, 1.5)",
        "SUBSTR(?n, 2, 1.5e0)",
        "SUBSTR(?n, 2.0)",
        'SUBSTR(?n, "2")',
    ],
)
def test_a_constant_start_or_length_that_is_not_an_integer_makes_the_call_unbound(call: str) -> None:
    assert "LET bv2 = null" in _aql(f"?s :name ?n BIND({call} AS ?x)")


def test_a_constant_integer_start_needs_no_check_at_run_time() -> None:
    aql = _aql("?s :name ?n BIND(SUBSTR(?n, 2, 1) AS ?x)")
    assert "IS_STRING(sub" in aql and "FLOOR(" not in aql


def test_a_variable_start_is_checked_at_run_time() -> None:
    aql = _aql("?s :name ?n ; :age ?a BIND(SUBSTR(?n, ?a) AS ?x)")
    assert "IS_NUMBER(sub" in aql and "FLOOR(sub" in aql
    # A start below 1 counts from position 1 (fn:substring), not from the end.
    assert "MAX([sub" in aql


@pytest.mark.parametrize(
    ("call", "cut"),
    [
        # fn:substring takes positions start <= p < start + length.
        ("SUBSTR(?n, 0, 2)", "MAX([sub3 - 1, 0]), MAX([sub3 + sub4 - MAX([sub3, 1]), 0])"),
        ("SUBSTR(?n, 0)", "MAX([sub3 - 1, 0])"),
        ("SUBSTR(?n, 2, ?a)", "sub3 - 1, MAX([sub4, 0])"),
        ("SUBSTR(?n, 2, 3)", "sub3 - 1, sub4)"),
    ],
)
def test_the_offset_and_length_are_clamped_unless_a_constant_makes_that_moot(call: str, cut: str) -> None:
    aql = _aql(f"?s :name ?n ; :age ?a BIND({call} AS ?x)")
    assert f"SUBSTRING(sub2, {cut}" in aql, aql


def test_encode_for_uri_encodes_what_encode_uri_component_leaves() -> None:
    result = translate(
        "PREFIX : <http://ex.org/> SELECT ?x WHERE { ?s :name ?n BIND(ENCODE_FOR_URI(?n) AS ?x) }",
        resolver=_RESOLVER,
    )
    assert "SUBSTITUTE(ENCODE_URI_COMPONENT(" in result.aql
    marks = next(v for k, v in result.bind_vars.items() if k.endswith("_marks"))
    codes = next(v for k, v in result.bind_vars.items() if k.endswith("_codes"))
    assert dict(zip(marks, codes, strict=True)) == {
        "!": "%21",
        "'": "%27",
        "(": "%28",
        ")": "%29",
        "*": "%2A",
    }


@pytest.mark.parametrize(
    "call",
    [
        'FILTER(REGEX(?n, "a", 5))',
        'FILTER(REGEX(?n, "a", ?e))',
        'BIND(REPLACE(?n, "a", "b", 1) AS ?x)',
        'BIND(REPLACE(?n, "a", "b", ?e) AS ?x)',
    ],
)
def test_flags_that_are_not_a_string_literal_are_refused(call: str) -> None:
    # A number used to crash the translation; a variable was read as its name.
    with pytest.raises(UnsupportedSparqlError, match="flags must be a string literal"):
        _aql(f"?s :name ?n ; :email ?e {call}")


@pytest.mark.parametrize(
    "call", ['FILTER(REGEX(?n, "a", "i"))', 'FILTER(REGEX(?n, "a"))', 'BIND(REPLACE(?n, "a", "b") AS ?x)']
)
def test_string_flags_and_no_flags_still_translate(call: str) -> None:
    assert "REGEX_" in _aql(f"?s :name ?n {call}")
