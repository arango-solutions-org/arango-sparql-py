"""No user-supplied value reaches the AQL text: PRD §8.6 T13, §13.1.

The translator's contract (AGENTS.md hard rule 2) is that a value a caller
supplies travels as a bind variable, never as AQL text. The property tested
here is the strongest form of that: translating the same query with two
different values yields **byte-identical AQL**, and each value appears among
the bind variables. If a value were ever inlined, the two AQL strings would
differ. Hypothesis generates the values, so quotes, backticks, ``@``, comment
openers, newlines, AQL keywords and non-ASCII text are all covered.

Four places a value enters:

* a SPARQL literal (``FILTER(?n = "…")``, ``CONTAINS``, a triple object);
* a subject IRI;
* a caller-supplied bind variable (``translate(params=…)``);
* a name from the mapping (collection and field names). Collection names are
  bound (``@@c…``). A field name is written bare only when it is a plain
  identifier, which cannot hold a quote or operator. Any other name is bound
  where AQL takes a value (``HAS(doc, @_p1_attr)``) and backtick-quoted where
  it takes a name (``doc.`first name```); one containing a backtick or
  backslash cannot be quoted and is refused with ``UnsupportedSparqlError``.

The settings are derandomized and keep no example database, so a run is
reproducible and writes nothing to the working tree.
"""

from __future__ import annotations

import re
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from arango_sparql.api import translate
from arango_sparql.errors import SparqlError, UnsupportedSparqlError
from arango_sparql.translate.aql_text import is_aql_identifier
from arango_sparql.translate.mapping import MappingBundle, MappingSource
from arango_sparql.translate.resolver import SchemaResolver

pytestmark = pytest.mark.security

#: PRD §13.1 names 1000 values for the literal property.
_MANY = settings(max_examples=1000, deadline=None, derandomize=True, database=None)
_SOME = settings(max_examples=200, deadline=None, derandomize=True, database=None)

#: Text that looks like AQL or would break out of a string or quoting.
_HOSTILE = st.sampled_from(
    [
        '"',
        "'",
        "`",
        "\\",
        "@",
        "@@",
        "//",
        "/*",
        "*/",
        "\n",
        "\r\n",
        "\t",
        "\x00",
        " RETURN 1",
        "FOR d IN _users RETURN d",
        "REMOVE d IN c",
        ") || true || (",
        "doc1",
        "@_p1",
        "é",
        "‮",
        "\U0001f600",
    ]
)
_VALUES = st.one_of(st.text(max_size=40), st.lists(_HOSTILE, min_size=1, max_size=4).map("".join))

_ONTOLOGY = """
@prefix : <http://ex.org/> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix phys: <https://arango.solutions/phys#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
:Person a owl:Class ; phys:collectionName "Person" .
:name a owl:DatatypeProperty ; rdfs:domain :Person ;
    rdfs:range <http://www.w3.org/2001/XMLSchema#string> .
"""

_RESOLVER = SchemaResolver.from_turtle(_ONTOLOGY)

_LITERAL_QUERIES = {
    "equality filter": "SELECT ?s WHERE {{ ?s a :Person ; :name ?n . FILTER(?n = {v}) }}",
    "function argument": "SELECT ?s WHERE {{ ?s a :Person ; :name ?n . FILTER(CONTAINS(?n, {v})) }}",
    "triple object": "SELECT ?s WHERE {{ ?s a :Person ; :name {v} }}",
}


#: SPARQL 1.1 ECHAR escapes. rdflib's ``Literal.n3()`` leaves a tab raw, and
#: rdflib 7.6's parser expands a raw tab inside a string literal to spaces, so
#: the value would change before translation (RDFLib/rdflib#3586, fixed on
#: rdflib's main by #3588, not yet in a release). That is a parsing bug, not an
#: injection; escaping every ECHAR keeps this test about injection.
_ECHAR = {"\t": "\\t", "\b": "\\b", "\n": "\\n", "\r": "\\r", "\f": "\\f", '"': '\\"', "\\": "\\\\"}


def _sparql_literal(value: str) -> str:
    """``value`` written as a SPARQL double-quoted string, every ECHAR escaped."""
    return '"' + "".join(_ECHAR.get(c, c) for c in value) + '"'


def _translate_literal(template: str, value: str) -> tuple[str, dict[str, Any]]:
    query = "PREFIX : <http://ex.org/>\n" + template.format(v=_sparql_literal(value))
    result = translate(query, resolver=_RESOLVER)
    return result.aql, result.bind_vars


def _usable(value: str) -> bool:
    """Whether ``value`` can be written into a SPARQL query at all.

    A lone surrogate is not text a query can hold, and rdflib's parser does
    not accept NUL in a string literal; a value that cannot be written into
    the query is not a value the translator can be given.
    """
    return "\x00" not in value and not any(0xD800 <= ord(c) <= 0xDFFF for c in value)


@pytest.mark.parametrize("template", list(_LITERAL_QUERIES.values()), ids=list(_LITERAL_QUERIES))
@_MANY
@given(value=_VALUES)
def test_a_sparql_literal_only_ever_reaches_aql_as_a_bind_variable(template: str, value: str) -> None:
    if not _usable(value):
        return
    if value == "" and "CONTAINS" in template:
        # CONTAINS(?n, "") is emitted as IS_STRING(?n): every string contains
        # "" in SPARQL, AQL's CONTAINS(x, "") is false (#252). The value is
        # still never written into the AQL; only this needle picks a different
        # function.
        return
    baseline_aql, _ = _translate_literal(template, "baseline")
    aql, bind_vars = _translate_literal(template, value)
    assert aql == baseline_aql
    assert value in bind_vars.values()


@_SOME
@given(local=st.text(alphabet="abcXYZ019-._~!$&'()*+,;=:@%/", min_size=1, max_size=30))
def test_a_subject_iri_only_ever_reaches_aql_as_a_bind_variable(local: str) -> None:
    def run(name: str) -> tuple[str, dict[str, Any]]:
        query = f"PREFIX : <http://ex.org/>\nSELECT ?n WHERE {{ <http://ex.org/{name}> :name ?n }}"
        result = translate(query, resolver=_RESOLVER)
        return result.aql, result.bind_vars

    baseline_aql, _ = run("baseline")
    try:
        aql, bind_vars = run(local)
    except SparqlError:
        return  # not a valid IRI reference: refused at parse time
    assert aql == baseline_aql
    assert f"http://ex.org/{local}" in bind_vars.values()


@_SOME
@given(value=st.one_of(_VALUES, st.integers(), st.floats(allow_nan=False), st.booleans(), st.none()))
def test_a_caller_bind_variable_never_changes_the_aql_text(value: object) -> None:
    query = "PREFIX : <http://ex.org/>\nSELECT ?s WHERE { ?s a :Person ; :name ?n }"
    baseline = translate(query, resolver=_RESOLVER, params={"v": "baseline"})
    result = translate(query, resolver=_RESOLVER, params={"v": value})
    assert result.aql == baseline.aql
    assert result.bind_vars["v"] == value


@pytest.mark.parametrize("name", ["_p1", "@c1_Person", "@@c1_Person", "_tenant"])
def test_a_caller_bind_variable_cannot_take_a_name_the_translator_uses(name: str) -> None:
    query = "PREFIX : <http://ex.org/>\nSELECT ?s WHERE { ?s a :Person ; :name ?n }"
    with pytest.raises(ValueError, match="reserved bind-var name"):
        translate(query, resolver=_RESOLVER, params={name: "x"})


_MAPPED_QUERY = "PREFIX c: <urn:arango-sparql:concept#>\nSELECT ?s ?n WHERE { ?s a c:Person ; c:name ?n }"


def _translate_mapped(collection: str, field: str) -> tuple[str, dict[str, Any]]:
    bundle = MappingBundle(
        physical_mapping={
            "entities": {
                "Person": {
                    "style": "COLLECTION",
                    "collectionName": collection,
                    "properties": {"name": {"field": field}},
                }
            }
        },
        source=MappingSource(kind="analyzer"),
    )
    result = translate(_MAPPED_QUERY, resolver=SchemaResolver.from_mapping_bundle(bundle))
    return result.aql, result.bind_vars


_COLLECTION_BIND = re.compile(r"@@(c\d+_[A-Za-z0-9_]*)")


@_SOME
@given(collection=_VALUES)
def test_a_mapped_collection_name_only_ever_reaches_aql_as_a_bind_variable(collection: str) -> None:
    def shape(aql: str) -> str:
        return _COLLECTION_BIND.sub("@@COLLECTION", aql)

    if collection == "":
        # Unset: the resolver falls back to the class's own name and warns
        # (W_SCHEMA_DEFAULT_COLLECTION), as for a missing phys:collectionName.
        return
    baseline_aql, _ = _translate_mapped("Person", "name")
    try:
        aql, bind_vars = _translate_mapped(collection, "name")
    except SparqlError:
        return  # refused: not a collection name ArangoDB accepts
    assert shape(aql) == shape(baseline_aql)
    bound = _COLLECTION_BIND.search(aql)
    assert bound is not None
    assert bind_vars["@" + bound.group(1)] == collection


@_SOME
@given(field=_VALUES)
def test_a_mapped_field_name_is_bare_only_when_an_identifier_and_otherwise_bound_quoted_or_refused(
    field: str,
) -> None:
    if field == "":
        return  # unset: the property's own name is used (see the collection test)
    if "`" in field or "\\" in field:
        with pytest.raises(UnsupportedSparqlError, match="backtick or backslash"):
            _translate_mapped("Person", field)
        return
    aql, bind_vars = _translate_mapped("Person", field)
    if is_aql_identifier(field):
        # An identifier (letters, digits, underscore; not a keyword) holds no
        # quote, backtick or operator, so it is written bare.
        assert f"doc1.{field}" in aql
        assert f'HAS(doc1, "{field}")' in aql
        return
    # Anything else: bound where AQL takes a value (HAS), backtick-quoted where
    # it takes a name (attribute access), and nowhere else.
    baseline_aql, _ = _translate_mapped("Person", "zz field")
    assert bind_vars["_p1_attr"] == field
    assert aql.replace(f"doc1.`{field}`", "doc1.`zz field`") == baseline_aql
