"""Joins the translator cannot decide by RDF value: boxed or refused before emission.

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
variable, records what kind of term each binder gives it:

* a stored IRI: a subject, an object property's value, a predicate or graph
  variable. A path's ends are typed by its steps, so in ``?v ^:age ?s`` the
  subject ``?v`` is an age, not an IRI, and past a step that can match with
  no step a sequence ends where the step before it does. A path that can
  match with no step (``:p?``, ``:p*``) binds two variable ends to any node
  of the graph, literals included (#243), and a variable end to the constant
  at its other end, which is checked against the rest of the pattern and
  against any other such constant (``{ 2 :age? ?o . ?t :sc ?o }`` joins the
  integer 2 with a stored score). A constant end next to a step that can be
  empty meets whatever that end of the path can be, and the other constant
  end (``?s (:sc/^:knows?) 2`` joins 2 with ``:sc``'s value; ``2 :knows?
  2.0`` joins two constants); next to a step that must match it is the
  triple-pattern constant this check leaves to value comparison;
* a class as the store reads it (``?c`` in ``?s a ?c``): a class IRI on a
  triples table, but the raw type-field value (``"Person"``) on documents
  (#206), so the class-hierarchy idiom ``?c rdfs:subClassOf* :X . ?s a ?c``
  is refused on any mapping until ``?s a ?c`` binds class IRIs there,
  so no constant or computed term is compared with it;
* a stored literal of a declared range: an ``owl:DatatypeProperty``'s value,
  of its ``rdfs:range`` when that is exactly one XSD datatype or
  ``rdf:langString``, and of unknown term when it declares several, a
  non-XSD one (``rdfs:Literal``) or a union. A date or time range means the
  value is stored as its lexical form (a mapping that stores epoch numbers
  under such a range misstates it);
* a stored geometry, where the property declares one: ``geo:geoJSONLiteral``,
  ``geo:wktLiteral`` or ``rdf:JSON`` (:mod:`~arango_sparql.geometry_terms`);
* a stored value of no declared range (a datatype property with none, or a
  property the ontology does not declare): its term is what the results
  serialisers render it as, a string of the IRI shape an IRI
  (:func:`~arango_sparql.iri_shape.looks_like_iri`), another string a plain
  literal, an integral number an ``xsd:integer`` (ArangoDB returns ``30.0``
  as ``30``). A join on it is answered as ``/execute`` reports the value
  (Arthur's decision, 2026-12-01); it can differ from the source RDF's term,
  which the database does not keep, and a declared range makes it exact.
  A variable predicate's or a negated path's object can be any stored kind,
  including the value of every declared range;
* a constant (a ``VALUES`` cell, a seed), checked for a lexical form its
  datatype admits (``"3_0"^^xsd:integer`` is not 30), and a decimal for being
  the value of its nearest double (AQL holds ``2.50000000000000001`` as 2.5);
* a computed value (a ``BIND``, a sub-select column, an aggregate), typed
  only where the emitted AQL provably computes the SPARQL value: a copy of a
  variable, a constant (``-1`` included), ``COALESCE`` of those, ``MIN``,
  ``MAX``, ``SAMPLE`` and a ``GROUP BY`` key (copies), ``COUNT``, and (by
  the decision above) ``+`` / ``-`` of one value of no declared range with
  integer constants (W3C ``bind03``), exact only below 2^53, since AQL adds
  in doubles (a documented limit, Arthur's decision, 2026-12-02: an untyped
  integer beyond it, such as a 64-bit id, joins the wrong row after + or -).
  ``IF`` is typed when its condition
  cannot error (``BOUND``, ``EXISTS``), or when its else-branch is an error
  and its condition ``x = constant`` with a pair AQL compares exactly (#226's
  erroring columns): with ``x`` unbound AQL's ``null == c`` is false where
  SPARQL errors, and both then take the erroring branch. A copy joins
  another value of its datatype only where AQL compares that datatype by
  value. A division by the constant zero on integers and decimals is an
  error, so no value. Everything else computed is of unknown term, because
  its AQL differs from SPARQL in a way a join exposes: other arithmetic,
  ``SUM``, ``AVG`` (64-bit doubles: ``4/2`` is not the decimal 2.0, ``2**53
  + 1`` is inexact, a double's INF is null), casts (``TO_NUMBER(null)`` is
  0), ``GROUP_CONCAT``, other
  ``IF``, comparisons, and string, date and type functions (an error is a
  value in AQL; several are emitted approximately, #255). A float constant,
  a double that is not finite or is ``-0``, and an integer beyond int64 are
  of unknown term.

Wherever two parts of the query join on a variable and one side is a constant
or computed value, the pair must be one whose equal AQL values are equal
terms, or one whose ``VALUES`` constant no stored value of the variable can
be as a term (:func:`_never_same_term`): that constant is then emitted *boxed*
(``translate/term_boxes.py``, #233 part 2), so it equals no stored value and
only a box of the same term. :func:`check_term_joins` returns those constants
as a :class:`~arango_sparql.translate.term_boxes.TermPlan`. Otherwise the
query is refused with ``E_SPARQL_UNSUPPORTED``, naming the variable and both
kinds. A constant one join needs plain and another boxed, and two constants of
one term spelled two ways AQL does not compare as one, are refused. Only a
``VALUES`` cell of the joined variable itself can be boxed: a copy under
another name (a ``BIND``, an aggregate) is read unboxed, so it is judged as
before.

Two stored binders are not checked: a variable used as a subject in one
triple and as a datatype property's value in another compares a stored IRI
with a stored string, which this translator has always compared by value,
and still does: stored values carry no term to box (decided 2026-12-07, #278).

What is safe (equal AQL values are equal terms, as the results serialiser
renders stored values, ``service/protocol/results.py::_classify_value``):

* IRI with IRI (stored or constant): both are compared as identifier text.
* A plain string, an ``xsd:integer`` or an ``xsd:boolean`` constant with a
  stored literal of that declared range.
* A constant of datatype D with a stored literal whose declared range is D,
  for D compared by value: string, integer, boolean, decimal, double,
  ``xsd:anyURI``, or an unzoned ``xsd:date`` (``YYYY-MM-DD``).
  The integer types derived from ``xsd:integer`` (``xsd:int``,
  ``xsd:nonNegativeInteger``, …) count as ``xsd:integer``: pyoxigraph joins
  ``"30"^^xsd:int`` with ``30``.
* A copy of a stored literal with the same property, or with another of the
  same datatype compared by value.
* With a stored value of no declared range: an IRI of the serialiser's IRI
  shape (``scheme://…``), a plain string constant not of that shape, an
  ``xsd:integer`` or an ``xsd:boolean``, or ``+`` / ``-`` on such a value with
  integer constants; each is the term an equal stored value is rendered as.
* Two constants of the same such datatype.
* Any pair whose AQL values can never be equal: a number or boolean with an
  IRI, a number with a string (a stored literal of a declared range is
  compared as a value of that datatype), a string with no digit with a
  stored date or time, and a plain string that holds neither ``:`` nor
  ``/`` with a stored IRI (every stored identifier is an absolute IRI, a
  ``_:`` blank node, or an ``_id`` of the form ``collection/key``).

Everything else is boxed where it is a ``VALUES`` constant no stored value
can be as a term, and refused otherwise: a language-tagged literal, a numeric literal
other than an integer (``30.0``, ``3.0e1``), a zoned date, dateTime or other
typed literal, against a stored value of another or no declared type (a zoned
date or dateTime even against a declared range: AQL compares its lexical form,
and one instant has several, ``Z`` and ``+00:00``); a string against a stored
IRI, or an IRI against a stored literal; and a computed value whose term the
translator cannot work out.

A ``FILTER`` comparison (``=``, ``!=``, ``IN``, ``NOT IN``, ``sameTerm``) is
recorded by the same walk with the terms its operands can be
(:class:`PendingComparison`) and decided in :mod:`.term_filters` (phase 3):
folded where its operands can never be equal, ``sameTerm`` by the join rules
above.

Out of scope, and answered as before (by AQL value, which can be wrong):

* A ``FILTER`` comparison :mod:`.term_filters` cannot decide: a column of
  several kinds, a stored ``rdf:langString`` against a tagged constant, two
  stored values, a computed value of unknown term.
* A constant in a triple pattern (``?s :age 30.0``, ``?s :name "A"@en``)
  is matched by value. Refusing it would refuse the usual way to write a
  lookup; carrying each stored value's term decides it.
"""

from __future__ import annotations

import decimal
import itertools
import math
import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, replace
from typing import Any

from rdflib import RDF, RDFS, XSD, Literal, URIRef, Variable
from rdflib.namespace import OWL
from rdflib.paths import AlternativePath, InvPath, MulPath, SequencePath

from ..errors import UnsupportedSparqlError
from ..geometry_terms import GEOJSON_LITERAL, JSON_DATATYPES, WKT_LITERAL
from ..iri_shape import looks_like_iri
from .geo_functions import is_geo_function, result_datatype
from .term_boxes import ColumnTerm, TermPlan

_ISSUE = "arango-solutions-org/arango-sparql-py#233"

# Term kinds.
_IRI = "iri"  # a constant or computed IRI
_IRI_STORED = "iri_stored"  # an identifier read from the store
_LITERAL = "literal"  # a constant or computed literal of a known datatype
_STORED = "stored"  # a declared datatype property's literal, read from the store
_STORED_ANY = "stored_any"  # a stored value of no declared kind: an IRI or a literal by its text
_TYPE_STORED = (
    "type_stored"  # ``?s a ?c``'s ?c: a class IRI on a triples table, the raw type value on documents
)
_COPY = "copy"  # a stored literal of a declared range carried out by BIND, MIN/MAX/SAMPLE or GROUP BY
_STORED_NUMBER = "stored_number"  # arithmetic on stored numbers of no declared range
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
#: A property declares a range, but not exactly one XSD datatype (several,
#: ``rdf:langString``, ``rdfs:Literal``, a union): its stored terms are unknown.
_MIXED = "mixed"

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
_VALUE_COMPARED = frozenset({_STRING, _INTEGER, _BOOLEAN, _DECIMAL, _DOUBLE})
#: Datatypes whose AQL value is their lexical form (``_term_to_python``).
_LEXICAL = frozenset(str(XSD[name]) for name in ("date", "dateTime", "time", "gYear", "gYearMonth", "anyURI"))
#: Constant datatypes a stored literal with no declared range is compared to
#: faithfully: the serialiser renders a stored string, integer or boolean as
#: exactly that term.
_FAITHFUL = frozenset({_STRING, _INTEGER, _BOOLEAN})

#: AQL types: string, number, boolean, and object or array.
_ALL = frozenset({"s", "n", "b", "o"})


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
    node: bool = False
    """A declared literal reached as a zero-length path's end, through the
    emitter's node set (``graph_nodes.py``, #243)."""
    term: Any = None
    """For a ``VALUES`` cell (a federation seed included), the constant
    itself: the one kind of binder that can be emitted boxed (#233, part 2)."""

    def aql_types(self) -> frozenset[str]:
        if self.kind in (_IRI, _IRI_STORED, _TYPE_STORED):
            return frozenset({"s"})
        if self.kind == _STORED_NUMBER:
            return frozenset({"n"})
        # A stored literal of a declared range holds values of that datatype,
        # so it is compared in AQL as a constant of it is.
        if self.kind in (_LITERAL, _COPY, _STORED) and self.datatype is not None:
            if self.datatype in (_STRING, _LANG_STRING, WKT_LITERAL) or self.datatype in _LEXICAL:
                return frozenset({"s"})
            if self.datatype in JSON_DATATYPES and self.kind != _LITERAL:
                return frozenset({"o"})  # a constant of one is its text
            if self.datatype in _NUMERIC:
                return frozenset({"n"})
            if self.datatype == _BOOLEAN:
                return frozenset({"b"})
        return _ALL

    @property
    def stored(self) -> bool:
        return self.kind in (_IRI_STORED, _STORED, _STORED_ANY, _TYPE_STORED)

    def describe(self) -> str:
        if self.kind == _IRI_STORED:
            return f"a stored IRI ({self.example})" if self.example else "a stored IRI"
        if self.kind == _STORED_ANY:
            return f"a stored value ({self.example})" if self.example else "a stored value"
        if self.kind == _TYPE_STORED:
            return "a class as the store reads it (an IRI, or a document's raw type value)"
        if self.kind == _STORED_NUMBER:
            return f"{self.example or 'arithmetic on stored numbers'}, typed as those numbers are"
        if self.kind == _COPY:
            return f"{self.example} (declared {_short(self.datatype)})"
        if self.kind == _STORED:
            typed = f" declared {_short(self.datatype)}" if self.datatype not in (None, _MIXED) else ""
            if self.datatype == _MIXED:
                typed = " of several or non-XSD declared ranges"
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


def check_term_joins(
    algebra: Any, ontology: Any, geometry_datatype: Callable[[URIRef], str | None] = lambda _: None
) -> TermPlan:
    """Decide how a query's joins compare terms, refusing those it cannot.

    *algebra* is rdflib's translated query (``ParsedQuery.algebra``);
    *ontology* the resolver's ``rdflib.Graph``, read for which properties
    are object properties and which XSD range a datatype property declares;
    *geometry_datatype* the resolver's, which gives the datatype of a property
    that declares a stored geometry (PRD §6.9.5).

    Returns the ``VALUES`` constants to emit boxed (:mod:`term_boxes`): those
    whose term no stored value they meet can be, although their AQL values
    can be equal (``VALUES ?a { 30.0 }`` against a stored integer). Raises
    :class:`~arango_sparql.errors.UnsupportedSparqlError` for a join it can
    neither answer plain nor answer boxed.
    """
    walker = _Walker(ontology, geometry_datatype)
    plan = walker.plan(walker.walk(algebra, {}))
    # Imported here: term_filters reads this module's term shapes (phase 3).
    from .term_filters import decide_comparisons, decide_term_functions

    return replace(
        plan,
        comparisons=decide_comparisons(walker.comparisons, walker.boxed_keys),
        term_functions=decide_term_functions(walker.comparisons, walker.boxed_keys),
    )


@dataclass(frozen=True)
class PendingComparison:
    """A FILTER comparison as the walk met it, with the terms each operand can
    be there (#233 part 2, phase 3), for :mod:`term_filters` to decide."""

    key: tuple[int, int | None]
    """``(id(node), index of an IN member or None)``: :attr:`TermPlan.comparisons`' key."""
    kind: str
    """``"equal"`` (``=``, ``!=``), ``"member"`` (one ``IN`` / ``NOT IN``
    member against the tested value), ``"same"`` (``sameTerm``), or a term
    function's node name (``Builtin_DATATYPE``, ``Builtin_LANG``), whose two
    operands are its argument."""
    operands: tuple[Any, Any]
    shapes: tuple[frozenset[_Shape], frozenset[_Shape]]


#: A ``VALUES`` constant as one RDF term: ``(variable, datatype, value, language)``
#: (:func:`_term_key`). Two cells that are one term (``30.0`` and ``30.00``,
#: ``"30"^^xsd:int`` and ``30``) share a key, so they are boxed alike.
_Key = tuple[str, str, Any, str]


class _Walker:
    def __init__(self, ontology: Any, geometry_datatype: Callable[[URIRef], str | None]) -> None:
        self._geometry_datatype = geometry_datatype
        self._ontology = ontology
        self._any_stored_cache: frozenset[_Shape] | None = None
        # #233 part 2: what each VALUES constant's joins need of it.
        self._plain: dict[_Key, tuple[_Shape, _Shape, str]] = {}
        """Constants a join needs plain: equal AQL values are equal terms there."""
        self._box: dict[_Key, tuple[_Shape, _Shape, str]] = {}
        """Constants a join needs boxed: equal AQL values are never equal terms there."""
        self._apart: list[tuple[str, _Shape, _Shape, str]] = []
        """Two different constants whose AQL values can be equal: one must be boxed."""
        self._seen: dict[_Key, set[Any]] = {}
        """Each VALUES constant's key → the rdflib terms written for it."""
        self.comparisons: list[PendingComparison] = []
        """Every FILTER comparison walked, for :mod:`term_filters` (phase 3)."""
        self.boxed_keys: frozenset[_Key] = frozenset()
        """The keys of the constants :meth:`plan` boxes."""

    def plan(self, result: Binders) -> TermPlan:
        """The constants to box, once every join has been walked, and the
        term of each column of *result* (the query's own binders)."""
        boxed: dict[_Key, _Shape] = {}
        for key, (constant, other, where) in self._box.items():
            if key in self._plain:
                plain_other, plain_where = self._plain[key][1], self._plain[key][2]
                raise UnsupportedSparqlError(
                    f"?{key[0]} holds {constant.describe()}, which is joined in {plain_where} "
                    f"with {plain_other.describe()}, where it must compare as its AQL value, and "
                    f"in {where} with {other.describe()}, which can never be the same RDF term. "
                    f"The translator cannot carry one constant both ways ({_ISSUE})."
                )
            boxed[key] = constant
        for var, a, b, where in self._apart:
            keys = [(_term_key(var, shape.term), shape) for shape in (a, b)]
            if any(key in boxed for key, _ in keys):
                continue  # a box never equals the other constant, boxed or not
            free = [(key, shape) for key, shape in keys if key not in self._plain]
            if not free:
                _refuse(f"?{var} is joined in {where}", a, b)
            for key, shape in free:
                boxed[key] = shape
        self.boxed_keys = frozenset(boxed)
        return TermPlan(
            {(key[0], term): (key[1], key[3]) for key in boxed for term in self._seen.get(key, ())},
            columns={
                var: frozenset(
                    (
                        _column_term(shape),
                        shape.term is not None and _term_key(var, shape.term) in boxed,
                    )
                    for shape in shapes
                )
                for var, shapes in result.items()
            },
        )

    def _any_stored(self, where: str) -> frozenset[_Shape]:
        """What a variable predicate's or a negated path's object can be: a
        document's identity, an undeclared attribute, the value of any declared
        datatype property. (On documents a variable predicate reads the declared
        attributes, never ``rdf:type`` with a raw type value; on a triples
        table ``rdf:type`` gives a class IRI, a stored IRI.)"""
        if self._any_stored_cache is None:
            shapes = {_Shape(_IRI_STORED, example=where), _Shape(_STORED_ANY, example=where)}
            for prop in self._ontology.subjects(RDF.type, OWL.DatatypeProperty):
                if isinstance(prop, URIRef):
                    # A declared range is what a variable predicate can reach
                    # beyond a value of no declared range (``_STORED_ANY``).
                    shapes |= self._object_shapes(prop)
            self._any_stored_cache = frozenset(shapes)
        return self._any_stored_cache

    # -- patterns ----------------------------------------------------------

    def walk(self, node: Any, outer: Binders) -> Binders:
        """The binders of *node*'s solutions, checking every join inside it.

        *outer* is the row an enclosing ``EXISTS`` substitutes in."""
        name = getattr(node, "name", None)
        if name in ("SelectQuery", "AskQuery", "ConstructQuery", "DescribeQuery"):
            return self.walk(node.p, outer) if _get(node, "p") is not None else {}
        if name == "BGP":
            return self._bgp(_get(node, "triples") or [])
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
            self._expression_patterns(_get(node, "expr"), _merge(outer, joined))
            return joined
        if name == "Union":
            return _merge(self.walk(node.p1, outer), self.walk(node.p2, outer))
        if name == "Filter":
            inner = self.walk(node.p, outer)
            self._expression_patterns(_get(node, "expr"), _merge(outer, inner))
            return inner
        if name == "Extend":
            inner = self.walk(node.p, outer)
            expr = _get(node, "expr")
            env = _merge(outer, inner)
            self._expression_patterns(expr, env)
            shapes = _as_computed(self.expression_shapes(expr, env), "a BIND")
            return {**inner, str(node.var): shapes}
        if name == "Graph":
            inner = self.walk(node.p, outer)
            term = _get(node, "term")
            if isinstance(term, Variable):
                graph = {str(term): frozenset({_Shape(_IRI_STORED, example="a named graph")})}
                self._check(graph, inner, "GRAPH")
                return _merge(graph, inner)
            return inner
        if name == "ToMultiSet":
            return self.walk(node.p, outer)
        if name == "values":
            binders = _values(_get(node, "res") or [])
            for var, shapes in binders.items():
                for shape in shapes:
                    if shape.term is not None:
                        self._seen.setdefault(_term_key(var, shape.term), set()).add(shape.term)
            return binders
        if name == "Project":
            inner = self.walk(node.p, outer)
            keep = {str(v) for v in _get(node, "PV") or []}
            return {v: s for v, s in inner.items() if v in keep}
        if name == "AggregateJoin":
            inner = self.walk(node.p, outer)
            env = _merge(outer, inner)
            out: Binders = {}
            for agg in _get(node, "A") or []:
                out[str(agg.res)] = self._aggregate_shapes(agg, env)
                self._comparisons(_get(agg, "vars"), env)
            return out
        if name in ("Group", "OrderBy", "Distinct", "Reduced", "Slice"):
            inner = self.walk(node.p, outer)
            for expr in _expressions_of(node):
                self._expression_patterns(expr, _merge(outer, inner))
            return inner
        # Anything else (SERVICE, which is refused when visited): its children.
        merged: Binders = {}
        for key in ("p", "p1", "p2"):
            child = _get(node, key)
            if getattr(child, "name", None) is not None:
                merged = _merge(merged, self.walk(child, outer))
        return merged

    def _bgp(self, triples: Iterable[tuple[Any, Any, Any]]) -> Binders:
        out: Binders = {}
        # What a zero-length path's constant end binds its variable end to,
        # kept apart so it is checked against the rest of the pattern and
        # against each other (``{ 2 :age? ?o . ?t :sc ?o }``,
        # ``{ 2 :knows? ?o . 2.0 :knows? ?o }``).
        constants: Binders = {}
        for s, p, o in triples:
            if not isinstance(p, (URIRef, Variable)):
                self._check_constant_ends(s, p, o)
            if _can_be_empty(p):
                # A path that can match with no step binds one end to the
                # other: a variable end can be the constant at the other end,
                # and two variable ends any node of the graph, literals
                # included (§18.4; #243).
                for var, const in ((s, o), (o, s)):
                    if isinstance(var, Variable) and isinstance(const, (URIRef, Literal)):
                        bound = {str(var): frozenset({_constant_shape(const)})}
                        self._check(bound, constants, "two zero-length paths")
                        constants = _merge(constants, bound)
                if isinstance(s, Variable) and isinstance(o, Variable):
                    node = frozenset(
                        replace(shape, node=True) if shape.kind == _STORED else shape
                        for shape in self._any_stored(f"any node {_n3(p)} can bind")
                    )
                    out = _merge(out, {str(s): node, str(o): node})
            if isinstance(s, Variable):
                out = _merge(out, {str(s): self._subject_shapes(p)})
            if isinstance(p, Variable):
                out = _merge(out, {str(p): frozenset({_Shape(_IRI_STORED, example="a predicate")})})
            if isinstance(o, Variable):
                out = _merge(out, {str(o): self._object_shapes(p)})
        if constants:
            self._check(constants, out, "a zero-length path")
        return _merge(out, constants)

    def _check_constant_ends(self, s: Any, path: Any, o: Any) -> None:
        """A constant end of a property path, where the step next to it can
        match with no step, meets whatever the path's end can be: in
        ``?s (:sc/^:knows?) 2`` the constant 2 joins ``:sc``'s stored value,
        and in ``2 :knows? 2.0`` the other constant. (Next to a step that
        must match, a constant is the triple-pattern constant this check
        leaves to value comparison, as ``?s :age 30.0``.)"""
        for const, end_name, can_end, shapes in (
            (o, "object", _end_can_be_empty(path, "object"), lambda: self._object_shapes(path)),
            (s, "subject", _end_can_be_empty(path, "subject"), lambda: self._subject_shapes(path)),
        ):
            if not isinstance(const, (URIRef, Literal)) or not can_end:
                continue
            end = shapes()
            other = s if end_name == "object" else o
            if isinstance(other, (URIRef, Literal)) and _can_be_empty(path):
                end |= frozenset({_constant_shape(other)})
            mine = _constant_shape(const)
            for b in end:
                if not _safe(mine, b):
                    _refuse(
                        f"the {end_name} {const.n3()} of {_n3(path)} meets, through a step that can be empty,",
                        mine,
                        b,
                    )

    def _object_shapes(self, predicate: Any) -> frozenset[_Shape]:
        where = f"the value of {_n3(predicate)}"
        if predicate == RDF.type:
            return frozenset({_Shape(_TYPE_STORED)})
        if isinstance(predicate, URIRef):
            if (predicate, RDF.type, OWL.ObjectProperty) in self._ontology:
                return frozenset({_Shape(_IRI_STORED, example=where)})
            geometry = self._geometry_datatype(predicate)
            if geometry is not None:
                return frozenset({_Shape(_STORED, datatype=geometry, example=where)})
            if (predicate, RDF.type, OWL.DatatypeProperty) in self._ontology:
                ranges = {str(r) for r in self._ontology.objects(predicate, RDFS.range)}
                declared: str | None = None
                if len(ranges) == 1 and (
                    next(iter(ranges)).startswith(str(XSD)) or next(iter(ranges)) == _LANG_STRING
                ):
                    # rdf:langString: strings, each with a language tag, so a
                    # number or boolean never equals one, and no string does.
                    declared = _canonical(next(iter(ranges)))
                elif ranges:
                    declared = _MIXED
                if declared is not None:
                    return frozenset({_Shape(_STORED, datatype=declared, example=where)})
            # A property with no declared range, declared or not, holds a value
            # whose term is what the results serialiser renders it as: a string
            # of the IRI shape is an IRI, another string a plain literal, an
            # integral number an xsd:integer (ArangoDB returns 30.0 as 30).
            # The check answers a join on it as /execute would report it
            # (Arthur's decision, 2026-12-01); a declared range is exact.
            return frozenset({_Shape(_STORED_ANY, example=where)})
        if isinstance(predicate, InvPath):
            # In ``?s ^p ?o``, ``?o`` is what ``p``'s subject is.
            return self._subject_shapes(predicate.arg)
        if isinstance(predicate, SequencePath) and predicate.args:
            # The last step's object, or, past steps that can match with no
            # step, an earlier one's (``:knows/:age*`` can end at a person).
            shapes: frozenset[_Shape] = frozenset()
            for part in reversed(predicate.args):
                shapes |= self._object_shapes(part)
                if not _can_be_empty(part):
                    break
            return shapes
        if isinstance(predicate, AlternativePath):
            out: set[_Shape] = set()
            for alt in predicate.args:
                out |= set(self._object_shapes(alt))
            return frozenset(out)
        if isinstance(predicate, MulPath) and predicate.mod in ("*", "?"):
            # A zero-length match binds both ends to the same node, which can be
            # anything either end of a step can be.
            return self._object_shapes(predicate.path) | self._subject_shapes(predicate.path)
        if isinstance(predicate, MulPath):
            return self._object_shapes(predicate.path)
        # A variable predicate, a negated path (whose arms can be inverse), or
        # a path form not listed above: anything stored.
        return self._any_stored(where)

    def _subject_shapes(self, predicate: Any) -> frozenset[_Shape]:
        """What the subject of a triple or path with *predicate* can be."""
        where = f"the subject of {_n3(predicate)}"
        if isinstance(predicate, (URIRef, Variable)):
            return frozenset({_Shape(_IRI_STORED, example=where)})
        if isinstance(predicate, InvPath):
            # In ``?v ^p ?s``, ``?v`` is ``p``'s value: a literal for a datatype property.
            return self._object_shapes(predicate.arg)
        if isinstance(predicate, SequencePath) and predicate.args:
            shapes: frozenset[_Shape] = frozenset()
            for part in predicate.args:
                shapes |= self._subject_shapes(part)
                if not _can_be_empty(part):
                    break
            return shapes
        if isinstance(predicate, AlternativePath):
            out: set[_Shape] = set()
            for alt in predicate.args:
                out |= set(self._subject_shapes(alt))
            return frozenset(out)
        if isinstance(predicate, MulPath):
            step = self._subject_shapes(predicate.path)
            if predicate.mod in ("*", "?"):
                return step | self._object_shapes(predicate.path)
            return step
        return self._any_stored(where)

    # -- joins ---------------------------------------------------------------

    def _check(self, left: Binders, right: Binders, where: str) -> None:
        for var in left.keys() & right.keys():
            for a in left[var]:
                for b in right[var]:
                    self._join(var, a, b, where)

    def _join(self, var: str, a: _Shape, b: _Shape, where: str) -> None:
        """Answer the pair plain, record a ``VALUES`` constant it needs plain
        or boxed (decided in :meth:`plan`), or refuse it."""
        if _safe(a, b):
            for constant, other in ((a, b), (b, a)):
                # A partner whose AQL value can equal the constant's needs it
                # plain. Another constant does not: the two are one term (``_safe``),
                # so share a key and are emitted alike.
                if constant.term is not None and other.term is None and not _never_aql_equal(constant, other):
                    self._plain.setdefault(_term_key(var, constant.term), (constant, other, where))
            return
        if a.term is not None and b.term is not None:
            # Two VALUES constants of different terms whose AQL values can be
            # equal (``VALUES ?a { 30 } VALUES ?a { 30.0 }``): boxing either keeps
            # them apart, if both are terms AQL holds faithfully. One term in
            # two spellings AQL does not compare as one (``Z`` and ``+00:00``
            # on a dateTime) is refused: a box holds the spelling.
            if _UNKNOWN not in (a.kind, b.kind) and _term_key(var, a.term) != _term_key(var, b.term):
                self._apart.append((var, a, b, where))
                return
        for constant, other in ((a, b), (b, a)):
            if constant.term is not None and _never_same_term(constant, other):
                self._box.setdefault(_term_key(var, constant.term), (constant, other, where))
                return
        _refuse(f"?{var} is joined in {where}", a, b)

    def _expression_patterns(self, expr: Any, env: Binders) -> None:
        """Check every ``EXISTS`` pattern inside *expr* against the row it
        substitutes in (§18.6)."""
        for graph in _exists_graphs(expr):
            inner = self.walk(graph, env)
            self._check(env, inner, "EXISTS")
        self._comparisons(expr, env)

    def _comparisons(self, expr: Any, env: Binders) -> None:
        """Record every ``=``, ``!=``, ``IN``, ``NOT IN`` and ``sameTerm`` in
        *expr*, with what each operand can be in *env* (phase 3). An
        ``EXISTS`` pattern's own are recorded when it is walked."""
        if expr is None or isinstance(expr, (Variable, URIRef, Literal)):
            return
        if isinstance(expr, list):
            for item in expr:
                self._comparisons(item, env)
            return
        name = getattr(expr, "name", None)
        if not isinstance(name, str) or name in ("Builtin_EXISTS", "Builtin_NOTEXISTS"):
            return
        if name == "RelationalExpression":
            op, left, right = _get(expr, "op"), _get(expr, "expr"), _get(expr, "other")
            if op in ("=", "!="):
                self._pend((id(expr), None), "equal", left, right, env)
            elif op in ("IN", "NOT IN") and isinstance(right, list):  # ``()`` is rdf:nil
                for index, item in enumerate(right):
                    self._pend((id(expr), index), "member", left, item, env)
        elif name == "Builtin_sameTerm":
            self._pend((id(expr), None), "same", _get(expr, "arg1"), _get(expr, "arg2"), env)
        elif name in ("Builtin_DATATYPE", "Builtin_LANG"):
            # A term function: both operands are its argument.
            self._pend((id(expr), None), name, _get(expr, "arg"), _get(expr, "arg"), env)
        for key, value in expr.items():
            if key != "_vars":
                self._comparisons(value, env)

    def _pend(self, key: tuple[int, int | None], kind: str, left: Any, right: Any, env: Binders) -> None:
        shapes = tuple(
            frozenset({replace(_constant_shape(o), term=o)})
            if isinstance(o, (URIRef, Literal))
            else self.expression_shapes(o, env)
            for o in (left, right)
        )
        self.comparisons.append(PendingComparison(key, kind, (left, right), (shapes[0], shapes[1])))

    # -- expressions ---------------------------------------------------------

    def expression_shapes(self, expr: Any, env: Binders) -> frozenset[_Shape]:
        """The kinds of term *expr* can evaluate to, given the binders in scope.

        Typed only where the emitted AQL provably computes the SPARQL value:
        a variable (a copy of its binders), a constant, ``COALESCE`` of
        those, an identity cast, and ``+`` / ``-`` of one value of no declared
        range with integer constants (W3C ``bind03``, by the 2026-12-01
        decision). Every other expression is of unknown term. Function by
        function the AQL differs from SPARQL in ways that change a join:
        errors (``LCASE(30)``, ``SUBSTR`` with offset 0, a string function on
        an unbound value) are values in AQL; numbers are 64-bit doubles (``4/2``
        is a decimal in SPARQL, ``2**53 + 1``, INF); and several builtins are
        emitted approximately (``STRDT``, ``ENCODE_FOR_URI``, ``DATATYPE``,
        ``isLITERAL``). Four reviews of #245 each found another such function,
        so the check stopped modelling them: joins on computed values beyond
        this list are refused until terms are carried through the join.
        """
        if isinstance(expr, Variable):
            return env.get(str(expr), frozenset())
        if isinstance(expr, URIRef):
            return frozenset({_Shape(_IRI, example=expr.n3())})
        if isinstance(expr, Literal):
            return frozenset({_literal_shape(expr)})
        name = getattr(expr, "name", None)
        if not isinstance(name, str):
            return _unknown("an expression")
        if name == "Builtin_IF":
            return self._if_shapes(expr, env)
        if name == "Builtin_COALESCE":
            # The first argument that is bound, as AQL's NOT_NULL: a copy.
            out: frozenset[_Shape] = frozenset()
            for arg in _as_list(_get(expr, "arg")):
                out |= self.expression_shapes(arg, env)
            return out
        if name in ("AdditiveExpression", "MultiplicativeExpression"):
            ops = list(_get(expr, "op") or [])
            others = list(_get(expr, "other") or [])
            first = _get(expr, "expr")
            operands = [first, *others]
            if any(op == "/" and _is_zero(other) for op, other in zip(ops, others, strict=False)) and all(
                _integer_or_decimal(self.expression_shapes(operand, env)) for operand in operands
            ):
                # ``x / 0`` on integers and decimals is an error in every
                # solution (XPath op:numeric-divide): no value to join, the
                # idiom for an expression that errors (``1/0``).
                return frozenset()
            if name == "AdditiveExpression":
                return self._stored_number_sum(operands, env)
            return _unknown("multiplication or division, computed in AQL as a double")
        if name in ("UnaryMinus", "UnaryPlus"):
            operand = _get(expr, "expr")
            if isinstance(operand, Literal) and _literal_shape(operand).datatype == _INTEGER:
                # ``-1`` parses as UnaryMinus(1): the integer constant -1.
                return frozenset({_literal_shape(operand)})
            return self._stored_number_sum([operand], env)
        if name == "Function":
            iri = str(_get(expr, "iri"))
            if is_geo_function(expr):
                return _computed(str(XSD) + result_datatype(expr), "a geof: function")
            if not iri.startswith(str(XSD)):
                return _unknown(f"the function <{iri}>(...)")
            # Every cast, even to the argument's own type: AQL's TO_NUMBER of
            # an unbound value is 0 (SPARQL: an error), and an integer passes
            # through a double, inexact past 2^53.
            return _unknown(f"the cast <{iri}>(...)")
        return _unknown(f"{_fn(name)}(...)")

    def _if_shapes(self, expr: Any, env: Binders) -> frozenset[_Shape]:
        """``IF(cond, a, b)``, typed where AQL's ``cond ? a : b`` picks the
        branch SPARQL does (§17.4.1.2).

        An error in the condition is an error of the whole ``IF`` in SPARQL,
        where AQL's condition is a boolean and picks a branch. So it is typed
        when the condition cannot error (``BOUND``, ``EXISTS``), as either
        branch; or when the else-branch is itself an error (``1/0``) and the
        condition an ``=`` / ``!=`` whose operands AQL compares exactly (the
        pair test of this check), as the then-branch: a condition that errors
        or is false gives no value either way (#226's erroring columns).
        """
        then = self.expression_shapes(_get(expr, "arg2"), env)
        other = self.expression_shapes(_get(expr, "arg3"), env)
        cond = _get(expr, "arg1")
        if getattr(cond, "name", None) in ("Builtin_BOUND", "Builtin_EXISTS", "Builtin_NOTEXISTS"):
            return then | other
        if not other and getattr(cond, "name", None) == "RelationalExpression" and _get(cond, "op") == "=":
            # ``x = constant`` only: with ``x`` unbound AQL's ``null == c`` is
            # false and SPARQL's is an error, and both then take the erroring
            # else-branch. ``!=`` (``null != c`` is true in AQL) and two
            # variables (``null == null``) are not, nor two stored values,
            # which the pair test does not check.
            left_expr, right_expr = _get(cond, "expr"), _get(cond, "other")
            if isinstance(right_expr, (URIRef, Literal)) or isinstance(left_expr, (URIRef, Literal)):
                left = self.expression_shapes(left_expr, env)
                right = self.expression_shapes(right_expr, env)
                if (
                    left
                    and right
                    and all(_safe(a, b) and not (a.stored and b.stored) for a in left for b in right)
                ):
                    return then
        return _unknown("IF(...), whose condition can be an error SPARQL and AQL treat apart")

    def _stored_number_sum(self, operands: list[Any], env: Binders) -> frozenset[_Shape]:
        """``+`` / ``-`` of one stored value of no declared range with integer
        constants, typed as the service renders the AQL result (the
        2026-12-01 decision; W3C ``bind03``). Anything else is unknown: a
        constant sum can pass 2^53, a declared number's sum is exact only
        below it, and a double's overflows to INF where AQL gives null."""
        per_operand: list[frozenset[_Shape]] = []
        for operand in operands:
            if operand is None:
                continue
            # An operand that is an IRI or a non-numeric literal makes the
            # expression a type error (§17.4), which leaves no value to join.
            numeric = frozenset(s for s in self.expression_shapes(operand, env) if _can_be_numeric(s))
            if not numeric:
                return frozenset()
            per_operand.append(numeric)
        results: set[_Shape] = set()
        for combo in itertools.product(*per_operand):
            results |= _stored_number_result(combo)
        return frozenset(results)

    def _aggregate_shapes(self, agg: Any, env: Binders) -> frozenset[_Shape]:
        name = agg.name
        arg = _get(agg, "vars")
        label = f"{name.removeprefix('Aggregate_').upper()}(...)"
        if name == "Aggregate_Count":
            # An integer, whatever it counts. (AQL's UNIQUE merges values that
            # are different terms, so COUNT(DISTINCT) can count fewer: a wrong
            # count in projection too, an emitter issue, #255.)
            return _computed(_INTEGER, "COUNT(...)")
        if name in ("Aggregate_Min", "Aggregate_Max", "Aggregate_Sample"):
            # One of the values aggregated: a copy, compared exactly. (AQL's
            # MIN / MAX order strings by ICU collation, so they can pick
            # another value than SPARQL: a wrong value in projection too,
            # #83, not a term the join misreads.)
            return _as_computed(self.expression_shapes(arg, env), label)
        # SUM, AVG and GROUP_CONCAT compute in AQL as SPARQL does not.
        return _unknown(label)


# -- term shapes ---------------------------------------------------------------


def _literal_shape(term: Literal) -> _Shape:
    if term.language:
        return _Shape(_LITERAL, _LANG_STRING, example=f"{term.n3()} (language-tagged)")
    datatype = _canonical(str(term.datatype)) if term.datatype is not None else _STRING
    if getattr(term, "ill_typed", False) or not _well_typed(term):
        return _Shape(_UNKNOWN, example=f"the ill-typed literal {term.n3()}")
    if datatype == _INTEGER and not -(2**63) <= int(str(term).strip()) <= 2**63 - 1:
        # ArangoDB holds integers as int64; beyond that a double, inexact.
        return _Shape(_UNKNOWN, example=f"{term.n3()}, beyond the integers AQL holds exactly")
    if (
        datatype in (_DOUBLE, _FLOAT)
        and _finite(str(term))
        and math.copysign(1.0, float(str(term))) < 0
        and float(str(term)) == 0
    ):
        # -0 is a double of its own in SPARQL, and 0 in AQL.
        return _Shape(_UNKNOWN, example=f"{term.n3()}, a negative zero AQL holds as 0")
    if datatype in (_DOUBLE, _FLOAT) and not _finite(str(term)):
        return _Shape(_UNKNOWN, example=f"{term.n3()}, which AQL cannot hold (INF, NaN, out of range)")
    if datatype == _DECIMAL and not _double_exact(str(term)):
        return _Shape(
            _UNKNOWN,
            example=f"{term.n3()}, a decimal AQL compares as the nearest double",
        )
    text = str(term) if datatype in (_STRING, _DATE) else None
    shown = term.n3() if term.datatype is None else f"{term.n3()} ({_short(str(term.datatype))})"
    return _Shape(_LITERAL, datatype, text=text, example=shown)


def _as_computed(shapes: frozenset[_Shape], what: str) -> frozenset[_Shape]:
    """A stored literal of a declared range, carried out of the store by a
    ``BIND``, ``MIN`` / ``MAX`` / ``SAMPLE`` or a ``GROUP BY`` key, as a copy.

    A copy is not a stored binder, so it is checked against stored values of
    another declared range rather than skipped as stored-with-stored. It keeps
    the stored value's lexical form, so it joins the property it came from
    even where the datatype has several lexical forms (a date).

    A copy of a ``VALUES`` cell is no cell: it is emitted as the cell's
    unboxed value (``visitor._value_of``), so it loses the constant that would
    let :meth:`_Walker.plan` box it, and is answered plain or refused (#233).
    """
    return frozenset(
        _Shape(_COPY, s.datatype, example=f"{what} of {s.example}")
        if s.kind == _STORED and s.datatype not in (None, _MIXED)
        else replace(s, term=None)
        for s in shapes
    )


def _column_term(shape: _Shape) -> ColumnTerm | None:
    """The term every value *shape* gives a result column has, if it is one
    literal datatype: a stored literal of one declared range, a copy of one, a
    constant, ``COUNT``. Its datatype is the canonical one, as pyoxigraph
    returns it (``"30"^^xsd:int`` comes back as an ``xsd:integer``). A stored
    ``rdf:langString`` has no tag the store keeps, and a stored value of no
    declared range, an IRI or a value of unknown term none the walk knows:
    ``None``, so the column keeps the serialiser's reading of each value."""
    if shape.kind not in (_LITERAL, _COPY, _STORED) or shape.datatype in (None, _MIXED):
        return None
    if shape.datatype == _LANG_STRING:
        language = getattr(shape.term, "language", None)
        return ColumnTerm(_LANG_STRING, language.lower()) if language else None
    return ColumnTerm(shape.datatype)


def _same_datatype_safe(a: _Shape, b: _Shape) -> bool:
    """Whether two terms of the same datatype compare identically in AQL and SPARQL."""
    datatype = a.datatype
    if datatype != b.datatype or datatype is None:
        return False
    if datatype in _VALUE_COMPARED or datatype in (_ANY_URI, WKT_LITERAL):
        return True
    if datatype == _DATE:
        # An unzoned ``YYYY-MM-DD`` has one canonical lexical form in pyoxigraph;
        # zoned dates (``Z`` vs ``+00:00``) have several and stay refused.
        return any(s.text is not None and bool(_UNZONED_DATE.fullmatch(s.text)) for s in (a, b))
    return False


#: XSD lexical forms (XML Schema 1.1 Part 2), ASCII digits only, no
#: surrounding whitespace: what pyoxigraph accepts as a value of the type.
_LEXICAL_FORM = {
    _INTEGER: re.compile(r"[+-]?[0-9]+"),
    _DECIMAL: re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)"),
    _DOUBLE: re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?|[+-]?INF|NaN"),
    _FLOAT: re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?|[+-]?INF|NaN"),
    _BOOLEAN: re.compile(r"true|false|1|0"),
}
#: Value bounds of the integer types derived from ``xsd:integer``.
_INTEGER_BOUNDS: dict[str, tuple[int | None, int | None]] = {
    str(XSD.long): (-(2**63), 2**63 - 1),
    str(XSD.int): (-(2**31), 2**31 - 1),
    str(XSD.short): (-(2**15), 2**15 - 1),
    str(XSD.byte): (-(2**7), 2**7 - 1),
    str(XSD.unsignedLong): (0, 2**64 - 1),
    str(XSD.unsignedInt): (0, 2**32 - 1),
    str(XSD.unsignedShort): (0, 2**16 - 1),
    str(XSD.unsignedByte): (0, 2**8 - 1),
    str(XSD.nonNegativeInteger): (0, None),
    str(XSD.positiveInteger): (1, None),
    str(XSD.nonPositiveInteger): (None, 0),
    str(XSD.negativeInteger): (None, -1),
}


def _well_typed(term: Literal) -> bool:
    """Whether a numeric or boolean literal's lexical form is one its
    datatype admits. rdflib converts ``"3_0"`` or ``" 30 "`` to 30 without
    marking it ill-typed; such a literal is not the integer 30."""
    if term.datatype is None:
        return True
    declared = str(term.datatype)
    pattern = _LEXICAL_FORM.get(_canonical(declared))
    if pattern is None:
        return True
    lexical = str(term)
    if not pattern.fullmatch(lexical):
        return False
    low, high = _INTEGER_BOUNDS.get(declared, (None, None))
    if low is None and high is None:
        return True
    value = int(lexical)
    return (low is None or value >= low) and (high is None or value <= high)


def _stored_number_result(combo: tuple[_Shape, ...]) -> frozenset[_Shape]:
    """The kind of ``a ± b ± …`` for one kind per operand (see
    :meth:`_Walker._stored_number_sum`)."""

    def untyped(shape: _Shape) -> bool:
        return shape.kind in (_STORED_ANY, _STORED_NUMBER) or (
            shape.kind == _STORED and shape.datatype is None
        )

    stored = [s for s in combo if untyped(s)]
    if len(stored) == 1 and all(untyped(s) or (s.kind == _LITERAL and s.datatype == _INTEGER) for s in combo):
        return frozenset({_Shape(_STORED_NUMBER, example="+ or - on a stored number")})
    return _unknown("arithmetic, computed in AQL as a double")


def _finite(lexical: str) -> bool:
    """Whether a double or float lexical form is a finite double."""
    try:
        return math.isfinite(float(lexical))
    except ValueError:
        return False


def _double_exact(lexical: str) -> bool:
    """Whether a decimal is the value of the double nearest to it, so AQL,
    which holds it as that double, compares it as SPARQL compares the
    decimal (``2.50000000000000001`` is the double 2.5, and would equal 2.5)."""
    try:
        value = decimal.Decimal(lexical)
        return decimal.Decimal(repr(float(value))) == value
    except (decimal.InvalidOperation, ValueError, OverflowError):
        return False


def _refuse(what: str, a: _Shape, b: _Shape) -> None:
    """Raise the refusal for a pair of terms whose AQL values can be equal
    while the terms differ."""
    raise UnsupportedSparqlError(
        f"{what} on {a.describe()} and {b.describe()}: "
        "the translator compares their AQL values, not their RDF terms, "
        'so different terms with the same value (30 and 30.0, "A" and '
        '"A"@en, a string and an IRI) would join as equal. Refused '
        f"until terms are carried through the join ({_ISSUE})."
    )


def _constant_shape(term: Any) -> _Shape:
    """The kind of a constant term."""
    return _literal_shape(term) if isinstance(term, Literal) else _Shape(_IRI, example=term.n3())


def _end_can_be_empty(path: Any, end: str) -> bool:
    """Whether the step of *path* at its *end* (``"subject"`` or
    ``"object"``) can match with no step, so that end can be the node the
    step before (or after) it reaches."""
    if isinstance(path, MulPath):
        return path.mod in ("*", "?") or _end_can_be_empty(path.path, end)
    if isinstance(path, SequencePath) and path.args:
        return _end_can_be_empty(path.args[-1] if end == "object" else path.args[0], end)
    if isinstance(path, AlternativePath):
        return any(_end_can_be_empty(arg, end) for arg in path.args)
    if isinstance(path, InvPath):
        return _end_can_be_empty(path.arg, "subject" if end == "object" else "object")
    return False


def _can_be_empty(path: Any) -> bool:
    """Whether a property path can match with no step (§18.4)."""
    if isinstance(path, MulPath):
        return path.mod in ("*", "?") or _can_be_empty(path.path)
    if isinstance(path, SequencePath):
        return all(_can_be_empty(arg) for arg in path.args)
    if isinstance(path, AlternativePath):
        return any(_can_be_empty(arg) for arg in path.args)
    if isinstance(path, InvPath):
        return _can_be_empty(path.arg)
    return False


def _as_list(value: Any) -> list[Any]:
    """A node value that is one expression or a list of them, as a list."""
    if value is None:
        return []
    return list(value) if isinstance(value, list) else [value]


def _get(node: Any, key: str, default: Any = None) -> Any:
    """*node*'s *key*, or *default*. rdflib's ``CompValue.get(key)`` returns
    the key's own name when it is missing, so it cannot be used for this."""
    try:
        return node[key] if key in node else default
    except TypeError:
        return default


def _can_be_numeric(shape: _Shape) -> bool:
    """Whether a value of *shape* can be an arithmetic operand."""
    if shape.kind in (_IRI, _IRI_STORED, _TYPE_STORED):
        return False
    if shape.kind in (_LITERAL, _COPY):
        return shape.datatype in _NUMERIC
    if shape.kind == _STORED and shape.datatype not in (None, _MIXED):
        return shape.datatype in _NUMERIC
    return True


def _canonical(datatype: str) -> str:
    """*datatype*, with the integer family read as ``xsd:integer``."""
    return _INTEGER if datatype in _INTEGER_FAMILY else datatype


def _integer_or_decimal(shapes: frozenset[_Shape]) -> bool:
    """Whether every value of *shapes* that can be a number is a constant or
    declared integer or decimal (never a double, a float or an untyped one)."""
    return all(
        s.kind in (_LITERAL, _COPY, _STORED) and _canonical(s.datatype or "") in (_INTEGER, _DECIMAL)
        for s in shapes
        if _can_be_numeric(s)
    )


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
            out = _merge(out, {str(var): frozenset({replace(shape, term=term)})})
    return out


def _term_key(var: str, term: Any) -> _Key:
    """*term*, a ``VALUES`` constant of *var*, as one RDF term: its canonical
    datatype (``""`` for an IRI, the integer family as ``xsd:integer``), its
    value, and its language tag lower-cased. pyoxigraph joins ``30.0`` with
    ``30.00``, ``"2.5e0"^^xsd:double`` with ``2.5``, ``"30"^^xsd:int`` with
    ``30``, and ``"A"@en`` with ``"A"@EN``; each pair shares a key."""
    if not isinstance(term, Literal):
        return (var, "", str(term), "")
    if term.language:
        return (var, _LANG_STRING, str(term), term.language.lower())
    datatype = _canonical(str(term.datatype)) if term.datatype is not None else _STRING
    value = term.toPython()
    # A value rdflib does not convert (a datatype it does not know, an
    # ill-typed form) comes back as the Literal: keyed by its lexical form.
    return (var, datatype, str(term) if isinstance(value, Literal) else value, "")


def _never_aql_equal(a: _Shape, b: _Shape) -> bool:
    """Whether a value of *a* and one of *b* can never be equal in AQL, so a
    join between them matches nothing whatever their terms."""
    if not (a.aql_types() & b.aql_types()):
        return True
    pair = {a.kind, b.kind}
    if pair == {_LITERAL, _IRI_STORED}:
        literal = a if a.kind == _LITERAL else b
        # A plain string with no ':' or '/' is no stored identifier's text.
        return literal.text is not None and ":" not in literal.text and "/" not in literal.text
    if pair == {_LITERAL, _STORED}:
        literal, stored = (a, b) if a.kind == _LITERAL else (b, a)
        # A date or time is stored as its lexical form, which has digits: a
        # string without any can equal none of them.
        return (
            literal.datatype == _STRING
            and stored.datatype in _LEXICAL - {_ANY_URI}
            and literal.text is not None
            and not any(c.isdigit() for c in literal.text)
        )
    if pair == {_IRI, _STORED}:
        stored = a if a.kind == _STORED else b
        # A date or time's lexical form starts with a digit or "-"; an IRI
        # starts with its scheme's letter.
        return stored.datatype in _LEXICAL - {_ANY_URI}
    return False


def _never_same_term(constant: _Shape, other: _Shape) -> bool:
    """Whether *constant*, a ``VALUES`` cell, can never be the same RDF term
    as a value of *other*, a stored value or a copy of one, so it can be
    emitted boxed (#233, part 2).

    Against a stored value of no declared range, the term is the one the
    results serialiser renders (decided 2026-12-01): an IRI-shaped string an
    IRI, another string a plain literal, an integral number an
    ``xsd:integer``, another number an ``xsd:double``, a boolean an
    ``xsd:boolean``, an object of GeoJSON's shape a ``geo:geoJSONLiteral``;
    never a decimal, a float, a language-tagged or another typed literal.
    A zero-length path's node (#256), a class read as the store reads it (#206), a property of several ranges, and a computed value
    are not decided here."""
    if constant.kind not in (_LITERAL, _IRI) or other.node:
        return False
    if other.kind == _IRI_STORED:
        return constant.kind == _LITERAL
    if other.kind in (_STORED, _COPY) and other.datatype not in (None, _MIXED):
        # A literal of the declared range. The same datatype is a value
        # comparison ``_safe`` answers, or one AQL cannot make (a zoned date,
        # a language tag the store does not keep): not decided here.
        return constant.kind == _IRI or constant.datatype != other.datatype
    if other.kind == _STORED_ANY or (other.kind == _STORED and other.datatype is None):
        if constant.kind == _IRI:
            return not looks_like_iri(str(constant.term))
        if constant.datatype == _STRING:
            return looks_like_iri(str(constant.term))
        if constant.datatype == _DOUBLE:
            return _integral(constant.term)
        # A stored object may be GeoJSON, which no constant's text equals in AQL.
        return constant.datatype not in (_INTEGER, _BOOLEAN, GEOJSON_LITERAL)
    return False


def _integral(term: Any) -> bool:
    """Whether a numeric constant's value is a whole number."""
    try:
        value = float(str(term))
    except ValueError:
        return False
    return math.isfinite(value) and value == int(value)


def _safe(a: _Shape, b: _Shape) -> bool:
    """Whether equal AQL values on *a* and *b* are always equal RDF terms."""
    if a.stored and b.stored:
        return True  # out of scope: see the module docstring
    if _never_aql_equal(a, b):
        return True  # never equal in AQL either
    if _UNKNOWN in (a.kind, b.kind):
        return False
    pair = {a.kind, b.kind}
    if pair == {_IRI, _STORED} and (a.node or b.node):
        # A documented limit (Arthur's decision, 2026-12-02): an IRI joined to
        # a zero-length path's end is answered although the emitter's node set
        # holds declared literals by AQL value, so a stored string whose text
        # is that IRI's matches it (``VALUES ?s { :z } ?s :knows* ?o`` with a
        # declared ``"http://ex.org/z"``). The node set should keep IRIs and
        # literals apart (#256). Other constants against such a node, a
        # number or a date, are checked as usual.
        return True
    if _TYPE_STORED in pair:
        # On documents ``?s a ?c`` binds the raw type-field value ("Person"),
        # not the class IRI, so no constant or computed term compares by value.
        return False
    if _MIXED in (a.datatype, b.datatype):
        return False
    if _STORED_NUMBER in pair:
        other = b if a.kind == _STORED_NUMBER else a
        # Typed as the stored numbers it was computed from (no declared range).
        if other.kind in (_STORED_ANY, _STORED_NUMBER) or (
            other.kind == _STORED and other.datatype in (None, _INTEGER)
        ):
            # As an integer constant is against such a value (``_FAITHFUL``).
            return True
        return other.kind == _LITERAL and other.datatype in _FAITHFUL
    if _COPY in pair:
        other = b if a.kind == _COPY else a
        copy = a if a.kind == _COPY else b
        if other.kind in (_STORED, _COPY):
            if other.datatype != copy.datatype:
                return False
            # Only a datatype AQL compares by value: a date's lexical forms
            # ("Z" and "+00:00") and a language tag are not in the AQL value.
            # A stored object equals another when their one lexical form does.
            return copy.datatype in JSON_DATATYPES or _same_datatype_safe(copy, other)
        if other.kind == _LITERAL:
            return _same_datatype_safe(other, copy)
        return False
    if pair <= {_IRI, _IRI_STORED}:
        return True
    if pair == {_LITERAL, _IRI_STORED}:
        return False  # a literal is no IRI; ``_never_aql_equal`` kept the strings no identifier has
    if _STORED_ANY in pair:
        other = b if a.kind == _STORED_ANY else a
        # Rendered by its text: a stored string equal to an IRI of the
        # serialiser's IRI shape is that IRI, and one equal to any other
        # plain string is that string.
        if other.kind == _IRI:
            return other.example.startswith("<") and looks_like_iri(other.example[1:-1])
        if other.kind == _LITERAL:
            if other.datatype == _STRING:
                # A computed string is rendered by its text as the stored one
                # is; a constant the user wrote as a literal is no IRI.
                # A constant the user wrote as a literal is no IRI (only
                # constants reach here: a computed string is of unknown term).
                return other.text is not None and not looks_like_iri(other.text)
            if other.datatype == _DOUBLE and other.term is not None:
                # A VALUES double that is no whole number equals only a stored
                # number that is none either, which renders as that xsd:double
                # (pyoxigraph joins doubles by value: "2.5e0" with 2.5).
                return not _integral(other.term)
            return other.datatype in (_INTEGER, _BOOLEAN)
        return False
    if pair == {_LITERAL, _STORED}:
        literal, stored = (a, b) if a.kind == _LITERAL else (b, a)
        if stored.datatype == _MIXED:
            return False
        if stored.datatype is None:
            return literal.datatype in _FAITHFUL
        return _same_datatype_safe(literal, stored)
    if pair == {_LITERAL}:
        return _same_datatype_safe(a, b)
    return False  # an IRI with a literal, stored or not (``_never_aql_equal`` kept a stored date)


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
        value = _get(node, key)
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
