"""Public ``include_term_metadata`` contract (#233 Part 2)."""

from __future__ import annotations

from arango_sparql.api import TERM_METADATA_KEY, split_term_row, translate
from arango_sparql.partition import translate_partition
from arango_sparql.translate.resolver import SchemaResolver

_TTL = """
@prefix : <http://ex.org/> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
@prefix phys: <https://arango.solutions/phys#> .
:Person a owl:Class ; phys:collectionName "Person" .
:name a owl:DatatypeProperty ; rdfs:domain :Person ; phys:attributeName "name" .
:age a owl:DatatypeProperty ; rdfs:domain :Person ; rdfs:range xsd:integer ; phys:attributeName "age" .
"""


def test_default_translate_keeps_plain_scalar_projection() -> None:
    result = translate(
        "PREFIX : <http://ex.org/> SELECT ?s ?n WHERE { ?s :name ?n }",
        resolver=SchemaResolver.from_turtle(_TTL),
    )
    assert result.term_metadata_key is None
    assert TERM_METADATA_KEY not in result.aql
    assert "$terms" not in result.aql


def test_include_term_metadata_emits_sidecar_and_reports_key() -> None:
    result = translate(
        "PREFIX : <http://ex.org/> SELECT ?s ?n WHERE { ?s :name ?n }",
        resolver=SchemaResolver.from_turtle(_TTL),
        include_term_metadata=True,
    )
    assert result.term_metadata_key == TERM_METADATA_KEY
    assert TERM_METADATA_KEY in result.aql or "`$terms`" in result.aql


def test_partition_include_term_metadata_matches_translate() -> None:
    resolver = SchemaResolver.from_turtle(_TTL)
    plan = translate_partition(
        "PREFIX : <http://ex.org/> SELECT ?s ?n WHERE { ?s :name ?n }",
        resolver=resolver,
        canonical_keys=["?s"],
        include_term_metadata=True,
    )
    assert plan.term_metadata_key == TERM_METADATA_KEY
    assert TERM_METADATA_KEY in plan.aql or "`$terms`" in plan.aql


def test_split_term_row_strips_sidecar() -> None:
    values, tags = split_term_row(
        {
            "n": "Alice",
            "a": 30,
            TERM_METADATA_KEY: {"n": "lang:en", "a": "lit:http://www.w3.org/2001/XMLSchema#integer"},
        }
    )
    assert values == {"n": "Alice", "a": 30}
    assert tags["n"] == "lang:en"
    assert TERM_METADATA_KEY not in values
