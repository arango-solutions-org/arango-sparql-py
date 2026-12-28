"""What a search's answer may leave out, and says so (PRD §6.9.4).

A vector index can miss a near neighbour (``W_SEARCH_APPROXIMATE``). The rest of
this module is about the other advisory, for a search with a limit.

A search's limit counts the entity's own matches, before the rest of the
pattern. "The 10 best tickets, open ones only" takes the 10 best and then drops
the closed ones, so it can answer fewer than 10, and nothing in the answer
shows it. :func:`narrowed_searches` finds the queries that do this; the visitor
reports one whose handler did set a limit as ``W_SEARCH_LIMIT_FIRST``.

A search is narrowed by a FILTER, MINUS, VALUES, a joined group or sub-select,
a property path, a constant object, another type, or a variable that a second
triple also matches. It is not by

* a FILTER on its own score: matches are kept from the best score down, so
  those a threshold drops are the ones a limit would drop first;
* HAVING, which drops groups;
* a property that is only read (``?t :title ?title``). A match without the
  property is dropped too, but warning of that would warn of nearly every query.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Iterator
from typing import Any

from rdflib import RDF, BNode, URIRef, Variable
from rdflib.plugins.sparql.parserutils import CompValue

SEARCH_LIMIT_FIRST = "W_SEARCH_LIMIT_FIRST"

#: What a client that sees only a header is told.
SEARCH_LIMIT_FIRST_SUMMARY = "a search's limit was applied before the rest of the pattern"

SEARCH_APPROXIMATE = "W_SEARCH_APPROXIMATE"

SEARCH_APPROXIMATE_SUMMARY = "a search can miss some of the nearest"

_LIST = (RDF.first, RDF.rest)


def limit_first_message(predicate: str) -> str:
    return (
        f"<{predicate}>: its limit keeps the best matches before the rest of the pattern is applied, "
        "and a match the rest drops is not replaced, so the answer can hold fewer than the limit. To "
        "limit last, leave the limit out of the search and write ORDER BY DESC(?score) LIMIT n"
    )


def approximate_message(predicate: str) -> str:
    return (
        f"<{predicate}>: the vector index looks only where the nearest are likely to be, so the answer "
        "can miss some of them"
    )


def narrowed_searches(algebra: Any, predicates: Collection[str]) -> frozenset[str]:
    """The entity variables whose search with a predicate in *predicates* the
    rest of *algebra* narrows."""
    if not predicates:
        return frozenset()
    triples = [t for bgp in _bgps(algebra) for t in bgp]
    walk = _Walk(frozenset(predicates), Counter(o for _, _, o in triples if isinstance(o, (Variable, BNode))))
    walk.visit(algebra, narrowed=False)
    return frozenset(walk.found)


class _Walk:
    def __init__(self, predicates: frozenset[str], objects: Counter[Any]) -> None:
        self.predicates = predicates
        self.objects = objects
        """How many triples of the query have each variable as their object."""
        self.found: set[str] = set()

    def visit(self, node: Any, *, narrowed: bool) -> None:
        """*narrowed*: something outside *node* drops solutions of it."""
        if not isinstance(node, CompValue):
            return
        if node.name == "BGP":
            self._visit_group(node.triples, narrowed=narrowed)
        elif node.name == "Filter":
            self.visit(node.p, narrowed=narrowed or not (_groups(node.p) or self._only_scores(node)))
        elif node.name == "Join":
            self.visit(node.p1, narrowed=narrowed or self._narrows(node.p2))
            self.visit(node.p2, narrowed=narrowed or self._narrows(node.p1))
        elif node.name == "Minus":
            self.visit(node.p1, narrowed=True)
        elif node.name == "LeftJoin":
            self.visit(node.p1, narrowed=narrowed)
        elif node.name == "Union":
            self.visit(node.p1, narrowed=narrowed)
            self.visit(node.p2, narrowed=narrowed)
        else:
            self.visit(node.get("p"), narrowed=narrowed)

    def _visit_group(self, triples: Any, *, narrowed: bool) -> None:
        for entity, _ in self._searches(triples):
            if narrowed or any(self._restricts(t, entity) for t in self._others(triples, entity)):
                self.found.add(str(entity))

    def _searches(self, triples: Any) -> Iterator[tuple[Any, list[Any]]]:
        """``(entity, the other variables of its subject list)`` of each search."""
        cells: dict[Any, dict[Any, Any]] = {}
        for s, p, o in triples:
            if p in _LIST:
                cells.setdefault(s, {})[p] = o
        for s, p, _ in triples:
            if str(p) not in self.predicates:
                continue
            items: list[Any] = []
            seen: set[Any] = set()
            while s in cells and s not in seen:
                seen.add(s)
                items.append(cells[s].get(RDF.first))
                s = cells[s].get(RDF.rest)
            items = items or [s]
            yield items[0], items[1:]

    def _others(self, triples: Any, entity: Any) -> Iterator[Any]:
        """The triples beside the searches and the type pattern *entity*'s
        search is opened by, which is the first."""
        opened = False
        for s, p, o in triples:
            if str(p) in self.predicates or p in _LIST:
                continue
            if not opened and s == entity and p == RDF.type and isinstance(o, URIRef):
                opened = True
                continue
            yield s, p, o

    def _restricts(self, triple: Any, entity: Any) -> bool:
        _, p, o = triple
        read = isinstance(p, URIRef) and p != RDF.type and isinstance(o, (Variable, BNode))
        return not read or o == entity or self.objects[o] > 1

    def _narrows(self, node: Any) -> bool:
        """Whether joining *node* to a search can drop matches."""
        if getattr(node, "name", None) != "BGP":
            return True
        return any(self._restricts(t, None) for t in node.triples)

    def _only_scores(self, node: Any) -> bool:
        """Whether the Filter *node* tests only what searches below it bind."""
        scores = {v for bgp in _bgps(node.p) for _, bound in self._searches(bgp) for v in bound}
        tested = set(_variables(node.expr))
        return bool(tested) and tested <= scores


def _groups(node: Any) -> bool:
    """Whether a Filter over *node* is a HAVING: rdflib puts it over the
    aggregation, with an Extend between them for each aggregate selected."""
    while getattr(node, "name", None) == "Extend":
        node = node.p
    return getattr(node, "name", None) == "AggregateJoin"


def _bgps(node: Any) -> Iterator[Any]:
    if isinstance(node, (list, tuple)):
        for item in node:
            yield from _bgps(item)
    elif isinstance(node, CompValue):
        if node.name == "BGP":
            yield node.triples
            return
        for value in node.values():
            yield from _bgps(value)


def _variables(expr: Any) -> Iterator[Any]:
    """Every variable in *expr*; for a pattern (EXISTS), one no search binds."""
    if isinstance(expr, Variable):
        yield expr
    elif isinstance(expr, (list, tuple)):
        for item in expr:
            yield from _variables(item)
    elif isinstance(expr, CompValue):
        if expr.name in ("Builtin_EXISTS", "Builtin_NOTEXISTS"):
            yield None
            return
        for value in expr.values():
            yield from _variables(value)


__all__ = [
    "SEARCH_APPROXIMATE",
    "SEARCH_APPROXIMATE_SUMMARY",
    "SEARCH_LIMIT_FIRST",
    "SEARCH_LIMIT_FIRST_SUMMARY",
    "approximate_message",
    "limit_first_message",
    "narrowed_searches",
]
