"""What a nested scope receives from the pattern around it, and hands back.

Every nested scope (UNION arm, OPTIONAL body, MINUS / EXISTS probe,
sub-SELECT) is translated by a child visitor. Each was set up by hand, and the
copies differed: #211 lost the tenant commitment, #337 the "this is a shifted
date" mark, #338 where a typed constant subject is stored. The answers are
checked on ArangoDB in ``tests/integration/test_child_scope_live.py``.
"""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest

from arango_sparql.api import translate
from arango_sparql.translate.binding_state import BindingState
from arango_sparql.translate.builder import AqlQueryBuilder
from arango_sparql.translate.resolver import SchemaResolver
from arango_sparql.translate.union_paths import _spawn_child
from arango_sparql.translate.visitor import AlgebraVisitor

_PREFIXES = """
@prefix : <http://ex.org/> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix phys: <https://arango.solutions/phys#> .
"""
_EVENTS = (
    _PREFIXES
    + """
:Event a owl:Class ; phys:collectionName "Event" .
:start a owl:DatatypeProperty ; rdfs:domain :Event .
:end a owl:DatatypeProperty ; rdfs:domain :Event .
:label a owl:DatatypeProperty ; rdfs:domain :Event .
"""
)
_DOCUMENTS = (
    _PREFIXES
    + """
:Company a owl:Class ; phys:collectionName "Company" .
:name a owl:DatatypeProperty .
"""
)
_MIXED = (
    _DOCUMENTS
    + """
:Person a owl:Class ; phys:collectionName "triples" ; phys:mappingStyle "RPT" .
"""
)
_QUERY = "PREFIX : <http://ex.org/> PREFIX xsd: <http://www.w3.org/2001/XMLSchema#> "
_DAY = '"P1D"^^xsd:dayTimeDuration'
_SHIFT = f"?e a :Event ; :start ?s . BIND(?s + {_DAY} AS ?x)"


def _translate(body: str, ontology: str, *, strict: bool = False) -> Any:
    resolver = SchemaResolver.from_turtle(ontology)
    resolver.strict_subject_resolution = strict
    return translate(_QUERY + body, resolver=resolver)


def _instant_reads(aql: str) -> int:
    """Uses of a date as an instant outside the shift itself, which spells its
    own ``DATE_TIMESTAMP`` with a year, month and day."""
    return aql.count("? DATE_TIMESTAMP(ts")


# --- a shifted date (#337) --------------------------------------------------


@pytest.mark.parametrize(
    ("body", "reads"),
    [
        pytest.param(f"SELECT ?e {{ {_SHIFT} ?e :end ?y FILTER(?y < ?x) }}", 2, id="same-scope"),
        pytest.param(
            f"SELECT ?e {{ {_SHIFT} FILTER EXISTS {{ ?e :end ?y FILTER(?y < ?x) }} }}", 2, id="into-exists"
        ),
        pytest.param(
            f"SELECT ?e {{ {_SHIFT} FILTER EXISTS {{ {{ ?e :end ?y FILTER EXISTS "
            f"{{ ?e :end ?z FILTER(?z < ?x) }} }} UNION {{ ?e :label ?y }} }} }}",
            2,
            id="into-exists-in-union-in-exists",
        ),
        pytest.param(
            f"SELECT ?e ?y {{ {_SHIFT} OPTIONAL {{ ?f a :Event ; :end ?y FILTER(?y < ?x) }} }}",
            2,
            id="into-optional-condition",
        ),
        pytest.param(
            f"SELECT ?e ?y {{ {_SHIFT} OPTIONAL {{ ?f a :Event ; :end ?y "
            f"FILTER EXISTS {{ ?f :end ?z FILTER(?z < ?x) }} }} }}",
            2,
            id="into-exists-of-optional-condition",
        ),
        pytest.param(
            f"SELECT ?e {{ {{ {_SHIFT} }} UNION {{ ?e a :Event ; :end ?s BIND(?s + {_DAY} AS ?x) }} "
            f"?e :end ?y FILTER(?y < ?x) }}",
            2,
            id="out-of-union",
        ),
        pytest.param(
            f"SELECT ?e {{ {{ SELECT ?e ?x {{ {_SHIFT} }} }} ?e :end ?y FILTER(?y < ?x) }}",
            2,
            id="out-of-sub-select",
        ),
        pytest.param(
            f"SELECT ?e {{ {{ SELECT ?e ?x {{ {_SHIFT} }} }} }} ORDER BY ?x", 1, id="order-by-sub-select"
        ),
        pytest.param(
            f"SELECT (MAX(?x) AS ?m) {{ {{ SELECT ?e ?x {{ {_SHIFT} }} }} }}", 1, id="max-of-sub-select"
        ),
        pytest.param(
            f"SELECT ?e {{ ?e a :Event ; :end ?y OPTIONAL {{ ?f a :Event ; :start ?s "
            f"BIND(?s + {_DAY} AS ?x) }} FILTER(?y < ?x) }}",
            2,
            id="out-of-optional",
        ),
        pytest.param(
            f"SELECT ?l (MAX(?x) AS ?m) {{ {_SHIFT} ?e :label ?l }} GROUP BY ?l ORDER BY ?m",
            2,
            id="out-of-max",
        ),
    ],
)
def test_a_shifted_date_is_read_as_an_instant_across_scopes(body: str, reads: int) -> None:
    assert _instant_reads(_translate(body, _EVENTS).aql) == reads


def test_a_union_variable_one_arm_binds_to_another_value_keeps_its_comparison() -> None:
    """Compared as an instant, the label arm's ``"x"`` would equal nothing."""
    body = f'SELECT ?e {{ {{ {_SHIFT} }} UNION {{ ?e a :Event ; :label ?x }} FILTER(?x = "x") }}'
    assert _instant_reads(_translate(body, _EVENTS).aql) == 0


def test_a_probe_binding_a_hidden_name_itself_keeps_its_comparison() -> None:
    """The nested group does not see the outer ``?x``, so the EXISTS binds a
    ``?x`` of its own: a label, not a date."""
    body = (
        f"SELECT ?e {{ {_SHIFT} {{ ?f a :Event "
        f'FILTER EXISTS {{ ?g a :Event ; :label ?x FILTER(?x = "x") }} }} }}'
    )
    assert _instant_reads(_translate(body, _EVENTS).aql) == 0


# --- a typed constant subject (#338) ----------------------------------------

_IRI = "<http://ex.org/x>"
_NESTED = [
    pytest.param(f"{{ {_IRI} :name ?n }} UNION {{ {_IRI} :nick ?n }}", id="union"),
    pytest.param(f"OPTIONAL {{ {_IRI} :name ?n }}", id="optional"),
    pytest.param(f"FILTER EXISTS {{ {_IRI} :name ?n }}", id="exists"),
    pytest.param(f"{{ SELECT ?n {{ {_IRI} :name ?n }} }}", id="sub-select"),
    pytest.param(f"{{ SELECT ?n {{ {{ SELECT ?n {{ {_IRI} :name ?n }} }} }} }}", id="sub-sub-select"),
    pytest.param(f"OPTIONAL {{ {{ {_IRI} :name ?n }} UNION {{ {_IRI} :nick ?n }} }}", id="union-in-optional"),
]


def _collections(result: Any) -> set[str]:
    return {value for name, value in result.bind_vars.items() if name.startswith("@")}


@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize("nested", _NESTED)
def test_a_typed_constant_is_read_where_its_class_is_stored(nested: str, strict: bool) -> None:
    result = _translate(f"SELECT * {{ {_IRI} a :Company . {nested} }}", _DOCUMENTS, strict=strict)
    assert _collections(result) == {"Company"}


@pytest.mark.parametrize("strict", [False, True])
@pytest.mark.parametrize("nested", _NESTED)
def test_a_constant_typed_in_a_triples_table_is_read_from_it(nested: str, strict: bool) -> None:
    result = _translate(f"SELECT * {{ {_IRI} a :Person . {nested} }}", _MIXED, strict=strict)
    assert _collections(result) == {"triples"}


def test_a_sub_select_does_not_receive_an_outer_variable_s_class() -> None:
    """``?c`` inside is another variable (SPARQL 1.1 §18.2.1), not a Company."""
    result = _translate("SELECT ?n { ?c a :Company . { SELECT ?n { ?c :name ?n } } }", _DOCUMENTS)
    assert _collections(result) == {"Company", "Document"}


# --- every field is accounted for -------------------------------------------

#: What belongs to the whole query: the child holds the parent's own object.
_SHARED = {"counters", "narrowed_searches", "tenant", "term_plan"}
#: What a child of any kind starts with a copy of.
_EVERY_CHILD = {"tenant_bind_placeholder", "const_subject_rpt_class", "outer_subject_homes"}
#: What a scope that continues its parent's (UNION arm, OPTIONAL body) adds.
_CONTINUED = {
    "var_to_expr",
    "var_to_doc_alias",
    "var_to_rpt_class",
    "doc_to_class",
    "copy_members",
    "reified_edges",
    "relationship_nodes",
    "maybe_unbound",
    "date_shift_vars",
    "graph_scope",
    "graph_vars_unbound_on_entry",
    "graph_vars_open_on_entry",
    "hidden_outer",
    "hidden_outer_unbound",
    "substituted",
}
#: What a child starts without, and why.
_PRIVATE = {
    # Bind placeholders of the parent's builder; a child mints its own.
    "box_tag_placeholder",
    "guard_binds",
    # The same, and what this body's FILTERs require of a stored geometry.
    "geo",
    # One BGP's, or one group's, bookkeeping.
    "bgp_entries",
    "pending_calls",
    "pending_copy_checks",
    "group_own",
    "own_group_scoped",
    # A constant is re-read in its class's collection (``outer_subject_homes``).
    "const_subject_alias",
    # Set by the scope that needs it (a MINUS probe, a Project).
    "optional_rebind_sink",
    "projection_vars",
    "distinct",
    # Choose a plan, not an answer: without them a child re-reads or filters.
    "doc_collections",
    "doc_to_collection",
    "reified_sources",
    "rarely_unbound",
}


def test_every_binding_state_field_says_what_a_nested_scope_does_with_it() -> None:
    """A new field must be put in one of the groups above, and handled."""
    groups = [_SHARED, _EVERY_CHILD, _CONTINUED, _PRIVATE]
    assert set().union(*groups) == {f.name for f in dataclasses.fields(BindingState)}
    assert sum(map(len, groups)) == len(set().union(*groups))


def _filled_visitor() -> AlgebraVisitor:
    """A visitor whose every inheritable field holds something."""
    visitor = AlgebraVisitor(builder=AqlQueryBuilder(), resolver=SchemaResolver.from_turtle(_EVENTS))
    state = visitor.state
    company = visitor.resolver.resolve_class(_uri("Event"))
    state.tenant_bind_placeholder = "@tenant"
    state.narrowed_searches = frozenset({"v"})
    state.const_subject_rpt_class = {"http://ex.org/x": company}
    state.outer_subject_homes = {"http://ex.org/y": ("Event", company), "v": ("Event", company)}
    state.var_to_expr = {"v": "doc1._uri", "r": "doc2.subject_uri"}
    state.var_to_doc_alias = {"v": "doc1"}
    state.var_to_rpt_class = {"r": company}
    state.doc_to_class = {"doc1": company}
    state.copy_members = {"doc1": object()}  # type: ignore[dict-item]
    state.reified_edges = {"e1": ("http://ex.org/rel", "v1")}
    state.relationship_nodes = {"v": {"http://ex.org/rel"}}
    state.graph_scope = [_uri("g")]
    state.hidden_outer = {"h": "doc1.h"}
    for name in ("maybe_unbound", "graph_vars_unbound_on_entry", "graph_vars_open_on_entry", "substituted"):
        setattr(state, name, {"v"})
    state.date_shift_vars = {"v", "h"}
    state.hidden_outer_unbound = {"h"}
    return visitor


def _uri(name: str) -> Any:
    from rdflib import URIRef

    return URIRef(f"http://ex.org/{name}")


def test_a_continued_scope_inherits_copies_of_what_the_groups_say() -> None:
    visitor = _filled_visitor()
    child = _spawn_child(visitor).state
    for name in _SHARED:
        assert getattr(child, name) is getattr(visitor.state, name), name
    for name in (_EVERY_CHILD | _CONTINUED) - {"tenant_bind_placeholder"}:
        assert getattr(child, name) == getattr(visitor.state, name), name
        assert getattr(child, name) is not getattr(visitor.state, name), name
    empty = BindingState()
    for name in _PRIVATE:
        assert getattr(child, name) == getattr(empty, name), name


def test_any_child_inherits_the_query_s_state_and_its_constants_only() -> None:
    visitor = _filled_visitor()
    child = visitor.new_child().state
    for name in _SHARED:
        assert getattr(child, name) is getattr(visitor.state, name), name
    assert child.tenant_bind_placeholder == "@tenant"
    assert child.const_subject_rpt_class == visitor.state.const_subject_rpt_class
    assert set(child.outer_subject_homes) == {"http://ex.org/y"}  # not the variable ``?v``
    empty = BindingState()
    for name in _CONTINUED | _PRIVATE:
        assert getattr(child, name) == getattr(empty, name), name
