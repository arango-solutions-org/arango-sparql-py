"""Search-extension names nothing answers are refused (WP-EXT-SAFE,
``translate.extension_iris``), wherever in the query they are written."""

from __future__ import annotations

import re

import pytest

from arango_sparql.api import translate, translate_partition
from arango_sparql.errors import UnsupportedSparqlError
from arango_sparql.translate.extension_iris import GEOSPARQL_FUNCTION_NAMESPACE, SEARCH_NAMESPACE
from arango_sparql.translate.predicates import TextIndex, text_match_handler
from arango_sparql.translate.resolver import SchemaResolver

_TTL = """
@prefix :     <http://ex.org/> .
@prefix owl:  <http://www.w3.org/2002/07/owl#> .
@prefix phys: <https://arango.solutions/phys#> .
:Chunk a owl:Class ; phys:collectionName "chunks" .
:Note  a owl:Class ; phys:collectionName "notes" .
:text  a owl:DatatypeProperty ; phys:attributeName "text" .
"""

_PREFIX = (
    f"PREFIX : <http://ex.org/>\nPREFIX fn: <{SEARCH_NAMESPACE}>\n"
    f"PREFIX geof: <{GEOSPARQL_FUNCTION_NAMESPACE}>\nPREFIX other: <urn:other#>\n"
)

_HANDLER = text_match_handler({"chunks": TextIndex("chunks_text", "text_en", ("text",))})
_REGISTERED = {
    f"{SEARCH_NAMESPACE}matchesText": _HANDLER,
    f"{SEARCH_NAMESPACE}nearText": _HANDLER,
    "urn:other#find": _HANDLER,
}


def _translate(query: str, predicates: dict | None = None):  # noqa: ANN202
    resolver = SchemaResolver.from_turtle(_TTL, predicates=_REGISTERED if predicates is None else predicates)
    return translate(_PREFIX + query, resolver=resolver)


def _refusal(query: str, predicates: dict | None = None) -> UnsupportedSparqlError:
    with pytest.raises(UnsupportedSparqlError) as refused:
        _translate(query, predicates)
    return refused.value


_TYPO = '(?c ?s) fn:matchTxt (:text "late")'


@pytest.mark.parametrize(
    "query",
    [
        f"SELECT ?c WHERE {{ ?c a :Chunk . {_TYPO} }}",
        'SELECT ?c WHERE { ?c a :Chunk ; fn:matchTxt "late" }',
        f"SELECT ?c WHERE {{ ?c a :Chunk OPTIONAL {{ {_TYPO} }} }}",
        f"SELECT ?c WHERE {{ {{ ?c a :Note }} UNION {{ ?c a :Chunk . {_TYPO} }} }}",
        f"SELECT ?c WHERE {{ {{ SELECT ?c WHERE {{ ?c a :Chunk . {_TYPO} }} }} }}",
        f"SELECT ?c WHERE {{ ?c a :Chunk MINUS {{ {_TYPO} }} }}",
        f"SELECT ?c WHERE {{ GRAPH ?g {{ ?c a :Chunk . {_TYPO} }} }}",
        f"SELECT ?n WHERE {{ ?n a :Note FILTER EXISTS {{ ?c a :Chunk . {_TYPO} }} }}",
        "SELECT ?c WHERE { ?c a :Chunk FILTER NOT EXISTS { ?c :text ?t ; :b ?u ; fn:matchTxt ?v } }",
        "SELECT ?n WHERE { ?n a :Note BIND(EXISTS { ?n fn:matchTxt ?v } AS ?has) }",
        "SELECT ?c WHERE { ?c a :Chunk ; fn:matchTxt+ ?d }",
        "SELECT ?c WHERE { ?c a :Chunk ; :b/fn:matchTxt ?d }",
        "SELECT ?c WHERE { ?c a :Chunk ; :b|(^fn:matchTxt)? ?d }",
        "SELECT ?c WHERE { ?c a :Chunk ; !fn:matchTxt ?d }",
        "SELECT ?c WHERE { ?c a :Chunk FILTER EXISTS { ?c fn:matchTxt/:b ?d } }",
        f"ASK {{ ?c a :Chunk . {_TYPO} }}",
        f"CONSTRUCT {{ ?c :found ?s }} WHERE {{ ?c a :Chunk . {_TYPO} }}",
        f"DESCRIBE ?c WHERE {{ ?c a :Chunk . {_TYPO} }}",
        "SELECT ?c WHERE { ?c a :Chunk ; :text ?t FILTER(fn:matchTxt(?t)) }",
    ],
)
def test_a_misspelt_search_name_is_refused_wherever_it_is_written(query: str) -> None:
    refused = _refusal(query)
    assert refused.code == "E_PREDICATE"
    assert str(refused) == (
        f"<{SEARCH_NAMESPACE}matchTxt>: there is no such search predicate; "
        f"did you mean <{SEARCH_NAMESPACE}matchesText>?"
    )


def test_a_name_like_none_of_the_registered_ones_lists_them() -> None:
    refused = _refusal("SELECT ?c WHERE { ?c a :Chunk ; fn:zzz ?d }")
    assert str(refused).endswith(
        f"available here: <{SEARCH_NAMESPACE}matchesText>, <{SEARCH_NAMESPACE}nearText>"
    )


def test_a_correct_name_with_nothing_registered_says_so() -> None:
    refused = _refusal('SELECT ?c WHERE { ?c a :Chunk ; fn:matchesText (:text "late") }', predicates={})
    assert str(refused) == f"<{SEARCH_NAMESPACE}matchesText>: no search predicate is available here"


def test_a_search_predicate_called_as_a_function_says_how_to_write_it() -> None:
    refused = _refusal('SELECT ?c WHERE { ?c a :Chunk ; :text ?t FILTER(fn:matchesText(?t, "late")) }')
    assert refused.code == "E_PREDICATE"
    assert "is a predicate, not a function" in str(refused)


@pytest.mark.parametrize(
    "query",
    [
        "SELECT ?c WHERE { ?c a :Chunk ; :text ?t FILTER(geof:distance(?t, ?t) < 5) }",
        "SELECT ?c WHERE { ?c a :Chunk ; :text ?t BIND(geof:distance(?t, ?t) AS ?d) }",
        "SELECT ?c WHERE { ?c a :Chunk ; :text ?t } ORDER BY geof:distance(?t, ?t)",
        "SELECT (MAX(geof:distance(?t, ?t)) AS ?d) WHERE { ?c a :Chunk ; :text ?t }",
        "SELECT ?c WHERE { ?c a :Chunk ; :text ?t OPTIONAL { ?c :b ?u FILTER(geof:distance(?t, ?u) < 5) } }",
        "SELECT ?c WHERE { ?c a :Chunk FILTER EXISTS { ?c :text ?t FILTER(geof:distance(?t, ?t) < 5) } }",
    ],
)
def test_a_geosparql_function_is_checked_wherever_it_is_called(query: str) -> None:
    refused = _refusal(query)
    assert refused.code == "E_GEO"
    assert str(refused).startswith("geof:distance: wrong number of arguments")


def test_a_geosparql_function_used_as_a_predicate_is_refused() -> None:
    refused = _refusal("SELECT ?c WHERE { ?c a :Chunk ; geof:sfWithin ?d }")
    assert refused.code == "E_GEO"
    assert "it cannot be used as a predicate" in str(refused)


@pytest.mark.parametrize("path", ["other:find+", "^other:find", ":b/other:find", "fn:matchesText|:b"])
def test_a_registered_predicate_inside_a_property_path_is_refused(path: str) -> None:
    # Read as a path step it would be a stored attribute named "find".
    refused = _refusal(f"SELECT ?c WHERE {{ ?c a :Chunk . ?c {path} ?d }}")
    assert refused.code == "E_PREDICATE"
    assert "cannot be part of a property path" in str(refused)


def test_a_federation_partition_is_checked_too() -> None:
    resolver = SchemaResolver.from_turtle(_TTL, predicates=_REGISTERED)
    with pytest.raises(UnsupportedSparqlError, match=re.escape("did you mean")):
        translate_partition(f"{_PREFIX}SELECT ?c WHERE {{ ?c a :Chunk . {_TYPO} }}", resolver=resolver)


def test_registered_names_still_translate() -> None:
    for name in ("fn:matchesText", "other:find"):
        assert " SEARCH " in _translate(f'SELECT ?c WHERE {{ ?c a :Chunk ; {name} (:text "late") }}').aql


def test_a_construct_template_may_write_any_name() -> None:
    assert _translate("CONSTRUCT { ?c fn:label ?t } WHERE { ?c a :Chunk ; :text ?t }").aql


@pytest.mark.parametrize(
    "iri", ["other:missing", "<urn:arango-sparql:fnord>", "<urn:arango-sparql:concept#x>"]
)
def test_an_unknown_name_in_any_other_namespace_is_an_ordinary_predicate(iri: str) -> None:
    aql = _translate(f"SELECT ?d WHERE {{ ?c a :Chunk ; {iri} ?d }}").aql
    assert re.search(r"FILTER doc1\.\S+ != null", aql)
