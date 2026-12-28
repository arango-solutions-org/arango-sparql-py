"""Joining a variable that an earlier part of the query can leave unbound.

SPARQL 1.1 §18.3: two solutions are compatible when no variable is bound to
different terms in both, so an unbound variable joins anything and takes the
other side's value. In AQL a plain ``==`` against its null matches nothing
(:func:`emit_unbound_join`). Every emitter that binds a variable a second time
goes through :func:`join_maybe_unbound`.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from rdflib import Variable

from ..errors import AqlEmitError
from .aql_text import attribute_ref, subject_matches
from .builder import AqlQueryBuilder

if TYPE_CHECKING:
    from .visitor import AlgebraVisitor


def subject_equals(value: str) -> Callable[[str], str]:
    """The identity join of a document alias to *value* (:func:`.aql_text.subject_matches`)."""
    return lambda alias: subject_matches(alias, value)


def column_equals(column: str, value: str) -> Callable[[str], str]:
    """``<alias>.<column> == value``, for a triples-table row."""
    return lambda alias: f"{attribute_ref(alias, column)} == {value}"


def join_maybe_unbound(
    visitor: AlgebraVisitor,
    name: str,
    existing: str,
    new_expr: str,
    match: str | Callable[[str], str],
    *,
    alias: str | None = None,
    attribute: bool = False,
) -> bool:
    """Join *name*, which an earlier OPTIONAL can leave unbound, to *new_expr*.

    An unbound variable is compatible with any value (SPARQL 1.1 §18.3):
    the row joins where *existing* is null and otherwise must pass
    ``match(alias)``, the ordinary equality join; the variable then reads
    *new_expr*, which equals *existing* wherever that was bound. ``False``,
    with nothing emitted, when the variable is certainly bound, so the
    caller's usual equality FILTER (and its index) applies (#193; the
    triples-table subject in #190, VALUES ``UNDEF`` in 4184932).
    """
    if name not in visitor.state.maybe_unbound:
        return False
    emit_unbound_join(visitor, existing, match, alias=alias, attribute=attribute)
    visitor.state.var_to_expr[name] = new_expr
    visitor.state.maybe_unbound.discard(name)
    return True


def emit_unbound_join(
    visitor: AlgebraVisitor,
    existing: str,
    match: str | Callable[[str], str],
    *,
    alias: str | None = None,
    builder: AqlQueryBuilder | None = None,
    attribute: bool = False,
) -> None:
    """Emit the compatible join of a value that can be null: the one
    place the triple emitters write it. (A VALUES or sub-select column
    joined to the outer scope, where either side can be null, has its
    own two-sided form in ``subselect._bind_outer_scope``.)

    Where *alias* is a plain collection scan the scan itself is split
    (:meth:`AqlQueryBuilder.split_scan_on_value`), so a bound value keeps
    its ``_uri`` / primary index lookup and only a null one scans. Where
    it is not (a traversal vertex, an attribute value, no alias), the join
    is the FILTER ``(existing == null || match)``, which costs no index.
    """
    target = builder if builder is not None else visitor.builder
    if (
        alias is not None
        and callable(match)
        and target.split_scan_on_value(
            alias,
            existing,
            match,
            attribute=attribute,
            structural_fields=visitor.resolver.structural_fields() if attribute else frozenset(),
        )
    ):
        return
    if callable(match):
        if alias is None:
            raise AqlEmitError("a document match needs the alias it tests")
        match = match(alias)
    target.filter_raw(f"({existing} == null || {match})")


def value_match_expr(visitor: AlgebraVisitor, attr_path: str, value_expr: str, *, fan_out: bool) -> str:
    """Equality between an attribute read and a value expression.

    Plain ``==`` normally. When the attribute fans out
    (:meth:`SchemaResolver.fans_out`: every attribute under
    ``fan_out_list_values``, else one declared multi-valued), a
    list-valued attribute represents multiple triples, so the
    match is a membership test over ``FLATTEN([attr])`` — which
    is ``[v1, v2, …]`` for a list attribute and ``[scalar]`` for
    a scalar, so one ``IN`` covers both cases (verified against a
    live ArangoDB). ``FLATTEN`` (vs. an ``IS_LIST`` ternary) keeps
    the emission free of the conditional the fan-out FOR also
    avoids."""
    if fan_out:
        return f"{value_expr} IN FLATTEN([{attr_path}])"
    return f"{attr_path} == {value_expr}"


def fan_out_source(visitor: AlgebraVisitor, attr_path: str) -> str:
    """The list a fan-out FOR iterates for *attr_path*:
    ``FLATTEN([attr])`` — the attribute's elements when it is a
    list, or a one-element ``[scalar]`` otherwise."""
    return f"FLATTEN([{attr_path}])"


def record_var_expr(visitor: AlgebraVisitor, var: Variable, expr: str) -> None:
    # First binding wins, matching legacy semantics: a variable that
    # appears in two triples gets its first-seen expression and any
    # later occurrence is enforced via FILTER (handled when we wire
    # multi-triple BGP joins).
    visitor.state.var_to_expr.setdefault(str(var), expr)
