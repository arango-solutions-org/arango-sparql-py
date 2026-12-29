"""The order a basic graph pattern's triples are joined in, and the walks over a
query's algebra that collect its triples.

SPARQL gives a BGP's triples no order; the AQL loops they become do have one, and
it decides which index each loop can use (:func:`iter_bgp_order`).
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Any

from rdflib import RDF, Literal, URIRef, Variable


# ----------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------
def expression_variable_names(node: Any) -> set[str]:
    """Names of every SPARQL Variable inside an rdflib expression tree.

    rdflib expressions are ``CompValue`` mappings whose operands sit under
    varying keys (``expr``, ``other``, ``arg``, …) and in lists, so this
    walks every value rather than a fixed set of attributes.
    """
    out: set[str] = set()
    stack = [node]
    while stack:
        item = stack.pop()
        if isinstance(item, Variable):
            out.add(str(item))
        elif isinstance(item, dict):
            stack.extend(item.values())
        elif isinstance(item, list | tuple):
            stack.extend(item)
    return out


def _term_known(term: Any, bound: set[str]) -> bool:
    """A constant, or a variable some earlier pattern already bound."""
    if isinstance(term, Variable):
        return str(term) in bound
    return isinstance(term, (URIRef, Literal))


def _join_rank(
    triple: tuple[Any, Any, Any],
    bound: set[str],
    relationship_nodes: set[str],
    exits: set[str],
    walks: bool = False,
) -> int:
    """Lower = emit earlier. See :func:`order_bgp`."""
    s, p, o = triple
    is_type = isinstance(p, URIRef) and p == RDF.type and isinstance(o, URIRef)
    subject_known = _term_known(s, bound)
    if not subject_known and isinstance(s, Variable) and str(s) in relationship_nodes:
        # An exit with a known object walks its relationship backwards.
        return 4 if str(p) in exits and _term_known(o, bound) else 6
    if is_type:
        return 0 if subject_known else 3
    if subject_known:
        return 1
    if walks:
        return 2
    if _term_known(o, bound):
        return 4
    return 5


def order_bgp(
    triples: list[tuple[Any, Any, Any]],
    bound: set[str],
    relationship_nodes: set[str] | None = None,
    exits: set[str] | None = None,
) -> list[tuple[Any, Any, Any]]:
    """:func:`iter_bgp_order` with no walks into a class, as a list."""
    return list(iter_bgp_order(triples, bound, relationship_nodes, exits))


def iter_bgp_order(
    triples: list[tuple[Any, Any, Any]],
    bound: set[str],
    relationship_nodes: set[str] | None = None,
    exits: set[str] | None = None,
    walks: Callable[[tuple[Any, Any, Any]], bool] | None = None,
) -> Iterator[tuple[Any, Any, Any]]:
    """Greedy, binding-aware order for a BGP's triples.

    Each step takes the lowest-ranked remaining triple, then counts its
    variables as bound:

      0. a type check on a subject already known (a filter, nothing more);
      1. a triple whose subject is known — a constant, a variable bound by an
         outer pattern, or the object of a triple already emitted — so the
         nested FOR is an index lookup, and chains (person → city → id)
         follow themselves;
      2. an edge walked backwards into its subject's class (*walks*, asked
         again before each choice, after the caller emitted the previous
         triple: :func:`.edges.class_walk`). ``?post :hasCreator
         ?foaf ; a :Post`` with ``?foaf`` a document reaches the friend's
         posts from the friend instead of scanning every post per friend
         (LDBC IC10), and the walk applies the type pattern's tests itself;
      3. a type pattern on an unknown subject — it anchors the subject to its
         class's collection (which PG / LPG routing needs before that
         subject's property triples) at the cost of a class scan;
      4. a triple whose object is known (a reverse lookup);
      5. anything else;
      6. a triple about a relationship node (D8) not bound yet: its entry
         triple (``?p :knows ?k``) binds it to an edge, which its exit and
         attribute triples need — except an exit whose object is known
         (``?m :hasPerson ?fr``), which ranks 4: it walks the relationship
         backwards from the object, binding the edge and its source.

    Ties keep rdflib's order, so output stays deterministic. Property-path
    triples rank like plain ones; their desugaring sees the same bindings.
    """
    bound = set(bound)
    remaining = list(enumerate(triples))
    while remaining:
        best = min(
            remaining,
            key=lambda item: (
                _join_rank(
                    item[1],
                    bound,
                    relationship_nodes or set(),
                    exits or set(),
                    walks is not None and walks(item[1]),
                ),
                item[0],
            ),
        )
        remaining.remove(best)
        yield best[1]
        for term in best[1]:
            if isinstance(term, Variable):
                bound.add(str(term))


def is_empty_bgp(node: Any) -> bool:
    """``True`` iff *node* is a ``BGP`` algebra node with zero
    triples.

    Used by :meth:`AlgebraVisitor.visit_Join` to detect the
    common ``Join(BGP[], BGP[triples])`` shape rdflib produces
    for ``Builtin_EXISTS`` / probe inner patterns, so the
    non-empty arm walks first and the empty arm becomes a true
    no-op (``visit_BGP``'s degenerate-FOR opener only fires when
    no other FOR has been emitted yet).
    """
    return getattr(node, "name", None) == "BGP" and not getattr(node, "triples", None)


def collect_query_triples(node: Any) -> list[tuple[Any, Any, Any]]:
    """Every triple pattern under *node* (BGPs of every group, OPTIONAL,
    UNION, GRAPH, sub-selects): :attr:`AlgebraVisitor.query_triples`."""
    return collect_bgp_triples(node)


def collect_bgp_triples(node: Any) -> list[tuple[Any, Any, Any]]:
    """Walk *node*'s subtree collecting every triple from every BGP
    descendant, in walk order.

    Used by :meth:`AlgebraVisitor.visit_ConstructQuery` to synthesise
    the implicit template that ``CONSTRUCT WHERE { … }`` (SPARQL 1.1
    §16.2.1 short-form) leaves blank. The spec mandates "the
    template is the BGP", but a real WHERE may wrap the BGP in
    ``Join``, ``Filter``, etc.; we walk past those wrappers and
    pick up every BGP we find so the template stays faithful even
    when the user adds a FILTER constraint that isn't itself a
    template triple.

    Triples from ``OPTIONAL`` (`LeftJoin`) are intentionally
    included — the spec treats the BGP under OPTIONAL as part of
    the matching pattern, and any binding that survives the
    OPTIONAL also surfaces in the output template. Unbound
    variables (no row matched the OPTIONAL) would raise in
    :func:`.query_forms._construct_term_to_aql`, which the spec accepts as a
    legitimate failure mode for malformed templates.
    """
    out: list[tuple[Any, Any, Any]] = []
    _walk_for_bgp_triples(node, out)
    return out


def peel_solution_wrappers(node: Any) -> tuple[Any, list[Any]]:
    """Strip the SELECT-shaped wrappers rdflib stamps on an ASK,
    CONSTRUCT or DESCRIBE WHERE, returning the pattern and any ``Slice``
    nodes found.

    Visiting the ``Project`` would emit a ``RETURN { … }`` before the
    query's own RETURN. ``LIMIT``/``OFFSET`` arrive as a
    ``Slice`` above the Project; the caller re-applies them with
    :meth:`AlgebraVisitor._apply_slice` after driving the pattern, so
    they cut the WHERE solutions before the template is instantiated
    (SPARQL 1.1 §16.2, #164). ``ORDER BY`` sits below the Project and
    is visited with the pattern.
    """
    slices: list[Any] = []
    while node is not None and getattr(node, "name", None) in ("Project", "Distinct", "Slice"):
        if node.name == "Slice":
            slices.append(node)
        node = node.p
    return node, slices


def _walk_for_bgp_triples(node: Any, out: list[tuple[Any, Any, Any]]) -> None:
    """Recursive helper for :func:`collect_bgp_triples`."""
    if node is None:
        return
    if getattr(node, "name", None) == "BGP":
        for triple in getattr(node, "triples", []) or []:
            out.append(triple)
        return
    for attr in ("p", "p1", "p2"):
        child = getattr(node, attr, None)
        if child is not None and hasattr(child, "name"):
            _walk_for_bgp_triples(child, out)
