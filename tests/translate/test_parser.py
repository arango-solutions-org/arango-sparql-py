"""Parser-wrapper unit tests — confirm error mapping and algebra shape."""

from __future__ import annotations

import pytest

from arango_sparql.errors import SparqlParseError
from arango_sparql.translate.parser import parse_sparql


def test_select_parses_to_select_query_root() -> None:
    parsed = parse_sparql("SELECT ?s WHERE { ?s ?p ?o }")
    assert parsed.algebra.name in {"SelectQuery", "Project", "Slice"}


def test_explicit_projection_preserves_declaration_order() -> None:
    parsed = parse_sparql("SELECT ?b ?a WHERE { ?a ?p ?b }")
    assert parsed.explicit_projection is not None
    assert [str(v) for v in parsed.explicit_projection] == ["b", "a"]


def test_select_star_has_no_explicit_projection() -> None:
    parsed = parse_sparql("SELECT * WHERE { ?s ?p ?o }")
    assert parsed.explicit_projection is None


def test_empty_string_raises() -> None:
    with pytest.raises(SparqlParseError):
        parse_sparql("")


def test_garbage_raises() -> None:
    with pytest.raises(SparqlParseError):
        parse_sparql("THIS IS NOT SPARQL")


def test_nested_service_is_unsupported_not_a_parse_error() -> None:
    # Valid SPARQL that rdflib's parser recurses on without bound
    # (RDFLib/rdflib#3082, fixed by #3608, unreleased): the query is not at
    # fault, so it must not be reported as malformed (LDBC IC13/IC14 use it).
    from arango_sparql.errors import UnsupportedSparqlError

    query = "SELECT * WHERE { SERVICE <http://a.example/> { SERVICE <http://b.example/> { ?s ?p ?o } } }"
    with pytest.raises(UnsupportedSparqlError, match="SERVICE nested in a SERVICE") as caught:
        parse_sparql(query)
    assert caught.value.code == "E_SPARQL_UNSUPPORTED"
    assert not isinstance(caught.value, SparqlParseError)


def test_a_single_service_block_still_parses() -> None:
    parse_sparql("SELECT * WHERE { SERVICE <http://a.example/> { ?s ?p ?o } }")


@pytest.mark.parametrize("missing", [0, 1], ids=["balanced", "one-paren-missing"])
def test_parser_recursion_never_claims_the_query_is_valid(missing: int) -> None:
    # Past the recursion limit the parser cannot tell valid from invalid, so
    # the message must not say either (#96 review: an invalid query was
    # reported as "valid SPARQL").
    from arango_sparql.errors import UnsupportedSparqlError

    depth = 300
    query = "SELECT * WHERE { ?s ?p ?o FILTER(" + "(" * depth + "1" + ")" * (depth - missing) + ") }"
    with pytest.raises(UnsupportedSparqlError) as caught:
        parse_sparql(query)
    message = str(caught.value)
    assert "recursion limit" in message
    assert "valid" not in message


def _filters(node: object) -> list[object]:
    """Every ``Filter`` node's expression in an algebra tree."""
    from rdflib.plugins.sparql.parserutils import CompValue

    found: list[object] = []
    if isinstance(node, CompValue):
        if node.name == "Filter":
            found.append(node["expr"])
        for value in node.values():
            found += _filters(value)
    elif isinstance(node, (list, tuple)):
        for value in node:
            found += _filters(value)
    return found


@pytest.mark.parametrize(
    "query",
    [
        pytest.param("SELECT * WHERE { ?s ?p ?o FILTER(false) }", id="top"),
        pytest.param('SELECT * WHERE { ?s ?p ?o FILTER("") }', id="empty_string"),
        pytest.param(
            'PREFIX xsd: <http://www.w3.org/2001/XMLSchema#> SELECT * WHERE { ?s ?p ?o FILTER("0"^^xsd:boolean) }',
            id="typed_prefixed",
        ),
        pytest.param("SELECT * WHERE { { SELECT ?s WHERE { ?s ?p ?o FILTER(0) } } }", id="sub_select"),
        pytest.param("SELECT * WHERE { GRAPH ?g { ?s ?p ?o FILTER(0.0) } }", id="graph"),
        pytest.param("ASK { FILTER(false) }", id="ask"),
    ],
)
def test_a_lone_false_constant_filter_stays_in_the_algebra(query: str) -> None:
    # rdflib drops a group's lone FILTER whose expression is a falsy Literal
    # (RDFLib/rdflib#3381), which kept every row (#225).
    assert len(_filters(parse_sparql(query).algebra)) == 1


def test_a_false_constant_filter_stays_with_inline_values() -> None:
    from rdflib import URIRef

    from arango_sparql.translate.parser import InlineValues

    values = InlineValues(variables=("s",), rows=[[URIRef("http://ex/a")]])
    assert len(_filters(parse_sparql("SELECT * WHERE { ?s ?p ?o FILTER(false) }", values).algebra)) == 1


@pytest.mark.parametrize(
    "query",
    [
        pytest.param("SELECT * WHERE { ?s ?p ?o FILTER(true) }", id="true"),
        pytest.param("SELECT * WHERE { ?s ?p ?o FILTER(1) }", id="one"),
        pytest.param("SELECT * WHERE { ?s ?p ?o FILTER(false) FILTER(?o = 1) }", id="two_filters"),
        pytest.param("SELECT * WHERE { ?s ?p ?o FILTER(?o = 0) }", id="not_a_constant"),
    ],
)
def test_only_a_lone_false_constant_gains_a_filter(query: str) -> None:
    # The workaround adds ``FILTER(true)`` to the one shape rdflib drops; any
    # other filter reaches the algebra exactly as rdflib builds it.
    from rdflib.plugins.sparql.algebra import translateQuery
    from rdflib.plugins.sparql.parser import parseQuery

    assert repr(_filters(parse_sparql(query).algebra)) == repr(
        _filters(translateQuery(parseQuery(query)).algebra)
    )
