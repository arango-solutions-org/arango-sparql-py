"""The zero-length arm of ``:p*`` / ``:p?``, as SPARQL 1.1 §18.4 defines it (#243).

* ``?s :p* ?o``, both ends free, pairs every node of the graph with itself:
  every subject and object, literals included, and IRIs known only as
  objects (``eval(Path(?x, ZeroOrMorePath(p), ?y))`` ranges over
  ``nodes(G)``). The arm read the default collection's documents, so
  ``("L0", "L0")`` was missing (``paths._emit_zero_hop_path``,
  ``graph_nodes``).
* ``:x :p* ?o`` contains ``:x`` (``ALP(x, p)`` does), whether or not the
  graph holds it; it did.
* ``?s :p* :x`` is the inverse path from ``:x``, so it contains ``:x`` too.
  The arm scanned the default collection for a document with that IRI, and
  answered nothing for a term no document holds.

**Oracles.** pyoxigraph is the ground truth (``AGENTS.md``) except where it
departs from §18.4: for a path from or to a term the graph does not hold
(``:nowhere :next* ?o``, ``?s :next* :nowhere``) it answers nothing, and
rdflib, which answers the term, is the oracle (``oracle="rdflib"`` below).
Each rdflib case is checked to disagree with pyoxigraph, so the exception
covers exactly the cases it is needed for; elsewhere both agree.

**The graph.** A mapping's class membership is part of it: ``?s a :Node``
answers from the ``Node`` documents, so ``:Node`` is a node, and the oracle
data states ``a :Node`` for each document of the class.

**Shapes.** An object property in an edge collection of its own (walked by a
traversal, ``paths._edge_closure``), an undeclared predicate stored as a
document attribute in the default collection (the W3C loader's layout, walked
by the bounded arms), a tenant, a ``UNION`` supertype, and named graphs on PG
(edges), LPG (typed shared edges) and RPT (a triples table), under strict
subject resolution (no default collection), each in the lax and the strict
default-graph mode.
``tests/integration/test_zero_length_path_live.py`` runs the same cases on
ArangoDB.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from tests.cross.test_multi_document_iri_cross import (
    EX,
    PREFIXES,
    Store,
    oracle_rows,
    rdflib_rows,
    translate_case,
)
from tests.cross.test_named_graph_scope_cross import _SCOPE_FACTS, _stores
from tests.helpers.aql_interp import run_aql_subset
from tests.helpers.oxi import assert_bindings_equal, drop_null_bindings

pytest.importorskip("pyoxigraph", reason="pyoxigraph required for cross tests")

#: n0 -> n1 -> n2 by ``:next``; n0 and n2 share the label "L0"; n3 has no
#: link; ``:h`` is known only as the object of n0's ``:home``.
_LABELS = {"n0": "L0", "n2": "L0", "n3": "L3"}
_NEXT = [("n0", "n1"), ("n1", "n2")]
_NODES = ("n0", "n1", "n2", "n3")


def _turtle(*, typed: bool, hidden: tuple[str, ...] = ()) -> str:
    lines = [f":{n} a :Node ." for n in _NODES if typed and n not in hidden]
    lines += [f':{n} :label "{v}" .' for n, v in _LABELS.items() if n not in hidden]
    lines += [f":{a} :next :{b} ." for a, b in _NEXT if a not in hidden and b not in hidden]
    lines.append(":n0 :home :h .")
    return "\n".join(lines)


def _edge_store(*, tenant: bool = False) -> Store:
    """``:next`` and ``:home`` in edge collections of their own; ``:h`` is a
    document of ``Page``, a collection no class maps. With *tenant*, ``b``
    (labelled "LB", linked both ways with n0 and n3) is another tenant's."""
    scoped = ' ; phys:tenantField "tenant"' if tenant else ""
    ontology = (
        PREFIXES
        + f"""
:Node a owl:Class ; phys:collectionName "Node"{scoped} .
:label a owl:DatatypeProperty ; rdfs:domain :Node .
:next a owl:ObjectProperty ; phys:edgeCollectionName "next" ; rdfs:domain :Node ; rdfs:range :Node .
:home a owl:ObjectProperty ; phys:edgeCollectionName "home" ; rdfs:domain :Node .
"""
    )
    owner = {"tenant": "T1"} if tenant else {}
    nodes = [
        {"_id": f"Node/{n}", "_uri": EX + n, **({"label": _LABELS[n]} if n in _LABELS else {}), **owner}
        for n in _NODES
    ]
    links = list(_NEXT)
    if tenant:
        nodes.append({"_id": "Node/b", "_uri": EX + "b", "label": "LB", "tenant": "T2"})
        links += [("n0", "b"), ("b", "n3")]
    return Store(
        ontology=ontology,
        docs={
            "Node": nodes,
            "Page": [{"_id": "Page/h", "_uri": EX + "h"}],
            "next": [{"_id": f"next/{a}_{b}", "_from": f"Node/{a}", "_to": f"Node/{b}"} for a, b in links],
            "home": [{"_id": "home/1", "_from": "Node/n0", "_to": "Page/h"}],
        },
        data=_turtle(typed=True),
        resolver_kwargs={"default_collection": "Node"},
        tenant_id="T1" if tenant else None,
    )


EDGE = _edge_store()
TENANT = _edge_store(tenant=True)
#: No ontology: every attribute is a triple, ``next`` and ``home`` hold the
#: object's IRI, and every subject is in the default collection.
ATTRIBUTE = Store(
    ontology="",
    docs={
        "Doc": [
            {"_id": "Doc/n0", "_uri": EX + "n0", "label": "L0", "next": EX + "n1", "home": EX + "h"},
            {"_id": "Doc/n1", "_uri": EX + "n1", "next": EX + "n2"},
            {"_id": "Doc/n2", "_uri": EX + "n2", "label": "L0"},
            {"_id": "Doc/n3", "_uri": EX + "n3", "label": "L3"},
        ]
    },
    data=_turtle(typed=False),
    resolver_kwargs={"default_collection": "Doc"},
)

#: (name, query, oracle)
QUERIES: list[tuple[str, str, str]] = [
    # (i) Every node, literals and the object-only :h included.
    ("free", "SELECT ?s ?o WHERE { ?s :next* ?o }", "pyoxigraph"),
    ("count", "SELECT (COUNT(*) AS ?c) WHERE { ?s :next* ?o }", "pyoxigraph"),
    ("distinct_objects", "SELECT DISTINCT ?o WHERE { ?s :next* ?o }", "pyoxigraph"),
    ("same_variable", "SELECT ?s WHERE { ?s :next* ?s }", "pyoxigraph"),
    ("zero_or_one", "SELECT ?s ?o WHERE { ?s :next? ?o }", "pyoxigraph"),
    ("inverse", "SELECT ?s ?o WHERE { ?s ^:next* ?o }", "pyoxigraph"),
    ("repeated_inverse", "SELECT ?s ?o WHERE { ?s (^:next)* ?o }", "pyoxigraph"),
    # (ii) From a term: the term, held or not.
    ("from_unknown", "SELECT ?o WHERE { :nowhere :next* ?o }", "rdflib"),
    ("from_known", "SELECT ?o WHERE { :n1 :next* ?o }", "pyoxigraph"),
    ("inverse_from_unknown", "SELECT ?o WHERE { :nowhere ^:next* ?o }", "rdflib"),
    ("repeated_inverse_from_unknown", "SELECT ?o WHERE { :nowhere (^:next)* ?o }", "rdflib"),
    ("from_a_literal", 'SELECT ?o WHERE { "L0" :next* ?o }', "pyoxigraph"),
    ("from_an_unknown_literal", 'SELECT ?o WHERE { "nope" :next* ?o }', "rdflib"),
    # (iii) To a term: the term, held or not.
    ("to_unknown", "SELECT ?s WHERE { ?s :next* :nowhere }", "rdflib"),
    ("to_known", "SELECT ?s WHERE { ?s :next* :n2 }", "pyoxigraph"),
    ("to_the_object_only_iri", "SELECT ?s WHERE { ?s :next* :h }", "pyoxigraph"),
    ("zero_or_one_to_unknown", "SELECT ?s WHERE { ?s :next? :nowhere }", "rdflib"),
    ("inverse_to_unknown", "SELECT ?s WHERE { ?s ^:next* :nowhere }", "rdflib"),
    ("repeated_inverse_to_unknown", "SELECT ?s WHERE { ?s (^:next)* :nowhere }", "rdflib"),
    ("both_unknown", "SELECT (COUNT(*) AS ?c) WHERE { :nowhere :next* :nowhere }", "rdflib"),
    # An end bound before the path: its value, a literal here.
    ("to_a_bound_literal", "SELECT ?x ?s WHERE { ?x :label ?l . ?s :next* ?l }", "pyoxigraph"),
    ("from_a_bound_literal", "SELECT ?x ?o WHERE { ?x :label ?l . ?l :next* ?o }", "pyoxigraph"),
    # An end an OPTIONAL can leave unbound: every node where it is.
    (
        "from_an_optional",
        "SELECT ?x ?y ?o WHERE { ?x :label ?l OPTIONAL { ?x :home ?y } ?y :next* ?o }",
        "pyoxigraph",
    ),
]

#: A ``UNION`` supertype (plan D9): each member is a ``:Message`` too, so
#: ``:Message`` is a node, as are ``:Post`` and ``:Comment``.
SUPERTYPE = Store(
    ontology=PREFIXES
    + """
:Post a owl:Class ; phys:collectionName "Post" .
:Comment a owl:Class ; phys:collectionName "Comment" .
:Message a owl:Class ; phys:mappingStyle "UNION" .
:Post rdfs:subClassOf :Message .
:Comment rdfs:subClassOf :Message .
:content a owl:DatatypeProperty ; rdfs:domain :Message .
:replyOf a owl:ObjectProperty ; phys:edgeCollectionName "replyOf" ; rdfs:domain :Comment ; rdfs:range :Message .
""",
    docs={
        "Post": [{"_id": "Post/p1", "_uri": EX + "p1", "content": "x"}],
        "Comment": [
            {"_id": "Comment/c1", "_uri": EX + "c1", "content": "y"},
            {"_id": "Comment/c2", "_uri": EX + "c2"},
        ],
        "replyOf": [
            {"_id": "replyOf/1", "_from": "Comment/c1", "_to": "Post/p1"},
            {"_id": "replyOf/2", "_from": "Comment/c2", "_to": "Comment/c1"},
        ],
    },
    data=""":p1 a :Post, :Message ; :content "x" .
:c1 a :Comment, :Message ; :content "y" ; :replyOf :p1 .
:c2 a :Comment, :Message ; :replyOf :c1 .""",
    strict=True,
)
SUPERTYPE_QUERIES: list[tuple[str, str, str]] = [
    ("free", "SELECT ?s ?o WHERE { ?s :replyOf* ?o }", "pyoxigraph"),
    ("same_variable", "SELECT ?s WHERE { ?s :replyOf* ?s }", "pyoxigraph"),
    ("to_unknown", "SELECT ?s WHERE { ?s :replyOf* :nowhere }", "rdflib"),
]


def _cases() -> list[Any]:
    out = []
    for shape, store in (("edge", EDGE), ("attribute", ATTRIBUTE), ("tenant", TENANT)):
        for name, query, oracle in QUERIES:
            out.append(pytest.param(store, query, oracle, id=f"{shape}-{name}"))
    for name, query, oracle in SUPERTYPE_QUERIES:
        out.append(pytest.param(SUPERTYPE, query, oracle, id=f"supertype-{name}"))
    return out


# --- Named graphs: PG, LPG, RPT ------------------------------------------------

#: ``_SCOPE_FACTS`` (people with names and emails in the default graph and
#: two named graphs, ``:knows`` between them), under strict subject
#: resolution: there is no default collection, and the arm used to refuse.
NAMED = {
    (mapping, lax): replace(store, strict=True)
    for lax in (True, False)
    for mapping, store in _stores(_SCOPE_FACTS, lax=lax).items()
}

GRAPH_QUERIES: list[tuple[str, str, str]] = [
    ("default_graph_nodes", "SELECT ?s WHERE { ?s :knows* ?s }", "pyoxigraph"),
    ("constant_graph", "SELECT ?s ?o WHERE { GRAPH :g1 { ?s :knows* ?o } }", "pyoxigraph"),
    ("graph_variable", "SELECT ?g ?s ?o WHERE { GRAPH ?g { ?s :knows* ?o } }", "pyoxigraph"),
    ("graph_variable_same", "SELECT ?g ?s WHERE { GRAPH ?g { ?s :knows* ?s } }", "pyoxigraph"),
    (
        "graph_bound_first",
        "SELECT ?g ?s ?o WHERE { GRAPH ?g { ?x :email ?e . ?s :knows* ?o } }",
        "pyoxigraph",
    ),
    ("constant_graph_to_unknown", "SELECT ?s WHERE { GRAPH :g1 { ?s :knows* :nowhere } }", "rdflib"),
    ("to_unknown", "SELECT ?s WHERE { ?s :knows* :nowhere }", "rdflib"),
    ("from_unknown", "SELECT ?o WHERE { :nowhere :knows* ?o }", "rdflib"),
]


#: Every pair in the default graph. Not in the lax mode on PG and LPG, whose
#: one-or-more steps do not pass from an IRI's copy in one named graph to its
#: copy in another (``:a :knows :c`` in ``:g1``, ``:d :knows :z`` in the
#: default graph), so ``?s :knows+ ?o`` misses ``(:a, :z)`` there with or
#: without this change: not the zero-length arm's to fix.
DEFAULT_GRAPH_PAIRS = [
    ("default_graph", "SELECT ?s ?o WHERE { ?s :knows* ?o }", "pyoxigraph"),
    ("to_known", "SELECT ?s WHERE { ?s :knows* :z }", "pyoxigraph"),
]


def _graph_cases() -> list[Any]:
    out = []
    for (mapping, lax), store in NAMED.items():
        queries = GRAPH_QUERIES if lax and mapping != "rpt" else [*GRAPH_QUERIES, *DEFAULT_GRAPH_PAIRS]
        for name, query, oracle in queries:
            out.append(
                pytest.param(store, query, oracle, id=f"{mapping}-{'lax' if lax else 'strict'}-{name}")
            )
    return out


def expected_rows(store: Store, query: str, oracle: str) -> list[dict[str, Any]]:
    """The oracle's answer (shared with the live test)."""
    return rdflib_rows(store, query) if oracle == "rdflib" else oracle_rows(store, query)


def run(store: Store, query: str) -> list[dict[str, Any]]:
    result = translate_case(store, query)
    return [drop_null_bindings(r) for r in run_aql_subset(result.aql, result.bind_vars, store.docs)]


@pytest.mark.parametrize("store, query, oracle", [*_cases(), *_graph_cases()])
def test_the_zero_length_arm_agrees_with_the_oracle(store: Store, query: str, oracle: str) -> None:
    assert_bindings_equal(expected_rows(store, query, oracle), run(store, query))


@pytest.mark.parametrize(
    "store, query, oracle",
    [p for p in [*_cases(), *_graph_cases()] if p.values[2] == "rdflib"],
)
def test_rdflib_is_the_oracle_only_where_pyoxigraph_departs_from_the_spec(
    store: Store, query: str, oracle: str
) -> None:
    rdflib_answer = sorted(map(repr, rdflib_rows(store, query)))
    assert rdflib_answer != sorted(map(repr, oracle_rows(store, query)))


@pytest.mark.parametrize(
    "store, query, oracle",
    [p for p in [*_cases(), *_graph_cases()] if p.values[2] == "pyoxigraph"],
)
def test_rdflib_agrees_where_pyoxigraph_is_the_oracle(store: Store, query: str, oracle: str) -> None:
    # The two oracles part only where the rdflib cases say. As sets: rdflib
    # repeats a node that a cycle through a fixed end also reaches
    # (``?s :knows* :z`` with ``:z :knows :z``), where §18.4's ALP is a set.
    assert {repr(sorted(r.items())) for r in oracle_rows(store, query)} == {
        repr(sorted(r.items())) for r in rdflib_rows(store, query)
    }


def test_the_issue_case_has_the_literal() -> None:
    # #243 (i): ("L0", "L0") was missing; :h, known only as an object, and
    # :Node, the class of every document, are nodes too.
    pairs = {(r["s"], r["o"]) for r in run(EDGE, "SELECT ?s ?o WHERE { ?s :next* ?o }")}
    assert {("L0", "L0"), ("L3", "L3"), (EX + "h", EX + "h"), (EX + "Node", EX + "Node")} <= pairs
    assert (EX + "n0", EX + "n2") in pairs


def test_another_tenants_nodes_are_not_listed() -> None:
    nodes = {r["s"] for r in run(TENANT, "SELECT ?s WHERE { ?s :next* ?s }")}
    assert EX + "b" not in nodes and "LB" not in nodes
    assert {EX + "n0", "L0", EX + "h", EX + "Node"} <= nodes
