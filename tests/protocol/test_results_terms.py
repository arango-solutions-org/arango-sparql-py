"""Exact terms in the SELECT serialisers (#233 part 2, phase 2).

:mod:`arango_sparql.service.protocol.results` renders a column with an entry
in ``translate()``'s ``terms`` map as that datatype, and a boxed constant as
its own term, in every tabular format. A value whose JSON type does not fit
its datatype is read from the value as before. The basic shapes are in
``test_results.py``; the terms against pyoxigraph in
``tests/cross/test_output_terms_cross.py``.
"""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from typing import Any

import pytest

from arango_sparql.service.protocol.results import render_select
from arango_sparql.translate.term_boxes import BOX_TAG

_XSD = "http://www.w3.org/2001/XMLSchema#"
_LANG_STRING = "http://www.w3.org/1999/02/22-rdf-syntax-ns#langString"
_NS = "{http://www.w3.org/2005/sparql-results#}"
_JSON = "application/sparql-results+json"


def _json_cell(value: Any, term: dict[str, str] | None = None) -> dict[str, str]:
    terms = {"v": term} if term is not None else None
    payload = json.loads(render_select(_JSON, [{"v": value}], explicit_vars=["v"], terms=terms))
    return payload["results"]["bindings"][0]["v"]


@pytest.mark.parametrize(
    "value,datatype,expected",
    [
        pytest.param(30, "decimal", "30", id="decimal_from_an_integer"),
        pytest.param(30.0, "decimal", "30", id="decimal_integral_float"),
        pytest.param(2.5, "decimal", "2.5", id="decimal"),
        pytest.param(1e-7, "decimal", "0.0000001", id="decimal_no_exponent"),
        pytest.param(-0.5, "decimal", "-0.5", id="negative_decimal"),
        pytest.param(30, "double", "30.0", id="double_from_an_integer"),
        pytest.param(2.5, "float", "2.5", id="float"),
        pytest.param(30.0, "integer", "30", id="integer_from_an_integral_float"),
        pytest.param(True, "boolean", "true", id="boolean"),
        pytest.param("2000-01-01", "date", "2000-01-01", id="date"),
        pytest.param("2000-01-01T00:00:00Z", "dateTime", "2000-01-01T00:00:00Z", id="date_time"),
        pytest.param("http://ex.org/a", "anyURI", "http://ex.org/a", id="any_uri"),
    ],
)
def test_a_column_term_types_each_value(value: Any, datatype: str, expected: str) -> None:
    assert _json_cell(value, {"datatype": _XSD + datatype}) == {
        "type": "typed-literal",
        "value": expected,
        "datatype": _XSD + datatype,
    }


def test_a_declared_string_of_iri_shape_is_a_literal() -> None:
    assert _json_cell("http://ex.org/a", {"datatype": _XSD + "string"}) == {
        "type": "literal",
        "value": "http://ex.org/a",
    }
    assert _json_cell("http://ex.org/a")["type"] == "uri"  # as before, with no term


def test_a_language_column_tags_each_value() -> None:
    assert _json_cell("A", {"datatype": _LANG_STRING, "language": "en"}) == {
        "type": "literal",
        "value": "A",
        "xml:lang": "en",
    }


@pytest.mark.parametrize(
    "value,datatype,expected",
    [
        pytest.param("30", "integer", {"type": "literal", "value": "30"}, id="string_under_integer"),
        pytest.param(
            30.5,
            "integer",
            {"type": "typed-literal", "value": "30.5", "datatype": _XSD + "double"},
            id="fraction_under_integer",
        ),
        pytest.param(
            True,
            "integer",
            {"type": "typed-literal", "value": "true", "datatype": _XSD + "boolean"},
            id="boolean_under_integer",
        ),
        pytest.param(
            1,
            "boolean",
            {"type": "typed-literal", "value": "1", "datatype": _XSD + "integer"},
            id="number_under_boolean",
        ),
        pytest.param(
            30,
            "string",
            {"type": "typed-literal", "value": "30", "datatype": _XSD + "integer"},
            id="number_under_string",
        ),
        pytest.param(
            20000101,
            "date",
            {"type": "typed-literal", "value": "20000101", "datatype": _XSD + "integer"},
            id="number_under_date",
        ),
        pytest.param(
            10**400,
            "decimal",
            {"type": "typed-literal", "value": str(10**400), "datatype": _XSD + "integer"},
            id="beyond_a_double",
        ),
        pytest.param({"_id": "P/1"}, "decimal", {"type": "uri", "value": "P/1"}, id="document_under_decimal"),
    ],
)
def test_a_value_that_misstates_its_datatype_is_read_as_before(
    value: Any, datatype: str, expected: dict[str, str]
) -> None:
    assert _json_cell(value, {"datatype": _XSD + datatype}) == expected


@pytest.mark.parametrize(
    "box,expected",
    [
        pytest.param(
            [BOX_TAG, 30, _XSD + "decimal", ""],
            {"type": "typed-literal", "value": "30", "datatype": _XSD + "decimal"},
            id="decimal",
        ),
        pytest.param(
            [BOX_TAG, 30, _XSD + "double", ""],
            {"type": "typed-literal", "value": "30.0", "datatype": _XSD + "double"},
            id="double",
        ),
        pytest.param(
            [BOX_TAG, "A", _LANG_STRING, "en"],
            {"type": "literal", "value": "A", "xml:lang": "en"},
            id="language",
        ),
        pytest.param(
            [BOX_TAG, "http://ex.org/a", "", ""], {"type": "uri", "value": "http://ex.org/a"}, id="iri"
        ),
        pytest.param([BOX_TAG, "urn:x", "", ""], {"type": "uri", "value": "urn:x"}, id="iri_of_no_iri_shape"),
        pytest.param(
            [BOX_TAG, "http://ex.org/a", _XSD + "string", ""],
            {"type": "literal", "value": "http://ex.org/a"},
            id="string",
        ),
        pytest.param(
            [BOX_TAG, "x", _XSD + "integer", ""],
            {"type": "literal", "value": "x"},
            id="misstated_is_read_as_its_value",
        ),
    ],
)
def test_a_box_is_rendered_as_its_own_term_whatever_the_column_says(
    box: list[Any], expected: dict[str, str]
) -> None:
    assert _json_cell(box) == expected
    assert _json_cell(box, {"datatype": _XSD + "integer"}) == expected


def test_a_list_that_is_not_a_box_is_json_text_as_before() -> None:
    assert _json_cell(["t", 30, _XSD + "decimal", ""]) == {
        "type": "literal",
        "value": json.dumps(["t", 30, _XSD + "decimal", ""]),
    }


def test_every_format_carries_the_term() -> None:
    rows = [{"p": 30, "n": [BOX_TAG, "A", _LANG_STRING, "en"]}]
    terms = {"p": {"datatype": _XSD + "decimal"}}

    xml = ET.fromstring(
        render_select("application/sparql-results+xml", rows, explicit_vars=["p", "n"], terms=terms)
    )
    literals = {b.get("name"): b.find(f"{_NS}literal") for b in xml.iter(f"{_NS}binding")}
    assert literals["p"].get("datatype") == _XSD + "decimal" and literals["p"].text == "30"
    assert (
        literals["n"].get("{http://www.w3.org/XML/1998/namespace}lang") == "en" and literals["n"].text == "A"
    )

    tsv = render_select("text/tab-separated-values", rows, explicit_vars=["p", "n"], terms=terms)
    assert tsv.splitlines()[1] == f'"30"^^<{_XSD}decimal>\t"A"@en'

    csv = render_select("text/csv", rows, explicit_vars=["p", "n"], terms=terms)
    assert csv.splitlines()[1] == "30,A"
