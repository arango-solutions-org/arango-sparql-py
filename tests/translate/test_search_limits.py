"""``W_SEARCH_LIMIT_FIRST``: the rest of the query narrows a search after its
limit (``translate.search_limits``, PRD §6.9.4)."""

from __future__ import annotations

import pytest

from arango_sparql.api import translate, translate_partition
from arango_sparql.translate.predicates import TextIndex, text_match_handler
from arango_sparql.translate.resolver import SchemaResolver

MATCHES = "urn:fn#matchesText"
_TTL = """
@prefix :     <http://ex.org/> .
@prefix owl:  <http://www.w3.org/2002/07/owl#> .
@prefix phys: <https://arango.solutions/phys#> .
:Ticket a owl:Class ; phys:collectionName "tickets" .
:Site   a owl:Class ; phys:collectionName "sites" .
:body   a owl:DatatypeProperty .
:status a owl:DatatypeProperty .
:title  a owl:DatatypeProperty .
:name   a owl:DatatypeProperty .
:atSite a owl:ObjectProperty ; phys:edgeCollectionName "atSite" .
"""
_PREFIX = "PREFIX : <http://ex.org/>\nPREFIX f: <urn:fn#>\n"
SEARCH = '?t a :Ticket . (?t ?s) f:matchesText (:body "late" 10) .'


def _resolver() -> SchemaResolver:
    handler = text_match_handler({"tickets": TextIndex("texts", "text_en", ("body",))})
    return SchemaResolver.from_turtle(_TTL, predicates={MATCHES: handler})


def _codes(query: str) -> list[str]:
    result = translate(_PREFIX + query, resolver=_resolver())
    return [w["code"] for w in result.warnings if w["code"].startswith("W_SEARCH")]


NARROWED = {
    "a constant object": f'SELECT ?t WHERE {{ {SEARCH} ?t :status "open" }}',
    "a constant object, written first": f'SELECT ?t WHERE {{ ?t :status "open" . {SEARCH} }}',
    "a filter": f'SELECT ?t WHERE {{ {SEARCH} ?t :status ?st . FILTER(?st = "open") }}',
    "a filter on the score and more": (
        f'SELECT ?t WHERE {{ {SEARCH} ?t :status ?st . FILTER(?s > 1 && ?st = "open") }}'
    ),
    "a filter that names no variable": f"SELECT ?t WHERE {{ {SEARCH} FILTER(1 = 2) }}",
    "not exists": f"SELECT ?t WHERE {{ {SEARCH} FILTER NOT EXISTS {{ ?t :title ?x }} }}",
    "minus": f'SELECT ?t WHERE {{ {SEARCH} MINUS {{ ?t :status "open" }} }}',
    "values": f'SELECT ?t WHERE {{ {SEARCH} ?t :status ?st . VALUES ?st {{ "open" }} }}',
    "a constant on the other end of an edge": f'SELECT ?t WHERE {{ {SEARCH} ?t :atSite ?x . ?x :name "a" }}',
    "the class of the other end": f"SELECT ?t WHERE {{ {SEARCH} ?t :atSite ?x . ?x a :Site }}",
    "two properties that must agree": f"SELECT ?t WHERE {{ {SEARCH} ?t :status ?v . ?t :title ?v }}",
    "a filter outside a sub-select": (
        f'SELECT ?t WHERE {{ {{ SELECT ?t ?st WHERE {{ {SEARCH} ?t :status ?st }} }} FILTER(?st = "open") }}'
    ),
}

WHOLE = {
    "the search alone": f"SELECT ?t WHERE {{ {SEARCH} }}",
    "no limit": 'SELECT ?t WHERE { ?t a :Ticket ; f:matchesText (:body "late") ; :status "open" }',
    "a property that is only read": f"SELECT ?t ?x WHERE {{ {SEARCH} ?t :title ?x }}",
    "a property read over an edge": f"SELECT ?t ?n WHERE {{ {SEARCH} ?t :atSite ?x . ?x :name ?n }}",
    "optional": f'SELECT ?t WHERE {{ {SEARCH} OPTIONAL {{ ?t :title ?x FILTER(?x != "a") }} }}',
    "bind": f"SELECT ?t ?b WHERE {{ {SEARCH} BIND(?s * 2 AS ?b) }}",
    "a filter on the score": f"SELECT ?t WHERE {{ {SEARCH} FILTER(?s > 1.5) }}",
    "order and limit": f"SELECT ?t WHERE {{ {SEARCH} }} ORDER BY ?t LIMIT 3",
    "having": (
        f"SELECT ?st (COUNT(?t) AS ?n) WHERE {{ {SEARCH} ?t :status ?st }} GROUP BY ?st HAVING(COUNT(?t) > 1)"
    ),
}


@pytest.mark.parametrize("query", NARROWED.values(), ids=NARROWED)
def test_a_limited_search_the_rest_narrows_is_reported_once(query: str) -> None:
    assert _codes(query) == ["W_SEARCH_LIMIT_FIRST"]


@pytest.mark.parametrize("query", WHOLE.values(), ids=WHOLE)
def test_a_search_nothing_narrows_is_not_reported(query: str) -> None:
    assert _codes(query) == []


def test_the_advisory_says_how_to_limit_last_and_is_not_a_schema_warning() -> None:
    result = translate(_PREFIX + NARROWED["a filter"], resolver=_resolver())
    (warning,) = [w for w in result.warnings if w["code"] == "W_SEARCH_LIMIT_FIRST"]
    assert "ORDER BY DESC(?score) LIMIT n" in warning["message"]
    assert result.schema_warnings == []


def test_a_federation_partition_reports_it_too() -> None:
    result = translate_partition(
        _PREFIX + NARROWED["a filter"], resolver=_resolver(), seed_bindings=[{"st": "open"}]
    )
    assert "W_SEARCH_LIMIT_FIRST" in [w["code"] for w in result.warnings]
