"""Queries and comparison for the terms ``/sparql`` returns (#233 part 2, phase 2).

Shared by the in-memory cross test (``tests/cross/test_output_terms_cross.py``)
and the live one (``tests/integration/test_term_joins_live.py``), over the
facts of :mod:`tests.helpers.term_join_cases` (``age`` declared
``xsd:integer``, ``score`` ``xsd:decimal``, ``rating`` ``xsd:double``,
``born`` ``xsd:date``, ``name`` with no declared range).

Each query is translated with ``keep_boxes`` as ``/sparql`` translates it,
its rows rendered by the SPARQL Results JSON serialiser with the
translation's ``terms`` map, and every binding compared as an RDF term with
pyoxigraph's: an IRI by its text, a literal by datatype, language and value
(``"30"^^xsd:decimal`` and ``"30.0"^^xsd:decimal`` are one term in
pyoxigraph, which returns the first).
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterable, Mapping
from typing import Any

import pytest
import rdflib

from arango_sparql.service.protocol.results import render_select

_XSD_STRING = "http://www.w3.org/2001/XMLSchema#string"
_LANG_STRING = "http://www.w3.org/1999/02/22-rdf-syntax-ns#langString"
_JSON = "application/sparql-results+json"

#: Queries whose every column ``/sparql`` renders as pyoxigraph's term.
#: (prefix ``:`` added by :func:`tests.helpers.term_join_cases.query`)
EXACT = [
    pytest.param(
        "SELECT ?s ?age ?score ?rating ?born ?name WHERE { ?s :age ?age ; :name ?name "
        "OPTIONAL { ?s :score ?score } OPTIONAL { ?s :rating ?rating } OPTIONAL { ?s :born ?born } }",
        id="declared_ranges",
    ),
    pytest.param("SELECT ?x WHERE { VALUES ?x { 30.0 2.50 } }", id="decimal_constants"),
    pytest.param("SELECT ?x WHERE { VALUES ?x { 3.0e1 2.5e0 } }", id="double_constants"),
    pytest.param('SELECT ?x WHERE { VALUES ?x { "A"@en "B"@EN } }', id="language_constants"),
    pytest.param('SELECT ?x WHERE { VALUES ?x { "http://ex.org/a" } }', id="string_of_iri_shape"),
    pytest.param(
        "SELECT ?a ?s WHERE { VALUES ?a { 30.0 30 } OPTIONAL { ?s :age ?a } }",
        id="boxed_decimal_and_plain_integer",
    ),
    pytest.param(
        'SELECT ?n ?s WHERE { VALUES ?n { "A"@en "A" } OPTIONAL { ?s :name ?n } }',
        id="boxed_language_and_plain_string",
    ),
    pytest.param(
        "SELECT DISTINCT ?a WHERE { VALUES ?a { 30.0 30 } OPTIONAL { ?s :age ?a } }",
        id="distinct_boxed_and_plain",
    ),
    pytest.param(
        "SELECT ?a (COUNT(?s) AS ?c) WHERE { VALUES ?a { 30.0 30 } OPTIONAL { ?s :age ?a } } GROUP BY ?a",
        id="group_by_boxed_key",
    ),
    pytest.param(
        "SELECT (MIN(?sc) AS ?m) (MAX(?sc) AS ?x) (COUNT(?sc) AS ?c) WHERE { ?s :score ?sc }",
        id="aggregates_of_a_declared_decimal",
    ),
    pytest.param(
        "SELECT ?s ?b WHERE { ?s :score ?sc BIND(?sc AS ?b) }",
        id="copy_of_a_declared_decimal",
    ),
    pytest.param(
        "SELECT ?a WHERE { { SELECT ?a WHERE { VALUES ?a { 30.0 } OPTIONAL { ?s :age ?a } } } }",
        id="subselect_column_keeps_the_box",
    ),
]

#: Queries the in-memory interpreter cannot run (a sub-select's rows read
#: back through ``FOR row IN (…)``); the live test runs them.
LIVE_ONLY = {"subselect_column_keeps_the_box"}


def rendered_terms(
    rows: Iterable[Mapping[str, Any]], variables: list[str], terms: Any
) -> list[tuple[Any, ...]]:
    """*rows* (one translation's AQL results) rendered as ``/sparql`` renders
    them, each binding as a comparable term (:func:`term_key`)."""
    payload = json.loads(render_select(_JSON, rows, explicit_vars=variables, terms=terms))
    out: list[tuple[Any, ...]] = []
    for binding in payload["results"]["bindings"]:
        out.append(
            tuple((var, _json_key(binding[var])) if var in binding else (var, None) for var in variables)
        )
    return out


def oxi_terms(store: Any, sparql: str) -> tuple[list[str], list[tuple[Any, ...]]]:
    """pyoxigraph's variables and solutions for *sparql*, as comparable terms."""
    result = store.query(sparql)
    variables = [v.value for v in result.variables]
    rows = []
    for solution in result:
        rows.append(
            tuple((var, None if solution[var] is None else _oxi_key(solution[var])) for var in variables)
        )
    return variables, rows


def assert_same_terms(expected: list[tuple[Any, ...]], actual: list[tuple[Any, ...]]) -> None:
    """Bag equality of two solution sequences of comparable terms."""
    assert Counter(actual) == Counter(expected), f"terms differ:\n  expected={expected}\n  actual={actual}"


def term_key(kind: str, value: str, datatype: str | None, language: str | None) -> tuple[Any, ...]:
    """An RDF term as a tuple equal for equal terms: an IRI by its text, a
    literal by datatype, language and value (its lexical form where rdflib
    does not convert it)."""
    if kind == "uri":
        return ("uri", value)
    if language:
        return ("literal", _LANG_STRING, value, language.lower())
    datatype = datatype or _XSD_STRING
    python = rdflib.Literal(value, datatype=rdflib.URIRef(datatype)).toPython()
    return ("literal", datatype, value if isinstance(python, rdflib.Literal) else python)


def _json_key(entry: Mapping[str, str]) -> tuple[Any, ...]:
    kind = "uri" if entry["type"] == "uri" else "literal"
    return term_key(kind, entry["value"], entry.get("datatype"), entry.get("xml:lang"))


def _oxi_key(term: Any) -> tuple[Any, ...]:
    if type(term).__name__ == "NamedNode":
        return term_key("uri", term.value, None, None)
    language = getattr(term, "language", None)
    return term_key("literal", term.value, term.datatype.value, language)
