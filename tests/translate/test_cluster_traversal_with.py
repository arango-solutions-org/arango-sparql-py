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


_HIERARCHY = """
@prefix : <http://ex.org/> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix phys: <https://arango.solutions/phys#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .

:Site a owl:Class ; phys:collectionName "Site" .
:Radar a owl:Class ; phys:collectionName "Radar" .
:SearchRadar a owl:Class ; rdfs:subClassOf :Radar ; phys:collectionName "SearchRadar" .
:hosts a owl:ObjectProperty ; rdfs:domain :Site ; rdfs:range :Radar ; phys:edgeCollectionName "hosts" .
"""


def _hierarchy(extra: str, sparql: str):
    resolver = SchemaResolver.from_turtle(_HIERARCHY + extra)
    return translate("PREFIX : <http://ex.org/>\n" + sparql, resolver=resolver)


def test_a_walk_into_a_class_names_its_subclass_collections() -> None:
    # A SearchRadar is a Radar: a hosts edge may point at one, and a cluster
    # refuses the walk (ERR 1521) unless the WITH names its collection.
    result = _hierarchy("", "SELECT ?s ?r WHERE { ?s a :Site ; :hosts ?r }")
    assert result.aql == (
        "WITH @@c3_Radar, @@c4_SearchRadar\n"
        "FOR doc1 IN @@c1_Site\n"
        "FOR v2, e3 IN OUTBOUND doc1 @@c2_hosts\n"
        "RETURN { s: NOT_NULL(doc1._uri, doc1._id), r: NOT_NULL(v2._uri, v2._id) }"
    )
    assert {result.bind_vars["@c3_Radar"], result.bind_vars["@c4_SearchRadar"]} == {"Radar", "SearchRadar"}


def test_subclasses_are_followed_transitively() -> None:
    extra = (
        ':LongRangeSearchRadar a owl:Class ; rdfs:subClassOf :SearchRadar ; phys:collectionName "LRSR" .\n'
    )
    result = _hierarchy(extra, "SELECT ?s ?r WHERE { ?s a :Site ; :hosts ?r }")
    assert _with_names(result) == {"Radar", "SearchRadar", "LRSR"}


def test_a_subclass_in_its_parents_collection_is_named_once() -> None:
    extra = ':FireControlRadar a owl:Class ; rdfs:subClassOf :Radar ; phys:collectionName "Radar" .\n'
    result = _hierarchy(extra, "SELECT ?s ?r WHERE { ?s a :Site ; :hosts ?r }")
    first = result.aql.split("\n", 1)[0]
    assert first == "WITH @@c3_Radar, @@c4_SearchRadar"


def test_an_inbound_walk_names_the_domain_subclasses() -> None:
    extra = ':Airbase a owl:Class ; rdfs:subClassOf :Site ; phys:collectionName "Airbase" .\n'
    result = _hierarchy(extra, "SELECT ?s WHERE { ?r a :Radar . ?s :hosts ?r }")
    assert _with_names(result) == {"Site", "Airbase"}


def test_a_subclass_cycle_is_walked_once() -> None:
    extra = ":Radar rdfs:subClassOf :SearchRadar .\n"
    reach = SchemaResolver.from_turtle(_HIERARCHY + extra).traversal_reach()
    assert reach["hosts"] == (("Site",), ("Radar", "SearchRadar"))


def test_an_any_walk_names_both_ends() -> None:
    builder = AqlQueryBuilder().declare_traversal_vertices(
        ["Site", "Radar", "SearchRadar", "Unrelated"], {"hosts": (("Site",), ("Radar", "SearchRadar"))}
    )
    builder.for_("doc1", "Site")
    builder.for_reachable(
        "v2",
        "e3",
        "doc1",
        "hosts",
        direction="ANY",
        min_depth=1,
        max_depth="@d",
        order="@o",
        unique_vertices="@u",
    )
    builder.return_scalar("v2")
    aql, binds = builder.finalize()
    first = aql.split("\n", 1)[0]
    assert {binds[ref.strip()[1:]] for ref in first[len("WITH ") :].split(",")} == {
        "Site",
        "Radar",
        "SearchRadar",
    }
