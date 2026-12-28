"""Triples of a class stored in a triples table (RPT, PRD §6.6).

A class pattern reads the table's ``rdf:type`` rows; a property pattern on that
subject joins one more row of the same table.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from rdflib import RDF, Literal, URIRef, Variable

from ..errors import AqlEmitError, SchemaResolutionError, UnsupportedSparqlError
from .aql_text import attribute_ref, subject_ref, triple_object_is_iri, triple_object_ref
from .bind_values import term_to_python
from .bundle_graph import is_synthetic_iri
from .resolved import ResolvedClass
from .scan_scope import open_collection
from .unbound_join import column_equals, join_maybe_unbound

if TYPE_CHECKING:
    from .visitor import AlgebraVisitor


def refuse_generated_iri_on_triples(iri: Any, table: str, *, role: str) -> None:
    """Refuse a class or predicate IRI the mapping invented
    (``urn:arango-sparql:concept#…``) where a triples table would compare it.

    A triples table stores the data's own IRIs in its predicate and
    ``rdf:type`` rows, never one :class:`SchemaResolver` generated for a
    mapping label, so the FILTER could only ever return no rows: a silent
    wrong answer (AGENTS.md, "never emit silently wrong AQL"). Schema
    detection without an ontology describes a triple store per table, with
    no classes or properties of its own (PRD §6.3.2).
    """
    if not is_synthetic_iri(iri):
        return
    if role == "class":
        advice = (
            "To query it by class, supply an ontology that declares the data's class "
            'IRIs with phys:mappingStyle "RPT"'
        )
    else:
        advice = "Use the predicate IRI the data stores"
    raise SchemaResolutionError(
        f"{role} {str(iri)!r} is an IRI generated from the mapping, which the triples "
        f"table {table!r} never stores, so it would match no rows: a schema detected "
        f"without an ontology describes a triple store per table, with no classes or "
        f"properties of its own (PRD §6.3.2). {advice}"
    )


def emit_rpt_type_pattern(
    visitor: AlgebraVisitor,
    subject: Any,
    class_iri: URIRef,
    resolved: ResolvedClass,
) -> None:
    """Emit the AQL for ``?s a :C`` against an RPT-style class.

    RPT (RDF Property Triples, PRD §6.1 / §6.6) stores every
    triple as a row in a denormalised ``_triples``-style
    collection with ``subject_uri`` / ``predicate`` /
    ``object_uri`` / ``object_value`` columns (overridable per
    class via ``phys:*Column``). A type pattern ``?s a :C``
    becomes a row scan with two equality FILTERs — one on the
    ``rdf:type`` predicate IRI and one on the class IRI in the
    ``object_uri`` column — and binds ``?s`` to the row's
    ``subject_uri`` value so subsequent property triples on the
    same variable can read the same triples table.

    Mirrors the legacy ``rpt-translator.js`` ``translateSelectRPT``
    loop's first branch.
    """
    triples_alias = open_collection(visitor, resolved.collection, resolved=resolved)
    rdf_type_bind = visitor.builder.bind(str(RDF.type), hint="rdftype")
    class_bind = visitor.builder.bind(str(class_iri), hint="cls")
    visitor.builder.filter_eq(attribute_ref(triples_alias, resolved.predicate_column), rdf_type_bind)
    visitor.builder.filter_eq(attribute_ref(triples_alias, resolved.object_uri_column), class_bind)
    if isinstance(subject, Variable):
        name = str(subject)
        subj_expr = attribute_ref(triples_alias, resolved.subject_column)
        existing_alias = visitor.state.var_to_doc_alias.get(name)
        existing_expr = visitor.state.var_to_expr.get(name)
        if existing_alias is None and existing_expr is None:
            # First binding — record the RPT context AND the
            # subject-URI expression so a follow-up property
            # triple knows it's RPT-bound.
            visitor.state.var_to_doc_alias[name] = triples_alias
            visitor.state.var_to_expr[name] = subj_expr
            visitor.state.var_to_rpt_class[name] = resolved
            return
        # ``?s`` was already bound by an earlier triple — could
        # be a sibling type pattern (multi-class subject) or a
        # PG/RPT mixed binding. Emit an equality FILTER so the
        # cross-product collapses to the SPARQL join.
        existing_uri_expr = (
            subject_ref(existing_alias)
            if existing_alias and name not in visitor.state.var_to_rpt_class
            else existing_expr
        )
        if existing_uri_expr != subj_expr:
            # An earlier OPTIONAL can leave a value-bound ?s unbound
            # (SPARQL 1.1 §18.3): the row joins every subject of the class
            # and ?s takes it (#190), as the RPT property-triple join does.
            joined = (
                existing_alias is None
                and existing_expr is not None
                and join_maybe_unbound(
                    visitor,
                    name,
                    existing_expr,
                    subj_expr,
                    column_equals(resolved.subject_column, existing_expr),
                    alias=triples_alias,
                )
            )
            if not joined:
                visitor.builder.filter_raw(f"{subj_expr} == {existing_uri_expr}")
        # If the prior binding was PG (no rpt_class entry) and
        # this one is RPT, record the RPT class too so subsequent
        # property triples on this var dispatch through the RPT
        # reader. The PG side already has its own FOR open and
        # the equality FILTER joins them — exactly the §3.4
        # mixed-model BGP join.
        visitor.state.var_to_rpt_class.setdefault(name, resolved)
        return
    if isinstance(subject, URIRef):
        uri_bind = visitor.builder.bind(str(subject), hint="uri")
        visitor.builder.filter_eq(attribute_ref(triples_alias, resolved.subject_column), uri_bind)
        visitor.state.const_subject_rpt_class.setdefault(str(subject), resolved)
        return
    raise UnsupportedSparqlError(
        f"RPT type pattern subject term type {type(subject).__name__!r} is not supported"
    )


def routes_to_triples(visitor: AlgebraVisitor, subject: Any) -> bool:
    """Whether ``subject :p ?o`` reads the RPT triples table.

    True for a subject an RPT type pattern already bound, and — when
    the whole mapping is one triple store
    (:meth:`SchemaResolver.triple_store_class`) — for any subject no
    document FOR has bound: a constant IRI, a variable bound only to a
    value (an earlier triple's object, a ``VALUES`` row), or a variable
    seen for the first time. In a triple store those triples can only
    be in the table, so routing there is the one correct reading, not a
    guess. Records the routing in ``var_to_rpt_class``.
    """
    if isinstance(subject, Variable) and str(subject) in visitor.state.var_to_rpt_class:
        return True
    if isinstance(subject, URIRef) and str(subject) in visitor.state.const_subject_rpt_class:
        return True
    store = visitor.resolver.triple_store_class()
    if store is None:
        return False
    if isinstance(subject, URIRef):
        return True
    if isinstance(subject, Variable) and str(subject) not in visitor.state.var_to_doc_alias:
        visitor.state.var_to_rpt_class[str(subject)] = store
        return True
    return False


def emit_rpt_property_triple(
    visitor: AlgebraVisitor,
    subject: Variable | URIRef,
    predicate: URIRef,
    obj: Any,
    triple: tuple[Any, Any, Any],
    *,
    rpt_class: ResolvedClass | None = None,
) -> None:
    """Emit the AQL for ``?s :p ?o`` where ``?s`` is RPT-bound.

    *rpt_class* is the table :func:`.mixed_store.route_subject` chose for
    a subject the query never placed (#191). That choice is this triple's
    only: the subject's next triple may be in another store, so it is
    not recorded as the subject's class, and a subject first seen here
    is bound to its value, not opened as a triples row.

    Opens a fresh FOR over the same triples table, FILTERs by the
    predicate IRI and joins on the subject URI captured in
    :attr:`BindingState.var_to_expr`. Object binding follows the
    legacy ``rpt-translator.js`` shape:

    * Variable object → bind to
      ``NOT_NULL(t.object_uri, t.object_value)`` so the same var
      can later be joined against either a URI or a literal
      column from another triple.
    * IRI object → equality FILTER on either ``object_uri`` or
      ``object_value`` (legacy permissively matched both columns
      to handle datasets where the loader stored URIs in the
      value column).
    * Literal object → equality FILTER on ``object_value`` only,
      since RDF literals never live in the URI column.
    """
    routed = rpt_class is not None
    if rpt_class is None and isinstance(subject, URIRef):
        known = (
            visitor.state.const_subject_rpt_class.get(str(subject)) or visitor.resolver.triple_store_class()
        )
        if known is None:
            raise AqlEmitError(f"RPT property triple on constant subject {subject} outside a triple store")
        rpt_class = known
    elif rpt_class is None:
        rpt_class = visitor.state.var_to_rpt_class[str(subject)]
    refuse_generated_iri_on_triples(predicate, rpt_class.collection, role="predicate")
    triples_alias = open_collection(visitor, rpt_class.collection, resolved=rpt_class)
    # Record the per-class metadata so the OBJECT variable, if
    # bound here, joins through the same column overrides the
    # subject's class declared.
    pred_bind = visitor.builder.bind(str(predicate), hint="pred")
    visitor.builder.filter_eq(attribute_ref(triples_alias, rpt_class.predicate_column), pred_bind)
    new_subj_expr = attribute_ref(triples_alias, rpt_class.subject_column)
    if isinstance(subject, URIRef):
        uri_bind = visitor.builder.bind(str(subject), hint="uri")
        visitor.builder.filter_eq(new_subj_expr, uri_bind)
    else:
        # Join on subject URI: the subject's value lives in
        # ``var_to_expr`` (set by the type pattern emitter, or by an
        # earlier triple that bound it as an object). A subject seen
        # for the first time in a triple store binds here, the same
        # way the type pattern emitter binds it.
        subj_expr = visitor.state.var_to_expr.get(str(subject))
        if subj_expr is None:
            if not routed and visitor.resolver.triple_store_class() is None:
                raise AqlEmitError(f"RPT property triple references unbound subject ?{subject}")
            if not routed:
                visitor.state.var_to_doc_alias[str(subject)] = triples_alias
            visitor.state.var_to_expr[str(subject)] = new_subj_expr
        elif subj_expr != new_subj_expr and not join_maybe_unbound(
            visitor,
            # An earlier OPTIONAL can leave the subject unbound (SPARQL 1.1
            # §18.3): the row joins every triple and the subject takes the
            # triple's, as a VALUES join does (4184932; #190).
            str(subject),
            subj_expr,
            new_subj_expr,
            column_equals(rpt_class.subject_column, subj_expr),
            alias=triples_alias,
        ):
            visitor.builder.filter_raw(f"{new_subj_expr} == {subj_expr}")
    # OBJECT — variable / IRI / literal each take a different shape.
    coalesce_expr = triple_object_ref(triples_alias, rpt_class)
    if isinstance(obj, Variable):
        o_name = str(obj)
        existing = visitor.state.var_to_expr.get(o_name)
        if existing is None:
            visitor.state.var_to_expr[o_name] = coalesce_expr
        elif existing != coalesce_expr and not join_maybe_unbound(
            visitor, o_name, existing, coalesce_expr, f"{coalesce_expr} == {existing}"
        ):
            # Object var was bound by a prior triple to a
            # different expression (PG ``doc._uri``, another RPT
            # COALESCE on a different alias, or an attribute
            # lookup); emit equality FILTER so the cross-product
            # gets pruned to the SPARQL join — same recipe as
            # the PG path.
            visitor.builder.filter_raw(f"{coalesce_expr} == {existing}")
        return
    if isinstance(obj, URIRef):
        uri_bind = visitor.builder.bind(str(obj), hint="obj")
        # Match either column — datasets that loaded URIs into
        # ``object_value`` (rare but observed in legacy fixtures)
        # still bind correctly. Mirrors the legacy
        # ``rpt-translator.js`` OR-filter.
        visitor.builder.filter_raw(triple_object_is_iri(triples_alias, rpt_class, uri_bind))
        return
    if isinstance(obj, Literal):
        val_bind = visitor.builder.bind(term_to_python(obj), hint="obj")
        visitor.builder.filter_eq(attribute_ref(triples_alias, rpt_class.object_value_column), val_bind)
        return
    raise UnsupportedSparqlError(
        f"RPT property triple object term type {type(obj).__name__!r} is not supported (triple {triple!r})"
    )
