"""GROUP BY and the aggregate functions (SPARQL 1.1 §11, §18.5).

:func:`emit_aggregate_join` closes the pattern's rows with one COLLECT. What an
aggregate does with an unbound argument depends on the function (§18.5.1), so
each argument is classified before it is aggregated.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from rdflib import Variable

from ..errors import UnsupportedSparqlError
from .aql_text import subject_ref
from .bind_values import term_to_python
from .date_arithmetic import instant
from .expression_errors import can_be_null

if TYPE_CHECKING:
    from .visitor import AlgebraVisitor

# rdflib ``Aggregate_<Name>`` → AQL aggregate function. rdflib
# synthesises a Sample for every GROUP BY variable the query projects
# (the SPARQL spec's "any value within the group, since they're all
# equal anyway"); those become COLLECT key aliases instead
# (``_is_group_key_sample``). A SAMPLE the query writes over anything
# else is a real aggregate: AQL's MAX returns one of the group's values
# and skips null, as SPARQL's Sample skips an unbound value (#58).
# The class names rdflib uses (e.g. ``Aggregate_Count``) — note no
# trailing underscore, despite ``pprintAlgebra`` rendering them as
# ``Aggregate_Count_{...}`` (the ``_{`` is a separator before the
# attribute-dict repr, not part of the name).
SPARQL_AGG_TO_AQL = {
    "Aggregate_Count": "COUNT",
    "Aggregate_Sum": "SUM",
    "Aggregate_Avg": "AVG",
    "Aggregate_Min": "MIN",
    "Aggregate_Max": "MAX",
    "Aggregate_GroupConcat": "CONCAT_SEPARATOR",
    "Aggregate_Sample": "MAX",
}


def emit_aggregate_join(visitor: AlgebraVisitor, node: Any) -> Any:
    group = node.p
    if getattr(group, "name", None) != "Group":
        # rdflib always wraps an AggregateJoin in a Group (even
        # ungrouped queries get ``Group(expr=None)``); a different
        # inner node would mean a SPARQL shape we haven't seen.
        raise UnsupportedSparqlError(f"AggregateJoin inner is {group.name!r}, expected 'Group'")

    # Visit the BGP / OPTIONAL / FILTER chain so every variable the
    # aggregates and group keys reference is bound in var_to_expr.
    visitor.visit(group.p)
    # The pre-COLLECT scope, for aggregate arguments. Only variables bound
    # before the COLLECT are visible inside ``AGGREGATE`` — a COLLECT key
    # alias there is ArangoDB ERR 1512 ("use of unknown variable … in
    # AGGREGATE expression") — but the samples pass below rebinds each
    # GROUP BY variable to its key alias for the projection.
    pattern_scope = dict(visitor.state.var_to_expr)
    group_exprs = list(getattr(group, "expr", None) or [])
    group_vars = {str(v) for v in group_exprs if isinstance(v, Variable)}
    # Every GROUP BY term is a COLLECT key, projected or not. rdflib only
    # synthesises a Sample for the variables the query projects, so keys
    # taken from the Samples alone dropped the rest: ``GROUP BY ?title
    # ?forum`` projecting only ?title merged forums that share a title
    # (LDBC IC5), and ``GROUP BY STR(?t)`` grouped nothing. Translate the
    # terms the Samples will not cover now, in the pre-COLLECT scope.
    projected_keys = {str(a.vars) for a in node.A if _is_group_key_sample(a, group_vars)}
    # A GROUP BY variable the pattern never binds is unbound on every row,
    # so it is one constant key (``GROUP BY ?typo ?name`` groups by ?name).
    # Only rdflib's own in-scope set may say so: a variable the visitor
    # failed to bind is still refused, never read as null.
    pattern_vars = getattr(group.p, "_vars", None)

    def group_key_expr(var: str) -> str:
        attr_expr = pattern_scope.get(var)
        if attr_expr is not None:
            return attr_expr
        if pattern_vars is not None and var not in {str(v) for v in pattern_vars}:
            return "null"
        raise UnsupportedSparqlError(f"GROUP BY references unbound variable ?{var}")

    extra_keys: list[tuple[str | None, str]] = []  # (variable or None for an expression, AQL)
    for term in group_exprs:
        if isinstance(term, Variable):
            if str(term) in projected_keys or any(v == str(term) for v, _ in extra_keys):
                continue
            extra_keys.append((str(term), group_key_expr(str(term))))
        else:
            extra_keys.append((None, visitor._translate_expr(term)))

    # Pre-allocate the COLLECT-key aliases for every Aggregate_Sample_
    # (one per GROUP BY variable), and rebind each GROUP BY variable to
    # its key alias — what the projection, HAVING and ORDER BY read after
    # the COLLECT. Aggregate *arguments* read ``pattern_scope`` instead:
    # ``COUNT(?d)`` over a grouping variable ``?d`` must count ``doc.d``,
    # since the key alias is not visible inside AGGREGATE.
    keys: list[tuple[str, str]] = []  # (alias, expression) for COLLECT
    sample_remap: dict[str, str] = {}  # __agg_N__ for samples → key alias
    key_alias_by_var: dict[str, str] = {}
    for agg in node.A:
        if not _is_group_key_sample(agg, group_vars):
            continue
        sparql_var = str(agg.vars)
        # One COLLECT key per GROUP BY variable. A second Sample of it (a
        # ``SAMPLE(?d)`` the query writes beside the projected ``?d``)
        # reuses the key; it used to read the first key's alias as its
        # expression (``grp3 = grp2``), which a COLLECT key cannot see.
        key_alias = key_alias_by_var.get(sparql_var)
        if key_alias is None:
            key_alias = visitor.builder.fresh_alias(prefix="grp")
            keys.append((key_alias, group_key_expr(sparql_var)))
            key_alias_by_var[sparql_var] = key_alias
        sample_remap[str(agg.res)] = key_alias
        if sparql_var in visitor.state.date_shift_vars:
            visitor.state.date_shift_vars.add(str(agg.res))
        # Also rebind the user-facing var: post-COLLECT it must
        # reference the COLLECT key alias, not the (now out-of-scope)
        # FOR alias's attribute.
        visitor.state.var_to_expr[sparql_var] = key_alias
        visitor.state.var_to_expr[str(agg.res)] = key_alias
    for sparql_var_or_none, attr_expr in extra_keys:
        key_alias = visitor.builder.fresh_alias(prefix="grp")
        keys.append((key_alias, attr_expr))
        if sparql_var_or_none is not None:
            # Unprojected, but HAVING and ORDER BY may still read it.
            visitor.state.var_to_expr[sparql_var_or_none] = key_alias

    # Real aggregates: everything but the group-key Samples.
    aggregates: list[tuple[str, str]] = []  # (alias, "AGG(expr)")
    null_counts: dict[str, str] = {}  # argument expression → alias counting its nulls
    row_count: list[str] = []  # the one COUNT(1) alias, once an ungrouped SUM / AVG needs it
    count_into: str | None = None
    non_sample_aggs = [a for a in node.A if not _is_group_key_sample(a, group_vars)]

    # Fast-path: a single non-DISTINCT COUNT collapses to the AQL idiom
    # ``WITH COUNT INTO <c>``. That counts rows, while SPARQL's COUNT
    # counts the rows where its argument has a value (§18.5.1.2) and an
    # unbound variable is null here (issue #46), so the idiom stands in
    # only when every row binds the argument (:func:`_counts_every_row`).
    is_count_shorthand = (
        len(non_sample_aggs) == 1
        and non_sample_aggs[0].name == "Aggregate_Count"
        and non_sample_aggs[0].distinct != "DISTINCT"
        and _counts_every_row(visitor, non_sample_aggs[0], pattern_scope)
    )

    for agg in non_sample_aggs:
        agg_var = str(agg.res)
        distinct = agg.distinct == "DISTINCT"
        agg_alias = visitor.builder.fresh_alias(prefix="agg")
        if agg.name in ("Aggregate_Min", "Aggregate_Max", "Aggregate_Sample") and visitor._is_date_valued(
            agg.vars
        ):
            # One of the shifted dates itself, so it compares as they do (#337).
            visitor.state.date_shift_vars.add(agg_var)

        if is_count_shorthand:
            count_into = agg_alias
            visitor.state.var_to_expr[agg_var] = agg_alias
            continue

        aql_func = SPARQL_AGG_TO_AQL.get(agg.name)
        if aql_func is None:
            raise UnsupportedSparqlError(f"SPARQL aggregate {agg.name!r} is not yet supported")

        if agg.name == "Aggregate_Count":
            if distinct and agg.vars == "*":
                # Counting distinct *solutions* needs every in-scope
                # variable as one value; ``COUNT_DISTINCT(1)`` (what this
                # used to emit) is 1 whatever the data. Refuse until it is
                # built and cross-validated.
                raise UnsupportedSparqlError(
                    "COUNT(DISTINCT *) is not supported yet; count DISTINCT over named variables"
                )
            # A variable the pattern never binds is unbound in every
            # solution, so it counts nothing: ``null`` below.
            arg_expr = _aggregate_arg_expr(visitor, agg, pattern_scope, unbound="null", unbox=False)
            # AQL's COUNT and COUNT_DISTINCT both count null, and an
            # unbound variable is null here (issue #46), so count only
            # the rows where the argument has a value — except where
            # every row has one, and the cheaper COUNT is the same.
            if distinct:
                # UNIQUE keeps null as one of the values; it is dropped
                # where the count is read (projection / HAVING / ORDER
                # BY), as GROUP_CONCAT applies its separator below.
                aggregates.append((agg_alias, f"UNIQUE({arg_expr})"))
                visitor.state.var_to_expr[agg_var] = f"LENGTH(REMOVE_VALUE({agg_alias}, null))"
                continue
            if _counts_every_row(visitor, agg, pattern_scope):
                aggregates.append((agg_alias, f"COUNT({arg_expr})"))
            else:
                aggregates.append((agg_alias, f"SUM({arg_expr} != null ? 1 : 0)"))
                if not keys:
                    # Ungrouped over no rows, SUM is null and the
                    # SPARQL count is 0.
                    visitor.state.var_to_expr[agg_var] = f"NOT_NULL({agg_alias}, 0)"
                    continue
        elif agg.name == "Aggregate_GroupConcat":
            # SPARQL GROUP_CONCAT defaults to a single-space
            # separator; the user can override via ``SEPARATOR=…``,
            # which rdflib stores as an rdflib ``Literal`` on
            # ``agg.separator``. Push the separator through
            # ``term_to_python`` so it goes into the bind-vars
            # dict as a plain string (rdflib Literals don't
            # JSON-encode cleanly).
            #
            # ``CONCAT_SEPARATOR`` is NOT a legal ``COLLECT
            # AGGREGATE`` function (ArangoDB ERR 1574 "invalid
            # aggregate expression" at runtime) — the AGGREGATE
            # clause accepts only the fixed builtin set. So we
            # aggregate the group's values with ``PUSH`` (``UNIQUE``
            # under DISTINCT) and apply CONCAT_SEPARATOR wherever
            # the aggregate variable is *read* (projection / HAVING),
            # via the var_to_expr rebinding below.
            # ``CompValue.get`` is not ``dict.get``: its second
            # positional argument controls variable substitution. Calling
            # ``agg.get("separator", " ")`` therefore returned the key
            # name ``"separator"`` when the clause omitted SEPARATOR.
            if (
                distinct
                and isinstance(agg.vars, Variable)
                and str(agg.vars) in visitor.state.term_plan.boxed_vars
            ):
                # De-duplicating boxes keeps 30 and 30.0 apart, as SPARQL
                # does, but their AQL strings are one text; how a term is
                # written is #233's other half.
                raise UnsupportedSparqlError(
                    f"GROUP_CONCAT(DISTINCT ?{agg.vars}) over constants carried as RDF terms "
                    "is not supported yet: AQL writes some distinct terms as one string "
                    "(arango-solutions-org/arango-sparql-py#233)"
                )
            arg_expr = _aggregate_arg_expr(visitor, agg, pattern_scope)
            raw_sep = getattr(agg, "separator", None)
            separator = term_to_python(raw_sep) if raw_sep is not None else " "
            sep_bind = visitor.builder.bind(separator, hint="sep")
            collect_func = "UNIQUE" if distinct else "PUSH"
            aggregates.append((agg_alias, f"{collect_func}({arg_expr})"))
            read = f"CONCAT_SEPARATOR({sep_bind}, {agg_alias})"
            if _argument_may_be_unbound(visitor, agg):
                read = _unbound_is_error(visitor, read, arg_expr, aggregates, null_counts)
                visitor.state.maybe_unbound.add(agg_var)
            visitor.state.var_to_expr[agg_var] = read
            continue
        else:
            if distinct and agg.name != "Aggregate_Sample":
                # (SAMPLE(DISTINCT x) is SAMPLE(x): any value either way.)
                # SUM / AVG / MIN / MAX with DISTINCT: AQL doesn't
                # have native DISTINCT-aggregates, so we'd need to
                # rewrite into a COLLECT … INTO subquery. Refuse
                # for now so the operator notices.
                raise UnsupportedSparqlError(
                    f"DISTINCT is only supported on COUNT aggregates; got DISTINCT inside {agg.name!r}"
                )
            arg_expr = _aggregate_arg_expr(visitor, agg, pattern_scope)
            read = agg_alias
            if agg.name in ("Aggregate_Min", "Aggregate_Max") and visitor._is_date_valued(agg.vars):
                # A shifted date keeps its input's zone: the least or greatest
                # instant, read back as its value (#123). ``[instant, value]``
                # pairs order by instant; an unbound value stays null.
                aggregates.append(
                    (
                        agg_alias,
                        f"{aql_func}({arg_expr} == null ? null : [{instant(visitor.builder, arg_expr)}, {arg_expr}])",
                    )
                )
                read = f"{agg_alias}[1]"
            else:
                aggregates.append((agg_alias, f"{aql_func}({arg_expr})"))
            if not keys and agg.name in ("Aggregate_Sum", "Aggregate_Avg"):
                # Ungrouped over no rows, AQL's SUM / AVG are null; SPARQL's
                # Sum and Avg of an empty group are 0 (SPARQL 1.1
                # §18.5.1.3-4) — the read COUNT already uses (issue #49).
                # MIN / MAX of an empty group are unbound in both. Over rows,
                # null is a value that is not a number, an error that stays
                # unbound (#237), so 0 is read only when there are none.
                if not row_count:
                    row_count.append(visitor.builder.fresh_alias(prefix="rows"))
                    aggregates.append((row_count[0], "COUNT(1)"))
                read = f"({row_count[0]} == 0 ? 0 : {agg_alias})"
            if agg.name in ("Aggregate_Sum", "Aggregate_Avg"):
                # AQL's SUM / AVG are null when a value is not a number
                # (``SUM(["a", 1])``), as SPARQL's are an error (§18.5.1),
                # so the result can be unbound and is joined and compared as
                # such (#237).
                visitor.state.maybe_unbound.add(agg_var)
            if agg.name in ("Aggregate_Min", "Aggregate_Max", "Aggregate_Sample"):
                visitor.state.maybe_unbound.add(agg_var)
            # SAMPLE skips an unbound value, as COUNT does; the others fail.
            if agg.name != "Aggregate_Sample" and _argument_may_be_unbound(visitor, agg):
                read = _unbound_is_error(visitor, read, arg_expr, aggregates, null_counts)
                visitor.state.maybe_unbound.add(agg_var)
            visitor.state.var_to_expr[agg_var] = read
            continue

        visitor.state.var_to_expr[agg_var] = agg_alias

    # Ungrouped queries with no aggregates would just be a COLLECT
    # producing one row of nothing — that's a SPARQL shape we don't
    # see in practice (``SELECT ?x WHERE { … } GROUP BY ?x`` always
    # has at least the Aggregate_Sample_ for ?x). Defer until we
    # have a real corpus example.
    if not keys and not aggregates and count_into is None:
        raise UnsupportedSparqlError(
            "AggregateJoin with neither GROUP BY keys nor aggregates is not supported"
        )

    visitor.builder.collect(keys=keys, aggregates=aggregates, count_into=count_into)
    if keys:
        visitor.builder.set_empty_result_fallback()
    _leave_pattern_scope(visitor, pattern_scope)


def _is_group_key_sample(agg: Any, group_vars: set[str]) -> bool:
    """Whether *agg* is a Sample of a GROUP BY variable — a COLLECT key.

    rdflib synthesises one for each GROUP BY variable the query projects,
    and a ``SAMPLE(?d)`` the query writes over a grouping variable is the
    same value. Any other Sample — ``SAMPLE(?a)`` over a non-key variable,
    or any SAMPLE in an ungrouped query — picks a value from the group and
    must not group on it: treating it as a key returned one row per
    distinct value (issue #58).
    """
    return agg.name == "Aggregate_Sample" and isinstance(agg.vars, Variable) and str(agg.vars) in group_vars


def _leave_pattern_scope(visitor: AlgebraVisitor, pattern_scope: dict[str, str]) -> None:
    """After a COLLECT, only its keys and aggregates are in scope.

    A pattern variable that is not a GROUP BY key is out of scope in
    SPARQL after grouping (§18.2.4.1), and its AQL — a FOR alias's
    attribute, a document — is out of scope after the COLLECT. Left in
    ``var_to_expr``, a later join read it: a trailing ``VALUES ?s`` after
    ``SELECT (COUNT(*) AS ?k)`` compared ``doc1`` after the COLLECT, and
    ArangoDB refused it (ERR 1203, issue #116). Now such a VALUES binds a
    variable the solutions do not have, a join with every row, as SPARQL
    and pyoxigraph read it.
    """
    state = visitor.state
    state.var_to_expr = {
        name: expr for name, expr in state.var_to_expr.items() if pattern_scope.get(name) != expr
    }
    state.var_to_doc_alias = {}
    state.const_subject_alias = {}
    # A GROUP BY key keeps its value, the subject's IRI, and with it the
    # triples table an RPT subject is read from (``DESCRIBE ?s … GROUP BY
    # ?s``); a constant's table does not depend on the scope.
    state.var_to_rpt_class = {k: v for k, v in state.var_to_rpt_class.items() if k in state.var_to_expr}
    state.relationship_nodes = {}
    state.reified_edges = {}
    state.maybe_unbound &= set(state.var_to_expr)
    state.date_shift_vars &= set(state.var_to_expr)


def _aggregate_arg_expr(
    visitor: AlgebraVisitor,
    agg: Any,
    scope: dict[str, str],
    *,
    unbound: str | None = None,
    unbox: bool = True,
) -> str:
    """Translate the argument of a SPARQL aggregate to an AQL expression.

    Handles three input shapes rdflib produces:
      * ``vars == '*'`` (only legal for COUNT(*)) → AQL ``1``
      * ``vars`` is a Variable → look up in ``scope``, the pre-COLLECT
        bindings (a GROUP BY variable's key alias is not visible inside
        ``AGGREGATE``). A variable the pattern never binds returns
        ``unbound`` when the caller gives one (COUNT: ``null``, which
        counts nothing) and is refused otherwise.
      * ``vars`` is a richer expression node → fall through to the
        FILTER expression translator.

    A variable that can hold a boxed term is read unboxed
    (``translate/term_boxes.py``, #233), unless ``unbox`` is false: COUNT
    keeps the boxes, so ``COUNT(DISTINCT ?x)`` tells ``30`` from ``30.0``.
    """
    v = agg.vars
    if v == "*":
        return "1"
    if isinstance(v, Variable):
        mapped = scope.get(str(v))
        if mapped is None:
            if unbound is not None:
                return unbound
            raise UnsupportedSparqlError(f"aggregate references unbound variable ?{v}")
        return visitor._value_of(str(v), mapped) if unbox else mapped
    return visitor._translate_expr(v)


def _counts_every_row(visitor: AlgebraVisitor, agg: Any, scope: dict[str, str]) -> bool:
    """Whether ``COUNT(<agg's argument>)`` equals the number of rows.

    True for ``COUNT(*)``, and for a variable bound to the identity of a
    document this builder scans at the top level
    (:meth:`AqlQueryBuilder.scanned_aliases`): that document exists in
    every row, and ``subject_ref`` falls back to its ``_id``, so the value
    is never null. Anything else — an attribute, an OPTIONAL variable, a
    UNION arm's column, an expression — may be null in some rows.
    """
    if agg.vars == "*":
        return True
    if not isinstance(agg.vars, Variable):
        return False
    expr = scope.get(str(agg.vars))
    return expr is not None and any(expr == subject_ref(alias) for alias in visitor.builder.scanned_aliases())


def _argument_may_be_unbound(visitor: AlgebraVisitor, agg: Any) -> bool:
    """Whether the aggregate's argument can be unbound or an error in some
    solution: a variable in ``state.maybe_unbound``, or an expression whose
    AQL can be null there (``can_be_null``: one over such a variable, or
    arithmetic, which a division by zero or a non-number makes null; #237).
    """
    v = agg.vars
    if v == "*":
        return False
    return can_be_null(v, visitor.state.maybe_unbound.__contains__)


def _unbound_is_error(
    visitor: AlgebraVisitor,
    read: str,
    arg_expr: str,
    aggregates: list[tuple[str, str]],
    null_counts: dict[str, str],
) -> str:
    """Wrap an aggregate's read so an unbound value in its group makes it unbound.

    SPARQL evaluates SUM / AVG / MIN / MAX / GROUP_CONCAT over the
    group's values, and an unbound one is an error that makes the whole
    result an error, which projects as unbound (SPARQL 1.1 §18.5.1;
    pyoxigraph agrees). AQL's SUM / AVG / MIN / MAX skip null and
    CONCAT_SEPARATOR drops it, so the group's nulls are counted beside the
    aggregate (one count per argument) and the read is null when there
    are any (issue #59). Over no rows the count is null, ``null > 0`` is
    false, and the read stands — SUM / AVG still give 0 (#49).
    """
    nulls = null_counts.get(arg_expr)
    if nulls is None:
        nulls = visitor.builder.fresh_alias(prefix="nulls")
        aggregates.append((nulls, f"SUM({arg_expr} == null ? 1 : 0)"))
        null_counts[arg_expr] = nulls
    return f"({nulls} > 0 ? null : {read})"
