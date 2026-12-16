"""SHACL-style SPARQL blank pre-binding → AQL bind parameters (#304 / ADR-0018)."""

from __future__ import annotations

import pytest
from rdflib import Literal, URIRef

from arango_sparql.api import translate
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
