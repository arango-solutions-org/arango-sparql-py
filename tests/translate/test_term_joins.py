"""The term-join check (``translate/term_joins.py``, #233), rule by rule.

The three-store cross tests (``tests/cross/test_term_joins_cross.py``) cover
declared properties against pyoxigraph. These cover what that fixture does
not reach: a property the ontology does not declare, a variable predicate, a
named graph, computed values, the federation entry point, and the refusal's
message.
"""

from __future__ import annotations

import pytest

from arango_sparql.api import translate
from arango_sparql.errors import UnsupportedSparqlError
from arango_sparql.partition import translate_partition
from arango_sparql.translate.resolver import SchemaResolver

_TTL = """
@prefix : <http://ex.org/> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
@prefix phys: <https://arango.solutions/phys#> .
:Person a owl:Class ; phys:collectionName "Person" .
:knows a owl:ObjectProperty ; phys:edgeCollectionName "knows" ; rdfs:domain :Person ; rdfs:range :Person .
:name a owl:DatatypeProperty ; rdfs:domain :Person .
:age a owl:DatatypeProperty ; rdfs:domain :Person ; rdfs:range xsd:integer .
:dec a owl:DatatypeProperty ; rdfs:domain :Person ; rdfs:range xsd:decimal .
:dbl a owl:DatatypeProperty ; rdfs:domain :Person ; rdfs:range xsd:double .
:born a owl:DatatypeProperty ; rdfs:domain :Person ; rdfs:range xsd:date .
:ts a owl:DatatypeProperty ; rdfs:domain :Person ; rdfs:range xsd:dateTime .
"""
_PREFIX = "PREFIX : <http://ex.org/>\n"


def _translate(where: str) -> None:
    translate(_PREFIX + where, resolver=SchemaResolver.from_turtle(_TTL))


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
            'SELECT ?s WHERE { ?s ?p ?o VALUES ?o { "plain" } }', id="variable_predicate_plain_string"
        ),
        pytest.param(
            "SELECT ?g WHERE { GRAPH ?g { ?s :name ?n } VALUES ?g { <http://ex.org/g> } }", id="graph_iri"
        ),
        # 1/0 is an error in every solution: no value to join.
        pytest.param(
            'SELECT ?s ?x WHERE { { SELECT ?s (IF(?n = "A", ?s, 1/0) AS ?x) WHERE { ?s :name ?n } } ?x :knows ?y }',
            id="error_branch_is_no_value",
        ),
        pytest.param(
            "SELECT ?s WHERE { ?s :name ?n BIND(UCASE(?n) AS ?u) ?t :name ?u }", id="ucase_of_stored"
        ),
        # W3C bind03: ?o may be an IRI, but ``?o + 1`` on an IRI is an error,
        # not a value; on a stored number it keeps the stored type.
        pytest.param("SELECT ?z ?s1 { ?s ?p ?o . BIND(?o+1 AS ?z) ?s1 ?p1 ?z }", id="w3c_bind03"),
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
        # Matching computed numeric types are safe.
        pytest.param(
            "SELECT ?s WHERE { ?s :dbl ?d BIND(?d + 0 AS ?y) ?t :dbl ?y }", id="double_bind_to_double"
        ),
        pytest.param(
            "SELECT ?s WHERE { { SELECT (AVG(?d) AS ?m) WHERE { ?p :dbl ?d } } ?s :dbl ?m }",
            id="avg_double_to_double",
        ),
        pytest.param(
            "SELECT ?s WHERE { { SELECT (AVG(?a) AS ?m) WHERE { ?p :age ?a } } ?s :dec ?m }",
            id="avg_integer_to_decimal",
        ),
        pytest.param(
            "SELECT ?s WHERE { ?s :age ?a FILTER EXISTS { BIND(?a AS ?x) VALUES ?x { 1 } } }",
            id="exists_bind_outer_integer_matches_integer",
        ),
        # Part 2 (#233): carried term metadata decides kind/datatype mismatches cleanly.
        pytest.param(
            'SELECT ?s WHERE { ?s ?p ?o VALUES ?o { "Person/a" } }', id="string_of_an_id_shape"
        ),
        pytest.param(
            'SELECT ?g WHERE { GRAPH ?g { ?s :name ?n } VALUES ?g { "g:1" } }', id="graph_string"
        ),
        pytest.param(
            'SELECT ?s WHERE { ?s :name ?n BIND(UCASE("a"@en) AS ?u) ?t :name ?u }',
            id="ucase_keeps_the_tag",
        ),
        pytest.param(
            'SELECT ?s WHERE { ?s :name ?n BIND(COALESCE(?z, "A"@en) AS ?u) ?t :name ?u }',
            id="coalesce_lang_against_string",
        ),
        pytest.param(
            'SELECT ?s WHERE { ?s :born ?b OPTIONAL { ?t :name ?n FILTER EXISTS { VALUES ?b { "x"@en } } } }',
            id="exists_in_an_optional_body_distinct_datatype",
        ),
        pytest.param(
            "SELECT ?s WHERE { ?s :dbl ?d BIND(?d + 0 AS ?y) ?t :dec ?y }",
            id="double_arithmetic_to_decimal",
        ),
        pytest.param(
            "SELECT ?s WHERE { ?s :dbl ?d BIND(?d AS ?y) ?t :dec ?y }",
            id="double_bind_copy_to_decimal",
        ),
        pytest.param(
            "SELECT ?s WHERE { { SELECT (SUM(?d) AS ?y) WHERE { ?p :dbl ?d } } ?s :dec ?y }",
            id="double_sum_to_decimal",
        ),
        pytest.param(
            "SELECT ?s WHERE { { SELECT (MAX(?d) AS ?y) WHERE { ?p :dbl ?d } } ?s :dec ?y }",
            id="double_max_to_decimal",
        ),
        pytest.param(
            "SELECT ?s WHERE { ?s :dbl ?d BIND(?d / 2 AS ?y) ?t :dec ?y }",
            id="double_division_to_decimal",
        ),
        pytest.param(
            "SELECT ?s WHERE { { SELECT (AVG(?d) AS ?y) WHERE { ?p :dbl ?d } } ?s :dec ?y }",
            id="double_avg_to_decimal",
        ),
        pytest.param(
            "SELECT ?s WHERE { ?s :age ?a FILTER EXISTS { BIND(?a AS ?x) VALUES ?x { 1.0 } } }",
            id="exists_bind_outer_integer_against_decimal",
        ),
        pytest.param(
            "SELECT ?s WHERE { ?s (:knows|:name) ?o VALUES ?o { <urn:x:a> } }",
            id="mixed_alternative_path_urn",
        ),
        # Untyped DatatypeProperty (no rdfs:range): JSON tags decide; decimal /
        # date constants never match a stored string/number tag (FILTER false).
        pytest.param(
            "SELECT ?s WHERE { ?s :name ?n VALUES ?n { 2.5 } }",
            id="untyped_property_against_decimal",
        ),
        pytest.param(
            'SELECT ?s WHERE { ?s :name ?n VALUES ?n { "2000-01-01"^^<http://www.w3.org/2001/XMLSchema#date> } }',
            id="untyped_property_against_date",
        ),
        pytest.param(
            "SELECT ?s WHERE { ?s :name ?n VALUES ?n { 2.5e0 } }",
            id="untyped_property_against_double",
        ),
    ],
)
def test_a_join_whose_equal_values_are_equal_terms_translates(where: str) -> None:
    _translate(where)


@pytest.mark.parametrize(
    "where,named",
    [
        # Of no IRI shape, so an undeclared PG attribute cannot tell a URN IRI
        # apart from a plain string without an ontology declaration.
        pytest.param(
            "SELECT ?s WHERE { ?s :homepage ?h VALUES ?h { <urn:x:home> } }", "?h", id="undeclared_urn"
        ),
        pytest.param(
            'SELECT ?s WHERE { ?s :homepage ?h VALUES ?h { "http://ex.org/home" } }',
            "?h",
            id="undeclared_iri_shaped_string",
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
        pytest.param(
            'SELECT ?s WHERE { ?s :ts ?b OPTIONAL { ?t :name ?n FILTER EXISTS { VALUES ?b { "2000-01-01T00:00:00Z"^^<http://www.w3.org/2001/XMLSchema#dateTime> } } } }',
            "?b",
            id="exists_in_an_optional_body_datetime",
        ),
        pytest.param(
            "SELECT ?s WHERE { { SELECT (AVG(?n) AS ?y) WHERE { ?p :name ?n } } ?s :dec ?y }",
            "?y",
            id="untyped_avg_to_decimal",
        ),
    ],
)
def test_a_join_on_terms_its_aql_value_cannot_tell_apart_is_refused(where: str, named: str) -> None:
    with pytest.raises(UnsupportedSparqlError, match="#233") as refused:
        _translate(where)
    assert str(refused.value).startswith(f"{named} is joined in ")
    assert refused.value.code == "E_SPARQL_UNSUPPORTED"


def test_the_refusal_names_the_variable_both_terms_and_the_join() -> None:
    with pytest.raises(UnsupportedSparqlError) as refused:
        _translate(
            'SELECT ?s WHERE { ?s :ts ?b VALUES ?b { "2000-01-01T00:00:00Z"^^<http://www.w3.org/2001/XMLSchema#dateTime> } }'
        )
    message = str(refused.value)
    assert message.startswith(
        "?b is joined in a join on a stored literal declared xsd:dateTime (the value of <http://ex.org/ts>) and"
    )
    assert "arango-solutions-org/arango-sparql-py#233" in message


def test_a_federation_seed_is_checked_as_a_trailing_values_is() -> None:
    # A seed from an earlier leg arrives as SPARQL-JSON bindings, rendered as
    # a trailing VALUES clause, and is joined like one.
    resolver = SchemaResolver.from_turtle(_TTL)
    # Language-tagged seed against untyped string property is now answered (FILTER false).
    lang_plan = translate_partition(
        _PREFIX + "SELECT ?s ?n WHERE { ?s :name ?n }",
        resolver=resolver,
        canonical_keys=["?s"],
        seed_bindings=[{"n": {"type": "literal", "value": "A", "xml:lang": "en"}}],
    )
    assert "FILTER false" in lang_plan.aql
    # A numeric seed against the same untyped property is also answered: JSON
    # never tags a stored value as xsd:decimal, so the join is FILTER false
    # (CDF bind-join seeds mix strings with 2.5 / True / None).
    decimal_plan = translate_partition(
        _PREFIX + "SELECT ?s ?n WHERE { ?s :name ?n }",
        resolver=resolver,
        canonical_keys=["?s"],
        seed_bindings=[
            {
                "n": {
                    "type": "literal",
                    "value": "2.5",
                    "datatype": "http://www.w3.org/2001/XMLSchema#decimal",
                }
            }
        ],
    )
    assert "FILTER false" in decimal_plan.aql
    # Zoned dateTime seed against xsd:dateTime property still cannot be decided lexically.
    with pytest.raises(UnsupportedSparqlError, match="#233"):
        translate_partition(
            _PREFIX + "SELECT ?s ?b WHERE { ?s :ts ?b }",
            resolver=resolver,
            canonical_keys=["?s"],
            seed_bindings=[
                {
                    "b": {
                        "type": "literal",
                        "value": "2000-01-01T00:00:00Z",
                        "datatype": "http://www.w3.org/2001/XMLSchema#dateTime",
                    }
                }
            ],
        )
    translate_partition(
        _PREFIX + "SELECT ?s ?n WHERE { ?s :name ?n }",
        resolver=resolver,
        canonical_keys=["?s"],
        seed_bindings=[{"n": {"type": "literal", "value": "A"}}],
    )
