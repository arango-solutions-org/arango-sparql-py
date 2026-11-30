"""Joins the translator cannot decide by RDF term, refused before emission.

SPARQL joins, MINUS and EXISTS substitution compare RDF **terms** (§18.3:
compatible mappings agree on the term of every shared variable). The
translator compares the AQL values it stores, and an AQL value loses what
tells some terms apart: ``30`` (``xsd:integer``) and ``30.0``
(``xsd:decimal``) are both the number 30, ``"A"@en`` and ``"A"`` are both
the string ``"A"``, and the string ``"http://example.org/a"`` is the same
AQL string as the IRI ``<http://example.org/a>`` read from ``_uri``. Where
such terms meet in a join, the emitted AQL would join them as equal: a
silent wrong answer (issue #233).

This module walks the algebra before anything is emitted and, for each
variable, records what kind of term each binder gives it: a stored IRI (a
subject, an object property's value, a predicate or graph variable), a
stored literal (a declared ``owl:DatatypeProperty``'s value, typed by its
``rdfs:range`` when the ontology names exactly one XSD datatype), a stored
value of no declared kind (a property the ontology does not declare, read as
an attribute, or the object of a variable predicate or a property path,
which the results serialisers render as an IRI or a literal by its text,
:func:`~arango_sparql.iri_shape.looks_like_iri`), a constant (a ``VALUES``
cell), or a computed value (a ``BIND``, a sub-select column, an aggregate). Wherever two parts of the query join on a variable
and one side is a constant or computed value, the pair must be one whose
equal AQL values are equal terms; otherwise the query is refused with
``E_SPARQL_UNSUPPORTED``, naming the variable and both kinds.

Two stored binders are not checked: a variable used as a subject in one
triple and as a datatype property's value in another compares a stored IRI
with a stored string, which this translator has always compared by value,
and only carrying term metadata (#233's second part) decides it.

What is safe (equal AQL values are equal terms, as the results serialiser
renders stored values, ``service/protocol/results.py::_classify_value``):

* IRI with IRI (stored or constant): both are compared as identifier text.
* A plain string, an ``xsd:integer`` or an ``xsd:boolean`` constant with a
  stored literal of no declared range, or of that range.
* A constant of datatype D with a stored literal whose declared range is D,
  for D compared by value: string, integer, boolean, decimal, double, float,
  ``xsd:anyURI``, or an unzoned ``xsd:date`` (``YYYY-MM-DD``).
  The integer types derived from ``xsd:integer`` (``xsd:int``,
  ``xsd:nonNegativeInteger``, …) count as ``xsd:integer``: pyoxigraph joins
  ``"30"^^xsd:int`` with ``30``.
* With a stored value of no declared kind: an IRI of the serialiser's IRI
  shape (``scheme://…``), a plain string not of that shape, an
  ``xsd:integer`` or an ``xsd:boolean``; each is the term an equal stored
  value is rendered as.
* Two constants of the same such datatype.
* Any pair whose AQL values can never be equal: a number or boolean with an
  IRI, a number with a string, and a plain string that holds neither ``:``
  nor ``/`` with a stored IRI (every stored identifier is an absolute IRI,
  a ``_:`` blank node, or an ``_id`` of the form ``collection/key``).

Everything else is refused: a language-tagged literal, a numeric literal
other than an integer (``30.0``, ``3.0e1``), a zoned date, dateTime or other
typed literal, against a stored value of another or no declared type (a zoned
date or dateTime even against a declared range: AQL compares its lexical form,
and one instant has several, ``Z`` and ``+00:00``); a string against a stored
IRI, or an IRI against a stored literal; and a computed value whose term the
translator cannot work out.

Out of scope, and answered as before:

* A ``FILTER`` comparison is not a join: ``=`` compares values in SPARQL
  too (``30 = 30.0`` is true). ``sameTerm`` and ``=`` between a literal and
  an IRI still compare AQL values.
* A constant in a triple pattern (``?s :age 30.0``, ``?s :name "A"@en``)
  is matched by value. Refusing it would refuse the usual way to write a
  lookup; carrying each stored value's term decides it.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import Any

from rdflib import RDF, RDFS, XSD, Literal, URIRef, Variable
from rdflib.namespace import OWL
from rdflib.paths import AlternativePath, InvPath, MulPath, NegatedPath, SequencePath

from ..errors import UnsupportedSparqlError
from ..iri_shape import looks_like_iri

_ISSUE = "arango-solutions-org/arango-sparql-py#233"

# Term kinds.
_IRI = "iri"  # a constant or computed IRI
_IRI_STORED = "iri_stored"  # an identifier read from the store
_LITERAL = "literal"  # a constant or computed literal of a known datatype
_STORED = "stored"  # a declared datatype property's literal, read from the store
_STORED_ANY = "stored_any"  # a stored value of no declared kind: an IRI or a literal by its text
_UNKNOWN = "unknown"  # a computed value whose term is not known

_STRING = str(XSD.string)
_INTEGER = str(XSD.integer)
_BOOLEAN = str(XSD.boolean)
_DECIMAL = str(XSD.decimal)
_FLOAT = str(XSD.float)
_DOUBLE = str(XSD.double)
_DATE = str(XSD.date)
_DATETIME = str(XSD.dateTime)
_ANY_URI = str(XSD.anyURI)
_LANG_STRING = str(RDF.langString)

#: Numeric promotion rank (SPARQL 1.1 / XPath §17.4): integer < decimal < float < double.
_NUM_RANK: dict[str, int] = {_INTEGER: 0, _DECIMAL: 1, _FLOAT: 2, _DOUBLE: 3}
_RANK_DATATYPE: tuple[str, ...] = (_INTEGER, _DECIMAL, _FLOAT, _DOUBLE)
#: An unzoned ``xsd:date`` lexical form (``YYYY-MM-DD``) has no alternate spelling in
#: pyoxigraph (unlike zoned dates, where ``Z``, ``+00:00`` and ``-00:00`` join as one term).
_UNZONED_DATE = re.compile(r"^-?(?:\d{4}|[1-9]\d{4,})-\d{2}-\d{2}$")

#: Datatypes whose AQL value is a number.
_NUMERIC = frozenset(
    str(XSD[name])
    for name in (
        "integer",
        "decimal",
        "double",
        "float",
        "int",
        "long",
        "short",
        "byte",
        "nonNegativeInteger",
        "nonPositiveInteger",
        "positiveInteger",
        "negativeInteger",
        "unsignedLong",
        "unsignedInt",
        "unsignedShort",
        "unsignedByte",
    )
)
#: Integer datatypes pyoxigraph joins as ``xsd:integer`` (``"30"^^xsd:int``
#: joins a stored ``30``; checked on pyoxigraph, the ground truth here).
_INTEGER_FAMILY = _NUMERIC - {_DECIMAL, _DOUBLE, str(XSD.float)}
#: Datatypes compared by value, as AQL compares their numbers, strings and
#: booleans: a constant of one joins a stored literal declared of the same
#: (``2.0`` and ``2.00`` are one ``xsd:decimal``, as in pyoxigraph). Zoned
#: dates and times are not: AQL compares their lexical form, and one instant
#: has several (``Z`` and ``+00:00`` join in pyoxigraph).
_VALUE_COMPARED = frozenset({_STRING, _INTEGER, _BOOLEAN, _DECIMAL, _DOUBLE, _FLOAT})
#: Datatypes whose AQL value is their lexical form (``_term_to_python``).
_LEXICAL = frozenset(str(XSD[name]) for name in ("date", "dateTime", "time", "gYear", "gYearMonth", "anyURI"))
#: Constant datatypes a stored literal with no declared range is compared to
#: faithfully: the serialiser renders a stored string, integer or boolean as
#: exactly that term.
_FAITHFUL = frozenset({_STRING, _INTEGER, _BOOLEAN})

_ALL = frozenset({"s", "n", "b"})


@dataclass(frozen=True)
class _Shape:
    """One kind of term a binder can give a variable."""

    kind: str
    datatype: str | None = None
    """For ``_LITERAL`` the term's datatype (``rdf:langString`` for a
    language-tagged literal); for ``_STORED`` the declared range, if any."""
    text: str | None = None
    """For a constant plain string, its text (a string with no ``:`` or
    ``/`` can never equal a stored identifier)."""
    example: str = ""

    def aql_types(self) -> frozenset[str]:
        if self.kind in (_IRI, _IRI_STORED):
            return frozenset({"s"})
        if self.kind == _LITERAL and self.datatype is not None:
            if self.datatype in (_STRING, _LANG_STRING) or self.datatype in _LEXICAL:
                return frozenset({"s"})
            if self.datatype in _NUMERIC:
                return frozenset({"n"})
            if self.datatype == _BOOLEAN:
                return frozenset({"b"})
        return _ALL

    @property
    def stored(self) -> bool:
        return self.kind in (_IRI_STORED, _STORED, _STORED_ANY)

    def describe(self) -> str:
        if self.kind == _IRI_STORED:
            return f"a stored IRI ({self.example})" if self.example else "a stored IRI"
        if self.kind == _STORED_ANY:
            return f"a stored value ({self.example})" if self.example else "a stored value"
        if self.kind == _STORED:
            typed = f" declared {_short(self.datatype)}" if self.datatype else ""
            where = f" ({self.example})" if self.example else ""
            return f"a stored literal{typed}{where}"
        if self.kind == _IRI:
            return f"the IRI {self.example}" if self.example else "a computed IRI"
        if self.kind == _LITERAL:
            return self.example or f"a computed {_short(self.datatype)} literal"
        return (
            f"{self.example}, whose RDF term the translator cannot tell"
            if self.example
            else "a computed value"
        )


Binders = dict[str, frozenset[_Shape]]


def check_term_joins(algebra: Any, ontology: Any) -> None:
    """Refuse a query that joins terms its AQL would compare by value alone.

    *algebra* is rdflib's translated query (``ParsedQuery.algebra``);
    *ontology* the resolver's ``rdflib.Graph``, read for which properties
    are object properties and which XSD range a datatype property declares.
    Raises :class:`~arango_sparql.errors.UnsupportedSparqlError`.
    """
    _Walker(ontology).walk(algebra, {})


class _Walker:
    def __init__(self, ontology: Any) -> None:
        self._ontology = ontology

    # -- patterns ----------------------------------------------------------

    def walk(self, node: Any, outer: Binders) -> Binders:
        """The binders of *node*'s solutions, checking every join inside it.

        *outer* is the row an enclosing ``EXISTS`` substitutes in."""
        name = getattr(node, "name", None)
        if name in ("SelectQuery", "AskQuery", "ConstructQuery", "DescribeQuery"):
            return self.walk(node.p, outer) if node.get("p") is not None else {}
        if name == "BGP":
            return self._bgp(node.get("triples") or [])
        if name in ("Join", "Minus"):
            left = self.walk(node.p1, outer)
            right = self.walk(node.p2, outer)
            self._check(left, right, "MINUS" if name == "Minus" else "a join")
            return left if name == "Minus" else _merge(left, right)
        if name == "LeftJoin":
            left = self.walk(node.p1, outer)
            right = self.walk(node.p2, outer)
            self._check(left, right, "OPTIONAL")
            joined = _merge(left, right)
            self._expression_patterns(node.get("expr"), _merge(outer, joined))
            return joined
        if name == "Union":
            return _merge(self.walk(node.p1, outer), self.walk(node.p2, outer))
        if name == "Filter":
            inner = self.walk(node.p, outer)
            self._expression_patterns(node.get("expr"), _merge(outer, inner))
            return inner
        if name == "Extend":
            inner = self.walk(node.p, outer)
            expr = node.get("expr")
            env = _merge(outer, inner)
            self._expression_patterns(expr, env)
            shapes = _as_computed(self.expression_shapes(expr, env), "a BIND")
            return {**inner, str(node.var): shapes}
        if name == "Graph":
            inner = self.walk(node.p, outer)
            term = node.get("term")
            if isinstance(term, Variable):
                graph = {str(term): frozenset({_Shape(_IRI_STORED, example="a named graph")})}
                self._check(graph, inner, "GRAPH")
                return _merge(graph, inner)
            return inner
        if name == "ToMultiSet":
            return self.walk(node.p, outer)
        if name == "values":
            return _values(node.get("res") or [])
        if name == "Project":
            inner = self.walk(node.p, outer)
            keep = {str(v) for v in node.get("PV") or []}
            return {v: s for v, s in inner.items() if v in keep}
        if name == "AggregateJoin":
            inner = self.walk(node.p, outer)
            env = _merge(outer, inner)
            out: Binders = {}
            for agg in node.get("A") or []:
                out[str(agg.res)] = self._aggregate_shapes(agg, env)
            return out
        if name in ("Group", "OrderBy", "Distinct", "Reduced", "Slice"):
            inner = self.walk(node.p, outer)
            for expr in _expressions_of(node):
                self._expression_patterns(expr, _merge(outer, inner))
            return inner
        # Anything else (SERVICE, which is refused when visited): its children.
        merged: Binders = {}
        for key in ("p", "p1", "p2"):
            child = node.get(key) if hasattr(node, "get") else None
            if getattr(child, "name", None) is not None:
                merged = _merge(merged, self.walk(child, outer))
        return merged

    def _bgp(self, triples: Iterable[tuple[Any, Any, Any]]) -> Binders:
        out: Binders = {}
        for s, p, o in triples:
            if isinstance(s, Variable):
                out = _merge(
                    out, {str(s): frozenset({_Shape(_IRI_STORED, example=f"the subject of {_n3(p)}")})}
                )
            if isinstance(p, Variable):
                out = _merge(out, {str(p): frozenset({_Shape(_IRI_STORED, example="a predicate")})})
            if isinstance(o, Variable):
                out = _merge(out, {str(o): self._object_shapes(p)})
        return out

    def _object_shapes(self, predicate: Any) -> frozenset[_Shape]:
        where = f"the value of {_n3(predicate)}"
        if predicate == RDF.type:
            return frozenset({_Shape(_IRI_STORED, example="a class")})
        if isinstance(predicate, URIRef):
            if (predicate, RDF.type, OWL.ObjectProperty) in self._ontology:
                return frozenset({_Shape(_IRI_STORED, example=where)})
            if (predicate, RDF.type, OWL.DatatypeProperty) in self._ontology:
                ranges = {
                    str(r)
                    for r in self._ontology.objects(predicate, RDFS.range)
                    if str(r).startswith(str(XSD))
                }
                declared = _canonical(next(iter(ranges))) if len(ranges) == 1 else None
                return frozenset({_Shape(_STORED, datatype=declared, example=where)})
            # A property the ontology does not declare is read as a local-name
            # attribute, whose string is an IRI or a literal by its text.
            return frozenset({_Shape(_STORED_ANY, example=where)})
        if isinstance(predicate, InvPath):
            # In ``?s ^p ?o``, ``?o`` is the subject of ``p``: always a stored IRI.
            return frozenset({_Shape(_IRI_STORED, example=where)})
        if isinstance(predicate, SequencePath) and predicate.args:
            return self._object_shapes(predicate.args[-1])
        if isinstance(predicate, AlternativePath):
            out: set[_Shape] = set()
            for alt in predicate.args:
                out |= set(self._object_shapes(alt))
            return frozenset(out)
        if isinstance(predicate, MulPath):
            step = self._object_shapes(predicate.path)
            if predicate.mod in ("*", "?"):
                return step | frozenset({_Shape(_IRI_STORED, example=where)})
            return step
        # A variable predicate or a negated path can also reach a document,
        # whose identity is an IRI.
        assert isinstance(predicate, (Variable, NegatedPath)) or predicate is not None
        return frozenset({_Shape(_IRI_STORED, example=where), _Shape(_STORED_ANY, example=where)})

    # -- joins ---------------------------------------------------------------

    def _check(self, left: Binders, right: Binders, where: str) -> None:
        for var in left.keys() & right.keys():
            for a in left[var]:
                for b in right[var]:
                    if not _safe(a, b):
                        raise UnsupportedSparqlError(
                            f"?{var} is joined in {where} on {a.describe()} and {b.describe()}: "
                            "the translator compares their AQL values, not their RDF terms, "
                            'so different terms with the same value (30 and 30.0, "A" and '
                            '"A"@en, a string and an IRI) would join as equal. Refused '
                            f"until terms are carried through the join ({_ISSUE})."
                        )

    def _expression_patterns(self, expr: Any, env: Binders) -> None:
        """Check every ``EXISTS`` pattern inside *expr* against the row it
        substitutes in (§18.6)."""
        for graph in _exists_graphs(expr):
            inner = self.walk(graph, env)
            self._check(env, inner, "EXISTS")

    # -- expressions ---------------------------------------------------------

    def expression_shapes(self, expr: Any, env: Binders) -> frozenset[_Shape]:
        """The kinds of term *expr* can evaluate to, given the binders in
        scope. Conservative: anything not recognised is ``_UNKNOWN``."""
        if isinstance(expr, Variable):
            return env.get(str(expr), frozenset())
        if isinstance(expr, URIRef):
            return frozenset({_Shape(_IRI, example=expr.n3())})
        if isinstance(expr, Literal):
            return frozenset({_literal_shape(expr)})
        name = getattr(expr, "name", None)
        if not isinstance(name, str):
            return _unknown("an expression")
        if name in _BOOLEAN_RESULT:
            return _computed(_BOOLEAN)
        if name in _INTEGER_RESULT:
            return _computed(_INTEGER)
        if name in _STRING_RESULT:
            return _computed(_STRING)
        if name in _IRI_RESULT:
            return frozenset({_Shape(_IRI)})
        if name in ("AdditiveExpression", "MultiplicativeExpression"):
            ops = list(expr.get("op") or [])
            others = list(expr.get("other") or [])
            if any(op == "/" and _is_zero(other) for op, other in zip(ops, others, strict=False)):
                # ``x / 0`` is an error in every solution (§17.4.1.7): no value
                # to join, the idiom for an expression that errors (``1/0``).
                return frozenset()
            return self._arithmetic([expr.get("expr"), *others], env, divides="/" in ops)
        if name in (
            "UnaryMinus",
            "UnaryPlus",
            "Builtin_ABS",
            "Builtin_ROUND",
            "Builtin_CEIL",
            "Builtin_FLOOR",
        ):
            return self._arithmetic([expr.get("expr") or expr.get("arg")], env, divides=False)
        if name == "Builtin_IF":
            return self.expression_shapes(expr.get("arg2"), env) | self.expression_shapes(
                expr.get("arg3"), env
            )
        if name == "Builtin_COALESCE":
            out: frozenset[_Shape] = frozenset()
            for arg in expr.get("arg") or []:
                out |= self.expression_shapes(arg, env)
            return out
        if name in _STRING_KEEPS_LANG:
            # The result keeps the language tag of the first argument (§17.4.3).
            first = expr.get("arg") or expr.get("arg1")
            if isinstance(first, list):
                first = first[0] if first else None
            shapes = self.expression_shapes(first, env) if first is not None else frozenset()
            if name == "Builtin_CONCAT":
                shapes = frozenset()
                for arg in expr.get("arg") or []:
                    shapes |= self.expression_shapes(arg, env)
            if any(s.kind == _UNKNOWN or s.datatype == _LANG_STRING for s in shapes):
                return _unknown(f"{_fn(name)}(...)")
            return _computed(_STRING)
        if name == "Builtin_STRLANG":
            return _computed(_LANG_STRING)
        if name == "Builtin_STRDT":
            dt = expr.get("arg2")
            return _computed(str(dt)) if isinstance(dt, URIRef) else _unknown("STRDT(...)")
        if name == "Function":
            iri = str(expr.get("iri"))
            if _canonical(iri) in _VALUE_COMPARED or iri == _DATETIME:
                return _computed(_canonical(iri))
            return _unknown(f"<{iri}>(...)")
        return _unknown(f"{_fn(name)}(...)")

    def _arithmetic(self, operands: list[Any], env: Binders, *, divides: bool) -> frozenset[_Shape]:
        """Promote numeric operands per SPARQL 1.1 / XPath §17.4.

        Every known numeric operand promotes along ``integer < decimal < float < double``
        (with division floored at ``decimal``), returning computed ``_LITERAL``
        shapes so joins against stored binders of another declared type are
        refused. An untyped stored operand with integer constants (not a
        division) preserves the stored numeric type (W3C ``bind03``); anything
        else whose numeric subtype cannot be fixed is ``_UNKNOWN``.
        """
        per_operand: list[frozenset[_Shape]] = []
        for operand in operands:
            if operand is not None:
                # An operand that is an IRI or a non-numeric literal makes the
                # expression a type error (§17.4), which leaves no value to
                # join: only the operands that can be numbers decide its type.
                numeric = frozenset(s for s in self.expression_shapes(operand, env) if _can_be_numeric(s))
                if not numeric:
                    return frozenset()
                per_operand.append(numeric)
        if not per_operand:
            return frozenset()
        all_shapes = frozenset().union(*per_operand)
        what = "a division" if divides else "arithmetic"
        if any(s.kind == _UNKNOWN for s in all_shapes):
            return _unknown(f"{what} with an unknown numeric type")
        if any(s.kind in (_STORED, _STORED_ANY) and s.datatype is None for s in all_shapes):
            if not divides and all(
                (s.kind in (_STORED, _STORED_ANY) and s.datatype is None) or s.datatype == _INTEGER
                for s in all_shapes
            ):
                # Untyped stored numbers with integer constants: the stored
                # number's own type wins (W3C ``bind03``).
                return frozenset({_Shape(_STORED, datatype=None, example="arithmetic on stored values")})
            return _unknown(
                "a division" if divides else "an arithmetic result that may not be an xsd:integer"
            )
        possible: set[int] = {1 if divides else 0}
        for numeric in per_operand:
            ranks: set[int] = set()
            for shape in numeric:
                rank = _NUM_RANK.get(_canonical(shape.datatype)) if shape.datatype is not None else None
                if rank is None:
                    return _unknown(f"{what} with an unknown numeric type")
                ranks.add(rank)
            possible = {max(a, b) for a in possible for b in ranks}
        return frozenset(
            _Shape(_LITERAL, _RANK_DATATYPE[r], example=f"{what} ({_short(_RANK_DATATYPE[r])})")
            for r in sorted(possible)
        )

    def _aggregate_shapes(self, agg: Any, env: Binders) -> frozenset[_Shape]:
        name = agg.name
        arg = agg.get("vars")
        if name == "Aggregate_Count":
            return _computed(_INTEGER)
        if name == "Aggregate_GroupConcat":
            shapes = self.expression_shapes(arg, env)
            if any(s.kind == _UNKNOWN or s.datatype == _LANG_STRING for s in shapes):
                return _unknown("GROUP_CONCAT(...)")
            return _computed(_STRING)
        if name == "Aggregate_Avg":
            return self._arithmetic([arg], env, divides=True)
        if name == "Aggregate_Sum":
            return self._arithmetic([arg], env, divides=False)
        if name in ("Aggregate_Min", "Aggregate_Max", "Aggregate_Sample"):
            label = f"{name.removeprefix('Aggregate_').upper()}(...)"
            return _as_computed(self.expression_shapes(arg, env), label)
        return _unknown(f"{name.removeprefix('Aggregate_').upper()}(...)")


# -- term shapes ---------------------------------------------------------------

_BOOLEAN_RESULT = frozenset(
    {
        "RelationalExpression",
        "ConditionalAndExpression",
        "ConditionalOrExpression",
        "UnaryNot",
        "Builtin_BOUND",
        "Builtin_EXISTS",
        "Builtin_NOTEXISTS",
        "Builtin_isIRI",
        "Builtin_isURI",
        "Builtin_isBLANK",
        "Builtin_isLITERAL",
        "Builtin_isNUMERIC",
        "Builtin_sameTerm",
        "Builtin_REGEX",
        "Builtin_CONTAINS",
        "Builtin_STRSTARTS",
        "Builtin_STRENDS",
        "Builtin_LANGMATCHES",
    }
)
_INTEGER_RESULT = frozenset(
    {"Builtin_STRLEN", "Builtin_YEAR", "Builtin_MONTH", "Builtin_DAY", "Builtin_HOURS", "Builtin_MINUTES"}
)
_STRING_RESULT = frozenset(
    {
        "Builtin_STR",
        "Builtin_LANG",
        "Builtin_ENCODE_FOR_URI",
        "Builtin_MD5",
        "Builtin_SHA1",
        "Builtin_SHA256",
        "Builtin_SHA384",
        "Builtin_SHA512",
        "Builtin_STRUUID",
        "Builtin_TZ",
    }
)
_IRI_RESULT = frozenset({"Builtin_IRI", "Builtin_URI", "Builtin_UUID", "Builtin_DATATYPE"})
#: String functions whose result keeps the first argument's language tag.
_STRING_KEEPS_LANG = frozenset(
    {
        "Builtin_UCASE",
        "Builtin_LCASE",
        "Builtin_SUBSTR",
        "Builtin_STRBEFORE",
        "Builtin_STRAFTER",
        "Builtin_REPLACE",
        "Builtin_CONCAT",
    }
)


def _literal_shape(term: Literal) -> _Shape:
    if term.language:
        return _Shape(_LITERAL, _LANG_STRING, example=f"{term.n3()} (language-tagged)")
    datatype = _canonical(str(term.datatype)) if term.datatype is not None else _STRING
    if getattr(term, "ill_typed", False):
        return _Shape(_UNKNOWN, example=f"the ill-typed literal {term.n3()}")
    text = str(term) if datatype in (_STRING, _DATE) else None
    shown = term.n3() if term.datatype is None else f"{term.n3()} ({_short(str(term.datatype))})"
    return _Shape(_LITERAL, datatype, text=text, example=shown)


def _as_computed(shapes: frozenset[_Shape], what: str) -> frozenset[_Shape]:
    """Promote stored shapes with a declared datatype to computed literals.

    A variable leaving ``BIND`` or an aggregate is computed, not a raw stored
    binder: keeping ``_STORED`` would let it bypass ``_safe`` when joined
    against a stored binder of a different declared datatype.
    """
    return frozenset(
        _Shape(_LITERAL, s.datatype, example=s.example or f"{what} ({_short(s.datatype)})")
        if s.kind == _STORED and s.datatype is not None
        else s
        for s in shapes
    )


def _same_datatype_safe(a: _Shape, b: _Shape) -> bool:
    """Whether two terms of the same datatype compare identically in AQL and SPARQL."""
    datatype = a.datatype
    if datatype != b.datatype or datatype is None:
        return False
    if datatype in _VALUE_COMPARED or datatype == _ANY_URI:
        return True
    if datatype == _DATE:
        # An unzoned ``YYYY-MM-DD`` has one canonical lexical form in pyoxigraph;
        # zoned dates (``Z`` vs ``+00:00``) have several and stay refused.
        return any(s.text is not None and bool(_UNZONED_DATE.fullmatch(s.text)) for s in (a, b))
    return False


def _can_be_numeric(shape: _Shape) -> bool:
    """Whether a value of *shape* can be an arithmetic operand."""
    if shape.kind in (_IRI, _IRI_STORED):
        return False
    if shape.kind == _LITERAL:
        return shape.datatype in _NUMERIC
    return True


def _canonical(datatype: str) -> str:
    """*datatype*, with the integer family read as ``xsd:integer``."""
    return _INTEGER if datatype in _INTEGER_FAMILY else datatype


def _is_zero(term: Any) -> bool:
    """A numeric constant equal to zero."""
    if not isinstance(term, Literal) or term.datatype is None or str(term.datatype) not in _NUMERIC:
        return False
    try:
        return bool(term.toPython() == 0)
    except (TypeError, ValueError):
        return False


def _computed(datatype: str, what: str | None = None) -> frozenset[_Shape]:
    example = f"{what} ({_short(datatype)})" if what else ""
    return frozenset({_Shape(_LITERAL, datatype, example=example)})


def _unknown(what: str) -> frozenset[_Shape]:
    return frozenset({_Shape(_UNKNOWN, example=what)})


def _values(rows: Iterable[dict[Any, Any]]) -> Binders:
    out: Binders = {}
    for row in rows:
        for var, term in row.items():
            if isinstance(term, URIRef):
                shape = _Shape(_IRI, example=term.n3())
            elif isinstance(term, Literal):
                shape = _literal_shape(term)
            else:
                continue  # UNDEF
            out = _merge(out, {str(var): frozenset({shape})})
    return out


def _safe(a: _Shape, b: _Shape) -> bool:
    """Whether equal AQL values on *a* and *b* are always equal RDF terms."""
    if a.stored and b.stored:
        return True  # out of scope: see the module docstring
    if not (a.aql_types() & b.aql_types()):
        return True  # never equal in AQL either
    if _UNKNOWN in (a.kind, b.kind):
        return False
    pair = {a.kind, b.kind}
    if pair <= {_IRI, _IRI_STORED}:
        return True
    if pair == {_LITERAL, _IRI_STORED}:
        literal = a if a.kind == _LITERAL else b
        # A plain string with no ':' or '/' is no stored identifier's text.
        return literal.text is not None and ":" not in literal.text and "/" not in literal.text
    if _STORED_ANY in pair:
        other = b if a.kind == _STORED_ANY else a
        # Rendered by its text: a stored string equal to an IRI of the
        # serialiser's IRI shape is that IRI, and one equal to any other
        # plain string is that string.
        if other.kind == _IRI:
            return other.example.startswith("<") and looks_like_iri(other.example[1:-1])
        if other.kind == _LITERAL:
            if other.datatype == _STRING:
                return other.text is not None and not looks_like_iri(other.text)
            return other.datatype in (_INTEGER, _BOOLEAN)
        return False
    if pair == {_LITERAL, _STORED}:
        literal, stored = (a, b) if a.kind == _LITERAL else (b, a)
        if stored.datatype is None:
            return literal.datatype in _FAITHFUL
        return _same_datatype_safe(literal, stored)
    if pair == {_LITERAL}:
        return _same_datatype_safe(a, b)
    return False  # an IRI with a literal, stored or not


def _merge(a: Binders, b: Binders) -> Binders:
    out = dict(a)
    for var, shapes in b.items():
        out[var] = out.get(var, frozenset()) | shapes
    return out


def _exists_graphs(expr: Any) -> Iterator[Any]:
    """Every ``EXISTS`` / ``NOT EXISTS`` pattern in an expression tree."""
    if expr is None or isinstance(expr, (Variable, URIRef, Literal)):
        return
    if isinstance(expr, list):
        for item in expr:
            yield from _exists_graphs(item)
        return
    name = getattr(expr, "name", None)
    if not isinstance(name, str):
        return
    if name in ("Builtin_EXISTS", "Builtin_NOTEXISTS"):
        yield expr.graph
        return
    for key, value in expr.items():
        if key != "_vars":
            yield from _exists_graphs(value)


def _expressions_of(node: Any) -> Iterator[Any]:
    """Expressions a solution modifier reads (ORDER BY keys, GROUP BY keys)."""
    for key in ("expr",):
        value = node.get(key)
        if value is not None:
            yield value


def _short(datatype: str | None) -> str:
    if datatype is None:
        return "untyped"
    if datatype == _LANG_STRING:
        return "language-tagged"
    if datatype.startswith(str(XSD)):
        return "xsd:" + datatype[len(str(XSD)) :]
    return f"<{datatype}>"


def _n3(term: Any) -> str:
    """A term as written; a property path (whose ``n3`` needs a namespace
    manager for some forms, e.g. a negated path) is named as one."""
    if isinstance(term, (URIRef, Variable)):
        return term.n3()
    return "a property path"


def _fn(name: str) -> str:
    return name.removeprefix("Builtin_")
