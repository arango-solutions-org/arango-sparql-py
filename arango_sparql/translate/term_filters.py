"""FILTER comparisons and term functions decided on RDF terms (#233 part 2, phase 3).

A FILTER's ``=``, ``!=``, ``IN``, ``NOT IN`` and ``sameTerm`` compare RDF
terms; the emitted AQL compares JSON values, which lose what tells some terms
apart. The term-joins walk (:mod:`.term_joins`) records each such comparison
with the terms its operands can be there; this module decides each one
(:func:`decide_comparisons`, into :attr:`.term_boxes.TermPlan.comparisons`)
and emits it (:func:`emit_comparison`, :func:`emit_same_term`).

``=`` compares values (SPARQL 1.1 §17.3, ``30 = 30.0`` is true), but two
literals of different kinds, or an IRI and a literal, are never equal:
pyoxigraph, the ground truth here, and rdflib give ``false`` for ``=`` and
``true`` for ``!=`` (``"A" = "A"@en``, ``"2000-01-01" = "2000-01-01"^^xsd:date``,
``"http://ex.org/a" = <http://ex.org/a>``). Where every value one operand can
hold is of another kind than every value of the other (:func:`_never_equal`),
the comparison is folded: ``=`` to false, ``!=`` to true, an ``IN`` member
dropped, each still an error where an operand is unbound. A variable that can
hold a boxed ``VALUES`` constant (:mod:`.term_boxes`) is read with its boxes
kept where every box it can hold is never equal to the constant it is compared
with, so the box gives false and the stored values compare by value. Anything
else is compared by AQL value, as before: a column of several kinds
(``{ ?s :name ?x } UNION { ?s :label ?x }`` against ``"A"@en``), a stored
``rdf:langString`` against a tagged constant (the store keeps no tag), two
stored values (#278), a computed value of unknown term.

``sameTerm`` is a join's comparison, so it is decided by the join rules
(:func:`.term_joins._safe`, ``_never_same_term``): compared by AQL value where
equal values are the same term, folded to false where no value of one is ever
the term of the other, and refused (``E_SPARQL_UNSUPPORTED``) where the
translator cannot tell. A boxed constant is compared boxed, so it is the same
term as its own box only.

``DATATYPE(x)`` and ``LANG(x)`` read the AQL value's JSON type, so a declared
decimal was an ``xsd:integer`` and a boxed ``"A"@en`` had no language. Where
every plain value of *x* has one term the walk knows they return it
(:func:`decide_term_functions`, :func:`emit_term_function`), and a box returns
its own datatype and language.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING, Any

from rdflib import Literal, URIRef, Variable

from ..errors import UnsupportedSparqlError
from ..iri_shape import looks_like_iri
from . import three_valued
from .term_boxes import BOX_TAG, Comparison, TermFunction
from .term_joins import (
    _BOOLEAN,
    _COPY,
    _DATE,
    _DATETIME,
    _IRI,
    _IRI_STORED,
    _ISSUE,
    _LANG_STRING,
    _LITERAL,
    _MIXED,
    _NUMERIC,
    _STORED,
    _STORED_ANY,
    _STORED_NUMBER,
    _STRING,
    PendingComparison,
    _column_term,
    _Key,
    _never_aql_equal,
    _never_same_term,
    _safe,
    _Shape,
    _term_key,
)

if TYPE_CHECKING:
    from .visitor import AlgebraVisitor

#: Kinds of value ``=`` compares only within: a value of one is never equal
#: to a value of another (pyoxigraph: ``false``, not an error). A date and a
#: dateTime are left out, as is every other datatype.
_FAMILIES = {
    _STRING: "string",
    _LANG_STRING: "language",
    _BOOLEAN: "boolean",
    _DATE: "date",
    _DATETIME: "dateTime",
}


def decide_comparisons(
    pending: Iterable[PendingComparison], boxed: frozenset[_Key]
) -> dict[tuple[int, int | None], Comparison]:
    """Each FILTER comparison the walk recorded, decided (module docstring).

    *boxed* holds the keys of the ``VALUES`` constants emitted boxed. A
    comparison met twice (a pattern walked in two scopes) is decided for
    every value either can hold."""
    merged: dict[tuple[int, int | None], PendingComparison] = {}
    for item in pending:
        if item.kind in _TERM_FUNCTIONS:
            continue  # :func:`decide_term_functions`
        seen = merged.get(item.key)
        if seen is not None:
            item = PendingComparison(
                item.key,
                item.kind,
                item.operands,
                (seen.shapes[0] | item.shapes[0], seen.shapes[1] | item.shapes[1]),
            )
        merged[item.key] = item
    out: dict[tuple[int, int | None], Comparison] = {}
    members: dict[int, list[PendingComparison]] = {}
    for key, item in merged.items():
        if not all(item.shapes):
            continue  # an operand nothing binds: an error the visitor emits as such
        if item.kind == "member":
            members.setdefault(key[0], []).append(item)
        elif item.kind == "equal":
            decided = _equality(item, boxed)
            if decided is not None:
                out[key] = decided
        else:
            out[key] = _same_term(item, boxed)
    for node, items in members.items():
        out.update(_membership(node, items, boxed))
    return out


#: The term functions decided on terms, by the rdflib node name, and the box
#: element holding each one's answer (``[tag, value, datatype, language]``).
_TERM_FUNCTIONS = {"Builtin_DATATYPE": 2, "Builtin_LANG": 3}


def decide_term_functions(
    pending: Iterable[PendingComparison], boxed: frozenset[_Key]
) -> dict[int, TermFunction]:
    """``DATATYPE(x)`` / ``LANG(x)`` where every plain value of *x* has one
    answer the walk knows: a declared range, a constant, a copy of either,
    ``COUNT`` (one datatype, and its language or none), or an IRI (an error).
    A box carries its own; *x* that can hold one is marked so. Anything else
    reads the AQL value, as before (a stored value of no declared range, a
    stored ``rdf:langString``, whose tag the store does not keep, a column of
    several datatypes, a computed value of unknown term)."""
    shapes: dict[int, tuple[str, Any, frozenset[_Shape]]] = {}
    for item in pending:
        if item.kind in _TERM_FUNCTIONS:
            seen = shapes.get(item.key[0], (item.kind, item.operands[0], frozenset()))[2]
            shapes[item.key[0]] = (item.kind, item.operands[0], seen | item.shapes[0])
    out: dict[int, TermFunction] = {}
    for node, (kind, operand, values) in shapes.items():
        if not values:
            continue  # an argument nothing binds: an error the visitor emits as such
        name = str(operand) if isinstance(operand, Variable) else None
        plain = [s for s in values if not (name and _boxed(name, s, boxed))]
        decided = _term_function(kind, plain)
        if decided is not None or len(plain) < len(values):
            known, value = decided if decided is not None else (False, None)
            out[node] = TermFunction(known, value, boxes=len(plain) < len(values))
    return out


def _term_function(kind: str, plain: list[_Shape]) -> tuple[bool, str | None] | None:
    """``(True, answer)`` for every value of *plain*, or ``None`` if unknown."""
    if not plain or all(s.kind in (_IRI, _IRI_STORED) and not s.node for s in plain):
        return (True, None)  # no plain value, or DATATYPE / LANG of an IRI: an error
    terms = {_column_term(s) for s in plain}
    if None in terms:
        return None
    if kind == "Builtin_DATATYPE":
        return (True, next(iter(terms)).datatype) if len(terms) == 1 else None  # type: ignore[union-attr]
    languages = {t.language for t in terms if t is not None}
    return (True, next(iter(languages))) if len(languages) == 1 else None


def _equality(item: PendingComparison, boxed: frozenset[_Key]) -> Comparison | None:
    left, right = item.shapes
    if all(_never_equal(a, b) for a in left for b in right):
        return Comparison(never=True)
    raw = _raw_reads(item, boxed)
    return Comparison(raw=raw) if raw else None


def _membership(node: int, items: list[PendingComparison], boxed: frozenset[_Key]) -> dict[Any, Comparison]:
    """``x IN (…)``: each constant member never equal to *x* is dropped, and
    *x* is read with its boxes kept where every box is equal to no member left."""
    out: dict[Any, Comparison] = {}
    kept: list[PendingComparison] = []
    for item in items:
        left, right = item.shapes
        if isinstance(item.operands[1], (URIRef, Literal)) and all(
            _never_equal(a, b) for a in left for b in right
        ):
            out[item.key] = Comparison(never=True)
        else:
            kept.append(item)
    if kept and all(isinstance(item.operands[1], (URIRef, Literal)) for item in kept):
        raws = [_raw_reads(item, boxed) for item in kept]
        raw = frozenset.intersection(*raws)
        if raw:
            out[(node, None)] = Comparison(raw=raw)
    return out


def _raw_reads(item: PendingComparison, boxed: frozenset[_Key]) -> frozenset[str]:
    """The variable operand compared with a constant whose every box is never
    equal to it: read with its boxes kept, each box gives false (``=``)."""
    out: set[str] = set()
    for side, other in ((0, 1), (1, 0)):
        var, constant = item.operands[side], item.operands[other]
        if not isinstance(var, Variable) or not isinstance(constant, (URIRef, Literal)):
            continue
        boxes = [s for s in item.shapes[side] if _boxed(str(var), s, boxed)]
        if boxes and all(_never_equal(a, b) for a in boxes for b in item.shapes[other]):
            out.add(str(var))
    return frozenset(out)


def _same_term(item: PendingComparison, boxed: frozenset[_Key]) -> Comparison:
    """``sameTerm(x, y)``: by AQL value, folded to false, or refused."""
    x, y = item.operands
    names = [str(o) if isinstance(o, Variable) else None for o in (x, y)]
    raw = frozenset(
        name
        for name, shapes in zip(names, item.shapes, strict=True)
        if name and any(_boxed(name, s, boxed) for s in shapes)
    )
    # A constant compared with a variable that holds it boxed is bound boxed.
    box: tuple[int, str, str] | None = None
    constant_boxed = [False, False]
    for index, (operand, var) in enumerate(((x, names[1]), (y, names[0]))):
        if var is not None and isinstance(operand, (URIRef, Literal)):
            key = _term_key(var, operand)
            if key in boxed:
                box = (index, key[1], key[3])
                constant_boxed[index] = True

    def is_boxed(index: int, shape: _Shape) -> bool:
        name = names[index]
        return constant_boxed[index] if name is None else _boxed(name, shape, boxed)

    never_all, ok_all = True, True
    culprit: tuple[_Shape, _Shape] | None = None
    for a in item.shapes[0]:
        for b in item.shapes[1]:
            never = _never_same(a, b)
            a_box, b_box = is_boxed(0, a), is_boxed(1, b)
            if a_box and b_box:
                ok = True  # boxes are equal exactly when they are one term
            elif a_box or b_box:
                ok = never  # a box never equals a plain value
            else:
                ok = _safe(a, b) or _never_aql_equal(a, b)
            never_all &= never
            if not ok:
                ok_all = False
                culprit = culprit or (a, b)
    if never_all:
        return Comparison(never=True)
    if ok_all:
        return Comparison(raw=raw, box=box)
    a, b = culprit or (next(iter(item.shapes[0])), next(iter(item.shapes[1])))
    raise UnsupportedSparqlError(
        f"sameTerm({_shown(x)}, {_shown(y)}) compares {a.describe()} with {b.describe()}: "
        "the translator compares their AQL values, which can be equal where the RDF terms "
        'differ (30 and 30.0, "A" and "A"@en, a string and an IRI), and cannot tell which '
        f"here. Refused until terms are carried through the comparison ({_ISSUE})."
    )


def _boxed(var: str, shape: _Shape, boxed: frozenset[_Key]) -> bool:
    return shape.term is not None and _term_key(var, shape.term) in boxed


def _family(shape: _Shape) -> str | None:
    """The one kind of value ``=`` compares *shape*'s values within, if known."""
    if shape.node:
        return None  # a zero-length path's node can be anything in the graph (#243)
    if shape.kind in (_IRI, _IRI_STORED):
        return "iri"
    if shape.kind == _STORED_NUMBER:
        return "numeric"
    if shape.kind in (_LITERAL, _COPY, _STORED) and shape.datatype not in (None, _MIXED):
        if shape.datatype in _NUMERIC:
            return "numeric"
        return _FAMILIES.get(shape.datatype)
    return None


def _untyped(shape: _Shape) -> bool:
    """A stored value of no declared range: its term is what the serialiser
    renders it as (an IRI-shaped string an IRI, another string a plain
    literal, a number or boolean as such; Arthur's decision of 2026-12-01)."""
    return not shape.node and (
        shape.kind == _STORED_ANY or (shape.kind == _STORED and shape.datatype is None)
    )


def _never_equal(a: _Shape, b: _Shape) -> bool:
    """Whether ``=`` is false for every value of *a* and of *b* (both bound)."""
    if a.stored and b.stored:
        return False  # two stored values compare by value (#278)
    family_a, family_b = _family(a), _family(b)
    if family_a and family_b:
        if family_a != family_b:
            return {family_a, family_b} != {"date", "dateTime"}
        if family_a == "language" and a.term is not None and b.term is not None:
            return _term_key("", a.term) != _term_key("", b.term)
        return False
    for untyped, other in ((a, b), (b, a)):
        if not _untyped(untyped):
            continue
        family = _family(other)
        if family in ("language", "date", "dateTime"):
            return True
        if family == "iri" and other.kind == _IRI and other.term is not None:
            # A stored string equal to this IRI's text is an IRI only of the IRI shape.
            return not looks_like_iri(str(other.term))
        if family == "string" and other.text is not None:
            # A stored string equal to this text is an IRI when it has the IRI shape.
            return looks_like_iri(other.text)
    return False


def _never_same(a: _Shape, b: _Shape) -> bool:
    """Whether no value of *a* is ever the same RDF term as a value of *b*."""
    if _never_aql_equal(a, b):
        return True
    if a.term is not None and b.term is not None:
        return _term_key("", a.term) != _term_key("", b.term)
    if (a.term is not None and _never_same_term(a, b)) or (b.term is not None and _never_same_term(b, a)):
        return True
    # An IRI is never a literal of a known datatype.
    families = {_family(a), _family(b)}
    return "iri" in families and None not in families and len(families) == 2


def _shown(operand: Any) -> str:
    # Not ``hasattr``: an rdflib expression node answers any attribute with None.
    return operand.n3() if isinstance(operand, (Variable, URIRef, Literal)) else "an expression"


# -- emission (visitor side) ---------------------------------------------------


def emit_comparison(visitor: AlgebraVisitor, expr: Any) -> str | None:
    """A ``RelationalExpression`` ``=``, ``!=``, ``IN`` or ``NOT IN`` decided
    on terms, or ``None`` to compare AQL values as before."""
    plan = visitor.state.term_plan.comparisons
    op = expr.op
    left_expr = expr.expr
    if op in ("=", "!="):
        decided = plan.get((id(expr), None))
        if decided is None:
            return None
        operands = [left_expr, expr.other]
        if decided.never:
            return _folded(visitor, operands, op == "!=")
        if any(visitor._is_date_valued(o) for o in operands):
            return None  # compared as instants (#123)
        left, right = (_read(visitor, o, decided.raw) for o in operands)
        nullable = (visitor._can_be_null(left_expr), visitor._can_be_null(expr.other))
        return three_valued.compare(visitor.builder, left, "==" if op == "=" else "!=", right, nullable)
    if op in ("IN", "NOT IN") and isinstance(expr.other, list):
        items = list(expr.other)
        dropped = {
            index for index in range(len(items)) if getattr(plan.get((id(expr), index)), "never", False)
        }
        decided = plan.get((id(expr), None))
        if not dropped and decided is None:
            return None
        kept = [item for index, item in enumerate(items) if index not in dropped]
        return three_valued.membership(
            visitor.builder,
            _read(visitor, left_expr, decided.raw if decided else frozenset()),
            [visitor._translate_expr(item) for item in kept],
            op == "NOT IN",
            (visitor._can_be_null(left_expr), [visitor._can_be_null(item) for item in kept]),
        )
    return None


def emit_same_term(visitor: AlgebraVisitor, expr: Any) -> str:
    """``sameTerm(x, y)``, as decided (an error where an operand is unbound is
    the caller's: ``sameTerm`` is a strict builtin, ``visitor._strict_call``)."""
    decided = visitor.state.term_plan.comparisons.get((id(expr), None))
    if decided is None:
        raise UnsupportedSparqlError(
            f"sameTerm is not supported where the translator does not check its operands' terms ({_ISSUE})"
        )
    if decided.never:
        return "false"
    box = decided.box
    sides = [
        _boxed_constant(visitor, o, box)
        if box is not None and i == box[0]
        else _read(visitor, o, decided.raw)
        for i, o in enumerate([expr.arg1, expr.arg2])
    ]
    return f"({sides[0]} == {sides[1]})"


def _boxed_constant(visitor: AlgebraVisitor, constant: Any, box: tuple[int, str, str]) -> str:
    """*constant* bound as the box its variable holds it in (and only so:
    ArangoDB refuses a bind parameter the query does not read)."""
    # Local import: the visitor imports this module (as subselect does).
    from .visitor import _term_to_python

    _, datatype, language = box
    return visitor.builder.bind([BOX_TAG, _term_to_python(constant), datatype, language], hint="term_box")


def emit_term_function(visitor: AlgebraVisitor, expr: Any, fallback: Callable[[], str]) -> str:
    """``DATATYPE(x)`` / ``LANG(x)``: the answer the walk knows for a plain
    value, the box's own for a box, and *fallback* (the AQL value's reading)
    where neither is known. An unbound *x* is the caller's (a strict builtin)."""
    decided = visitor.state.term_plan.term_functions.get(id(expr))
    if decided is None:
        return fallback()
    if not decided.known:
        plain = fallback()
    elif decided.value is None:
        plain = "null"  # of an IRI: an error
    else:
        plain = visitor.builder.bind(decided.value)
    if not decided.boxes:
        return plain
    raw = visitor.state.var_to_expr.get(str(expr.arg))
    if raw is None:
        return plain
    tag = visitor._box_tag()
    # A box's datatype is "" for an IRI, whose datatype and language are errors.
    own = f'({raw}[2] == "" ? null : {raw}[{_TERM_FUNCTIONS[expr.name]}])'
    return f"(IS_ARRAY({raw}) && {raw}[0] == {tag} ? {own} : {plain})"


def _read(visitor: AlgebraVisitor, operand: Any, raw: frozenset[str]) -> str:
    """*operand*'s AQL: for a variable in *raw*, its bound AQL with boxes kept."""
    if isinstance(operand, Variable) and str(operand) in raw:
        mapped = visitor.state.var_to_expr.get(str(operand))
        if mapped is not None:
            return mapped
    return visitor._translate_expr(operand)


def _folded(visitor: AlgebraVisitor, operands: list[Any], value: bool) -> str:
    """*value*, or an error (``null``) where an operand is unbound."""
    nullable = [visitor._translate_expr(o) for o in operands if visitor._can_be_null(o)]
    return three_valued.constant(visitor.builder, value, nullable)
