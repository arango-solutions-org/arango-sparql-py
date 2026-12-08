"""Constants carried as RDF terms where their AQL value would join wrongly.

SPARQL joins compare RDF terms; the emitted AQL compares JSON values, which
lose what tells some terms apart (``30`` and ``30.0``, ``"A"`` and ``"A"@en``,
a string and an IRI; issue #233). No stored value carries a datatype or a
language, so a stored value's term follows from the mapping, and a
constant's term is known before emission
(``docs/architecture/proposals/term-joins-part-2.md``).

:func:`~arango_sparql.translate.term_joins.check_term_joins` decides which
constants no stored value of their variable can equal as a term, and returns
them as a :class:`TermPlan`. Each such constant is emitted *boxed*::

    ["\\u0000t", <AQL value>, "<datatype IRI>", "<language>"]

An AQL array never equals a number, string or boolean, so a boxed constant
fails every join comparison against a stored value, wherever the translator
compares the variable, with no change to the code that emits the joins. Two
boxes are equal exactly when they are the same term: the box holds the
canonical value and datatype, and a lower-cased language tag, as pyoxigraph
joins ``30.0`` with ``30.00`` and ``"A"@en`` with ``"A"@EN``. The datatype is
``""`` for an IRI. Stored values stay plain, so their reads keep their
indexes.

Where a variable that can hold a box is read as a value (an expression, the
query's result), it is unboxed to its AQL value (:func:`unbox`).

The same walk tells, for each result column, the term its values have where
every binder of the column gives one datatype (a declared range, a constant,
a copy of either, ``COUNT``): :meth:`TermPlan.column_terms`, as a
:class:`ColumnTerm` (phase 2). ``translate()`` returns them as its ``terms``
map, and ``/sparql`` renders values with them, and a box as its own term
(:func:`as_box`), instead of guessing from the JSON value.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

#: The first element of a boxed term. Stored data is JSON a loader wrote, so a
#: stored array that starts with a NUL-led string is not expected; a box differs
#: from a stored array of any other shape in any case.
BOX_TAG = "\u0000t"


@dataclass(frozen=True)
class ColumnTerm:
    """The RDF term kind of every value of a result column: a literal of
    *datatype*, with *language* (lower-cased) for ``rdf:langString``."""

    datatype: str
    language: str = ""

    def as_json(self) -> dict[str, str]:
        """The column's entry in ``translate()``'s ``terms`` map."""
        return {"datatype": self.datatype, **({"language": self.language} if self.language else {})}


@dataclass(frozen=True)
class Comparison:
    """How one FILTER comparison is emitted (#233 part 2, phase 3), decided by
    :func:`~arango_sparql.translate.term_filters.decide_comparisons` from the
    terms its operands can be. A comparison with no entry compares AQL values,
    as before."""

    never: bool = False
    """No value of one operand is ever equal to one of the other (``=``), or
    the same term (``sameTerm``): ``=`` is false and ``!=`` true, an ``IN``
    member matches nothing, wherever both operands are bound."""

    raw: frozenset[str] = frozenset()
    """Variables read with their boxes kept rather than unboxed: a box then
    equals only the same box, never a plain value."""

    box: tuple[int, str, str] | None = None
    """For ``sameTerm`` with a constant operand: ``(operand index, datatype
    IRI, language)``, to bind the constant as the box its variable holds it in."""


@dataclass(frozen=True)
class TermFunction:
    """``DATATYPE(x)`` or ``LANG(x)`` where the walk knows *x*'s term (phase 3),
    decided by :func:`~arango_sparql.translate.term_filters.decide_comparisons`."""

    known: bool
    """Every plain (unboxed) value of *x* has :attr:`value` as its answer."""
    value: str | None = None
    """The datatype IRI or language tag; ``None`` for an error (*x* is an IRI)."""
    boxes: bool = False
    """*x* can hold a box, which carries its own datatype and language."""


@dataclass(frozen=True)
class TermPlan:
    """The constants a query's VALUES rows carry boxed, from
    :func:`~arango_sparql.translate.term_joins.check_term_joins`."""

    boxed: Mapping[tuple[str, Any], tuple[str, str]] = field(default_factory=dict)
    """``(variable name, rdflib term)`` → ``(datatype IRI, language)`` of each
    boxed constant. The datatype is ``""`` for an IRI."""

    columns: Mapping[str, frozenset[tuple[ColumnTerm | None, bool]]] = field(default_factory=dict)
    """Each variable of the query's result → what each of its binders gives
    it: ``(term, boxed)``, the term ``None`` where it is not one literal
    datatype (an IRI, a stored value of no declared range, a computed value of
    unknown term), and *boxed* for a ``VALUES`` constant this plan boxes."""

    comparisons: Mapping[tuple[int, int | None], Comparison] = field(default_factory=dict)
    """FILTER comparisons decided on terms (phase 3), by ``(id(node), item)``:
    the rdflib ``RelationalExpression`` or ``Builtin_sameTerm`` node, and the
    index of an ``IN`` / ``NOT IN`` member (``None`` for the node itself).
    Keyed by identity because the visitor translates the very nodes the walk
    read (``translate`` passes one parsed algebra to both)."""

    term_functions: Mapping[int, TermFunction] = field(default_factory=dict)
    """``DATATYPE`` / ``LANG`` nodes decided on terms, by ``id(node)``."""

    def column_terms(self, *, boxes_kept: bool = False) -> dict[str, ColumnTerm]:
        """The term of every value of each result column that has one.

        With *boxes_kept* the rows keep their boxes (``/sparql``, which decodes
        each box as its own term), so a boxed constant does not count against
        its column; otherwise its value is one more value of the column."""
        out: dict[str, ColumnTerm] = {}
        for var, binders in self.columns.items():
            terms = {term for term, boxed in binders if not (boxed and boxes_kept)}
            if len(terms) == 1:
                (term,) = terms
                if term is not None:
                    out[var] = term
        return out

    @property
    def boxed_vars(self) -> frozenset[str]:
        """The variables that can hold a box, so are unboxed where read as values."""
        return frozenset(var for var, _ in self.boxed)

    def box(self, var: str, term: Any, value: Any) -> Any:
        """*value* (the constant's AQL value), boxed if the plan boxes *term*
        as a value of *var*; *value* unchanged otherwise."""
        kind = self.boxed.get((var, term))
        if kind is None:
            return value
        datatype, language = kind
        return [BOX_TAG, value, datatype, language]


def as_box(value: Any) -> tuple[Any, str, str] | None:
    """``(AQL value, datatype IRI, language)`` of a boxed term, or ``None``
    when *value* is not a box. The datatype is ``""`` for an IRI."""
    if (
        isinstance(value, list)
        and len(value) == 4
        and value[0] == BOX_TAG
        and isinstance(value[2], str)
        and isinstance(value[3], str)
    ):
        return value[1], value[2], value[3]
    return None


def unbox(expr: str, tag: Callable[[], str]) -> str:
    """The AQL value of *expr*: the value a box holds, or *expr* itself.

    *tag* returns the bind placeholder holding :data:`BOX_TAG`; it is called
    only once, so a caller can mint the bind lazily."""
    placeholder = tag()
    return f"(IS_ARRAY({expr}) && {expr}[0] == {placeholder} ? {expr}[1] : {expr})"
