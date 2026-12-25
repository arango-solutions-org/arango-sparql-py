"""Issue #126 — a MappingBundle without OWL carries the LABELS, MULTI_LABEL
and UNION styles (#94).

``_synthesize_graph_from_bundle`` copied no ``labelsField`` / ``labelValue``
and turned no ``members`` into ``rdfs:subClassOf``, so those entities failed
on the bundle path. Each case here runs the bundle's translation and the
equivalent OWL mapping's on the AQL interpreter, and both must answer alike.
"""

from __future__ import annotations

from typing import Any

import pytest

from arango_sparql.api import translate
from arango_sparql.errors import SchemaResolutionError
from arango_sparql.translate.mapping import MappingBundle, MappingSource
from arango_sparql.translate.resolver import SchemaResolver
from tests.helpers.aql_interp import run_aql_subset

_C = "urn:arango-sparql:concept#"
_PHYSICAL = {
    "entities": {
        "Person": {
            "style": "LABELS",
            "collectionName": "nodes",
            "labelsField": "labels",
            "labelValue": "Person",
        },
        "Tag": {
            "style": "MULTI_LABEL",
            "collectionName": "nodes",
            "labelsField": "labels",
            "labelValue": "Tag",
        },
        "Post": {"style": "COLLECTION", "collectionName": "Post"},
        "Comment": {"style": "COLLECTION", "collectionName": "Comment"},
        "Message": {"style": "UNION", "members": ["Post", "Comment"]},
        "Content": {"style": "UNION"},
    },
    "relationships": {},
}
_CONCEPTUAL = {"entities": [{"name": "Content", "subtypes": ["Post", "Comment"]}]}
_OWL = f"""
@prefix owl:  <http://www.w3.org/2002/07/owl#> .
@prefix phys: <https://arango.solutions/phys#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
<{_C}Person> a owl:Class ; phys:mappingStyle "LABELS" ; phys:collectionName "nodes" ;
    phys:labelsField "labels" ; phys:labelValue "Person" .
<{_C}Tag> a owl:Class ; phys:mappingStyle "MULTI_LABEL" ; phys:collectionName "nodes" ;
    phys:labelsField "labels" ; phys:labelValue "Tag" .
<{_C}Post> a owl:Class ; phys:collectionName "Post" ; rdfs:subClassOf <{_C}Message>, <{_C}Content> .
<{_C}Comment> a owl:Class ; phys:collectionName "Comment" ; rdfs:subClassOf <{_C}Message>, <{_C}Content> .
<{_C}Message> a owl:Class ; phys:mappingStyle "UNION" .
<{_C}Content> a owl:Class ; phys:mappingStyle "UNION" .
"""
_DOCS: dict[str, list[dict[str, Any]]] = {
    "nodes": [
        {"_id": "nodes/a", "_uri": "http://ex.org/a", "labels": ["Person"]},
        {"_id": "nodes/b", "_uri": "http://ex.org/b", "labels": ["Person", "Tag"]},
        {"_id": "nodes/t", "_uri": "http://ex.org/t", "labels": ["Tag"]},
    ],
    "Post": [{"_id": "Post/p1", "_uri": "http://ex.org/p1"}],
    "Comment": [{"_id": "Comment/c1", "_uri": "http://ex.org/c1"}],
}


def _rows(resolver: SchemaResolver, cls: str) -> list[str]:
    result = translate(f"SELECT ?s WHERE {{ ?s a <{_C}{cls}> }}", resolver=resolver)
    return sorted(r["s"] for r in run_aql_subset(result.aql, result.bind_vars, _DOCS))


@pytest.mark.parametrize(
    ("cls", "expected"),
    [
        ("Person", ["http://ex.org/a", "http://ex.org/b"]),
        ("Tag", ["http://ex.org/b", "http://ex.org/t"]),
        ("Message", ["http://ex.org/c1", "http://ex.org/p1"]),
        # Members from the conceptual entity's ``subtypes``.
        ("Content", ["http://ex.org/c1", "http://ex.org/p1"]),
    ],
)
def test_a_bundle_without_owl_reads_the_style_as_its_owl_mapping_does(cls: str, expected: list[str]) -> None:
    bundle = MappingBundle(
        conceptual_schema=_CONCEPTUAL, physical_mapping=_PHYSICAL, source=MappingSource(kind="manual")
    )
    from_bundle = _rows(SchemaResolver.from_mapping_bundle(bundle), cls)
    assert from_bundle == expected
    assert from_bundle == _rows(SchemaResolver.from_turtle(_OWL), cls)


def test_a_bundle_relationship_with_an_unknown_style_is_refused() -> None:
    """#89: the bundle path reads an unknown relationship style the way the OWL
    path does — refused, not read as a dedicated edge collection whose other
    relationships' edges come back under this one."""
    bundle = MappingBundle(
        conceptual_schema=_CONCEPTUAL,
        physical_mapping={
            **_PHYSICAL,
            "relationships": {
                "replyOf": {
                    "style": "GENERIC_WITH_TYP",
                    "edgeCollectionName": "edges",
                    "typeField": "relation",
                    "typeValue": "replyOf",
                }
            },
        },
        source=MappingSource(kind="manual"),
    )
    with pytest.raises(SchemaResolutionError, match="GENERIC_WITH_TYP"):
        translate(
            f"SELECT ?a ?b WHERE {{ ?a <{_C}replyOf> ?b }}",
            resolver=SchemaResolver.from_mapping_bundle(bundle),
        )


def test_a_variable_predicate_still_answers_beside_an_edgeless_relationship_style() -> None:
    """#220 review: the unknown-style refusal applies only to an edge-backed
    property. A FOREIGN_KEY relationship has no edge collection, so ``?s ?p
    ?o`` leaves it out and must still answer, not be refused over it."""
    bundle = MappingBundle(
        conceptual_schema=_CONCEPTUAL,
        physical_mapping={
            **_PHYSICAL,
            "relationships": {
                "replyOf": {
                    "style": "FOREIGN_KEY",
                    "fromCollection": "Comment",
                    "toCollection": "Post",
                    "fromFields": ["post_id"],
                    "toKeyFields": ["_key"],
                    "fromEntity": "Comment",
                    "toEntity": "Post",
                }
            },
        },
        source=MappingSource(kind="manual"),
    )
    result = translate(
        f"SELECT ?s ?p ?o WHERE {{ ?s a <{_C}Comment> ; ?p ?o }}",
        resolver=SchemaResolver.from_mapping_bundle(bundle),
    )
    docs = {**_DOCS, "Comment": [{"_id": "Comment/c1", "_uri": "http://ex.org/c1", "post_id": "p1"}]}
    rows = run_aql_subset(result.aql, result.bind_vars, docs)
    assert ("http://ex.org/c1", "p1") in {(r["s"], r["o"]) for r in rows}


def test_a_bundle_reads_endpoints_and_properties_from_its_conceptual_schema() -> None:
    """arango-query-core puts a relationship's ``fromEntity`` / ``toEntity``
    and an entity's properties in the conceptual schema; the physical block
    has neither (review of #138). Without them the subject was read from the
    default collection, and the answer was empty."""
    bundle = MappingBundle(
        conceptual_schema={
            "entities": [
                {"name": "Person", "properties": [{"name": "firstName", "type": "string"}]},
                {"name": "Post", "properties": [{"name": "content", "type": "string"}]},
            ],
            "relationships": [{"type": "hasCreator", "fromEntity": "Post", "toEntity": "Person"}],
        },
        physical_mapping={
            "entities": {
                "Person": {"style": "COLLECTION", "collectionName": "Person"},
                "Post": {"style": "COLLECTION", "collectionName": "Post"},
            },
            "relationships": {
                "hasCreator": {"style": "DEDICATED_COLLECTION", "edgeCollectionName": "hasCreator"}
            },
        },
        source=MappingSource(kind="manual"),
    )
    docs = {
        "Person": [{"_id": "Person/p1", "_uri": "http://ex.org/p1"}],
        "Post": [{"_id": "Post/m1", "_uri": "http://ex.org/m1", "content": "x"}],
        "hasCreator": [{"_id": "hasCreator/1", "_from": "Post/m1", "_to": "Person/p1"}],
        "Document": [],
    }
    resolver = SchemaResolver.from_mapping_bundle(bundle)
    for query, expected in [
        (
            f"SELECT ?m ?p WHERE {{ ?m <{_C}hasCreator> ?p }}",
            [{"m": "http://ex.org/m1", "p": "http://ex.org/p1"}],
        ),
        (f"SELECT ?m ?c WHERE {{ ?m <{_C}content> ?c }}", [{"m": "http://ex.org/m1", "c": "x"}]),
    ]:
        result = translate(query, resolver=resolver)
        assert run_aql_subset(result.aql, result.bind_vars, docs) == expected


def test_an_undeclared_class_in_a_domain_or_range_is_reported() -> None:
    ttl = """
    @prefix : <http://ex.org/> .
    @prefix owl: <http://www.w3.org/2002/07/owl#> .
    @prefix phys: <https://arango.solutions/phys#> .
    @prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
    :Person a owl:Class ; phys:collectionName "Person" .
    :knows a owl:ObjectProperty ; phys:edgeCollectionName "knows" ; rdfs:domain :Person, :Any ; rdfs:range :Ghost .
    """
    result = translate(
        "PREFIX : <http://ex.org/>\nSELECT ?x WHERE { ?x :knows :b }",
        resolver=SchemaResolver.from_turtle(ttl),
    )
    codes = {(w.get("code"), w.get("iri")) for w in result.schema_warnings}
    assert ("W_SCHEMA_UNDECLARED_DOMAIN_CLASS", "http://ex.org/Any") in codes
    assert ("W_SCHEMA_UNDECLARED_RANGE_CLASS", "http://ex.org/Ghost") in codes


_UNDECLARED_DOMAIN = """
@prefix : <http://ex.org/> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix phys: <https://arango.solutions/phys#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
:Person a owl:Class ; phys:collectionName "Person" .
:name a owl:DatatypeProperty ; phys:fieldName "name" ; rdfs:domain DOMAIN .
"""


@pytest.mark.parametrize("domain", [":Any", ":Person, :Any"])
def test_undeclared_domain_class_by_resolution_mode(domain: str) -> None:
    """PRD §6.1: strict resolution refuses an undeclared domain class, even
    beside a declared one, but not for a subject the query types itself;
    permissive resolution reads the default collection for it."""
    ontology = SchemaResolver.from_turtle(_UNDECLARED_DOMAIN.replace("DOMAIN", domain)).ontology
    untyped = "PREFIX : <http://ex.org/> SELECT ?n WHERE { ?x :name ?n }"
    typed = "PREFIX : <http://ex.org/> SELECT ?n WHERE { ?x a :Person ; :name ?n }"

    strict = SchemaResolver(ontology=ontology, strict_subject_resolution=True)
    with pytest.raises(SchemaResolutionError):
        translate(untyped, resolver=strict)
    assert "Person" in translate(typed, resolver=strict).bind_vars.values()

    permissive = SchemaResolver(
        ontology=ontology, strict_subject_resolution=True, permissive_class_resolution=True
    )
    result = translate(untyped, resolver=permissive)
    assert "Document" in result.bind_vars.values()
    assert "W_SCHEMA_UNMAPPED_CLASS" in {w["code"] for w in result.schema_warnings}
