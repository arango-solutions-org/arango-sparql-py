"""How the zero-length arm of ``:p*`` / ``:p?`` is translated, and what it refuses (#243).

Two free ends list every node of the graph (``graph_nodes``), once per query;
a bound or constant end binds the other end to its term, and lists nothing.
Where the nodes cannot be listed exactly, the path is refused by name. The
answers are checked against pyoxigraph and rdflib in
``tests/cross/test_zero_length_path_cross.py`` and on ArangoDB in
``tests/integration/test_zero_length_path_live.py``.
"""

from __future__ import annotations

from typing import Any

import pytest

from arango_sparql.api import TranslateResult, translate
from arango_sparql.errors import CrossTenantJoinError, SchemaResolutionError, UnsupportedSparqlError
from arango_sparql.translate.resolver import SchemaResolver

_PREFIXES = """
@prefix :     <http://ex.org/> .
@prefix owl:  <http://www.w3.org/2002/07/owl#> .
@prefix phys: <https://arango.solutions/phys#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
"""
_NODE = (
    _PREFIXES
    + """
:Node a owl:Class ; phys:collectionName "Node" .
:label a owl:DatatypeProperty ; rdfs:domain :Node .
:next a owl:ObjectProperty ; phys:edgeCollectionName "next" ; rdfs:domain :Node ; rdfs:range :Node .
"""
)


def _translate(body: str, ttl: str = _NODE, **kwargs: Any) -> TranslateResult:
    options = {key: kwargs.pop(key) for key in ("tenant_id",) if key in kwargs}
    resolver = SchemaResolver(ontology=SchemaResolver.from_turtle(ttl).ontology, **kwargs)
    return translate("PREFIX : <http://ex.org/>\n" + body, resolver=resolver, **options)


def _body(aql: str) -> str:
    """The query after its leading ``WITH``, which a query that walks an edge
    carries (a cluster refuses the walk without it, ERR 1521)."""
    return aql.split("\n", 1)[1] if aql.startswith("WITH ") else aql


def _lists_nodes(aql: str) -> bool:
    return "LET nodes" in aql


@pytest.mark.parametrize(
    "query",
    [
        pytest.param("SELECT ?s ?o WHERE { ?s :next* ?o }", id="free"),
        pytest.param("SELECT ?s WHERE { ?s :next* ?s }", id="same_variable"),
        pytest.param("SELECT ?s ?o WHERE { ?s :next? ?o }", id="zero_or_one"),
        pytest.param("SELECT ?s ?o WHERE { ?s ^:next* ?o }", id="inverse"),
        pytest.param("SELECT ?s ?o WHERE { ?s (^:next)* ?o }", id="repeated_inverse"),
    ],
)
def test_two_free_ends_list_every_node_once_per_query(query: str) -> None:
    aql = _translate(query).aql
    # A root LET: computed once, however many rows an outer pattern has.
    assert _body(aql).startswith("LET nodes")
    assert aql.count("LET nodes") == 1


def test_the_list_stays_at_the_root_after_another_pattern() -> None:
    aql = _translate('SELECT ?x ?s ?o WHERE { ?x :label "a" . ?s :next* ?o }').aql
    assert _body(aql).startswith("LET nodes")


@pytest.mark.parametrize(
    "query",
    [
        pytest.param("SELECT ?o WHERE { :x :next* ?o }", id="constant_subject"),
        pytest.param("SELECT ?s WHERE { ?s :next* :x }", id="constant_object"),
        pytest.param('SELECT ?o WHERE { "L" :next* ?o }', id="literal_subject"),
        # A group of its own is joined first; in one BGP the two triples
        # tie, and rdflib's order puts the path first.
        pytest.param("SELECT ?l ?s WHERE { { ?x :label ?l } ?s :next* ?l }", id="bound_object"),
        pytest.param("SELECT ?s WHERE { ?s :next? :x }", id="zero_or_one_to_a_constant"),
    ],
)
def test_a_bound_end_lists_nothing(query: str) -> None:
    assert not _lists_nodes(_translate(query).aql)


def test_a_constant_object_binds_the_subject_to_it() -> None:
    # (iii): the term itself, not a scan of the default collection for it.
    result = _translate("SELECT ?s WHERE { ?s :next* :nowhere }")
    first_arm = _body(result.aql).split("),\n(")[0]
    assert "@@" not in first_arm and "RETURN { s: @_p" in first_arm
    assert "http://ex.org/nowhere" in result.bind_vars.values()


def test_a_literal_subject_is_its_own_answer() -> None:
    # No step leaves a literal (RDF has no literal subjects): one arm, no walk.
    result = _translate('SELECT ?o WHERE { "L" :next* ?o }')
    assert "@@" not in result.aql and "L" in result.bind_vars.values()


def test_a_literal_subject_of_one_or_more_steps_is_still_refused() -> None:
    with pytest.raises(UnsupportedSparqlError, match="subject term type 'Literal'"):
        _translate('SELECT ?o WHERE { "L" :next+ ?o }')


def test_the_depth_check_of_a_bounded_walk_lists_nothing() -> None:
    # ``?s :p* :x`` over arms walks one more step to check the limit; its
    # zero-length arm reads the default collection as before.
    aql = _translate("SELECT ?s WHERE { ?s :undeclared* :x }", _PREFIXES).aql
    assert "MINUS(" in aql and not _lists_nodes(aql)


def test_under_strict_resolution_the_depth_check_lists_every_node() -> None:
    # There is no default collection to read; it was refused before.
    aql = _translate("SELECT ?s WHERE { ?s (:next/:next)* :x }", strict_subject_resolution=True).aql
    assert "MINUS(" in aql and _lists_nodes(aql)


# --- Refused --------------------------------------------------------------------


@pytest.mark.parametrize(
    "ttl, message",
    [
        pytest.param(
            _NODE
            + ':knows a owl:ObjectProperty ; phys:edgeCollectionName "knows" ; phys:reifiedEdge "true" .',
            r"reified relationships \(http://ex.org/knows\)",
            id="reified_relationship",
        ),
        pytest.param(
            _NODE
            + """:city a owl:DatatypeProperty ; rdfs:domain :Node ; phys:attributePath '["address", "city"]' .""",
            r"nested object \(http://ex.org/city\)",
            id="nested_attribute",
        ),
        pytest.param(
            _PREFIXES
            + """
:Person a owl:Class ; phys:collectionName "nodes" ; phys:mappingStyle "LABEL" ; phys:typeField "labels" ;
    phys:typeFieldIsArray "true" ; phys:typeValue "Person" ; phys:tenantField "org" .
:Place a owl:Class ; phys:collectionName "nodes" ; phys:mappingStyle "LABEL" ; phys:typeField "labels" ;
    phys:typeFieldIsArray "true" ; phys:typeValue "Place" .
:next a owl:ObjectProperty ; phys:edgeCollectionName "next" .
""",
            r"collection 'nodes' holds classes scoped by different tenant fields",
            id="tenant_scoped_and_unscoped_in_one_collection",
        ),
        pytest.param(
            _PREFIXES
            + """
:Post a owl:Class ; phys:collectionName "Post" .
:Row a owl:Class ; phys:mappingStyle "RPT" ; phys:triplesCollection "triples" .
:Message a owl:Class ; phys:mappingStyle "UNION" .
:Post rdfs:subClassOf :Message .
:Row rdfs:subClassOf :Message .
:next a owl:ObjectProperty ; phys:edgeCollectionName "next" .
""",
            r"supertype 'http://ex.org/Message' has a member stored as RDF triples",
            id="supertype_with_a_triples_table_member",
        ),
    ],
)
def test_nodes_that_cannot_be_listed_exactly_are_refused(ttl: str, message: str) -> None:
    with pytest.raises(UnsupportedSparqlError, match=message):
        _translate("SELECT ?s ?o WHERE { ?s :next* ?o }", ttl)
    # A bound end lists nothing, so it is answered.
    assert _translate("SELECT ?o WHERE { :x :next* ?o }", ttl).aql


def test_tenant_roots_that_one_tenant_cannot_scope_are_refused() -> None:
    ttl = (
        _PREFIXES
        + """
:Person a owl:Class ; phys:collectionName "Person" ; phys:tenantField "org" ; phys:tenantEntity "Org" .
:Doc a owl:Class ; phys:collectionName "Doc" ; phys:tenantField "ws" ; phys:tenantEntity "Workspace" .
:next a owl:ObjectProperty ; phys:edgeCollectionName "next" .
"""
    )
    with pytest.raises(CrossTenantJoinError):
        _translate("SELECT ?s ?o WHERE { ?s :next* ?o }", ttl, tenant_id="t1")


def test_a_graph_variable_the_path_cannot_bind_is_refused() -> None:
    # ``GRAPH ?g { ?s :p* :x }`` is (g, :x) for every named graph, which
    # needs the list of named graphs.
    with pytest.raises(UnsupportedSparqlError, match=r"GRAPH \?g needs a required pattern"):
        _translate("SELECT ?g ?s WHERE { GRAPH ?g { ?s :next* :x } }")


def test_an_optional_end_inside_a_graph_variable_is_refused() -> None:
    query = "SELECT ?g ?y ?o WHERE { GRAPH ?g { ?x :label ?l OPTIONAL { ?x :label ?y } ?y :next* ?o } }"
    with pytest.raises(
        UnsupportedSparqlError, match=r"inside GRAPH \?g for an end an OPTIONAL can leave unbound"
    ):
        _translate(query)


def test_strict_resolution_no_longer_refuses_two_free_ends() -> None:
    # The arm read the default collection, which strict resolution has not.
    assert _lists_nodes(_translate("SELECT ?s ?o WHERE { ?s :next* ?o }", strict_subject_resolution=True).aql)


def test_schema_errors_still_surface_for_a_free_subject_elsewhere() -> None:
    with pytest.raises(SchemaResolutionError):
        _translate("SELECT ?s ?o WHERE { ?s :undeclared ?o }", strict_subject_resolution=True)
