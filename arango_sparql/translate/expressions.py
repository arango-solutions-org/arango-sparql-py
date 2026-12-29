"""SPARQL expressions (FILTER, BIND, ORDER BY, HAVING) as AQL.

:func:`translate_expr` dispatches one expression node: operators here, builtins
to :mod:`.filter_builtins`, term comparisons to :mod:`.term_filters`. Those call
back through ``AlgebraVisitor._translate_expr`` for their own operands, so the
visitor keeps that method and the small tests they share.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from rdflib import RDF, XSD, Literal, URIRef, Variable

from ..errors import UnsupportedSparqlError
from . import three_valued
from .bind_values import term_to_python
from .date_arithmetic import compare_instants, is_duration_literal
from .expression_errors import certainly_error, unbound_variables
from .filter_builtins import translate_builtin, translate_function
from .term_filters import emit_comparison

if TYPE_CHECKING:
    from .visitor import AlgebraVisitor

# SPARQL → AQL operator map for RelationalExpression. SPARQL uses
# ``=`` / ``!=`` for equality; AQL needs ``==`` / ``!=``.
RELATIONAL_OP_MAP = {
    "=": "==",
    "!=": "!=",
    "<": "<",
    "<=": "<=",
    ">": ">",
    ">=": ">=",
}


_DATE_TYPES = frozenset({str(XSD.date), str(XSD.dateTime)})


def _is_non_date_literal(term: Any) -> bool:
    """A literal the query writes with a type other than xsd:date /
    xsd:dateTime (a plain string, a number): never a date's equal."""
    return isinstance(term, Literal) and str(term.datatype or XSD.string) not in _DATE_TYPES


def translate_expr(visitor: AlgebraVisitor, expr: Any) -> str:
    """Translate a SPARQL Algebra expression node to an AQL expression
    string.

    Returns a parenthesized expression suitable for use in a
    ``FILTER`` clause. Every literal goes through
    :meth:`AqlQueryBuilder.bind` so AQL never sees inlined values.
    Mirrors the legacy ``filter-translator.js``'s
    ``translateFilterExpression`` / ``translateFilterTerm`` /
    ``translateFilterFunction`` switch.
    """
    named = visitor._named_operands.get(id(expr))
    if named is not None:
        # An argument a strict builtin already named (:meth:`_strict_call`).
        return named
    in_scope = visitor.state.var_to_expr.__contains__
    if not isinstance(expr, Variable) and certainly_error(expr, in_scope):
        # Needs the value of a variable nothing binds: an error in every
        # solution, which ``null`` stands for as a whole (#125).
        for unbound in unbound_variables(expr, in_scope):
            _warn_unbound_variable(visitor, unbound)
        return "null"
    # ----- Leaf terms -------------------------------------------------
    if isinstance(expr, Variable):
        mapped = visitor.state.var_to_expr.get(str(expr))
        if mapped is None:
            # SPARQL §17.2.1: a variable referenced in an expression
            # but not bound by the surrounding pattern evaluates to
            # the spec's "error" value, and the SURROUNDING OPERATOR
            # decides what to do with the error:
            #
            #   * ``FILTER(expr)`` — row is excluded (§18.5).
            #   * ``BIND(expr AS ?v)`` — row is kept, ``?v`` is left
            #     unbound on this row (§18.6).
            #   * ``NOT_NULL(a, b, …)`` — skip to the next argument
            #     (§17.4.1.3).
            #   * Most other builtins (DATATYPE, arithmetic, …) —
            #     propagate the error so the enclosing assignment
            #     leaves its target unbound.
            #
            # AQL's ``null`` does NOT propagate as SPARQL's error does
            # (``null != X`` is true, ``null + 1`` is 1, ``CONCAT(null,
            # "x")`` is ``"x"``), so an expression that needs this
            # variable's value is emitted as ``null`` as a whole before
            # it gets here (:mod:`expression_errors`, #125). What
            # reaches this point is read by an error-tolerant operator:
            # ``NOT_NULL(null, x)`` → ``x``, ``BOUND``, ``FILTER null``.
            #
            # A SPARQL typo (``?nove`` vs ``?nova``) presents
            # identically to a deliberate use of an OPTIONAL-bound
            # variable, so we surface a ``W_UNBOUND_VARIABLE_IN_EXPR``
            # warning on the builder. The translation harness and
            # ops UI both render warnings, giving operators the
            # disambiguation a silent ``null`` would deny them.
            # The translation itself does NOT raise — that would
            # block W3C-conformant queries like
            # ``NOT_NULL(?z, -3)`` from translating.
            _warn_unbound_variable(visitor, str(expr))
            return "null"
        return visitor._value_of(str(expr), mapped)
    if isinstance(expr, URIRef):
        return visitor.builder.bind(str(expr), hint="uri")
    if isinstance(expr, Literal):
        return visitor.builder.bind(term_to_python(expr))

    name = getattr(expr, "name", None)
    if name is None:
        raise UnsupportedSparqlError(f"FILTER expression has no .name attribute: {type(expr).__name__}")

    # ----- Boolean composition ---------------------------------------
    if name in ("ConditionalAndExpression", "ConditionalOrExpression"):
        is_and = name == "ConditionalAndExpression"
        operands = [expr.expr, *expr.other]
        # An operand that is certainly an error (it needs an unbound
        # variable's value) decides nothing by itself: ``error && X`` is
        # false when X is, else an error; ``error || X`` is true when X
        # is, else an error (SPARQL 1.1 §17.2). Its AQL ``null`` would
        # make ``null && false`` null (review of #140).
        errors = [o for o in operands if certainly_error(o, in_scope)]
        kept = [o for o in operands if not any(o is e for e in errors)]
        parts = [visitor._translate_expr(o) for o in kept]
        nullable = [visitor._can_be_null(o) for o in kept]
        if any(nullable):
            # An operand null in some rows: SPARQL's rules, with each
            # certain error as a null operand (#238).
            parts += ["null"] * len(errors)
            nullable += [True] * len(errors)
            return three_valued.connective(visitor.builder, parts, nullable, is_and)
        joined = "(" + (" && " if is_and else " || ").join(parts) + ")"
        if not errors:
            return joined
        return f"({joined} ? null : false)" if is_and else f"({joined} ? true : null)"

    # ----- Unary -----------------------------------------------------
    if name == "UnaryNot":
        return three_valued.negate(
            visitor.builder, visitor._translate_expr(expr.expr), visitor._can_be_null(expr.expr)
        )
    if name == "UnaryMinus":
        inner = visitor._translate_expr(expr.expr)
        alias = visitor.builder.fresh_alias(prefix="num")
        # ArangoDB 3.12 rejects ``-@value`` with ERR 1552. The
        # one-row subquery also enforces SPARQL's numeric operand
        # contract instead of allowing AQL to coerce strings.
        return f"(FOR {alias} IN [{inner}] RETURN IS_NUMBER({alias}) ? (0 - {alias}) : null)[0]"
    if name == "UnaryPlus":
        inner = visitor._translate_expr(expr.expr)
        alias = visitor.builder.fresh_alias(prefix="num")
        return f"(FOR {alias} IN [{inner}] RETURN IS_NUMBER({alias}) ? {alias} : null)[0]"

    # ----- Relational ------------------------------------------------
    if name == "RelationalExpression":
        # Decided on the terms its operands can be, where it can be (#233, phase 3).
        decided = emit_comparison(visitor, expr)
        if decided is not None:
            return decided
        op = expr.op
        if op in RELATIONAL_OP_MAP:
            left = visitor._translate_expr(expr.expr)
            right = visitor._translate_expr(expr.other)
            shifted = (visitor._is_date_valued(expr.expr), visitor._is_date_valued(expr.other))
            if any(shifted):
                # ``date ± duration`` is a date in its operand's form: compare
                # instants, not strings (#123).
                return compare_instants(
                    visitor.builder,
                    left,
                    right,
                    RELATIONAL_OP_MAP[op],
                    shifted=shifted,
                    not_a_date=(_is_non_date_literal(expr.expr), _is_non_date_literal(expr.other)),
                )
            return three_valued.compare(
                visitor.builder,
                left,
                RELATIONAL_OP_MAP[op],
                right,
                (visitor._can_be_null(expr.expr), visitor._can_be_null(expr.other)),
            )
        if op in ("IN", "NOT IN"):
            left = visitor._translate_expr(expr.expr)
            # ``other`` for IN/NOT IN is normally a Python list of
            # expressions to test against. BUT rdflib represents an
            # EMPTY list (``?x IN ()`` / ``?x NOT IN ()``) as the
            # ``rdf:nil`` URIRef rather than ``[]`` — and since
            # ``URIRef`` is a ``str`` subclass, naively iterating it
            # would walk the IRI's characters and crash downstream
            # with "FILTER expression has no .name attribute: str"
            # (W3C ``functions/notin01``). Normalise nil → empty
            # list so the membership test degenerates correctly:
            # ``x IN []`` is always false, ``x NOT IN []`` always
            # true — exactly SPARQL 1.1 §17.4.1.9's contract for the
            # empty-set case.
            raw_items = expr.other
            if isinstance(raw_items, URIRef) and raw_items == RDF.nil:
                raw_items = []
            items = [visitor._translate_expr(item) for item in raw_items]
            return three_valued.membership(
                visitor.builder,
                left,
                items,
                op == "NOT IN",
                (visitor._can_be_null(expr.expr), [visitor._can_be_null(item) for item in raw_items]),
            )
        raise UnsupportedSparqlError(f"unsupported relational operator in FILTER: {op!r}")

    # ----- Arithmetic ------------------------------------------------
    if name == "AdditiveExpression":
        return _chain_binary(visitor, expr.expr, expr.op, expr.other)
    if name == "MultiplicativeExpression":
        return _chain_binary(visitor, expr.expr, expr.op, expr.other)

    # ----- SPARQL builtins -------------------------------------------
    # The full Builtin_* dispatch table lives in
    # :mod:`arango_sparql.translate.filter_builtins` so this module
    # stays under the 1500-line modularity cap. Non-builtin
    # expression nodes (relational / arithmetic / unary / boolean
    # composition above) recurse back here.
    if name.startswith("Builtin_"):
        return visitor._strict_call(expr, translate_builtin)

    # ----- Function call (XSD constructor casts, etc.) ---------------
    # rdflib emits a ``Function`` node for IRI-named function calls
    # such as the XSD constructor casts ``xsd:double(?x)`` /
    # ``xsd:integer(?x)`` (SPARQL 1.1 §17.5). Delegated to
    # :mod:`filter_builtins` so this over-cap module doesn't grow.
    if name == "Function":
        return visitor._strict_call(expr, translate_function)

    raise UnsupportedSparqlError(
        f"FILTER expression node {name!r} is not yet supported (see "
        f"references/arango-sparql/src/lib/filter-translator.js for the "
        f"legacy implementation)"
    )


def _chain_binary(visitor: AlgebraVisitor, head: Any, ops: list[str], tail: list[Any]) -> str:
    """Render an AdditiveExpression or MultiplicativeExpression.

    rdflib stores these with ``.expr`` (head), ``.op`` (a list of
    operator strings parallel to ``.other``), and ``.other`` (a list
    of subsequent operands). E.g. ``?a + 1 - 2`` becomes
    ``head=?a, ops=['+', '-'], tail=[1, 2]``.
    """
    pairs = list(zip(ops, tail, strict=True))
    if pairs and pairs[0][0] == "+" and is_duration_literal(head):
        # ``duration + date`` is ``date + duration`` (addition commutes).
        result = visitor._date_shift("+", visitor._translate_expr(pairs[0][1]), head)
        pairs = pairs[1:]
    else:
        result = visitor._translate_expr(head)
    for op, operand in pairs:
        if op in ("+", "-") and is_duration_literal(operand):
            result = visitor._date_shift(op, result, operand)
            continue
        right = visitor._translate_expr(operand)
        left_alias = visitor.builder.fresh_alias(prefix="num")
        right_alias = visitor.builder.fresh_alias(prefix="num")
        result = (
            f"(FOR {left_alias} IN [{result}] "
            f"FOR {right_alias} IN [{right}] "
            f"RETURN IS_NUMBER({left_alias}) && IS_NUMBER({right_alias}) "
            f"? ({left_alias} {op} {right_alias}) : null)[0]"
        )
    return result


def _warn_unbound_variable(visitor: AlgebraVisitor, name: str) -> None:
    """``W_UNBOUND_VARIABLE_IN_EXPR``: *name* is read but never bound."""
    visitor.builder.warn(
        code="W_UNBOUND_VARIABLE_IN_EXPR",
        message=(
            f"variable ?{name} is referenced in an expression "
            f"but never bound by the surrounding pattern; per "
            f"SPARQL §17.2.1 this evaluates to an 'error' value "
            f"(emitted as AQL ``null``, which the surrounding "
            f"FILTER / BIND / COALESCE / arithmetic handles "
            f"per its own null-propagation rules)"
        ),
        variable=name,
    )
