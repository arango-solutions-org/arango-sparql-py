"""Caller-registered predicates (``translate.predicates``, issue #102).

Covers the seam with two handlers, the ready ArangoSearch text handler and a
nearest-neighbour handler written here as a caller would, and every refusal.
Live: the text handler in
``tests/integration/test_predicates_live.py``, the nearest-neighbour one in
``tests/integration/test_vector_predicates_live.py``.
"""

from __future__ import annotations

import re

import pytest
from rdflib import Literal

from arango_sparql.api import translate
from arango_sparql.errors import SearchIndexMissingError, SparqlError, UnsupportedSparqlError
from arango_sparql.translate.predicates import (
    LoopEmitter,
    LoopPlan,
    PredicateCall,
    TextIndex,
    text_match_handler,
)
from arango_sparql.translate.resolver import SchemaResolver

MATCHES = "urn:fn#matchesText"
NEAR = "urn:fn#nearVector"
ALL = "urn:fn#all"

_TTL = """
@prefix :     <http://ex.org/> .
@prefix owl:  <http://www.w3.org/2002/07/owl#> .
@prefix phys: <https://arango.solutions/phys#> .
:Chunk    a owl:Class ; phys:collectionName "chunks" .
:Document a owl:Class ; phys:collectionName "documents" .
:Memo     a owl:Class ; phys:collectionName "notes" ; phys:typeField "kind" ; phys:typeValue "memo" .
:text     a owl:DatatypeProperty ; phys:attributeName "text" .
:title    a owl:DatatypeProperty ; phys:attributeName "title" .
:embedding a owl:DatatypeProperty ; phys:attributeName "embedding" .
:about    a owl:ObjectProperty ; phys:edgeCollectionName "about" .
"""

_PREFIX = "PREFIX : <http://ex.org/>\nPREFIX f: <urn:fn#>\n"


def near_vector(call: PredicateCall, emit: LoopEmitter) -> LoopPlan:
    """A nearest-neighbour handler as a caller would write it:
    ``(?e ?sim) f:nearVector (:embedding k)`` against a fixed vector.

    ``tests/integration/test_vector_predicates_live.py`` runs this one on
    ArangoDB, so what is pinned here is what the server accepts."""
    assert call.searched is not None
    k = call.arguments[1].toPython()
    similarity = (
        f"APPROX_NEAR_COSINE({emit.field(call.searched.field_path)}, {emit.bind([0.1, 0.2], hint='vector')})"
    )
    return LoopPlan(
        source=emit.bind_source(call.collection),
        sort=similarity,
        limit=emit.bind(k, hint="k"),
        bindings={str(v): similarity for v in call.subjects[1:]},
    )


def _resolver() -> SchemaResolver:
    return SchemaResolver.from_turtle(
        _TTL,
        predicates={
            MATCHES: text_match_handler({"chunks": TextIndex("chunks_text", "text_en", ("text",))}),
            NEAR: near_vector,
            ALL: lambda call, emit: LoopPlan(source=emit.bind_source(call.collection)),
        },
    )


def _translate(query: str):  # noqa: ANN202
    return translate(_PREFIX + query, resolver=_resolver())


def test_a_text_match_iterates_the_view_and_binds_bm25() -> None:
    result = _translate(
        'SELECT ?c ?score WHERE { (?c ?score) f:matchesText (:text "late renewal") . ?c a :Chunk }'
    )
    assert result.aql == (
        "FOR doc1 IN @@c1_chunks_text "
        "SEARCH LENGTH(TOKENS(@_p1_text, @_p2_analyzer)) > 0 "
        "AND ANALYZER(TOKENS(@_p1_text, @_p2_analyzer) ALL == doc1.text, @_p2_analyzer) "
        "OPTIONS { collections: [@_p3_collection] }\n"
        "FILTER IS_SAME_COLLECTION(@_p4_coll, doc1)\n"
        "RETURN { c: NOT_NULL(doc1._uri, doc1._id), score: BM25(doc1) }"
    )
    assert result.bind_vars == {
        "@c1_chunks_text": "chunks_text",
        "_p1_text": "late renewal",
        "_p2_analyzer": "text_en",
        "_p3_collection": "chunks",
        "_p4_coll": "chunks",
    }


def test_a_text_match_with_a_limit_keeps_the_best_scored_before_the_rest_of_the_pattern() -> None:
    result = _translate('SELECT ?c WHERE { ?c :seq ?n . ?c a :Chunk . ?c f:matchesText (:text "renewal" 3) }')
    lines = result.aql.splitlines()
    # The class test comes before SORT / LIMIT, so the limit counts chunks only.
    assert lines[1:4] == [
        "FILTER IS_SAME_COLLECTION(@_p5_coll, doc1)",
        "SORT BM25(doc1) DESC",
        "LIMIT @_p4_limit",
    ]
    assert lines[4] == "FILTER doc1.seq != null"
    assert result.bind_vars["_p4_limit"] == 3


def test_a_text_match_with_a_limit_and_a_score_computes_the_score_once() -> None:
    result = _translate('SELECT ?c ?s WHERE { ?c a :Chunk . (?c ?s) f:matchesText (:text "renewal" 3) }')
    assert result.aql.splitlines()[2:] == [
        "LET score2 = BM25(doc1)",
        "SORT score2 DESC",
        "LIMIT @_p4_limit",
        "RETURN { c: NOT_NULL(doc1._uri, doc1._id), s: score2 }",
    ]


def test_a_text_match_with_a_limit_still_guards_against_terms_with_no_token() -> None:
    # The guard sits in SEARCH, before SORT / LIMIT: a limit must not turn
    # "no token, every document" into "no token, the top k" (#159).
    result = _translate('SELECT ?c WHERE { ?c a :Chunk ; f:matchesText (:text "?" 3) }')
    first = result.aql.splitlines()[0]
    assert " SEARCH LENGTH(TOKENS(@_p1_text, @_p2_analyzer)) > 0 AND ANALYZER(" in first
    assert result.bind_vars["_p1_text"] == "?"


def test_a_nearest_neighbour_handler_sorts_and_limits_the_entitys_loop() -> None:
    result = _translate("SELECT ?c ?sim WHERE { ?c a :Chunk . (?c ?sim) f:nearVector (:embedding 5) }")
    assert result.aql == (
        "FOR doc1 IN @@c1_chunks\n"
        "LET score2 = APPROX_NEAR_COSINE(doc1.embedding, @_p1_vector)\n"
        "SORT score2 DESC\n"
        "LIMIT @_p2_k\n"
        "RETURN { c: NOT_NULL(doc1._uri, doc1._id), sim: score2 }"
    )
    assert result.bind_vars == {"@c1_chunks": "chunks", "_p1_vector": [0.1, 0.2], "_p2_k": 5}


def test_a_sorted_loop_whose_score_is_not_bound_sorts_on_the_expression() -> None:
    result = _translate("SELECT ?c WHERE { ?c a :Chunk ; f:nearVector (:embedding 5) }")
    assert result.aql.splitlines()[1:3] == [
        "SORT APPROX_NEAR_COSINE(doc1.embedding, @_p1_vector) DESC",
        "LIMIT @_p2_k",
    ]


def test_a_sorted_loop_tests_its_documents_in_one_filter() -> None:
    # ArangoDB serves a vector SORT from the index with one FILTER before it,
    # and fails the query (ERR 1554) with two: here the class's type field,
    # and the two tests a GRAPH variable already bound outside it brings.
    result = _translate(
        "SELECT ?c ?sim WHERE { GRAPH ?g { ?c a :Memo . (?c ?sim) f:nearVector (:embedding 5) } }"
    )
    assert result.aql.splitlines()[:5] == [
        "FOR doc1 IN @@c1_notes",
        "FILTER (doc1._graph != null) && ((doc1.kind == @_p3_kind || @_p3_kind IN doc1.kind))",
        "LET score2 = APPROX_NEAR_COSINE(doc1.embedding, @_p1_vector)",
        "SORT score2 DESC",
        "LIMIT @_p2_k",
    ]


def test_an_unsorted_loop_keeps_its_filters_apart() -> None:
    result = _translate("SELECT ?c WHERE { GRAPH ?g { ?c a :Memo ; f:all (:embedding) } }")
    assert result.aql.splitlines()[1:3] == [
        "FILTER doc1._graph != null",
        "FILTER (doc1.kind == @_p1_kind || @_p1_kind IN doc1.kind)",
    ]


def test_the_entity_opens_first_whatever_order_the_pattern_is_written_in() -> None:
    result = _translate(
        'SELECT ?d ?c WHERE { ?d a :Document ; :title ?t . ?c a :Chunk ; f:matchesText (:text "x" 2) }'
    )
    assert result.aql.startswith("FOR doc1 IN @@c1_chunks_text SEARCH")


def test_the_score_orders_like_any_variable() -> None:
    result = _translate(
        'SELECT ?c WHERE { ?c a :Chunk . (?c ?s) f:matchesText (:text "x") } ORDER BY DESC(?s)'
    )
    assert "SORT BM25(doc1) DESC\nRETURN" in result.aql


def test_a_collection_may_have_a_text_index_for_each_analyzer_and_view() -> None:
    handler = text_match_handler(
        {
            "chunks": [
                TextIndex("bodies", "text_en", ("text",)),
                TextIndex("titles", "text_de", ("title", "text")),
            ]
        }
    )
    resolver = SchemaResolver.from_turtle(_TTL, predicates={MATCHES: handler})

    def bind_vars(prop: str) -> list:
        query = f'SELECT ?c WHERE {{ ?c a :Chunk ; f:matchesText (:{prop} "x") }}'
        return list(translate(_PREFIX + query, resolver=resolver).bind_vars.values())

    # The first that has the field, with that one's own analyzer.
    assert {"bodies", "text_en"} <= set(bind_vars("text"))
    assert {"titles", "text_de"} <= set(bind_vars("title"))
    with pytest.raises(
        UnsupportedSparqlError, match="view 'bodies' or 'titles' does not index chunks.embedd"
    ):
        bind_vars("embedding")


def test_an_empty_list_of_text_indexes_is_no_index() -> None:
    resolver = SchemaResolver.from_turtle(_TTL, predicates={MATCHES: text_match_handler({"chunks": ()})})
    with pytest.raises(UnsupportedSparqlError, match="collection 'chunks' has no text index"):
        translate(_PREFIX + 'SELECT ?c WHERE { ?c a :Chunk ; f:matchesText (:text "x") }', resolver=resolver)


@pytest.mark.parametrize(
    ("pattern", "raised"),
    [
        ('?c a :Chunk ; f:matchesText (:text "x")', None),
        ('?c a :Chunk ; f:matchesText (:title "x")', "chunks title"),
        ('?d a :Document ; f:matchesText (:title "x")', "documents title"),
        # What is wrong here is the query, not an index.
        ('?d a :Document ; f:matchesText (:about "x")', "E_PREDICATE"),
        ('?d a :Document ; f:matchesText (:title "")', "E_PREDICATE"),
    ],
)
def test_a_caller_may_say_what_a_missing_text_index_means(pattern: str, raised: str | None) -> None:
    def missing(call: PredicateCall) -> SearchIndexMissingError:
        assert call.searched is not None
        return SearchIndexMissingError(f"{call.collection} {'.'.join(call.searched.field_path)}")

    handler = text_match_handler({"chunks": TextIndex("v", "text_en", ("text",))}, missing=missing)
    resolver = SchemaResolver.from_turtle(_TTL, predicates={MATCHES: handler})
    query = f"{_PREFIX}SELECT * WHERE {{ {pattern} }}"
    if raised is None:
        assert "SEARCH" in translate(query, resolver=resolver).aql
        return
    with pytest.raises(SparqlError) as error:
        translate(query, resolver=resolver)
    assert raised in (error.value.code, str(error.value))


def test_an_unregistered_iri_stays_an_ordinary_predicate() -> None:
    resolver = SchemaResolver.from_turtle(_TTL)
    result = translate(_PREFIX + 'SELECT ?c WHERE { ?c a :Chunk ; f:matchesText "x" }', resolver=resolver)
    assert "SEARCH" not in result.aql
    assert "FILTER doc1.matchesText == @_p1_matchesText" in result.aql


@pytest.mark.parametrize(
    ("pattern", "message"),
    [
        ('?d a :Document ; f:matchesText (:text "x")', "collection 'documents' has no text index"),
        ('?c a :Chunk ; f:matchesText (:title "x")', "does not index chunks.title"),
        ('?c a :Chunk ; f:matchesText (:about "x")', "is not a mapped datatype property"),
        ('?c a :Chunk ; f:matchesText ("x")', 'takes (:property "terms")'),
        ('?c a :Chunk ; f:matchesText (:text "x" 1 2)', 'takes (:property "terms")'),
        ('?c a :Chunk ; f:matchesText ("x" "y")', "must be an IRI"),
        ('?c a :Chunk ; f:matchesText (:text "")', "non-empty plain string"),
        ("?c a :Chunk ; f:matchesText (:text 42)", "non-empty plain string"),
        ('?c a :Chunk ; f:matchesText (:text "x" 0)', "positive integer"),
        ('(?c ?s ?t) f:matchesText (:text "x") . ?c a :Chunk', "at most a score"),
        ('?c f:matchesText (:text "x")', "needs ?c's class in the same group"),
        ('?c a :Chunk . OPTIONAL { ?c f:matchesText (:text "x") }', "not bound before it"),
        ('?c a :Chunk . FILTER EXISTS { ?c f:matchesText (:text "x") }', "not bound before it"),
        (
            '?x a :Document ; :title ?s . { ?c a :Chunk . (?c ?s) f:matchesText (:text "x") }',
            "is already bound",
        ),
        ('?c a :Chunk . { ?c f:matchesText (:text "x") }', "not bound before it"),
        ('?c a :Chunk ; f:matchesText (:text "x"), (:text "y")', "take one registered predicate"),
        (
            '?d a :Document . { ?c a :Chunk ; f:matchesText (:text "x" 2) }',
            "must apply to the query's first loop",
        ),
        ('(<http://ex.org/c1>) f:matchesText (:text "x")', "must be a variable"),
        ('(?c "s") f:matchesText (:text "x") . ?c a :Chunk', "binds only variables"),
    ],
)
def test_a_call_the_handler_or_the_seam_cannot_answer_is_refused_by_name(pattern: str, message: str) -> None:
    with pytest.raises(UnsupportedSparqlError, match=re.escape(message)) as refused:
        _translate(f"SELECT * WHERE {{ {pattern} }}")
    assert refused.value.code == "E_PREDICATE"


def test_a_handler_may_bind_only_its_subject_list() -> None:
    def rogue(call: PredicateCall, emit: LoopEmitter) -> LoopPlan:
        return LoopPlan(source=emit.bind_source(call.collection), bindings={"elsewhere": "1"})

    resolver = SchemaResolver.from_turtle(_TTL, predicates={MATCHES: rogue})
    with pytest.raises(UnsupportedSparqlError, match="not in its subject list"):
        translate(
            _PREFIX + 'SELECT ?c WHERE { ?c a :Chunk . (?c ?s) f:matchesText (:text "x") }', resolver=resolver
        )


def test_a_handler_sees_the_call_resolved() -> None:
    seen: list[PredicateCall] = []

    def spy(call: PredicateCall, emit: LoopEmitter) -> LoopPlan:
        seen.append(call)
        return LoopPlan(source=emit.bind_source(call.collection))

    resolver = SchemaResolver.from_turtle(_TTL, predicates={MATCHES: spy})
    translate(
        _PREFIX + 'SELECT ?c WHERE { ?c a :Chunk . (?c ?s) f:matchesText (:text "x" 4) }', resolver=resolver
    )
    (call,) = seen
    assert call.predicate == MATCHES
    assert [str(v) for v in call.subjects] == ["c", "s"]
    assert call.arguments[1:] == (Literal("x"), Literal(4))
    assert (call.class_iri, call.collection) == ("http://ex.org/Chunk", "chunks")
    assert call.searched is not None and call.searched.field_path == ("text",)


def test_a_text_index_needs_a_view_an_analyzer_and_fields() -> None:
    with pytest.raises(ValueError, match="needs a view"):
        TextIndex("v", "text_en", ())


def _view_without_options(call: PredicateCall, emit: LoopEmitter) -> LoopPlan:
    """A caller's handler that iterates a view and does not restrict it to
    the entity's collection (no ``OPTIONS { collections }``)."""
    return LoopPlan(
        source=emit.bind_source("all_text"),
        search=f"ANALYZER({emit.field(('text',))} == {emit.bind('x')}, {emit.bind('text_en')})",
    )


def test_a_loop_over_another_source_keeps_only_the_classs_documents() -> None:
    # A view can link several collections; without this test every document
    # it holds would answer as a :Chunk.
    resolver = SchemaResolver.from_turtle(_TTL, predicates={"urn:fn#t": _view_without_options})
    result = translate(_PREFIX + 'SELECT ?c WHERE { ?c a :Chunk ; f:t (:text "x") }', resolver=resolver)
    lines = result.aql.splitlines()
    assert lines[0].startswith("FOR doc1 IN @@c1_all_text SEARCH ")
    assert lines[1] == "FILTER IS_SAME_COLLECTION(@_p3_coll, doc1)"
    assert result.bind_vars["_p3_coll"] == "chunks"


def test_a_loop_over_the_classs_own_collection_needs_no_collection_test() -> None:
    # Nothing to restrict, and a FILTER there would stand between a vector
    # index and its SORT.
    result = _translate("SELECT ?c WHERE { ?c a :Chunk . (?c ?sim) f:nearVector (:embedding 5) }")
    assert "IS_SAME_COLLECTION" not in result.aql


def test_an_entity_with_an_edge_to_a_known_document_still_opens_through_its_predicate() -> None:
    # ``?c :about ?d`` with ?d a document could walk ``about`` backwards into
    # ?c's class (the join order's walk into a class); the predicate's
    # entity opens first instead, so its loop is the one the handler shapes.
    ttl = _TTL + ":about rdfs:range :Document .\n"
    ttl = ttl.replace(
        "@prefix phys:", "@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .\n@prefix phys:"
    )
    resolver = SchemaResolver.from_turtle(
        ttl,
        predicates={MATCHES: text_match_handler({"chunks": TextIndex("chunks_text", "text_en", ("text",))})},
    )
    result = translate(
        _PREFIX
        + 'SELECT ?c WHERE { { ?d a :Document } { ?c a :Chunk ; :about ?d ; f:matchesText (:text "x") } }',
        resolver=resolver,
    )
    assert " SEARCH " in result.aql
    assert " IN INBOUND " not in result.aql
