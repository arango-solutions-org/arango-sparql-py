"""No storage name reaches the LLM provider (PRD §17.4).

The ontology is sent without its ``phys:`` annotations, and a refusal is shown
to the model without the collection and field names the translator quotes. The
resolver and the caller keep both.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys

import pytest
from arango_query_core.nl import FewShotIndex
from rdflib import Graph

from arango_sparql.nl2sparql.client import ScriptedLLMClient
from arango_sparql.nl2sparql.conceptual import (
    REDACTED,
    UNREADABLE_ONTOLOGY,
    conceptual_ontology,
    redact_storage_names,
)
from arango_sparql.nl2sparql.engine_adapter import SparqlAdapter
from arango_sparql.nl2sparql.models import LLMResponse
from arango_sparql.nl2sparql.pipeline import NlPipeline
from arango_sparql.translate.bundle_graph import _PHYS_NAMESPACES
from arango_sparql.translate.resolver import SchemaResolver

_HEAD = """
@prefix : <http://example.org/> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
"""

#: Two classes in one collection under different tenant fields: a path over
#: every node is refused, and the refusal quotes the collection (``_REFUSED``).
_TTL = (
    _HEAD
    + """
@prefix phys: <http://arangodb.com/schema/physical#> .
# kept in warehouse_docs_v7
phys:collectionName a owl:AnnotationProperty .
:Order a owl:Class ; rdfs:label "Order" ; rdfs:comment "What a customer bought" ;
  phys:collectionName "warehouse_docs_v7" ; phys:tenantField "org_key" .
:Invoice a owl:Class ;
  phys:collectionName "warehouse_docs_v7" ; phys:tenantField "acct_key" .
:billedBy a owl:ObjectProperty, owl:FunctionalProperty ; rdfs:domain :Order ; rdfs:range :Invoice ;
  phys:edgeCollectionName "bill_edges_v7" .
:total a owl:DatatypeProperty ; rdfs:domain :Order ; rdfs:range xsd:decimal ;
  phys:attributeName "tot_amt" .
"""
)
_STORAGE = ("warehouse_docs_v7", "bill_edges_v7", "org_key", "acct_key", "tot_amt", "phys")
_REFUSED = "PREFIX : <http://example.org/>\nSELECT * WHERE { ?o :total* ?t }"


# ---------------------------------------------------------------------------
# The ontology
# ---------------------------------------------------------------------------


def test_the_concepts_stay_and_the_storage_goes() -> None:
    text = conceptual_ontology(_TTL)
    for name in _STORAGE:
        assert name not in text
    kept = Graph().parse(data=text, format="turtle")
    supplied = Graph().parse(data=_TTL, format="turtle")
    physical = tuple(str(ns) for ns in _PHYS_NAMESPACES)
    expected = {t for t in supplied if not any(str(term).startswith(physical) for term in t)}
    assert set(kept) == expected
    assert "What a customer bought" in text and "owl:FunctionalProperty" in text
    assert "@prefix : <http://example.org/> ." in text


@pytest.mark.parametrize("namespace", [*map(str, _PHYS_NAMESPACES), "http://elsewhere.example/phys#"])
def test_every_spelling_of_the_physical_namespace_goes(namespace: str) -> None:
    text = conceptual_ontology(
        f'{_HEAD}@prefix phys: <{namespace}> .\n:A a owl:Class ; phys:collectionName "a_v7" .'
    )
    assert "a_v7" not in text and namespace not in text
    assert ":A a owl:Class ." in text


def test_a_physical_term_goes_under_another_prefix_too() -> None:
    text = conceptual_ontology(
        f'{_HEAD}@prefix store: <{_PHYS_NAMESPACES[0]}> .\n:A a owl:Class ; store:collectionName "a_v7" .'
    )
    assert "a_v7" not in text and "store" not in text


def test_a_blank_node_only_an_annotation_led_to_goes_with_it() -> None:
    text = conceptual_ontology(
        f"{_HEAD}@prefix phys: <{_PHYS_NAMESPACES[0]}> .\n"
        ':A a owl:Class ; phys:mapping [ rdfs:label "a_v7" ; rdfs:seeAlso [ rdfs:label "b_v7" ] ] .\n'
        ":p a owl:ObjectProperty ; rdfs:domain [ a owl:Class ; owl:unionOf ( :A :B ) ] ."
    )
    assert "_v7" not in text
    assert "owl:unionOf ( :A :B )" in text


def test_an_ontology_without_annotations_is_sent_as_supplied() -> None:
    supplied = _HEAD + ":A a owl:Class . # a comment\n"
    assert conceptual_ontology(supplied) == supplied.strip()


def test_text_that_does_not_parse_is_left_out(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        text = conceptual_ontology(_TTL + "\n:broken phys:collectionName")
    assert text == UNREADABLE_ONTOLOGY
    assert "left out" in caplog.text
    assert "warehouse_docs_v7" not in caplog.text


def test_a_relative_iri_does_not_become_a_path_on_the_server() -> None:
    text = conceptual_ontology(
        f'{_HEAD}@prefix phys: <{_PHYS_NAMESPACES[0]}> .\n<thing> a owl:Class ; phys:collectionName "a_v7" .'
    )
    assert "<thing> a owl:Class ." in text
    assert "file:" not in text and "relative.invalid" not in text


def test_a_declared_prefix_stays_declared_when_nothing_uses_it() -> None:
    assert "@prefix xsd: <http://www.w3.org/2001/XMLSchema#> ." in conceptual_ontology(
        f'{_HEAD}@prefix phys: <{_PHYS_NAMESPACES[0]}> .\n:A a owl:Class ; phys:collectionName "a_v7" .'
    )


def test_the_text_is_the_same_in_every_process() -> None:
    """A provider's prefix cache is shared by the service's replicas (PRD §7.2)."""
    unions = "\n".join(
        f":p{i} a owl:ObjectProperty ; rdfs:domain [ owl:unionOf ( :A{i} :B ) ], [ owl:unionOf ( :C :D{i} ) ] ."
        for i in range(12)
    )
    code = (
        "import sys; from arango_sparql.nl2sparql.conceptual import conceptual_ontology as c;"
        "sys.stdout.write(c(sys.stdin.read()))"
    )
    texts = {
        subprocess.run(
            [sys.executable, "-c", code],
            input=_TTL + unions,
            env={**os.environ, "PYTHONHASHSEED": seed},
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        for seed in ("1", "2", "3")
    }
    assert len(texts) == 1
    conceptual_ontology.cache_clear()
    assert texts == {conceptual_ontology(_TTL + unions)}


# ---------------------------------------------------------------------------
# The refusal
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("message", "shown"),
    [
        ("collection 'warehouse_docs_v7' has no text index", f"collection {REDACTED} has no text index"),
        ("'org_key' is not \"acct_key\"", f"{REDACTED} is not {REDACTED}"),
        (
            "no vector index is known for warehouse_docs_v7.body.vec",
            f"no vector index is known for {REDACTED}",
        ),
        ("view 'v1' or 'v2' does not index it", f"view {REDACTED} does not index it"),
        ("class 'http://example.org/Order' is refused", "class 'http://example.org/Order' is refused"),
        ("a SPARQL 1.1 feature: ?tot_amt is unbound", "a SPARQL 1.1 feature: ?tot_amt is unbound"),
    ],
)
def test_storage_names_are_taken_out_of_a_message(message: str, shown: str) -> None:
    assert redact_storage_names(message, SchemaResolver.from_turtle(_TTL)) == shown


def test_detected_tables_and_shard_families_are_storage_names() -> None:
    resolver = SchemaResolver.from_turtle(_HEAD)
    resolver.detected_triples_tables = ("facts_v7",)
    resolver.shard_families = (("docs_eu", "docs_us"),)
    message = "triples in 'facts_v7'; read ('docs_eu', 'docs_us')"
    assert redact_storage_names(message, resolver) == f"triples in {REDACTED}; read ({REDACTED}, {REDACTED})"


def test_a_parse_error_still_quotes_the_query() -> None:
    adapter = SparqlAdapter(resolver=SchemaResolver.from_turtle(_TTL), ontology_ttl=_TTL)
    failure = adapter.validate("SELECT ?x WHERE { ?x a 'org_key' ")
    assert failure.code == "E_SPARQL_PARSE"
    assert adapter.repair_hint("", failure) == f"[E_SPARQL_PARSE] {failure.error}"


# ---------------------------------------------------------------------------
# Everything one request sends
# ---------------------------------------------------------------------------


def test_no_storage_name_is_sent_when_the_translator_refuses_the_query() -> None:
    client = ScriptedLLMClient([LLMResponse(content=f"```sparql\n{_REFUSED}\n```")] * 2)
    outcome = NlPipeline(
        client=client,
        resolver=SchemaResolver.from_turtle(_TTL),
        ontology_ttl=_TTL,
        max_repairs=1,
        few_shot_index=FewShotIndex.from_corpus_files([], mode="bm25"),
        tenant_id="t1",
    ).run("list the orders")
    sent = [message["content"] for messages in client.calls for message in messages]
    assert len(sent) == 4  # system and user, for the first attempt and its repair
    assert f"when collection {REDACTED} holds classes" in sent[3]
    for text in sent:
        for name in _STORAGE:
            assert name not in text
    # The caller, who owns the schema, still sees which collection it was.
    assert "warehouse_docs_v7" in str(outcome.warnings)
