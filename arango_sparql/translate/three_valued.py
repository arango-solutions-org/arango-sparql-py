"""SPARQL's error in comparisons and boolean operators, as AQL ``null`` (#238).

Split out of :mod:`visitor` (over its size cap), as :mod:`filter_builtins` is.

A variable an OPTIONAL, a VALUES ``UNDEF`` or an erroring BIND leaves unbound
in some rows is AQL ``null`` there, and the translator lets ``null`` stand for
SPARQL's error (§17.2). AQL does not treat ``null`` as an error:

- ``null != "x"`` is true, and ``null < 1`` is true (null sorts first);
- ``null == "x"`` is false, so ``!(null == "x")`` is true;
- ``null NOT IN [1]`` is true;
- ``null || false`` is false, so ``!(null || false)`` is true.

In SPARQL each of these is an error, which drops the row in a FILTER and
leaves a BIND's target unbound. So where an operand can be null
(:func:`~arango_sparql.translate.expression_errors.can_be_null`), the
comparison, ``!``, ``IN`` / ``NOT IN``, ``&&`` and ``||`` are emitted with
SPARQL's rules (§17.2, the truth tables for ``&&`` and ``||``):

- a comparison, ``!``, ``IN`` and ``NOT IN`` are ``null`` when an operand is;
- ``A || B`` is true when either is true, else ``null`` when either is
  ``null``, else false; ``A && B`` is false when either is false, else
  ``null`` when either is ``null``, else true.

An operand that cannot be null keeps the plain AQL, so a query that reads no
possibly-unbound value translates as it did.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .builder import AqlQueryBuilder

#: An AQL expression cheap to repeat: a bind parameter, or a variable with
#: attribute accesses (``v2.email``, ``optrow4.f0``, ``doc1.`e-mail```).
_SIMPLE = re.compile(r"@?[A-Za-z_][A-Za-z0-9_]*(?:\.(?:[A-Za-z_][A-Za-z0-9_]*|`[^`]*`))*")


def _named(builder: AqlQueryBuilder, operands: Sequence[str]) -> tuple[list[str], list[str]]:
    """Each operand as a name to read it by, and the ``FOR`` lines naming the
    ones too costly to repeat (each read once, as :func:`.expressions._chain_binary` does)."""
    names: list[str] = []
    loops: list[str] = []
    for operand in operands:
        if _SIMPLE.fullmatch(operand):
            names.append(operand)
        else:
            alias = builder.fresh_alias(prefix="tv")
            loops.append(f"FOR {alias} IN [{operand}]")
            names.append(alias)
    return names, loops


def _wrap(loops: list[str], body: str) -> str:
    if not loops:
        return f"({body})"
    return f"({' '.join(loops)} RETURN {body})[0]"


def _any_null(names: Sequence[str]) -> str:
    return " || ".join(f"{name} == null" for name in names)


def compare(builder: AqlQueryBuilder, left: str, op: str, right: str, nullable: tuple[bool, bool]) -> str:
    """``left op right``, ``null`` when a nullable operand is."""
    if not any(nullable):
        return f"({left} {op} {right})"
    (left_name, right_name), loops = _named(builder, [left, right])
    checked = [name for name, can in zip((left_name, right_name), nullable, strict=True) if can]
    return _wrap(loops, f"{_any_null(checked)} ? null : ({left_name} {op} {right_name})")


def constant(builder: AqlQueryBuilder, value: bool, nullable: Sequence[str]) -> str:
    """*value*, decided before emission, or ``null`` when one of the
    *nullable* operands is: a comparison of an unbound value is an error."""
    literal = "true" if value else "false"
    if not nullable:
        return f"({literal})"
    names, loops = _named(builder, nullable)
    return _wrap(loops, f"{_any_null(names)} ? null : {literal}")


def negate(builder: AqlQueryBuilder, operand: str, nullable: bool) -> str:
    """``!operand``, ``null`` when the operand is."""
    if not nullable:
        return f"!({operand})"
    (name,), loops = _named(builder, [operand])
    return _wrap(loops, f"{name} == null ? null : !({name})")


def membership(
    builder: AqlQueryBuilder,
    left: str,
    items: Sequence[str],
    negated: bool,
    nullable: tuple[bool, Sequence[bool]],
) -> str:
    """``left IN [items]`` (or ``NOT IN``) with SPARQL's rule (§17.4.1.9).

    ``IN`` is true when the value equals a member, else ``null`` when the
    value or a member is, else false; ``NOT IN`` is its negation.
    """
    left_nullable, item_nullable = nullable
    aql_op = "NOT IN" if negated else "IN"
    if not left_nullable and not any(item_nullable):
        return f"({left} {aql_op} [{', '.join(items)}])"
    names, loops = _named(builder, [left, *items])
    left_name, item_names = names[0], names[1:]
    found = f"{left_name} IN [{', '.join(item_names)}]"
    null_items = [name for name, can in zip(item_names, item_nullable, strict=True) if can]
    if null_items:
        hit, miss = ("false", "true") if negated else ("true", "false")
        body = f"{found} ? {hit} : ({_any_null(null_items)} ? null : {miss})"
    else:
        body = f"{left_name} {aql_op} [{', '.join(item_names)}]"
    if left_nullable:
        body = f"{left_name} == null ? null : ({body})"
    return _wrap(loops, body)


def connective(
    builder: AqlQueryBuilder, operands: Sequence[str], nullable: Sequence[bool], is_and: bool
) -> str:
    """``A && B && …`` or ``A || B || …`` with SPARQL's error rules."""
    joiner = " && " if is_and else " || "
    if not any(nullable):
        return "(" + joiner.join(operands) + ")"
    names, loops = _named(builder, operands)
    null_names = [name for name, can in zip(names, nullable, strict=True) if can]
    if is_and:
        # Decided by any operand that is false (and not null, which ! reads as false).
        decided = " || ".join(
            f"({name} != null && !({name}))" if can else f"!({name})"
            for name, can in zip(names, nullable, strict=True)
        )
        body = f"{decided} ? false : ({_any_null(null_names)} ? null : true)"
    else:
        # A condition reads ``null`` as false, so a null operand decides nothing here.
        body = f"({' || '.join(names)}) ? true : ({_any_null(null_names)} ? null : false)"
    return _wrap(loops, body)


#: Builtins that read a missing value without an error (§17.4.1): BOUND,
#: COALESCE, IF (its condition is guarded where it is translated) and EXISTS.
#: Every other builtin and every XSD cast is an error when an argument is.
NOT_STRICT = frozenset(
    {"Builtin_BOUND", "Builtin_COALESCE", "Builtin_IF", "Builtin_EXISTS", "Builtin_NOTEXISTS"}
)


def strict_call(
    builder: AqlQueryBuilder,
    nullable: Sequence[str],
    emit: Callable[[dict[int, str]], str],
    nodes: Sequence[object],
) -> str:
    """A builtin call that is ``null`` when one of its *nullable* arguments is.

    AQL reads ``null`` as a value in most functions (``LOWER(null)`` is
    ``""``, ``LENGTH(null)`` 0, ``TO_NUMBER(null)`` 0); SPARQL's builtin is an
    error, which leaves a BIND unbound (#255). *nullable* are the arguments'
    AQL, *nodes* their algebra nodes. An argument too costly to repeat is
    named once with ``FOR``; *emit* translates the call with each node read as
    the name given for it (a map from ``id(node)``).
    """
    names, loops = _named(builder, nullable)
    body = emit({id(node): name for node, name in zip(nodes, names, strict=True)})
    return _wrap(loops, f"{_any_null(names)} ? null : {body}")
