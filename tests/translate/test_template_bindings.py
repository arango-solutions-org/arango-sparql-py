"""SHACL-style SPARQL blank pre-binding → AQL bind parameters (#304 / ADR-0018)."""

from __future__ import annotations

import re

import pytest
from rdflib import Literal, URIRef

from arango_sparql.api import InlineValues, translate
from arango_sparql.errors import TemplateBindingError
from arango_sparql.translate.resolver import SchemaResolver

_TTL = """
@prefix : <http://ex.org/> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix phys: <https://arango.solutions/phys#> .

:Person a owl:Class ; phys:collectionName "Person" .
"""

_PREFIX = "PREFIX : <http://ex.org/>\n"


@pytest.fixture
def resolver() -> SchemaResolver:
    return SchemaResolver.from_turtle(_TTL)


def test_literal_blank_becomes_bind_not_interpolated(resolver: SchemaResolver) -> None:
    sparql = _PREFIX + "SELECT ?s WHERE { ?s a :Person ; :name $name }"
    result = translate(sparql, resolver=resolver, bindings={"$name": "Alice"})

    assert "Alice" not in result.aql
    assert "Alice" in result.bind_vars.values()
    placeholders = [k for k, v in result.bind_vars.items() if v == "Alice"]
    assert len(placeholders) == 1
    assert f"@{placeholders[0]}" in result.aql
    assert "doc1.name ==" in result.aql


def test_binding_key_without_sigil(resolver: SchemaResolver) -> None:
    sparql = _PREFIX + "SELECT ?s WHERE { ?s a :Person ; :name ?name }"
    result = translate(sparql, resolver=resolver, bindings={"name": "Bob"})
    assert "Bob" not in result.aql
    assert "Bob" in result.bind_vars.values()


def test_rdflib_literal_binding(resolver: SchemaResolver) -> None:
    sparql = _PREFIX + "SELECT ?s WHERE { ?s a :Person ; :name $name }"
    result = translate(sparql, resolver=resolver, bindings={"name": Literal("Carol")})
    assert "Carol" not in result.aql
    assert "Carol" in result.bind_vars.values()


def test_subject_iri_blank_filters_by_bind(resolver: SchemaResolver) -> None:
    sparql = _PREFIX + "SELECT ?n WHERE { $person a :Person ; :name ?n }"
    iri = "http://ex.org/alice"
    result = translate(
        sparql,
        resolver=resolver,
        bindings={"$person": URIRef(iri)},
    )
    assert iri not in result.aql
    assert iri in result.bind_vars.values()
    # Subject already bound → equality join against the bind placeholder.
    assert any(k.startswith("_p") and result.bind_vars[k] == iri for k in result.bind_vars)


def test_empty_binding_name_rejected(resolver: SchemaResolver) -> None:
    sparql = _PREFIX + "SELECT ?s WHERE { ?s a :Person }"
    with pytest.raises(ValueError, match="invalid SPARQL binding name"):
        translate(sparql, resolver=resolver, bindings={"$": "x"})


# --- SHACL pre-binding: a blank is filled wherever the query uses it --------
#
# Before pre-binding replaced the variable in the parse tree, a blank was only
# seeded as a join value: a FILTER compared against null, a sub-query or EXISTS
# dropped the blank's condition, and a class blank read the default
# collection. Each test below failed that way.

_PREBIND_TTL = """
@prefix : <http://ex.org/> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix phys: <https://arango.solutions/phys#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .

:Person a owl:Class ; phys:collectionName "Person" .
:Company a owl:Class ; phys:collectionName "Company" .
:name a owl:DatatypeProperty ; rdfs:domain :Person ; rdfs:range xsd:string .
:age a owl:DatatypeProperty ; rdfs:domain :Person ; rdfs:range xsd:integer .
:worksFor a owl:ObjectProperty ; phys:edgeCollectionName "worksFor" ;
    rdfs:domain :Person ; rdfs:range :Company .
"""


@pytest.fixture
def typed() -> SchemaResolver:
    return SchemaResolver.from_turtle(_PREBIND_TTL)


def _placeholder(result: object, value: object) -> str:
    names = [k for k, v in result.bind_vars.items() if v == value]  # type: ignore[attr-defined]
    assert len(names) == 1, result.bind_vars  # type: ignore[attr-defined]
    return f"@{names[0]}"


def test_blank_in_a_filter_is_compared_with_its_value(typed: SchemaResolver) -> None:
    sparql = _PREFIX + "SELECT ?s WHERE { ?s a :Person ; :age ?a FILTER(?a > $min) }"
    result = translate(sparql, resolver=typed, bindings={"min": 30})

    assert f"doc1.age > {_placeholder(result, 30)}" in result.aql
    assert "FILTER null" not in result.aql


def test_blank_in_a_sub_query_filters_inside_it(typed: SchemaResolver) -> None:
    sparql = _PREFIX + "SELECT ?s WHERE { { SELECT ?s $name WHERE { ?s a :Person ; :name $name } } }"
    result = translate(sparql, resolver=typed, bindings={"name": "Alice"})

    inner = result.aql.split("RETURN")[0]
    assert "doc1.name ==" in inner
    assert "Alice" not in result.aql


def test_blank_in_exists_filters_the_probe(typed: SchemaResolver) -> None:
    sparql = _PREFIX + "SELECT ?s WHERE { ?s a :Person FILTER EXISTS { ?s :name $name } }"
    result = translate(sparql, resolver=typed, bindings={"name": "Alice"})

    probe = result.aql.split("LIMIT 1")[0]
    assert f"doc2.name == {_placeholder(result, 'Alice')}" in probe


def test_blank_in_the_class_position_reads_that_class(typed: SchemaResolver) -> None:
    sparql = _PREFIX + "SELECT ?s WHERE { ?s a $cls }"
    result = translate(sparql, resolver=typed, bindings={"cls": URIRef("http://ex.org/Company")})

    assert "Company" in result.bind_vars.values()
    assert "Document" not in result.bind_vars.values()


def test_blank_in_the_predicate_position_walks_that_edge(typed: SchemaResolver) -> None:
    sparql = _PREFIX + "SELECT ?s ?c WHERE { ?s a :Person ; $p ?c }"
    result = translate(sparql, resolver=typed, bindings={"p": URIRef("http://ex.org/worksFor")})

    assert "worksFor" in result.bind_vars.values()
    assert "OUTBOUND" in result.aql


def test_a_returned_blank_keeps_its_column(typed: SchemaResolver) -> None:
    sparql = _PREFIX + "SELECT ?s $name WHERE { ?s a :Person ; :name $name }"
    result = translate(sparql, resolver=typed, bindings={"name": "Alice"})

    assert "name:" in result.aql
    assert "Alice" not in result.aql


def test_a_value_meant_to_break_out_of_a_string_stays_a_bind(typed: SchemaResolver) -> None:
    hostile = 'x" || true || "'
    sparql = _PREFIX + "SELECT ?s WHERE { ?s a :Person ; :name $name }"
    result = translate(sparql, resolver=typed, bindings={"name": hostile})

    assert hostile not in result.aql
    assert hostile in result.bind_vars.values()


@pytest.mark.parametrize(
    ("label", "query", "bindings", "message"),
    [
        ("misspelled", "SELECT ?s WHERE { ?s a :Person ; :name $name }", {"nmae": "A"}, "no variable"),
        ("reserved", "SELECT ?s WHERE { ?s a :Person ; :name $this }", {"this": "A"}, "reserved"),
        ("twice", "SELECT ?s WHERE { ?s a :Person ; :name $name }", {"$name": "A", "?name": "B"}, "twice"),
        ("minus", "SELECT ?s WHERE { ?s :name $name MINUS { ?s :age 3 } }", {"name": "A"}, "MINUS"),
        (
            "service",
            "SELECT ?s WHERE { ?s :name $name SERVICE <http://x.org/> { ?s ?p ?o } }",
            {"name": "A"},
            "SERVICE",
        ),
        ("inner values", "SELECT ?s WHERE { ?s :name $name VALUES ?s { :a } }", {"name": "A"}, "VALUES"),
        ("final values", "SELECT ?s WHERE { ?s :name $name } VALUES ?s { :a }", {"name": "A"}, "VALUES"),
        ("bind as", 'SELECT ?s WHERE { ?s a :Person BIND("x" AS $name) }', {"name": "A"}, "AS"),
        ("select as", 'SELECT ?s ("x" AS $name) WHERE { ?s a :Person }', {"name": "A"}, "AS"),
        (
            "sub-query omits",
            "SELECT ?s WHERE { { SELECT ?s WHERE { ?s :name $name } } }",
            {"name": "A"},
            "omits $name",
        ),
        (
            "sub-query star",
            "SELECT ?s WHERE { { SELECT * WHERE { ?s :name $name } } }",
            {"name": "A"},
            "SELECT *",
        ),
        ("blank node value", "SELECT ?s WHERE { ?s :name $name }", {"name": object()}, "must be"),
    ],
)
def test_a_blank_that_cannot_be_filled_is_refused(
    typed: SchemaResolver, label: str, query: str, bindings: dict[str, object], message: str
) -> None:
    with pytest.raises(TemplateBindingError, match=re.escape(message)):
        translate(_PREFIX + query, resolver=typed, bindings=bindings)


def test_blanks_and_values_rows_together_are_refused(typed: SchemaResolver) -> None:
    rows = InlineValues(variables=("s",), rows=[[URIRef("http://ex.org/a")]])
    with pytest.raises(TemplateBindingError, match="VALUES"):
        translate(
            _PREFIX + "SELECT ?s WHERE { ?s :name $name }",
            resolver=typed,
            bindings={"name": "A"},
            values=rows,
        )
