"""WR-02: parity gate -- the two adapters' `grounding_prompt_section` must
stay byte-identical forever.

`SparqlLanguageAdapter` (adapter.py) inherits the renderers of
`SparqlAdapter` (engine_adapter.py), whose wording must not be paraphrased:
"rephrasing invalidates the measured lift" (the empirically measured CK25
+12.2pt lift). They were two verbatim copies once, and nothing but this test
exercises both adapters side by side, so an override that reworded one would
go unnoticed. This test constructs both adapters against the same
`LabelIndex`/question fixture and asserts their rendered
`grounding_prompt_section` outputs are equal.
"""

from __future__ import annotations

import pytest

pytest.importorskip("arango_query_core", reason="nl extra (arango-query-core) required")

from arango_query_core.nl.grounding import (  # noqa: E402
    GroundedEntity,
    GroundedPredicate,
    LabelIndex,
    PredicateIndex,
)
from arango_query_core.nl.pathindex import ClassPathIndex  # noqa: E402

from arango_sparql.nl2sparql.adapter import SparqlLanguageAdapter  # noqa: E402
from arango_sparql.nl2sparql.engine_adapter import SparqlAdapter  # noqa: E402
from arango_sparql.translate.resolver import SchemaResolver  # noqa: E402

ONTOLOGY_TTL = """
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix phys: <https://arango.solutions/phys#> .
<http://example.org/Person> a owl:Class ; phys:collectionName "Person" .
<http://example.org/name> a owl:DatatypeProperty .
""".strip()

_SENTINEL_LABEL = "Sentinel Widget XYZ123"


def _index() -> LabelIndex:
    return LabelIndex.from_items(
        [GroundedEntity(id="http://ex.org/w1", labels=(_SENTINEL_LABEL,), type="Widget")]
    )


def test_grounding_prompt_section_byte_identical_across_adapters() -> None:
    resolver = SchemaResolver.from_turtle(ONTOLOGY_TTL)
    index = _index()
    question = f"find the {_SENTINEL_LABEL}"

    language_adapter = SparqlLanguageAdapter(resolver=resolver, ontology_ttl=ONTOLOGY_TTL)
    engine_adapter = SparqlAdapter(resolver=resolver, ontology_ttl=ONTOLOGY_TTL)

    language_output = language_adapter.grounding_prompt_section(question, index, k=20)
    engine_output = engine_adapter.grounding_prompt_section(question, index, k=20)

    assert language_output == engine_output
    # Sanity: the fixture actually rendered something (not two empty strings
    # that happen to be equal) -- a real retrieval hit for the sentinel.
    assert _SENTINEL_LABEL in language_output


_SENTINEL_PREDICATE_LABEL = "sentinelPredicateXYZ123"


def _predicate_index() -> PredicateIndex:
    return PredicateIndex.from_items(
        [
            GroundedPredicate(
                iri="http://ex.org/sentinelPredicateXYZ123",
                label=_SENTINEL_PREDICATE_LABEL,
                kind="datatype",
                domain="Person",
                range="string",
                shape="literal",
            )
        ]
    )


def test_predicate_prompt_section_byte_identical_across_adapters() -> None:
    resolver = SchemaResolver.from_turtle(ONTOLOGY_TTL)
    index = _predicate_index()
    question = f"find the {_SENTINEL_PREDICATE_LABEL}"

    language_adapter = SparqlLanguageAdapter(resolver=resolver, ontology_ttl=ONTOLOGY_TTL)
    engine_adapter = SparqlAdapter(resolver=resolver, ontology_ttl=ONTOLOGY_TTL)

    language_output = language_adapter.predicate_prompt_section(question, index, k=20)
    engine_output = engine_adapter.predicate_prompt_section(question, index, k=20)

    assert language_output == engine_output
    # Sanity: the fixture actually rendered something (not two empty strings
    # that happen to be equal) -- a real retrieval hit for the sentinel.
    assert _SENTINEL_PREDICATE_LABEL in language_output


_SENTINEL_PATH_TARGET = "sentinelPathPredicateXYZ123"


def _path_predicate_index() -> PredicateIndex:
    return PredicateIndex.from_items(
        [
            GroundedPredicate(
                iri=f"http://ex.org/{_SENTINEL_PATH_TARGET}",
                label=_SENTINEL_PATH_TARGET,
                kind="object",
                domain="Widget",
                range="Gadget",
                shape="linked_entity",
            )
        ]
    )


def _path_index() -> ClassPathIndex:
    return ClassPathIndex(edges=[(_SENTINEL_PATH_TARGET, "Widget", "Gadget")], subclass_of=[])


def test_path_prompt_section_byte_identical_across_adapters() -> None:
    resolver = SchemaResolver.from_turtle(ONTOLOGY_TTL)
    grounding = _index()  # entity type="Widget" (the anchor class, D-02)
    predicates = _path_predicate_index()
    paths = _path_index()
    question = f"find the {_SENTINEL_LABEL} {_SENTINEL_PATH_TARGET}"

    language_adapter = SparqlLanguageAdapter(
        resolver=resolver,
        ontology_ttl=ONTOLOGY_TTL,
        grounding_index=grounding,
        predicate_index=predicates,
    )
    engine_adapter = SparqlAdapter(
        resolver=resolver,
        ontology_ttl=ONTOLOGY_TTL,
        grounding_index=grounding,
        predicate_index=predicates,
    )

    language_output = language_adapter.path_prompt_section(question, paths, k=5)
    engine_output = engine_adapter.path_prompt_section(question, paths, k=5)

    assert language_output == engine_output
    # Sanity: the fixture actually rendered something (not two empty strings
    # that happen to be equal) -- a real path retrieval hit for the sentinel.
    assert _SENTINEL_PATH_TARGET in language_output
