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
class TermPlan:
    """The constants a query's VALUES rows carry boxed, from
    :func:`~arango_sparql.translate.term_joins.check_term_joins`."""

    boxed: Mapping[tuple[str, Any], tuple[str, str]] = field(default_factory=dict)
    """``(variable name, rdflib term)`` → ``(datatype IRI, language)`` of each
    boxed constant. The datatype is ``""`` for an IRI."""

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


def unbox(expr: str, tag: Callable[[], str]) -> str:
    """The AQL value of *expr*: the value a box holds, or *expr* itself.

    *tag* returns the bind placeholder holding :data:`BOX_TAG`; it is called
    only once, so a caller can mint the bind lazily."""
    placeholder = tag()
    return f"(IS_ARRAY({expr}) && {expr}[0] == {placeholder} ? {expr}[1] : {expr})"
