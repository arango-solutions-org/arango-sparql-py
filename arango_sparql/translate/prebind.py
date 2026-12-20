"""SHACL pre-binding of template blanks (CDF ADR-0018 D4, #304).

A template blank (``$name`` or ``?name``) is filled the way SHACL 2017 defines
pre-binding (Appendix A): its value replaces the variable wherever the query
uses it. The substitution is made on rdflib's parse tree, before
``translateQuery``, so rdflib builds the algebra exactly as it would for the
value written in place, and the visitor translates it as any other constant:
a FILTER, a sub-query, an EXISTS, a predicate or a class position all see it.
The value is an rdflib term throughout and is never written into query text;
the visitor sends every constant to ArangoDB as a bind parameter.

SHACL's rules for a query with pre-bound variables hold, as D4 requires. A
query that breaks one is refused, never translated with a blank ignored:

* no ``MINUS``, ``SERVICE`` or ``VALUES``;
* no ``AS ?blank`` (``BIND``, a projection, or ``GROUP BY``);
* every sub-query returns every blank in its projection;
* a blank is not one of the names SHACL reserves (``$this``,
  ``$shapesGraph``, ``$currentShape``).

A binding whose name is not a variable of the query is refused too: a
misspelled blank would otherwise leave the query unfiltered.
"""

from __future__ import annotations

import datetime
from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from pyparsing import ParseResults
from rdflib import Literal, URIRef, Variable
from rdflib.plugins.sparql.parserutils import CompValue

from ..errors import TemplateBindingError

__all__ = ["RESERVED_BLANK_NAMES", "normalize_bindings", "pre_bind"]

#: Variables SHACL pre-binds itself; ADR-0018 D4 keeps them off template blanks.
RESERVED_BLANK_NAMES = frozenset({"this", "shapesGraph", "currentShape"})

#: Python values a blank may take besides an rdflib term; each becomes the
#: ``Literal`` rdflib makes of it (``bool`` before ``int``: it is one).
_PLAIN_VALUES = (bool, int, float, Decimal, str, datetime.datetime, datetime.date)

#: Parse-tree nodes SHACL 2017 forbids in a query with pre-bound variables.
_FORBIDDEN = {
    "MinusGraphPattern": "MINUS",
    "ServiceGraphPattern": "SERVICE",
    "InlineData": "VALUES",
}


def normalize_bindings(bindings: Mapping[str, Any]) -> dict[str, URIRef | Literal]:
    """Blank name (no sigil) to its rdflib term, refusing a bad name or value."""
    out: dict[str, URIRef | Literal] = {}
    for raw_name, raw_value in bindings.items():
        name = _blank_name(raw_name)
        if name in RESERVED_BLANK_NAMES:
            raise TemplateBindingError(f"${name} is reserved by SHACL and cannot be a template blank")
        if name in out:
            raise TemplateBindingError(
                f"the blank ${name} is given twice ({raw_name!r} and another spelling)"
            )
        out[name] = _term(name, raw_value)
    return out


def pre_bind(parsed: Any, blanks: Mapping[str, URIRef | Literal]) -> None:
    """Replace each blank in rdflib's parse tree ``(prologue, query)`` by its value.

    Refuses, before changing anything, a query that breaks SHACL's pre-binding
    rules or does not use every blank given.
    """
    if not blanks:
        return
    _, query = parsed
    if _has(query, "valuesClause") and query["valuesClause"] is not None:
        raise TemplateBindingError("a query with template blanks cannot end in VALUES (SHACL pre-binding)")
    seen: set[str] = set()
    _check(query, blanks, seen)
    unknown = sorted(set(blanks) - seen)
    if unknown:
        names = ", ".join(f"${n}" for n in unknown)
        raise TemplateBindingError(f"no variable of the query is named {names}, so it cannot be filled")
    _substitute(query, blanks)


def _blank_name(raw: Any) -> str:
    if not isinstance(raw, str) or not raw:
        raise TemplateBindingError(f"invalid SPARQL binding name: {raw!r}")
    name = raw[1:] if raw[0] in "?$" else raw
    if not name:
        raise TemplateBindingError(f"invalid SPARQL binding name: {raw!r}")
    return name


def _term(name: str, value: Any) -> URIRef | Literal:
    if isinstance(value, (URIRef, Literal)):
        return value
    if isinstance(value, _PLAIN_VALUES):
        return Literal(value)
    raise TemplateBindingError(
        f"the blank ${name} must be an IRI (rdflib URIRef), an RDF literal, or a plain "
        f"string, number, boolean or date; got {type(value).__name__}"
    )


def _has(node: CompValue, key: str) -> bool:
    # ``CompValue.get`` returns the key's own name for a missing key, so ask ``in``.
    return key in node


def _children(node: Any) -> list[Any]:
    if isinstance(node, CompValue):
        return list(node.values())
    if isinstance(node, (ParseResults, list, tuple)):
        return list(node)
    return []


def _check(node: Any, blanks: Mapping[str, Any], seen: set[str]) -> None:
    if isinstance(node, Variable):
        if str(node) in blanks:
            seen.add(str(node))
        return
    if isinstance(node, CompValue):
        if node.name in _FORBIDDEN:
            raise TemplateBindingError(
                f"a query with template blanks cannot use {_FORBIDDEN[node.name]} (SHACL pre-binding)"
            )
        for key in ("evar", "var"):
            target = node[key] if _has(node, key) else None
            renamed = key == "evar" or node.name == "Bind"
            if renamed and isinstance(target, Variable) and str(target) in blanks:
                raise TemplateBindingError(
                    f"the blank ${target} cannot be assigned with AS (SHACL pre-binding)"
                )
        if node.name == "SubSelect":
            _check_sub_select(node, blanks)
    for child in _children(node):
        _check(child, blanks, seen)


def _check_sub_select(node: CompValue, blanks: Mapping[str, Any]) -> None:
    projection = node["projection"] if _has(node, "projection") else None
    if not projection:
        raise TemplateBindingError(
            "a sub-query in a query with template blanks must list its columns, "
            "and return every blank (SHACL pre-binding); SELECT * does not"
        )
    returned = {str(e["var"]) for e in projection if isinstance(e, CompValue) and _has(e, "var")}
    missing = sorted(set(blanks) - returned)
    if missing:
        names = ", ".join(f"${n}" for n in missing)
        raise TemplateBindingError(
            f"a sub-query must return every template blank (SHACL pre-binding); it omits {names}"
        )


def _substitute(node: Any, blanks: Mapping[str, URIRef | Literal]) -> Any:
    if isinstance(node, Variable):
        return blanks.get(str(node), node)
    if isinstance(node, CompValue):
        if node.name == "vars" and _has(node, "var") and str(node["var"]) in blanks:
            # A returned blank keeps its column: ``?b`` becomes ``(value AS ?b)``.
            var = node["var"]
            del node["var"]
            node["expr"] = blanks[str(var)]
            node["evar"] = var
            return node
        for key in list(node.keys()):
            node[key] = _substitute(node[key], blanks)
        return node
    if isinstance(node, ParseResults):
        for i in range(len(node)):
            node[i] = _substitute(node[i], blanks)
        return node
    if isinstance(node, list):
        node[:] = [_substitute(child, blanks) for child in node]
        return node
    if isinstance(node, tuple):
        return tuple(_substitute(child, blanks) for child in node)
    return node
