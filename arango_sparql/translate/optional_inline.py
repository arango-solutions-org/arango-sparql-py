"""OPTIONAL bodies emitted into the row they extend (ADR-0002).

A body of plain triples on subjects the row already holds needs no sub-query of
its own shape: each attribute is a LET, and edges are one padded sub-query
(:func:`_emit_padded_rows`). Bodies this cannot express go to
:mod:`.optional_subquery` and :mod:`.optional_crosssubject`.
"""

from __future__ import annotations

from collections.abc import Collection
from typing import TYPE_CHECKING, Any

from rdflib import URIRef, Variable

from ..errors import SchemaResolutionError, UnsupportedSparqlError
from .aql_text import indent_aql, subject_ref
from .edges import walk_edge
from .optional_crosssubject import emit_rpt_cross_subject_optional, is_rpt_cross_subject_optional
from .optional_subquery import (
    certain_variables,
    emit_optional_subquery,
    group_own_value,
    group_scoped_variables,
)
from .optional_subquery import needs_subquery as needs_optional_subquery
from .resolver import ResolvedProperty
from .stored_geometry import read_property
from .tenant_scope import guard_tenants
from .unbound_join import fan_out_source

if TYPE_CHECKING:
    from .visitor import AlgebraVisitor


def emit_optional_side(visitor: AlgebraVisitor, node: Any, scope_before: set[str]) -> None:
    """Emit the OPTIONAL side of ``LeftJoin(p1, p2, expr)``, ``p1`` visited.

    *scope_before* is the scope before ``p1`` was visited: the variables
    bound around the group (:func:`group_scoped_variables`, #194).
    """
    p2 = node.p2

    # A variable bound around this OPTIONAL's group, but not by its
    # required side, is not shared with the optional side: the group is
    # evaluated on its own (SPARQL 1.1 §18.5), so the optional side
    # binds it afresh and is joined to the outer value by compatibility
    # (#194). Only the subquery emitter can express that.
    loose = group_scoped_variables(visitor, scope_before, node)
    if loose:
        own = {name: group_own_value(visitor, node.p1, name) for name in sorted(loose)}
        untracked = [name for name, value in own.items() if value is None]
        if untracked:
            # The required side binds it in only some solutions in a way
            # whose own value is not recorded (a UNION arm, a VALUES column
            # with UNDEF, a sub-select column, or in a MINUS probe an
            # OPTIONAL its inline conditional add lowered), so the padding
            # test has nothing to compare with: refuse, not guess.
            raise UnsupportedSparqlError(
                f"OPTIONAL binding ?{untracked[0]}, which the surrounding pattern binds and this "
                f"group's required side binds in only some solutions (through a UNION arm, a VALUES "
                f"column with UNDEF, a sub-select column, or inside MINUS an OPTIONAL read inline), "
                f"is not supported (#194)"
            )
        emit_optional_subquery(visitor, node, loose={name: value for name, value in own.items() if value})
        return

    # RPT-native cross-subject OPTIONAL (ADR-0002 Problem 1, Option
    # A): the OPTIONAL subject is bound only as a *value* by the
    # required side, and we're in RPT mode, so the OPTIONAL is a
    # plain left-join scan of the triples table.
    if getattr(p2, "name", None) == "BGP" and is_rpt_cross_subject_optional(visitor, p2, node):
        emit_rpt_cross_subject_optional(visitor, p2.triples[0], node)
        return

    # Any other shape the inline emitter below cannot lower — a body
    # that is not a plain BGP, or a triple whose subject the required
    # side did not open as a document — is the optional pattern run as
    # a correlated subquery (ADR-0002 Option A, generalised).
    if needs_optional_subquery(visitor, p2):
        emit_optional_subquery(visitor, node)
        return
    if getattr(p2, "name", None) != "BGP":
        raise UnsupportedSparqlError(
            f"OPTIONAL whose body is {p2.name!r} (not a plain BGP) is not supported inside a MINUS probe"
        )

    # Walk the optional triples once to collect (var, source_expr)
    # pairs, *without* mutating ``var_to_expr`` yet — the inner
    # FILTER (if any) needs the optional vars in scope to translate
    # but we want to install the final (possibly conditional)
    # bindings after we've decided whether the OPTIONAL block needs
    # an all-or-nothing gate.
    #
    # ``new_bindings`` carries one entry per optional binding; the
    # source expression is either an attribute path
    # (``doc1.email``) for datatype properties or a LET alias
    # (``opt2``) for object properties. The downstream emitter does
    # not need to distinguish the two.
    new_bindings: list[tuple[str, str]] = []  # (sparql_var, source_expr)
    # The datatype bindings read one row per list element: every one under
    # ``fan_out_list_values``, else those declared multi-valued (CDF #220).
    fan_out_vars: set[str] = set()
    # Object-property bindings, emitted together below: an edge can match
    # more than once, so they need rows, not a scalar (issue #48).
    edge_bindings: list[tuple[str, ResolvedProperty, str]] = []  # (var, prop, subject alias)
    seen_vars: set[str] = set()
    # Variables the required side binds in every row, and the optional
    # triples that only re-bind one of them inside a MINUS probe (#143).
    required_certain = certain_variables(node.p1) if visitor.state.optional_rebind_sink is not None else set()
    noop_rebinds: list[str] = []
    for triple in getattr(p2, "triples", []) or []:
        s, p, o = triple
        # OPTIONAL semantics in AQL only stay simple when the
        # OPTIONAL block doesn't open a new FOR — the AQL "join" is
        # then either an attribute lookup on a doc we've already
        # opened (datatype property) or a single-step OUTBOUND
        # subquery from that doc (object property). Cross-subject
        # OPTIONAL (which would need a real subquery of the form
        # ``LET o = (FOR x IN coll FILTER … RETURN x)[0]``) is the
        # legacy ``aql-translator.js#processOptionalPatterns``
        # branch we'll port when there's a corpus need.
        if not isinstance(s, Variable) or str(s) not in visitor.state.var_to_doc_alias:
            raise UnsupportedSparqlError(
                "OPTIONAL whose subject is not already bound by the required side "
                "is not yet supported (cross-subject LEFT JOIN needs a subquery emitter)"
            )
        if not isinstance(p, URIRef):
            raise UnsupportedSparqlError("OPTIONAL with a variable predicate is not supported")
        if not isinstance(o, Variable):
            # OPTIONAL { ?s :p "literal" } would mean "test for
            # existence of this exact triple", which AQL can't
            # express without a subquery. Refuse for now.
            raise UnsupportedSparqlError("OPTIONAL with a non-variable object is not yet supported")
        o_name = str(o)
        is_rebind = o_name in visitor.state.var_to_expr
        if is_rebind and visitor.state.optional_rebind_sink is None:
            # The var was already bound by p1 and we are NOT inside a
            # MINUS probe — OPTIONAL re-binding an in-scope variable
            # would shift semantics from LEFT JOIN toward INNER JOIN.
            # Inside a probe (sink set) this is instead a valid
            # conditional-add per SPARQL §18.2.5.2 (handled below);
            # everywhere else we still reject (ADR-0002 Problem 2).
            raise UnsupportedSparqlError(
                f"OPTIONAL re-binds variable ?{o_name} that's already bound by the required side"
            )
        if is_rebind and o_name in required_certain:
            # Inside a MINUS probe, the OPTIONAL's own required side binds
            # the variable in every row: a failed match keeps the row
            # unextended (§18.5 LeftJoin), so the triple cannot remove a
            # row or change a shared value. Testing it as a conditional add
            # dropped those rows and kept outer rows MINUS must remove (#143).
            noop_rebinds.append(o_name)
            continue
        if str(s) in visitor.state.var_to_rpt_class and is_rebind:
            # Reached only inside a MINUS probe (elsewhere the subquery
            # emitter takes a triples-table subject): the reads below are
            # document attribute paths, which cannot read a triples-table
            # row's properties and always come back null. A re-bound shared
            # variable decides the probe, so refuse rather than answer
            # wrongly; an unshared one, filtered or not, cannot change a
            # MINUS result.
            raise UnsupportedSparqlError(
                f"OPTIONAL binding ?{o_name} on a subject read from a triples table (RPT) "
                f"is not supported inside MINUS when the binding is shared"
            )
        prop = visitor.resolver.resolve_property(p)
        subject_alias = visitor.state.var_to_doc_alias[str(s)]
        if prop.is_object_property:
            if prop.edge_collection is None:
                raise SchemaResolutionError(
                    visitor.resolver.no_edge_collection_message(prop, where=" in OPTIONAL")
                )
            if not is_rebind:
                edge_bindings.append((o_name, prop, subject_alias))
                seen_vars.add(o_name)
                continue
            # Re-bound inside a MINUS / EXISTS probe: the compatibility test
            # below must hold for *some* matching edge (or there is none),
            # so the probe gets one row per edge target, padded with one
            # null row, and the per-row test is unchanged (issue #52; it
            # compared the first edge only).
            [(_, value_expr)] = _emit_padded_rows(visitor, [(o_name, prop, subject_alias)], [], None)
        else:
            value_expr = read_property(visitor, subject_alias, prop)
            if visitor.resolver.fans_out(prop):
                fan_out_vars.add(o_name)

        if is_rebind:
            # Conditional-add inside a MINUS probe (SPARQL §18.2.5.2):
            # the optional triple does NOT introduce a fresh binding;
            # it tests compatibility with the value the variable
            # already carries. The optional "matches" iff its value
            # is absent (the optional didn't fire) or equals the
            # existing binding — a null on either side is vacuously
            # compatible. The disjoint-domain "overlap" guard
            # (§8.3.4) is assembled by ``emit_minus`` from the sink.
            bound_expr = visitor.state.var_to_expr[o_name]
            visitor.builder.filter_raw(
                f"({value_expr} == null || {bound_expr} == null || {value_expr} == {bound_expr})"
            )
            assert visitor.state.optional_rebind_sink is not None
            visitor.state.optional_rebind_sink.append((o_name, value_expr, bound_expr))
            continue

        new_bindings.append((o_name, value_expr))
        seen_vars.add(o_name)

    if noop_rebinds and len(noop_rebinds) < len(p2.triples):
        # The other triples extend a row only where the re-binding ones
        # match too; the inline emitter cannot gate them on that, so refuse
        # rather than answer wrongly (#143).
        names = ", ".join(f"?{name}" for name in noop_rebinds)
        raise UnsupportedSparqlError(
            f"OPTIONAL inside MINUS that re-binds {names}, already bound by its required side, "
            f"together with other triples is not supported"
        )
    if not new_bindings and not edge_bindings:
        # Empty OPTIONAL (e.g. only a FILTER, no triples) is a
        # no-op under our same-subject restriction — return cleanly
        # rather than emit dead AQL.
        return

    expr = getattr(node, "expr", None)
    has_filter = expr is not None and getattr(expr, "name", "") != "TrueFilter"

    # Rows, not scalars, whenever a binding can match more than once: an
    # edge (issue #48), or an attribute read one triple per list element
    # as in a required triple — any attribute under ``fan_out_list_values``
    # (issue #53), a declared multi-valued one otherwise (CDF #220).
    if edge_bindings or any(var in fan_out_vars for var, _ in new_bindings):
        _emit_optional_rows(
            visitor, edge_bindings, new_bindings, expr if has_filter else None, fan_out_vars=fan_out_vars
        )
        return

    # Fast path: a single new binding, no inner FILTER. For both
    # attribute-path bindings (``doc.attr`` returns null when the
    # attribute is missing — SPARQL's "unbound" already) and edge
    # LETs (the LET evaluates to null when the subquery returned no
    # rows), the source expression is itself the right semantics —
    # no extra null-coalescing needed.
    if not has_filter and len(new_bindings) == 1:
        var, source_expr = new_bindings[0]
        visitor.state.var_to_expr[var] = source_expr
        visitor.state.maybe_unbound.add(var)
        return

    # Multi-binding or filtered OPTIONAL needs the all-or-nothing
    # match condition. SPARQL semantics: the OPTIONAL block matches
    # as a unit, so if *any* triple in the group fails (or the
    # inner FILTER rejects the candidate), *every* var the block
    # would have bound becomes unbound.
    #
    # The null-check predicate works for both attribute paths and
    # edge LET aliases — both evaluate to ``null`` when the
    # underlying datum is missing, so ``<expr> != null`` is the
    # uniform "this binding matched" probe.
    null_checks = [f"{source_expr} != null" for _, source_expr in new_bindings]
    if has_filter:
        # Translate the FILTER with the optional vars resolving to
        # their source expressions (the FILTER references them by
        # SPARQL name); we'll rebind to the per-binding LET aliases
        # immediately after.
        for var, source_expr in new_bindings:
            visitor.state.var_to_expr[var] = source_expr
        aql_filter = visitor._translate_expr(expr)
        match_terms = [*null_checks, aql_filter]
    else:
        match_terms = null_checks
    match_expr = " && ".join(match_terms)
    if len(match_terms) > 1:
        match_expr = f"({match_expr})"
    for var, source_expr in new_bindings:
        alias = visitor.builder.fresh_alias(prefix="opt")
        visitor.builder.let(alias, f"({match_expr} ? {source_expr} : null)")
        visitor.state.var_to_expr[var] = alias
        visitor.state.maybe_unbound.add(var)


def _emit_optional_rows(
    visitor: AlgebraVisitor,
    edge_bindings: list[tuple[str, ResolvedProperty, str]],
    attr_bindings: list[tuple[str, str]],
    filter_expr: Any,
    *,
    fan_out_vars: Collection[str] = (),
) -> None:
    """An OPTIONAL block with object-property triples: emit its padded rows
    (:func:`_emit_padded_rows`) and bind the block's variables to them."""
    for var, row_expr in _emit_padded_rows(
        visitor, edge_bindings, attr_bindings, filter_expr, fan_out_vars=fan_out_vars
    ):
        visitor.state.var_to_expr[var] = row_expr
        visitor.state.maybe_unbound.add(var)


def _emit_padded_rows(
    visitor: AlgebraVisitor,
    edge_bindings: list[tuple[str, ResolvedProperty, str]],
    attr_bindings: list[tuple[str, str]],
    filter_expr: Any,
    *,
    fan_out_vars: Collection[str] = (),
) -> list[tuple[str, str]]:
    """An OPTIONAL block with object-property triples, as a padded left join.

    Returns ``(sparql_var, row expression)`` per variable of the block and
    installs nothing: :func:`_emit_optional_rows` binds the variables to
    them, and the MINUS / EXISTS re-bind test in :meth:`visit_LeftJoin`
    compares each row against the outer value instead (issue #52).

    SPARQL's LeftJoin keeps every compatible solution of the OPTIONAL
    block (SPARQL 1.1 §18.5), so a subject with two matching edges gives
    two solutions, and one that matches nothing keeps its single solution
    with the block's variables unbound. The block's matches become a
    correlated subquery and the outer query iterates them, padded with one
    ``null`` row when there are none — the shape the RPT cross-subject
    OPTIONAL already emits (``optional_crosssubject.py``)::

        LET <optsub> = (
          FOR <v>, <e> IN OUTBOUND <subject> @@<edges>   -- per edge triple
          [FILTER <e>.<type_field> == @<type>]          -- GENERIC_WITH_TYPE
          FILTER <subject>.<attr> != null               -- per attribute triple
        -- (an attribute that fans out, *fan_out_vars*:
        --  FOR <lv> IN FLATTEN([<subject>.<attr>]) FILTER <lv> != null,
        --  one row per list element; issue #53, CDF #220)
          [FILTER <inner filter>]
          RETURN {f0: <target identity>, f1: <subject>.<attr>, …}
        )
        FOR <optrow> IN (LENGTH(<optsub>) > 0 ? <optsub> : [null])

    The whole block is one subquery, so it still matches as a unit: an
    edge without the block's attribute, or a row the inner FILTER rejects,
    is not a match. It used to follow the first edge only
    (``LIMIT 1 … [0]``), losing a row per extra edge (issue #48). The
    legacy ``aql-translator.js#processOptionalPatterns`` did the same; this
    follows SPARQL, with pyoxigraph as the reference, instead.
    """
    child = visitor.builder.create_child()
    fields: list[tuple[str, str]] = []  # (sparql_var, source expression in the subquery)
    for var, prop, subject_alias in edge_bindings:
        v_alias, _ = walk_edge(visitor, prop, subject_alias, child)
        guard_tenants(visitor, v_alias, child)
        fields.append((var, subject_ref(v_alias)))
    for var, source_expr in attr_bindings:
        if var in fan_out_vars:
            # One row per element, the fan-out a required triple gets
            # (``visit_BGP``): FLATTEN([attr]) is the list's elements, or
            # ``[scalar]``; a missing attribute is ``[null]``, no match.
            value_alias = child.fresh_alias(prefix="lv")
            child.for_inline(value_alias, fan_out_source(visitor, source_expr))
            child.filter_raw(f"{value_alias} != null")
            fields.append((var, value_alias))
        else:
            child.filter_raw(f"{source_expr} != null")
            fields.append((var, source_expr))
    if filter_expr is not None:
        # The inner FILTER reads the block's variables by SPARQL name, so
        # they resolve to their subquery expressions while it translates;
        # the visitor writes to the child meanwhile, so any bind variable
        # the FILTER needs is minted there and merged by absorb_child.
        for var, source_expr in fields:
            visitor.state.var_to_expr[var] = source_expr
        parent = visitor.builder
        visitor.builder = child
        try:
            aql_filter = visitor._translate_expr(filter_expr)
        finally:
            visitor.builder = parent
        child.filter_raw(aql_filter)
    names = [f"f{i}" for i in range(len(fields))]
    projection = ", ".join(f"{name}: {source}" for name, (_, source) in zip(names, fields, strict=True))
    child.return_scalar("{" + projection + "}")

    inner_aql = visitor.builder.absorb_child(child)
    indented = indent_aql(inner_aql)
    sub_alias = visitor.builder.fresh_alias(prefix="optsub")
    visitor.builder.let(sub_alias, f"(\n{indented}\n)")
    row_alias = visitor.builder.fresh_alias(prefix="optrow")
    visitor.builder.for_inline(row_alias, f"(LENGTH({sub_alias}) > 0 ? {sub_alias} : [null])")
    return [(var, f"{row_alias}.{name}") for name, (var, _source) in zip(names, fields, strict=True)]
