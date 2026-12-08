"""FILTER comparisons on RDF terms (#233 part 2, phase 3): the cases.

Shared by the in-memory cross test (``tests/cross/test_term_filters_cross.py``)
and the live one (``tests/integration/test_term_joins_live.py``), over the
facts of :mod:`tests.helpers.term_join_cases` (``age`` declared
``xsd:integer``, ``score`` ``xsd:decimal``, ``rating`` ``xsd:double``,
``born`` ``xsd:date``, ``name`` with no declared range; ``a`` was born on
2000-01-01, aged 30, scored 2.5).

Each case records the subjects of pyoxigraph's answer. ``DECIDED`` holds the
comparisons the translator decides on terms (:mod:`arango_sparql.translate.term_filters`):
comparing AQL values, as before phase 3, gives another answer for each
(``"A" = "A"@en`` is false, ``"2000-01-01" = "2000-01-01"^^xsd:date`` is
false, ``sameTerm(30, 30.0)`` is false), or the query was refused
(``sameTerm`` was not translated at all). ``BY_VALUE`` holds comparisons
AQL values still answer, and must go on answering. ``REFUSED`` holds the
``sameTerm`` the translator cannot decide.
"""

from __future__ import annotations

import pytest

#: Decided on terms: (query, subjects of pyoxigraph's answer, ``None`` for an unbound ``?s``).
DECIDED = [
    pytest.param('SELECT ?s WHERE { ?s :name ?n FILTER(?n = "A"@en) }', [], id="plain_eq_tagged"),
    pytest.param(
        'SELECT ?s WHERE { ?s :name ?n FILTER(?n != "A"@en) }', ["a", "b", "c", "d"], id="plain_ne_tagged"
    ),
    pytest.param('SELECT ?s WHERE { ?s :born ?b FILTER(?b = "2000-01-01") }', [], id="date_eq_string"),
    pytest.param('SELECT ?s WHERE { ?s :born ?b FILTER(?b != "2000-01-01") }', ["a"], id="date_ne_string"),
    pytest.param(
        'SELECT ?s WHERE { ?s :name ?n FILTER(?n IN ("A"@en, "B")) }', ["b"], id="in_drops_a_tagged_member"
    ),
    pytest.param(
        'SELECT ?s WHERE { ?s :name ?n FILTER(?n NOT IN ("A"@en)) }',
        ["a", "b", "c", "d"],
        id="not_in_a_tagged_member",
    ),
    pytest.param(
        'SELECT ?s WHERE { ?s :knows ?o FILTER(?o = "http://ex.org/b") }', [], id="iri_eq_string_of_its_text"
    ),
    pytest.param(
        'SELECT ?s WHERE { ?s :knows ?o FILTER(?o != "http://ex.org/b") }',
        ["a", "a", "b"],
        id="iri_ne_string_of_its_text",
    ),
    # An unbound operand is still an error: only a keeps its row.
    pytest.param(
        'SELECT ?s WHERE { ?s :name ?n OPTIONAL { ?s :born ?b } FILTER(!(?b = "2000-01-01")) }',
        ["a"],
        id="negated_fold_keeps_the_error",
    ),
    pytest.param(
        'SELECT ?s WHERE { ?s :name ?n OPTIONAL { ?s :born ?b } FILTER(?b NOT IN ("2000-01-01")) }',
        ["a"],
        id="not_in_fold_keeps_the_error",
    ),
    pytest.param("SELECT ?s WHERE { ?s :age ?a FILTER(sameTerm(?a, 30)) }", ["a"], id="same_term_integer"),
    pytest.param(
        "SELECT ?s WHERE { ?s :age ?a FILTER(sameTerm(?a, 30.0)) }", [], id="same_term_decimal_of_integer"
    ),
    pytest.param(
        "SELECT ?s WHERE { ?s :score ?x FILTER(sameTerm(?x, 2.50)) }", ["a"], id="same_term_decimal"
    ),
    pytest.param(
        "SELECT ?s WHERE { ?s :score ?x FILTER(sameTerm(?x, 2.5e0)) }", [], id="same_term_double_of_decimal"
    ),
    pytest.param(
        "SELECT ?s WHERE { ?s :rating ?r FILTER(sameTerm(?r, 2.5e0)) }", ["a"], id="same_term_double"
    ),
    pytest.param(
        'SELECT ?s WHERE { ?s :name ?n FILTER(!sameTerm(?n, "A")) }',
        ["b", "c", "d"],
        id="not_same_term_string",
    ),
    pytest.param("SELECT ?s WHERE { ?s :name ?n FILTER(sameTerm(?s, :a)) }", ["a"], id="same_term_iri"),
    # A boxed VALUES constant: the same term as its own box only.
    pytest.param(
        "SELECT ?a ?s WHERE { VALUES ?a { 30.0 30 } OPTIONAL { ?s :age ?a } FILTER(sameTerm(?a, 30.00)) }",
        [None],
        id="same_term_boxed_constant",
    ),
    pytest.param(
        "SELECT ?a ?s WHERE { VALUES ?a { 30.0 30 } OPTIONAL { ?s :age ?a } FILTER(sameTerm(?a, 30)) }",
        ["a"],
        id="same_term_beside_a_box",
    ),
    # ``"A"@en`` is boxed (no stored name is tagged): its box is never "A".
    pytest.param(
        'SELECT ?s WHERE { VALUES ?n { "A"@en "B" } OPTIONAL { ?s :name ?n } FILTER(?n != "A") }',
        [None, "b"],
        id="boxed_tagged_ne_plain",
    ),
    pytest.param(
        'SELECT ?s WHERE { VALUES ?n { "A"@en "B" } OPTIONAL { ?s :name ?n } FILTER(?n IN ("A", "B")) }',
        ["b"],
        id="boxed_tagged_in_plain",
    ),
]

#: Still compared by AQL value, which answers them as pyoxigraph does.
BY_VALUE = [
    pytest.param("SELECT ?s WHERE { ?s :age ?a FILTER(?a = 30.0) }", id="numbers_compare_by_value"),
    pytest.param('SELECT ?s WHERE { ?s :name ?n FILTER(?n = "A") }', id="strings"),
    pytest.param(
        'SELECT ?s WHERE { ?s :born ?b FILTER(?b = "2000-01-01"^^<http://www.w3.org/2001/XMLSchema#date>) }',
        id="dates",
    ),
    pytest.param("SELECT ?s WHERE { ?s :knows ?o FILTER(?o = :b) }", id="iris"),
    pytest.param('SELECT ?s WHERE { ?s :name ?n FILTER(?n IN ("A", "C")) }', id="in_strings"),
    pytest.param(
        "SELECT ?a WHERE { VALUES ?a { 30.0 } OPTIONAL { ?t :age ?a } FILTER(?a = 30) }",
        id="a_box_equals_its_value",
    ),
]

#: ``sameTerm`` the translator cannot decide: ``?a`` is an integer or a
#: decimal, and AQL's 2.5 is both a's score and no age; (query, pyoxigraph's subjects).
REFUSED = [
    pytest.param(
        "SELECT ?s WHERE { { ?s :age ?a } UNION { ?s :score ?a } FILTER(sameTerm(?a, 30.0)) }",
        [],
        id="same_term_over_two_datatypes",
    ),
]

#: ``DATATYPE`` and ``LANG`` of a value whose term the walk knows: a declared
#: range, a boxed constant (which carries its own), an IRI (an error). Before
#: phase 3 they read the AQL value: a declared decimal or double was an
#: ``xsd:integer``, a date an ``xsd:string``, an IRI an ``xsd:string``, a
#: boxed ``"A"@en`` had no language. (Rows compared whole, so no subjects.)
TERM_FUNCTIONS = [
    pytest.param("SELECT ?s (DATATYPE(?x) AS ?d) WHERE { ?s :score ?x }", id="datatype_of_declared_decimal"),
    pytest.param("SELECT ?s (DATATYPE(?x) AS ?d) WHERE { ?s :rating ?x }", id="datatype_of_declared_double"),
    pytest.param("SELECT ?s (DATATYPE(?x) AS ?d) WHERE { ?s :born ?x }", id="datatype_of_declared_date"),
    pytest.param(
        "SELECT ?s (DATATYPE(?o) AS ?d) WHERE { ?s :knows ?o }", id="datatype_of_an_iri_is_an_error"
    ),
    pytest.param("SELECT ?s (LANG(?o) AS ?d) WHERE { ?s :knows ?o }", id="lang_of_an_iri_is_an_error"),
    pytest.param(
        "SELECT ?s WHERE { ?s :rating ?r FILTER(DATATYPE(?r) = <http://www.w3.org/2001/XMLSchema#double>) }",
        id="filter_on_datatype",
    ),
    pytest.param(
        "SELECT (DATATYPE(?a) AS ?d) WHERE { VALUES ?a { 30.0 30 } OPTIONAL { ?t :age ?a } }",
        id="datatype_of_a_box_and_a_stored_integer",
    ),
    pytest.param(
        'SELECT (LANG(?n) AS ?l) (DATATYPE(?n) AS ?d) WHERE { VALUES ?n { "A"@EN } OPTIONAL { ?t :name ?n } }',
        id="lang_of_a_box",
    ),
    pytest.param(
        'SELECT (STR(?n) AS ?v) WHERE { VALUES ?n { "A"@en "B" } OPTIONAL { ?t :name ?n } FILTER(LANGMATCHES(LANG(?n), "en")) }',
        id="langmatches_on_a_box",
    ),
]
