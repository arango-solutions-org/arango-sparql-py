"""Which SPARQL features a query uses, as a short closed list (PRD §9.5).

:func:`query_features` names the feature families of the metric
``translate_aql_size_bytes``: ``AGG``, ``BGP``, ``BIND``, ``FILTER``, ``OPT``,
``ORDER`` and ``UNION``. The list is closed, so a caller may use it as a metric
label: a query cannot mint a value.

The names follow the algebra, so they are what is translated rather than what
was typed: ``HAVING`` is a ``FILTER``, and ``SELECT (?a + 1 AS ?b)`` a ``BIND``.
"""

from __future__ import annotations

from typing import Any

from rdflib import Variable
from rdflib.plugins.sparql.parserutils import CompValue

#: Algebra node → feature. rdflib leaves the pattern inside ``EXISTS`` as it was
#: parsed, so the parser's names for the same constructs are here too.
_FEATURES = {
    "BGP": "BGP",
    "TriplesBlock": "BGP",
    "LeftJoin": "OPT",
    "OptionalGraphPattern": "OPT",
    "Filter": "FILTER",
    "AggregateJoin": "AGG",
    "Extend": "BIND",
    "Bind": "BIND",
    "OrderBy": "ORDER",
    "Union": "UNION",
}


def query_features(algebra: Any) -> tuple[str, ...]:
    """The features of *algebra*, sorted; empty for a query that uses none of them."""
    found: set[str] = set()
    _collect(algebra, found)
    return tuple(sorted(found))


def _collect(node: Any, found: set[str]) -> None:
    if isinstance(node, (list, tuple)):
        for item in node:
            _collect(item, found)
        return
    if not isinstance(node, CompValue):
        return
    name = node.name
    feature = _FEATURES.get(name)
    if name == "Extend" and _names_an_aggregate(node.get("expr")):
        feature = None
    elif name == "GroupOrUnionGraphPattern" and len(node.get("graph") or ()) > 1:
        feature = "UNION"
    elif name == "LeftJoin" and getattr(node.get("expr"), "name", None) not in (None, "TrueFilter"):
        # An OPTIONAL's own FILTER is the join's condition, not a Filter node.
        found.add("FILTER")
    if feature is not None:
        found.add(feature)
    for key, child in node.items():
        if key != "triples":
            _collect(child, found)


def _names_an_aggregate(expr: Any) -> bool:
    """Whether an ``Extend`` only gives rdflib's own aggregate variable its output name."""
    return isinstance(expr, Variable) and expr.startswith("__agg_")


__all__ = ["query_features"]
