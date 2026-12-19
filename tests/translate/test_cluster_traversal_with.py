"""A query that walks an edge names, in one leading ``WITH``, the vertex
collections the walk may reach, and no others.

An ArangoDB cluster refuses a traversal whose reachable vertex collections
the query does not declare (ERR 1521, "collection not known to traversal"); a
single server accepts the same AQL, so the gap showed only on a cluster. A
``WITH`` is legal only as the first clause of the whole query (ERR 1501
inside a subquery, #231), so a walk inside an OPTIONAL hands its collections
to the root query rather than writing its own, and an ASK writes it before
its ``RETURN LENGTH(...)`` wrapper. Every collection a ``WITH`` names must
exist (ERR 1203), so a walk names only the end it walks to, as the mapping's
``rdfs:domain`` / ``rdfs:range`` place it, and every mapped collection only
when that end is left open.
"""

from __future__ import annotations

import pytest

from arango_sparql.api import translate
from arango_sparql.translate.builder import AqlQueryBuilder
from arango_sparql.translate.mapping import MappingBundle, MappingSource
from arango_sparql.translate.resolver import SchemaResolver

_TTL = """
@prefix : <http://ex.org/> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix phys: <https://arango.solutions/phys#> .

:Person a owl:Class ; phys:collectionName "Person" .
:Company a owl:Class ; phys:collectionName "Company" .
:name a owl:DatatypeProperty .
:knows a owl:ObjectProperty ; phys:edgeCollectionName "knows" .
:worksAt a owl:ObjectProperty ; phys:edgeCollectionName "worksAt" .
"""


def _translate(sparql: str):
    return translate("PREFIX : <http://ex.org/>\n" + sparql, resolver=SchemaResolver.from_turtle(_TTL))


def _with_names(result) -> set[str]:
    first = result.aql.split("\n", 1)[0]
    assert first.startswith("WITH "), result.aql
    return {result.bind_vars[ref.strip()[1:]] for ref in first[len("WITH ") :].split(",")}


def test_a_walk_to_an_open_end_names_every_vertex_collection_first() -> None:
    # worksAt declares no range. The far end (Company) is never scanned: only
    # the WITH tells a cluster the walk may reach it.
    result = _translate("SELECT ?p ?c WHERE { ?p a :Person ; :worksAt ?c }")
    assert _with_names(result) == {"Person", "Company"}
    assert "OUTBOUND" in result.aql


def test_a_query_that_walks_no_edge_has_no_with() -> None:
    result = _translate("SELECT ?p ?n WHERE { ?p a :Person ; :name ?n }")
    assert "WITH" not in result.aql
    assert "@Company" not in result.bind_vars.values()


def test_a_walk_inside_optional_names_its_collections_at_the_root_only() -> None:
    result = _translate("SELECT ?p ?c WHERE { ?p a :Person . OPTIONAL { ?p :worksAt ?c } }")
    assert _with_names(result) == {"Person", "Company"}
    assert result.aql.count("WITH ") == 1


def test_two_walks_share_one_with() -> None:
    result = _translate("SELECT ?p ?q ?c WHERE { ?p a :Person ; :knows ?q . ?q :worksAt ?c }")
    assert _with_names(result) == {"Person", "Company"}
    assert result.aql.count("WITH ") == 1


_SHARDED = SchemaResolver.from_mapping_bundle(
    MappingBundle(
        owl_turtle=(
            "@prefix : <http://ex.org/> .\n"
            "@prefix owl: <http://www.w3.org/2002/07/owl#> .\n"
            "@prefix phys: <https://arango.solutions/phys#> .\n"
            ':Person a owl:Class ; phys:collectionName "Person_us" .\n'
        ),
        physical_mapping={"entities": {}, "relationships": {}, "shardFamilies": [["Person_us", "Person_eu"]]},
        source=MappingSource(kind="manual"),
    )
)


@pytest.mark.parametrize(
    "body",
    [
        "SELECT ?s ?n WHERE { { SELECT ?s ?n WHERE { ?s a :Person ; :name ?n } } }",
        'SELECT ?s WHERE { ?s a :Person ; :name ?n FILTER NOT EXISTS { ?s :name "x" } }',
    ],
)
def test_a_shard_family_read_in_a_subquery_is_named_at_the_root_only(body: str) -> None:
    # #231: a WITH inside a subquery fails to parse (ERR 1501).
    result = translate("PREFIX : <http://ex.org/>\n" + body, resolver=_SHARDED)
    assert _with_names(result) == {"Person_us", "Person_eu"}
    assert result.aql.count("WITH ") == 1


def test_the_resolver_lists_the_mapped_document_collections() -> None:
    assert set(SchemaResolver.from_turtle(_TTL).vertex_collections()) == {"Person", "Company"}


@pytest.mark.parametrize("bad", ["", 7, None])
def test_an_invalid_vertex_collection_name_is_refused(bad) -> None:
    with pytest.raises(ValueError, match="invalid vertex collection name"):
        AqlQueryBuilder().declare_traversal_vertices(["Person", bad])


_DECLARED = """
@prefix : <http://ex.org/> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix phys: <https://arango.solutions/phys#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .

:Person a owl:Class ; phys:collectionName "Person" .
:Post a owl:Class ; phys:collectionName "Post" .
:Comment a owl:Class ; phys:collectionName "Comment" .
:Company a owl:Class ; phys:collectionName "Company" .
:likes a owl:ObjectProperty ; phys:edgeCollectionName "likes" ; rdfs:domain :Person ;
    rdfs:range :Post , :Comment .
"""


def _declared(sparql: str):
    return translate("PREFIX : <http://ex.org/>\n" + sparql, resolver=SchemaResolver.from_turtle(_DECLARED))


def test_a_walk_names_only_the_end_it_walks_to() -> None:
    # Company is mapped but no walk reaches it; a WITH naming it fails with
    # ERR 1203 wherever it was never created.
    assert _with_names(_declared("SELECT ?p ?m WHERE { ?p a :Person ; :likes ?m }")) == {"Comment", "Post"}
    assert _with_names(_declared("SELECT ?p WHERE { ?m a :Post . ?p :likes ?m }")) == {"Person"}


def test_the_resolver_maps_each_edge_collection_to_its_ends() -> None:
    reach = SchemaResolver.from_turtle(_DECLARED).traversal_reach()
    assert reach == {"likes": (("Person",), ("Comment", "Post"))}
    assert SchemaResolver.from_turtle(_TTL).traversal_reach()["worksAt"] == (None, None)


def test_an_ask_writes_its_with_before_the_wrapper() -> None:
    # Inside RETURN LENGTH(...) a WITH is a syntax error (ERR 1501).
    result = _declared("ASK { :alice :likes ?m }")
    assert _with_names(result) == {"Comment", "Post"}
    assert result.aql.split("\n", 1)[1].startswith("RETURN LENGTH(")
    assert result.aql.count("WITH ") == 1


def test_a_shard_family_ask_names_its_family_before_the_wrapper() -> None:
    # #231 lists ASK { :p2 :name ?n } among the ERR 1501 shapes.
    result = translate("PREFIX : <http://ex.org/>\nASK { ?s a :Person ; :name ?n }", resolver=_SHARDED)
    assert _with_names(result) == {"Person_us", "Person_eu"}
    assert result.aql.split("\n", 1)[1].startswith("RETURN LENGTH(")
