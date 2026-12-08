"""The term-join check (``translate/term_joins.py``, #233), rule by rule.

The three-store cross tests (``tests/cross/test_term_joins_cross.py``) cover
declared properties against pyoxigraph. These cover what that fixture does
not reach: a property the ontology does not declare, a variable predicate, a
named graph, computed values, the federation entry point, and the refusal's
message.
"""

from __future__ import annotations

from typing import Any

import pytest

from arango_sparql.api import translate
from arango_sparql.errors import UnsupportedSparqlError
from arango_sparql.partition import translate_partition
from arango_sparql.translate.resolver import SchemaResolver
from arango_sparql.translate.term_boxes import BOX_TAG

_TTL = """
@prefix : <http://ex.org/> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
@prefix rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#> .
@prefix phys: <https://arango.solutions/phys#> .
:Person a owl:Class ; phys:collectionName "Person" .
:knows a owl:ObjectProperty ; phys:edgeCollectionName "knows" ; rdfs:domain :Person ; rdfs:range :Person .
:name a owl:DatatypeProperty ; rdfs:domain :Person .
:age a owl:DatatypeProperty ; rdfs:domain :Person ; rdfs:range xsd:integer .
:dec a owl:DatatypeProperty ; rdfs:domain :Person ; rdfs:range xsd:decimal .
:dbl a owl:DatatypeProperty ; rdfs:domain :Person ; rdfs:range xsd:double .
:born a owl:DatatypeProperty ; rdfs:domain :Person ; rdfs:range xsd:date .
:code a owl:DatatypeProperty ; rdfs:domain :Person ; rdfs:range xsd:string .
:flag a owl:DatatypeProperty ; rdfs:domain :Person ; rdfs:range xsd:boolean .
:fl a owl:DatatypeProperty ; rdfs:domain :Person ; rdfs:range xsd:float .
:ts a owl:DatatypeProperty ; rdfs:domain :Person ; rdfs:range xsd:dateTime .
:label a owl:DatatypeProperty ; rdfs:domain :Person ; rdfs:range rdf:langString .
:amount a owl:DatatypeProperty ; rdfs:domain :Person ; rdfs:range xsd:decimal, xsd:double .
:any a owl:DatatypeProperty ; rdfs:domain :Person ; rdfs:range rdfs:Literal .
"""
_PREFIX = "PREFIX : <http://ex.org/>\n"


def _translate(where: str) -> None:
    translate(_PREFIX + where, resolver=SchemaResolver.from_turtle(_TTL))


def _boxes(bind_vars: dict[str, Any]) -> list[list[Any]]:
    """Every boxed constant a translation binds (in a VALUES row's cells)."""
    found: list[list[Any]] = []

    def visit(value: Any) -> None:
        if isinstance(value, list):
            if value[:1] == [BOX_TAG]:
                found.append(value)
                return
            for item in value:
                visit(item)
        elif isinstance(value, dict):
            for item in value.values():
                visit(item)

    visit(list(bind_vars.values()))
    return found


def _binds_a_box(bind_vars: dict[str, Any]) -> bool:
    return bool(_boxes(bind_vars))


@pytest.mark.parametrize(
    "where",
    [
        # :homepage is not declared: its attribute is an IRI or a literal by its
        # text, as the results serialiser renders it.
        pytest.param(
            "SELECT ?s WHERE { ?s :homepage ?h VALUES ?h { <http://ex.org/home> } }", id="undeclared_iri"
        ),
        pytest.param(
            'SELECT ?s WHERE { ?s :homepage ?h VALUES ?h { "home" } }', id="undeclared_plain_string"
        ),
        pytest.param(
            "SELECT ?s WHERE { ?s :homepage ?h VALUES ?h { 7 true } }", id="undeclared_integer_boolean"
        ),
        pytest.param(
            "SELECT ?g WHERE { GRAPH ?g { ?s :name ?n } VALUES ?g { <http://ex.org/g> } }", id="graph_iri"
        ),
        pytest.param(
            "SELECT ?s ?c WHERE { { SELECT (COUNT(?k) AS ?c) WHERE { ?p :knows ?k } } ?s :homepage ?c }",
            id="count_joined",
        ),
        pytest.param('SELECT ?s WHERE { ?s :born ?b FILTER(?b = "2000-01-01") }', id="filter_is_no_join"),
        # A sub-select's column it does not project is not the outer variable.
        pytest.param(
            "SELECT ?s WHERE { { SELECT ?s WHERE { ?s :name ?n BIND(30.0 AS ?a) } } ?s :born ?a }",
            id="unprojected_column",
        ),
        # Unzoned xsd:date has a single canonical lexical form in pyoxigraph.
        pytest.param(
            'SELECT ?s WHERE { ?s :born ?b VALUES ?b { "2000-01-01"^^<http://www.w3.org/2001/XMLSchema#date> } }',
            id="unzoned_date_against_a_declared_date",
        ),
        # Object-property paths always bind stored IRIs, including URNs.
        pytest.param("SELECT ?s WHERE { ?s ^:knows ?o VALUES ?o { <urn:x:a> } }", id="inverse_path_urn"),
        pytest.param("SELECT ?s WHERE { ?s :knows+ ?o VALUES ?o { <urn:x:a> } }", id="plus_path_urn"),
        pytest.param(
            "SELECT ?s WHERE { ?s :knows/:knows ?o VALUES ?o { <urn:x:a> } }", id="sequence_path_urn"
        ),
        # A string with no digit is no date's lexical form.
        pytest.param(
            'SELECT ?s WHERE { ?s :born ?b VALUES ?b { "unknown" } }', id="digitless_string_on_a_date"
        ),
        # A boolean is never an integer in AQL (true == 1 is false).
        pytest.param("SELECT ?s WHERE { ?s :age ?a VALUES ?a { true } }", id="boolean_on_a_declared_integer"),
        pytest.param(
            "SELECT ?s WHERE { ?s :age ?a FILTER EXISTS { BIND(?a AS ?x) VALUES ?x { 1 } } }",
            id="exists_bind_outer_integer_matches_integer",
        ),
        # Recheck of #245: an identity cast is the value; a langString range
        # holds strings, which no number equals.
        pytest.param("SELECT ?s WHERE { ?s :label ?v VALUES ?v { 2 } }", id="integer_on_a_lang_string_range"),
        # Fifth check of #245: the typed surface, pinned.
        pytest.param(
            "SELECT ?s WHERE { ?s :name ?n OPTIONAL { ?s :knows ?k } BIND(IF(BOUND(?k), ?k, ?s) AS ?x) ?x :knows ?y }",
            id="if_on_bound",
        ),
        pytest.param(
            "SELECT ?s WHERE { ?s :knows ?k BIND(IF(?k = :c, ?k, 1/0) AS ?x) ?x :knows ?y }",
            id="if_equal_to_a_constant_else_error",
        ),
        pytest.param(
            "SELECT ?s WHERE { ?s :name ?n OPTIONAL { ?s :knows ?k } BIND(COALESCE(?k, ?s) AS ?x) ?x :knows ?y }",
            id="coalesce_of_copies",
        ),
        pytest.param(
            "SELECT ?s WHERE { ?s :homepage ?v BIND(?v + -1 AS ?x) ?t :homepage ?x }", id="plus_a_negative"
        ),
        # An IRI operand is a type error: no value, nothing to compare.
        pytest.param(
            "SELECT ?s WHERE { ?s :knows ?k BIND(?k + 1 AS ?x) ?t :age ?x }", id="iri_operand_no_value"
        ),
        pytest.param(
            "SELECT ?s WHERE { { SELECT ?s (SAMPLE(?a) AS ?x) WHERE { ?s :age ?a } GROUP BY ?s } ?t :age ?x }",
            id="sample_is_a_copy",
        ),
        # MIN / MAX are copies of the values aggregated (W3C subquery08), and a
        # declared string is compared by value; COUNT is an integer.
        pytest.param(
            "SELECT ?s WHERE { { SELECT (MIN(?n) AS ?x) WHERE { ?p :code ?n } } ?s :code ?x }", id="min_copy"
        ),
        pytest.param(
            "SELECT ?t WHERE { { SELECT (COUNT(DISTINCT ?l) AS ?c) WHERE { ?s :label ?l } } ?t :age ?c }",
            id="count_distinct_integer",
        ),
        # Sixth check of #245: pins for the typed rules.
        pytest.param(
            "SELECT ?s WHERE { ?s :age ?x VALUES ?x { 9007199254740993 } }", id="int64_constant_beyond_2_53"
        ),
        pytest.param(
            "SELECT ?t WHERE { { SELECT (MAX(?a) AS ?x) WHERE { ?p :age ?a } } ?t :age ?x }",
            id="max_is_a_copy",
        ),
        # A path that cannot be empty binds no constant to its other end.
        pytest.param("SELECT ?t WHERE { :a :knows/:age ?o . ?t :age ?o }", id="non_empty_sequence_constant"),
        pytest.param(
            "SELECT ?t WHERE { { SELECT ?t WHERE { ?t :name ?n BIND(2.5 AS ?a) } } ?u :age ?a }",
            id="unprojected_decimal_column",
        ),
        pytest.param("SELECT ?s WHERE { ?s :age ?x VALUES ?x { UNDEF } }", id="undef_only"),
        # Seventh check of #245: answered where a mutant would over-refuse.
        pytest.param("SELECT ?s WHERE { ?s :label ?x VALUES ?x { UNDEF } }", id="undef_on_a_lang_range"),
        pytest.param(
            "SELECT ?t WHERE { :a (:knows?/:code) ?o . ?t :code ?o }", id="iri_constant_before_an_empty_step"
        ),
        # Seeded closures: an IRI joined to a zero-length end is answered, a
        # documented limit (Arthur's decision, 2026-12-02; #256).
        pytest.param("SELECT ?o WHERE { VALUES ?s { :a } ?s :knows* ?o }", id="seeded_closure"),
        pytest.param("SELECT ?s WHERE { ?s :knows? ?o VALUES ?o { :c } }", id="trailing_iri_on_a_closure"),
        # Eighth check of #245: answered-side pins.
        pytest.param(
            'SELECT ?s WHERE { ?s :flag ?f VALUES ?f { "1"^^<http://www.w3.org/2001/XMLSchema#boolean> } }',
            id="boolean_lexical_one",
        ),
        pytest.param("SELECT ?s WHERE { ?s (:knows/:dec) 2 }", id="constant_after_a_step_that_must_match"),
        pytest.param("SELECT ?s WHERE { ?s :dec+ 2 }", id="constant_after_one_or_more"),
    ],
)
def test_a_join_whose_equal_values_are_equal_terms_translates(where: str) -> None:
    _translate(where)


@pytest.mark.parametrize(
    "where,named",
    [
        pytest.param(
            'SELECT ?s WHERE { ?s ?p ?o VALUES ?o { "Person/a" } }', "?o", id="string_of_an_id_shape"
        ),
        pytest.param(
            'SELECT ?s WHERE { ?s :name ?n BIND(UCASE("a"@en) AS ?u) ?t :name ?u }',
            "?u",
            id="ucase_keeps_the_tag",
        ),
        pytest.param(
            'SELECT ?s WHERE { ?s :name ?n BIND(COALESCE(?z, "A"@en) AS ?u) ?t :name ?u }',
            "?u",
            id="coalesce",
        ),
        pytest.param(
            "SELECT ?s WHERE { ?s :name ?n BIND(?n / 2 AS ?h) ?t :homepage ?h }", "?h", id="division"
        ),
        pytest.param(
            "SELECT ?s WHERE { ?s :name ?n BIND(BNODE() AS ?b) ?t :name ?b }", "?b", id="unknown_function"
        ),
        # Zoned dates and dateTimes have multiple lexical forms for one term (Z vs +00:00).
        pytest.param(
            'SELECT ?s WHERE { ?s :born ?b VALUES ?b { "2000-01-01Z"^^<http://www.w3.org/2001/XMLSchema#date> } }',
            "?b",
            id="zoned_date_against_a_declared_date",
        ),
        pytest.param(
            'SELECT ?s WHERE { ?s :ts ?b VALUES ?b { "2000-01-01T00:00:00Z"^^<http://www.w3.org/2001/XMLSchema#dateTime> } }',
            "?b",
            id="datetime_against_a_declared_datetime",
        ),
        # Review of #245: computed numeric values must not keep _STORED and bypass _safe.
        pytest.param(
            "SELECT ?s WHERE { ?s :dbl ?d BIND(?d + 0 AS ?y) ?t :dec ?y }",
            "?y",
            id="double_arithmetic_to_decimal",
        ),
        pytest.param(
            "SELECT ?s WHERE { ?s :dbl ?d BIND(?d AS ?y) ?t :dec ?y }",
            "?y",
            id="double_bind_copy_to_decimal",
        ),
        pytest.param(
            "SELECT ?s WHERE { { SELECT (SUM(?d) AS ?y) WHERE { ?p :dbl ?d } } ?s :dec ?y }",
            "?y",
            id="double_sum_to_decimal",
        ),
        pytest.param(
            "SELECT ?s WHERE { { SELECT (MAX(?d) AS ?y) WHERE { ?p :dbl ?d } } ?s :dec ?y }",
            "?y",
            id="double_max_to_decimal",
        ),
        # Review of #245: division and AVG promote float/double, not always decimal.
        pytest.param(
            "SELECT ?s WHERE { ?s :dbl ?d BIND(?d / 2 AS ?y) ?t :dec ?y }",
            "?y",
            id="double_division_to_decimal",
        ),
        pytest.param(
            "SELECT ?s WHERE { { SELECT (AVG(?d) AS ?y) WHERE { ?p :dbl ?d } } ?s :dec ?y }",
            "?y",
            id="double_avg_to_decimal",
        ),
        pytest.param(
            "SELECT ?s WHERE { { SELECT (AVG(?n) AS ?y) WHERE { ?p :name ?n } } ?s :dec ?y }",
            "?y",
            id="untyped_avg_to_decimal",
        ),
        # Alternative path mixing an object property and a datatype property can bind a literal.
        pytest.param(
            "SELECT ?s WHERE { ?s (:knows|:name) ?o VALUES ?o { <urn:x:a> } }",
            "?o",
            id="mixed_alternative_path_urn",
        ),
        # An inverse path's subject is the property's value: 2 can be an integer age.
        pytest.param(
            "SELECT ?s WHERE { ?v (^:age|^:dec) ?s VALUES ?v { 2 } }", "?v", id="inverse_alternative_subject"
        ),
        # Finding 2: a variable predicate's object reaches the declared ranges.
        pytest.param(
            "SELECT ?s ?p WHERE { ?s ?p ?o VALUES ?o { 2 } }", "?o", id="variable_predicate_integer"
        ),
        pytest.param(
            'SELECT ?s ?p WHERE { ?s ?p ?o VALUES ?o { "2000-01-01" } }',
            "?o",
            id="variable_predicate_date_string",
        ),
        pytest.param("SELECT ?s WHERE { ?s !:name ?o VALUES ?o { 2 } }", "?o", id="negated_path_integer"),
        pytest.param(
            "SELECT ?s ?t WHERE { ?t ?p ?o VALUES ?p { :dec } BIND(?o * 10 AS ?y) ?s :age ?y }",
            "?y",
            id="arithmetic_on_a_variable_predicate_object",
        ),
        # Finding 3: on documents ``?s a ?c`` binds the raw type value.
        pytest.param('SELECT ?s WHERE { ?s a ?c VALUES ?c { "Person" } }', "?c", id="type_value_string"),
        # Finding 4: decimal arithmetic and AVG are doubles in AQL.
        pytest.param(
            "SELECT ?s WHERE { ?s :dec ?v BIND(?v + 0.2 AS ?y) ?x :dec ?y }", "?y", id="decimal_arithmetic"
        ),
        pytest.param(
            "SELECT ?s WHERE { { SELECT (AVG(?a) AS ?m) WHERE { ?p :age ?a } } ?s :dec ?m }",
            "?m",
            id="avg_to_decimal",
        ),
        pytest.param("SELECT ?s WHERE { ?s :amount ?v VALUES ?v { 2 } }", "?v", id="two_ranges"),
        pytest.param("SELECT ?s WHERE { ?s :any ?v VALUES ?v { 2 } }", "?v", id="rdfs_literal_range"),
        # Finding 6: a copy of a date joined to another date property.
        pytest.param(
            "SELECT ?s WHERE { ?x :born ?d BIND(?d AS ?e) ?s :ts ?e }",
            "?e",
            id="copy_of_a_date_to_another_type",
        ),
        # Finding 8: lexical forms rdflib converts but XSD does not admit.
        pytest.param(
            'SELECT ?s WHERE { ?s :age ?a VALUES ?a { "3_0"^^<http://www.w3.org/2001/XMLSchema#integer> } }',
            "?a",
            id="underscore_integer",
        ),
        pytest.param(
            'SELECT ?s WHERE { ?s :age ?a VALUES ?a { " 30 "^^<http://www.w3.org/2001/XMLSchema#integer> } }',
            "?a",
            id="padded_integer",
        ),
        pytest.param(
            'SELECT ?s WHERE { ?s :age ?a VALUES ?a { "300"^^<http://www.w3.org/2001/XMLSchema#byte> } }',
            "?a",
            id="byte_out_of_range",
        ),
        # Recheck of #245, M3: a double divided by zero is INF, a value.
        pytest.param(
            "SELECT ?s ?t WHERE { ?s :dbl ?d BIND(?d / 0 AS ?y) ?t :age ?y }", "?y", id="double_by_zero"
        ),
        # S1: a decimal a double cannot hold equals the double nearest it in AQL.
        pytest.param(
            "SELECT ?s WHERE { ?s :dec ?v VALUES ?v { 2.50000000000000001 } }",
            "?v",
            id="decimal_beyond_a_double",
        ),
        # S2: a widening or narrowing cast converts as XPath does not.
        pytest.param(
            "SELECT ?s WHERE { ?x :dec ?v BIND(<http://www.w3.org/2001/XMLSchema#double>(?v) AS ?y) ?s :dbl ?y }",
            "?y",
            id="cast_decimal_to_double",
        ),
        pytest.param(
            "SELECT ?s WHERE { ?x :dbl ?v BIND(<http://www.w3.org/2001/XMLSchema#integer>(?v) AS ?y) ?s :age ?y }",
            "?y",
            id="cast_double_to_integer",
        ),
        # Third check of #245. Arithmetic on a declared double: x/0 and an
        # overflow are INF in SPARQL but null in AQL, which joins every row.
        pytest.param(
            "SELECT ?s WHERE { ?s :dbl ?d BIND(?d + 0 AS ?y) ?t :dbl ?y }", "?y", id="double_plus_zero"
        ),
        pytest.param(
            "SELECT ?s ?t WHERE { ?s :dbl ?d BIND(?d / 0 AS ?y) ?t :dbl ?y }",
            "?y",
            id="double_by_zero_to_double",
        ),
        pytest.param(
            "SELECT ?s WHERE { ?s :dbl ?v BIND(?v * 1e308 AS ?y) ?t :dbl ?y }", "?y", id="double_overflow"
        ),
        pytest.param(
            "SELECT ?s WHERE { { SELECT (AVG(?d) AS ?m) WHERE { ?p :dbl ?d } } ?s :dbl ?m }",
            "?m",
            id="avg_of_doubles",
        ),
        # Integer arithmetic is exact in AQL only below 2^53.
        pytest.param(
            "SELECT ?s WHERE { ?s :age ?v BIND(?v + 1 AS ?y) ?t :age ?y }", "?y", id="integer_arithmetic"
        ),
        # A string function on a number or an IRI is an error in SPARQL.
        pytest.param(
            "SELECT ?s WHERE { ?s :age ?v BIND(LCASE(?v) AS ?k) ?t :code ?k }", "?k", id="lcase_of_a_number"
        ),
        pytest.param(
            "SELECT ?s WHERE { ?s :knows ?v BIND(STRLEN(?v) AS ?k) ?t :age ?k }", "?k", id="strlen_of_an_iri"
        ),
        pytest.param(
            "SELECT ?s WHERE { ?s :name ?n BIND(UCASE(?n) AS ?u) ?t :name ?u }", "?u", id="ucase_of_untyped"
        ),
        pytest.param(
            "SELECT ?t WHERE { { SELECT (GROUP_CONCAT(?v) AS ?k) WHERE { ?s :age ?v } } ?t :code ?k }",
            "?k",
            id="group_concat_of_numbers",
        ),
        # STR of an IRI is a plain literal, not the IRI a stored string of its
        # text is rendered as.
        pytest.param(
            "SELECT ?s WHERE { ?s :knows ?o BIND(STR(?o) AS ?k) ?t :homepage ?k }",
            "?k",
            id="str_of_an_iri_untyped",
        ),
        # STR of a decimal is its canonical form, which AQL writes differently.
        pytest.param(
            "SELECT ?s WHERE { ?s :dec ?v BIND(STR(?v) AS ?k) ?t :code ?k }", "?k", id="str_of_a_decimal"
        ),
        # A copy of a language-tagged value joins only the same tag.
        pytest.param(
            "SELECT ?s WHERE { ?x :label ?l BIND(?l AS ?y) ?s :label ?y }", "?y", id="copy_of_a_lang_string"
        ),
        # A float constant is not compared as pyoxigraph compares floats.
        pytest.param(
            'SELECT ?s WHERE { ?s :fl ?v VALUES ?v { "0.1"^^<http://www.w3.org/2001/XMLSchema#float> } }',
            "?v",
            id="float_constant",
        ),
        pytest.param(
            'SELECT ?s WHERE { ?s :dbl ?v VALUES ?v { "INF"^^<http://www.w3.org/2001/XMLSchema#double> } }',
            "?v",
            id="infinite_double_constant",
        ),
        # An XSD cast to a derived type converts differently in AQL.
        pytest.param(
            "SELECT ?s WHERE { ?x :age ?a BIND(<http://www.w3.org/2001/XMLSchema#int>(?a) AS ?y) ?s :age ?y }",
            "?y",
            id="cast_to_a_derived_integer",
        ),
        # Fourth check of #245: computed values beyond copies, constants,
        # COALESCE, identity casts and bind03's + / - are of unknown term.
        # An IF whose condition can error and whose else-branch is a value:
        # SPARQL leaves ?x unbound where AQL picks the else-branch.
        pytest.param(
            "SELECT ?s WHERE { ?s :name ?n BIND(IF(?n > 1, 1, 2) AS ?x) ?t :age ?x }",
            "?x",
            id="if_is_unknown",
        ),
        pytest.param(
            "SELECT ?s WHERE { ?s :code ?n BIND(UCASE(?n) AS ?u) ?t :code ?u }", "?u", id="ucase_of_a_string"
        ),
        pytest.param(
            "SELECT ?s WHERE { BIND(4/2 AS ?x) ?s :age ?x }", "?x", id="integer_division_is_a_decimal"
        ),
        pytest.param(
            "SELECT ?s WHERE { BIND(9007199254740992 + 1 AS ?x) ?s :age ?x }",
            "?x",
            id="constant_sum_past_2_53",
        ),
        pytest.param(
            "SELECT ?s WHERE { ?s :age ?x VALUES ?x { 100000000000000000001 } }",
            "?x",
            id="integer_beyond_int64",
        ),
        pytest.param(
            'SELECT ?s WHERE { ?s :code ?n BIND(CONCAT("http://ex.org/", ?n) AS ?x) ?t :homepage ?x }',
            "?x",
            id="concat_to_an_untyped_iri",
        ),
        pytest.param(
            'SELECT ?s WHERE { BIND(STRDT("2", <http://www.w3.org/2001/XMLSchema#integer>) AS ?x) ?s :age ?x }',
            "?x",
            id="strdt",
        ),
        pytest.param("SELECT ?s WHERE { ?s :age ?a BIND(?a > 10 AS ?b) ?t :age ?b }", "?b", id="comparison"),
        # Two stored values of no declared range: their sum is not one of them.
        pytest.param(
            "SELECT ?z WHERE { ?s ?p ?o BIND(?o + ?o AS ?z) ?t ?q ?z }", "?z", id="sum_of_two_untyped"
        ),
        # Fifth check of #245. Identity casts: TO_NUMBER(null) is 0.
        pytest.param(
            "SELECT ?s WHERE { ?x :age ?a BIND(<http://www.w3.org/2001/XMLSchema#integer>(?a) AS ?y) ?s :age ?y }",
            "?y",
            id="identity_cast",
        ),
        # IF on = / != : null != 5 and null == null are true in AQL.
        pytest.param(
            "SELECT ?s WHERE { ?s :name ?n OPTIONAL { ?s :age ?k } BIND(IF(?k != 5, 1, 1/0) AS ?x) ?t :age ?x }",
            "?x",
            id="if_not_equal",
        ),
        pytest.param(
            "SELECT ?s WHERE { ?s :age ?k . ?u :age ?m BIND(IF(?k = ?m, 1, 1/0) AS ?x) ?t :age ?x }",
            "?x",
            id="if_two_variables",
        ),
        # A copy of a date is not compared by text: one instant has several
        # lexical forms ("Z" and "+00:00"), which AQL compares as strings.
        pytest.param(
            "SELECT ?s WHERE { { SELECT (MAX(?d) AS ?d) WHERE { ?x :born ?d } } ?s :born ?d }",
            "?d",
            id="max_of_a_date",
        ),
        pytest.param(
            "SELECT ?s WHERE { { SELECT ?b (COUNT(*) AS ?n) WHERE { ?x :born ?b } GROUP BY ?b } ?s :born ?b }",
            "?b",
            id="group_key_of_a_date",
        ),
        # Two stored values of no declared range in one sum.
        pytest.param(
            "SELECT ?s WHERE { ?s :homepage ?v . ?u :homepage ?w BIND(?v + ?w AS ?x) ?t :homepage ?x }",
            "?x",
            id="sum_of_two_stored_numbers",
        ),
        # A sum on a value of no declared range against a declared decimal.
        pytest.param(
            "SELECT ?s WHERE { ?s :homepage ?v BIND(?v + 1 AS ?x) ?t :dec ?x }",
            "?x",
            id="stored_number_on_a_decimal",
        ),
        # A zero-length path binds its variable end to the constant.
        pytest.param("SELECT ?t WHERE { { 0 :age? ?o } { ?t :dec ?o } }", "?o", id="zero_length_constant"),
        # -0 is a double of its own in SPARQL, 0 in AQL.
        pytest.param(
            'SELECT ?s WHERE { ?s :dbl ?v VALUES ?v { "-0"^^<http://www.w3.org/2001/XMLSchema#double> } }',
            "?v",
            id="negative_zero_double",
        ),
        # Sixth check of #245. A zero-length path's constant end, joined in
        # the same pattern: 2 :age? ?o binds ?o to the integer 2.
        pytest.param("SELECT ?t WHERE { 2 :age? ?o . ?t :dec ?o }", "?o", id="zero_length_constant_same_bgp"),
        pytest.param(
            "SELECT ?t WHERE { ?t :dec ?o . ?o :age? 2 }", "?o", id="zero_length_constant_subject_end"
        ),
        pytest.param(
            "SELECT ?t WHERE { 2 (:age/:dec)? ?o . ?t :dec ?o }",
            'the subject "2"^^<http://www.w3.org/2001/XMLSchema#integer>',
            id="zero_length_sequence_constant",
        ),
        # Two variable ends bind any node, literals included (#243).
        pytest.param("SELECT ?s ?o WHERE { ?s :knows* ?o VALUES ?o { 2 } }", "?o", id="zero_length_any_node"),
        pytest.param(
            'SELECT ?s ?o WHERE { ?s :knows? ?o VALUES ?s { "x" } }', "?s", id="zero_length_any_subject"
        ),
        # IF on BOUND is either branch: here a decimal against an integer.
        pytest.param(
            "SELECT ?s WHERE { ?s :code ?c OPTIONAL { ?s :age ?k } BIND(IF(BOUND(?k), ?k, 2.5) AS ?x) ?t :age ?x }",
            "?x",
            id="if_on_bound_else_branch",
        ),
        # IF's erroring-else rule needs a constant: two bound constants still
        # compare as two variables.
        pytest.param(
            "SELECT ?t WHERE { VALUES (?k ?m) { (1 1) } BIND(IF(?k = ?m, 2.5, 1/0) AS ?x) ?t :age ?x }",
            "?x",
            id="if_two_values_variables",
        ),
        # Seventh check of #245. A constant meets a stored value through a
        # step that can be empty (F1), another constant (F2, F3), or the raw
        # type value (F5, the path form of the #206 idiom).
        pytest.param(
            "SELECT ?s WHERE { ?s (:dec/^:knows?) 2 }", "the object", id="constant_past_empty_inverse"
        ),
        pytest.param(
            "SELECT ?s WHERE { :b (:knows?/^:code) ?s }", "the subject", id="iri_constant_to_a_string"
        ),
        pytest.param(
            "SELECT ?s WHERE { 2 (:knows?/^:dec) ?s }", "the subject", id="constant_before_empty_step"
        ),
        pytest.param(
            "SELECT ?s WHERE { ?s (:code/:knows?) :b }", "the object", id="iri_constant_after_a_string"
        ),
        pytest.param(
            "SELECT ?o WHERE { 2 :knows? ?o . 2.0 :knows? ?o }", "?o", id="two_zero_length_constants"
        ),
        pytest.param("SELECT * WHERE { 2 :knows? 2.0 }", "the object", id="zero_length_between_constants"),
        pytest.param('SELECT * WHERE { "x" :knows? "x"@en }', "the object", id="zero_length_between_strings"),
        pytest.param(
            "SELECT ?s WHERE { ?s a/<http://www.w3.org/2000/01/rdf-schema#subClassOf>* :Person }",
            "the object",
            id="class_idiom_path_form",
        ),
        # Pins for rules the seventh check's mutants did not reach.
        pytest.param(
            "SELECT ?t WHERE { ?s :age ?a BIND(IF(?a = 3, 7, 2.0) AS ?x) ?t :age ?x }",
            "?x",
            id="if_else_not_error",
        ),
        pytest.param(
            "SELECT ?t WHERE { VALUES (?k ?m) { (1 1) (UNDEF UNDEF) } BIND(IF(?k = ?m, 7, 1/0) AS ?x) ?t :age ?x }",
            "?x",
            id="if_two_variables_integer_branch",
        ),
        pytest.param(
            'SELECT ?t WHERE { ?s :code ?a BIND(IF(?a = "x"@en, 7, 1/0) AS ?x) ?t :age ?x }',
            "?x",
            id="if_condition_not_exact",
        ),
        pytest.param(
            'SELECT ?t WHERE { BIND(IF("a" + 1 = 1, 7, 1/0) AS ?x) ?t :age ?x }',
            "?x",
            id="if_condition_no_value",
        ),
        pytest.param(
            "SELECT ?t WHERE { ?s :name ?v ; :dec ?a BIND(?v + ?a AS ?x) ?t :age ?x }",
            "?x",
            id="sum_with_a_declared",
        ),
        pytest.param(
            "SELECT ?s WHERE { ?s :name ?v BIND(?v + 1 AS ?x) VALUES ?x { 3.0 } }",
            "?x",
            id="stored_sum_vs_decimal",
        ),
        pytest.param("SELECT ?t WHERE { ?s :dec ?a BIND(?a AS ?x) ?t :name ?x }", "?x", id="copy_vs_untyped"),
        pytest.param(
            "SELECT ?s WHERE { { ?s :age ?a } UNION { ?s :dec ?a } VALUES ?a { 2 } }",
            "?a",
            id="union_right_arm",
        ),
        pytest.param("SELECT ?t WHERE { BIND(-0.0e0 AS ?x) ?t :dbl ?x }", "?x", id="negated_double_constant"),
        pytest.param("SELECT ?t WHERE { ?o ^(:knows?) 2 . ?t :dec ?o }", "?o", id="inverse_of_empty"),
        # Eighth check of #245: pins for the path rules it found unpinned.
        pytest.param(
            "SELECT ?t WHERE { :a :knows? ?o . ?t :code ?o }", "?o", id="iri_constant_zero_length_end"
        ),
        pytest.param(
            "SELECT ?s WHERE { ?s :code ?m . ?m :knows? :b }", "?m", id="iri_constant_zero_length_object"
        ),
        pytest.param(
            "SELECT ?t WHERE { :a (:knows?)+ ?o . ?t :code ?o }", "?o", id="one_or_more_of_an_empty_step"
        ),
        pytest.param(
            "SELECT ?t WHERE { :a (:knows|:knows?) ?o . ?t :code ?o }",
            "?o",
            id="alternative_with_an_empty_arm",
        ),
        pytest.param(
            "SELECT ?s WHERE { ?s (:code/(:age|:knows?)) :b }", "the object", id="end_alternative_empty_arm"
        ),
        pytest.param(
            "SELECT ?s WHERE { ?s (:code/(:knows?)+) :b }", "the object", id="end_one_or_more_empty"
        ),
        pytest.param(
            "SELECT ?s WHERE { ?s ^(:knows?/^:dec) 2 }", "the object", id="end_of_an_inverse_sequence"
        ),
    ],
)
def test_a_join_on_terms_its_aql_value_cannot_tell_apart_is_refused(where: str, named: str) -> None:
    with pytest.raises(UnsupportedSparqlError, match="#233") as refused:
        _translate(where)
    assert str(refused.value).startswith(f"{named} ")
    assert refused.value.code == "E_SPARQL_UNSUPPORTED"


@pytest.mark.parametrize(
    "where",
    [
        # Of no IRI shape, so an equal stored string is a literal, not this IRI.
        pytest.param("SELECT ?s WHERE { ?s :homepage ?h VALUES ?h { <urn:x:home> } }", id="undeclared_urn"),
        pytest.param(
            'SELECT ?s WHERE { ?s :homepage ?h VALUES ?h { "http://ex.org/home" } }',
            id="undeclared_iri_shaped_string",
        ),
        pytest.param('SELECT ?g WHERE { GRAPH ?g { ?s :name ?n } VALUES ?g { "g:1" } }', id="graph_string"),
        pytest.param(
            'SELECT ?s WHERE { ?s :born ?b OPTIONAL { ?t :name ?n FILTER EXISTS { VALUES ?b { "x"@en } } } }',
            id="exists_in_an_optional_body",
        ),
        # Review of #245: EXISTS must propagate outer shapes into BIND.
        pytest.param(
            "SELECT ?s WHERE { ?s :age ?a FILTER EXISTS { BIND(?a AS ?x) VALUES ?x { 1.0 } } }",
            id="exists_bind_outer_integer_against_decimal",
        ),
        # Review of b2a74c5, finding 1: an inverse path's subject is the value.
        pytest.param("SELECT ?s WHERE { ?v ^:age ?s VALUES ?v { 30.0 } }", id="inverse_path_subject"),
        pytest.param(
            "SELECT ?s WHERE { ?v ^:age/^:knows ?s VALUES ?v { 20.0 } }", id="inverse_sequence_subject"
        ),
        pytest.param(
            "SELECT ?s WHERE { ?v ^(:knows/:age) ?s VALUES ?v { 20.0 } }", id="inverse_of_a_sequence"
        ),
        # A declared rdf:langString holds language-tagged literals, never a plain one.
        pytest.param('SELECT ?s WHERE { ?s :label ?v VALUES ?v { "A" } }', id="lang_string_range"),
        # A declared xsd:string is a literal: an IRI with the same text is not it.
        pytest.param("SELECT ?s WHERE { ?s :code ?c VALUES ?c { <http://ex.org/x> } }", id="iri_on_a_string"),
        # Past a step that can be empty, a sequence ends where the earlier one does.
        pytest.param(
            'SELECT ?s WHERE { ?s :knows/:age* ?o VALUES ?o { "Person/a" } }',
            id="sequence_past_an_empty_step",
        ),
        pytest.param(
            'SELECT ?s WHERE { ?s :born ?d VALUES ?d { "2000-01-01" } }', id="date_string_with_digits"
        ),
        pytest.param(
            'SELECT ?s WHERE { GRAPH ?g { VALUES ?g { "x:y" } ?s :age ?a } }', id="graph_string_inside"
        ),
        pytest.param(
            "SELECT ?s WHERE { ?s :age ?a BIND(EXISTS { VALUES ?a { 2.0 } } AS ?e) }", id="exists_in_bind"
        ),
        pytest.param(
            "SELECT ?s WHERE { ?s :dec/:knows? ?o VALUES ?o { 2 } }", id="sequence_object_past_empty"
        ),
        pytest.param(
            "SELECT ?o WHERE { ?s (:knows?/^:dec) ?o VALUES ?s { 2 } }", id="sequence_subject_past_empty"
        ),
        pytest.param("SELECT ?s WHERE { ?s :dec+ ?o VALUES ?o { 2 } }", id="one_or_more_object"),
    ],
)
def test_a_constant_no_stored_value_can_equal_is_boxed(where: str) -> None:
    # Refused before #233 part 2: each constant's AQL value can equal a stored
    # value of another term, but no stored value of its variable is its term,
    # so it is carried boxed and joins none of them.
    result = translate(_PREFIX + where, resolver=SchemaResolver.from_turtle(_TTL))
    assert _binds_a_box(result.bind_vars), result.bind_vars


_XSD = "http://www.w3.org/2001/XMLSchema#"


def _result(where: str) -> Any:
    return translate(_PREFIX + where, resolver=SchemaResolver.from_turtle(_TTL))


@pytest.mark.parametrize(
    "where,box",
    [
        # The canonical value and datatype: 30.0 and 30.00 are one decimal.
        pytest.param(
            "SELECT ?s WHERE { ?s :age ?a VALUES ?a { 30.00 } }", [30.0, _XSD + "decimal", ""], id="decimal"
        ),
        # The language tag lower-cased: "A"@EN is "A"@en.
        pytest.param(
            'SELECT ?s WHERE { ?s :name ?n VALUES ?n { "A"@EN } }',
            ["A", "http://www.w3.org/1999/02/22-rdf-syntax-ns#langString", "en"],
            id="language_tag",
        ),
        # An IRI's datatype is "".
        pytest.param(
            "SELECT ?s WHERE { ?s :code ?c VALUES ?c { <http://ex.org/x> } }",
            ["http://ex.org/x", "", ""],
            id="iri",
        ),
    ],
)
def test_a_box_holds_the_value_datatype_and_language(where: str, box: list[Any]) -> None:
    assert _boxes(_result(where).bind_vars) == [[BOX_TAG, *box]]


def test_a_query_with_no_box_reads_its_values_as_before() -> None:
    result = _result("SELECT ?s ?a WHERE { ?s :age ?a VALUES ?a { 30 } }")
    assert not _boxes(result.bind_vars)
    assert "IS_ARRAY(" not in result.aql


def test_the_result_is_unboxed_and_a_childs_rows_are_not() -> None:
    # The sub-select's rows keep the box for the outer join on ?a; the
    # query's own result reads its value.
    result = _result("SELECT ?s ?a WHERE { { SELECT ?a WHERE { VALUES ?a { 30.0 40 } } } ?s :age ?a }")
    assert _boxes(result.bind_vars) == [[BOX_TAG, 30.0, _XSD + "decimal", ""]]
    child, _, outer = result.aql.rpartition("RETURN {")
    assert "IS_ARRAY(" not in child
    assert "IS_ARRAY(" in outer


def test_distinct_compares_the_boxes_then_unboxes() -> None:
    # SPARQL keeps a stored 30 and the constant 30.0 as two rows; their AQL
    # values are one number, so the unboxing comes after RETURN DISTINCT.
    result = _result(
        "SELECT DISTINCT ?a WHERE { { ?s :age ?a } UNION { VALUES ?a { 30.0 } OPTIONAL { ?t :age ?a } } }"
    )
    distinct = result.aql.index("RETURN DISTINCT")
    assert "IS_ARRAY(" not in result.aql[:distinct]
    assert "IS_ARRAY(" in result.aql[distinct:].split("\n", 1)[1]


def test_constants_of_two_terms_one_aql_value_are_both_boxed() -> None:
    result = _result("SELECT ?a WHERE { VALUES ?a { 30 } VALUES ?a { 30.0 } }")
    assert sorted(_boxes(result.bind_vars), key=str) == sorted(
        [[BOX_TAG, 30, _XSD + "integer", ""], [BOX_TAG, 30.0, _XSD + "decimal", ""]], key=str
    )


def test_one_term_spelled_two_ways_is_refused() -> None:
    # One instant, two lexical forms: a box holds the spelling, so the two
    # would never join, though SPARQL joins them.
    with pytest.raises(UnsupportedSparqlError, match="#233"):
        _translate(
            f'SELECT ?v WHERE {{ VALUES ?v {{ "2000-01-01T00:00:00Z"^^<{_XSD}dateTime> }} '
            f'VALUES ?v {{ "2000-01-01T00:00:00+00:00"^^<{_XSD}dateTime> }} }}'
        )


def test_a_constant_needed_plain_and_boxed_is_refused() -> None:
    # 30.0 joins a stored decimal by its value, and must never join an integer age.
    with pytest.raises(UnsupportedSparqlError, match="cannot carry one constant both ways"):
        _translate("SELECT ?s WHERE { VALUES ?a { 30.0 } ?s :dec ?a . ?t :age ?a }")


@pytest.mark.parametrize(
    "where",
    [
        pytest.param("SELECT ?s WHERE { VALUES ?a { 30.0 } BIND(?a AS ?b) ?s :age ?b }", id="bind"),
        pytest.param(
            "SELECT ?s WHERE { VALUES ?a { 30.0 } BIND(COALESCE(?a, 1) AS ?b) ?s :age ?b }", id="coalesce"
        ),
        pytest.param(
            "SELECT ?s WHERE { { SELECT (?a AS ?b) WHERE { VALUES ?a { 30.0 } } } ?s :age ?b }",
            id="renamed_column",
        ),
        pytest.param(
            "SELECT ?s WHERE { { SELECT (SAMPLE(?a) AS ?b) WHERE { VALUES ?a { 30.0 } } } ?s :age ?b }",
            id="sample",
        ),
    ],
)
def test_a_copy_of_a_constant_is_not_boxed(where: str) -> None:
    # A copy is read as the constant's value, so it cannot be kept from a join
    # its AQL value would make.
    with pytest.raises(UnsupportedSparqlError, match="#233"):
        _translate(where)


def test_group_concat_distinct_over_a_boxed_column_is_refused() -> None:
    with pytest.raises(UnsupportedSparqlError, match=r"GROUP_CONCAT\(DISTINCT \?a\)"):
        _translate(
            "SELECT (GROUP_CONCAT(DISTINCT ?a) AS ?c) WHERE "
            "{ { ?s :age ?a } UNION { VALUES ?a { 30.0 } OPTIONAL { ?t :age ?a } } }"
        )


def test_the_refusal_names_the_variable_both_terms_and_the_join() -> None:
    # "A"@en may be a stored label's term or not: AQL holds no language.
    with pytest.raises(UnsupportedSparqlError) as refused:
        _translate('SELECT ?s WHERE { ?s :label ?n VALUES ?n { "A"@en } }')
    message = str(refused.value)
    assert message.startswith(
        "?n is joined in a join on a stored literal declared language-tagged "
        '(the value of <http://ex.org/label>) and "A"@en'
    )
    assert "compares their AQL values, not their RDF terms" in message
    assert "arango-solutions-org/arango-sparql-py#233" in message


def test_a_federation_seed_is_checked_as_a_trailing_values_is() -> None:
    # A seed from an earlier leg arrives as SPARQL-JSON bindings, rendered as
    # a trailing VALUES clause, and is joined like one.
    resolver = SchemaResolver.from_turtle(_TTL)
    with pytest.raises(UnsupportedSparqlError, match="#233"):
        translate_partition(
            _PREFIX + "SELECT ?s ?n WHERE { ?s :label ?n }",
            resolver=resolver,
            canonical_keys=["?s"],
            seed_bindings=[{"n": {"type": "literal", "value": "A", "xml:lang": "en"}}],
        )
    # No stored name is language-tagged: the seed is carried boxed, joins none,
    # and the partition's own rows are unboxed.
    boxed = translate_partition(
        _PREFIX + "SELECT ?s ?n WHERE { ?s :name ?n }",
        resolver=resolver,
        canonical_keys=["?s"],
        seed_bindings=[{"n": {"type": "literal", "value": "A", "xml:lang": "en"}}],
    )
    assert _boxes(boxed.bind_vars) == [
        [BOX_TAG, "A", "http://www.w3.org/1999/02/22-rdf-syntax-ns#langString", "en"]
    ]
    assert "IS_ARRAY(" in boxed.aql
    plain = translate_partition(
        _PREFIX + "SELECT ?s ?n WHERE { ?s :name ?n }",
        resolver=resolver,
        canonical_keys=["?s"],
        seed_bindings=[{"n": {"type": "literal", "value": "A"}}],
    )
    assert not _boxes(plain.bind_vars)
    assert "IS_ARRAY(" not in plain.aql


#: Without decimal, double or open-ended ranges, a variable predicate's object
#: is an identifier, an undeclared value, a name, an integer age or a date.
_PLAIN_TTL = """
@prefix : <http://ex.org/> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
@prefix phys: <https://arango.solutions/phys#> .
:Person a owl:Class ; phys:collectionName "Person" .
:knows a owl:ObjectProperty ; phys:edgeCollectionName "knows" ; rdfs:domain :Person ; rdfs:range :Person .
:name a owl:DatatypeProperty ; rdfs:domain :Person .
:age a owl:DatatypeProperty ; rdfs:domain :Person ; rdfs:range xsd:integer .
:born a owl:DatatypeProperty ; rdfs:domain :Person ; rdfs:range xsd:date .
"""


@pytest.mark.parametrize(
    "where",
    [
        pytest.param(
            'SELECT ?s WHERE { ?s ?p ?o VALUES ?o { "plain" } }', id="variable_predicate_plain_string"
        ),
        # W3C bindings/values2: :name declares no range, so its value is
        # rendered by its text, and an IRI of the IRI shape is that IRI.
        pytest.param(
            "SELECT ?s ?p WHERE { ?s ?p ?o VALUES ?o { <http://ex.org/b> } }", id="variable_predicate_iri"
        ),
    ],
)
def test_a_variable_predicate_join_its_reachable_ranges_decide_translates(where: str) -> None:
    translate(_PREFIX + where, resolver=SchemaResolver.from_turtle(_PLAIN_TTL))


def test_w3c_bind03_is_answered_on_values_of_no_declared_range() -> None:
    # ``?o + 1`` on a stored value of no declared range is typed as the
    # service renders it (Arthur's decision, 2026-12-01), so it joins another
    # such value: W3C bind03, whose ontology declares no ranges.
    ttl = "@prefix owl: <http://www.w3.org/2002/07/owl#> .\n<http://ex.org/p> a owl:DatatypeProperty ."
    translate(
        _PREFIX + "SELECT ?z ?s1 { ?s ?p ?o . BIND(?o+1 AS ?z) ?s1 ?p1 ?z }",
        resolver=SchemaResolver.from_turtle(ttl),
    )


def test_a_missing_node_key_reads_as_absent() -> None:
    # rdflib's CompValue.get(key) returns the key's own name when the key is
    # missing; the check reads node keys through _get, which does not.
    from rdflib.plugins.sparql.parserutils import CompValue

    from arango_sparql.translate.term_joins import _get

    node = CompValue("Builtin_ABS", arg=1)
    assert node.get("expr") == "expr"
    assert _get(node, "expr") is None
    assert _get(node, "arg") == 1


def test_a_variable_predicate_object_reaches_document_identities() -> None:
    # A variable predicate's object can be a document's identity, an _id of
    # the form collection/key: a string of that shape is refused against it
    # (the eighth check's any_stored_no_iri; no langString range here).
    with pytest.raises(UnsupportedSparqlError, match="#233"):
        translate(
            _PREFIX + 'SELECT ?s WHERE { ?s ?p ?o VALUES ?o { "P_x/a" } }',
            resolver=SchemaResolver.from_turtle(_PLAIN_TTL),
        )
