"""The query forms that return triples: CONSTRUCT and DESCRIBE.

SELECT and ASK stay in :mod:`.visitor`: they only visit their pattern.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from rdflib import BNode, Literal, URIRef, Variable

from ..errors import AqlEmitError, SchemaResolutionError, UnsupportedSparqlError
from .aql_text import attribute_ref, subject_in, subject_ref, triple_object_ref
from .bgp_order import collect_bgp_triples, peel_solution_wrappers
from .bind_values import term_to_python
from .builder import AqlQueryBuilder
from .resolver import ResolvedClass
from .scan_scope import graph_scope_test
from .tenant_scope import refuse_tenant_scoped_triples, tenant_test

if TYPE_CHECKING:
    from .visitor import AlgebraVisitor


def emit_construct(visitor: AlgebraVisitor, node: Any) -> Any:
    """Translate ``CONSTRUCT { …template… } WHERE { …pattern… }``.

    rdflib shape::

        ConstructQuery(
            p = Project(BGP(...))           # optionally Distinct
            template = [(s, p, o), ...]      # the construct template
            datasetClause = None | [...]
        )

    Strategy (mirrors the legacy
    ``rpt-translator.js#translateConstructRPT`` /
    ``pgt-translator.js#translateConstructPGT`` shape):

    1. Drive the inner WHERE pattern (bypassing the synthetic
       ``Project`` rdflib stamps on top — same trick as
       :meth:`visit_AskQuery`) so every variable referenced by the
       template ends up bound in :attr:`BindingState.var_to_expr`.
    2. For each template triple ``(s, p, o)`` build the AQL
       expression that yields its value at execution time, then
       ask the builder to emit a single ``RETURN
       [{subject,predicate,object}, …]`` clause. The route layer
       feeds each cursor row through the RDF renderer
       (:mod:`arango_sparql.service.protocol.results_rdf`), which
       dedupes triples via :class:`rdflib.Graph` set semantics
       and serialises into the negotiated RDF wire format.
    """

    template = list(getattr(node, "template", []) or [])

    # The Project's PV is the union of vars referenced by the
    # template — we don't need it because we re-derive expressions
    # directly from var_to_expr.
    inner, slices = peel_solution_wrappers(node.p)
    if inner is None:
        # CONSTRUCT WHERE {} with no pattern is grammatically legal
        # but produces no bindings → no triples. Refuse so the
        # operator notices rather than emit unbound AQL.
        raise UnsupportedSparqlError("CONSTRUCT with an empty WHERE pattern is not supported")

    if not template:
        # ``CONSTRUCT WHERE { … }`` (template-less, SPARQL 1.1
        # §16.2.1 short-form) — synthesise the template from the
        # WHERE BGP's triples. Per the spec, the BGP itself
        # serves as both the matching pattern AND the output
        # template, so every matched binding row produces one
        # output triple per BGP triple. The inner BGP shape is
        # exactly the template shape; if WHERE is wrapped in
        # something more complex (Join, Filter, etc.) we collect
        # triples from every BGP descendant so a query like
        # ``CONSTRUCT WHERE { ?s :a ?o . FILTER (?o > 0) }``
        # still produces the right template.
        template = collect_bgp_triples(inner)
        if not template:
            raise UnsupportedSparqlError(
                "CONSTRUCT WHERE pattern has no BGP triples to synthesise a template from"
            )

    visitor.visit(inner)
    for s in slices:
        visitor._apply_slice(s)

    triple_exprs: list[tuple[str, str, str]] = []
    for s_term, p_term, o_term in template:
        triple_exprs.append(
            (
                _construct_term_to_aql(visitor, s_term, "subject"),
                _construct_term_to_aql(visitor, p_term, "predicate"),
                _construct_term_to_aql(visitor, o_term, "object"),
            )
        )

    visitor.builder.return_triples(triple_exprs)


def _construct_term_to_aql(visitor: AlgebraVisitor, term: Any, position: str) -> str:
    """Render a CONSTRUCT/DESCRIBE template term as an AQL expression.

    * ``Variable``  → the variable's already-bound AQL expression
      (raises :class:`UnsupportedSparqlError` if the WHERE failed
      to bind it — that's a SPARQL contract violation by the user).
    * ``URIRef``    → bind as a ``@_pN_uri`` placeholder.
    * ``Literal``   → bind as a ``@_pN`` placeholder, with the
      Python-typed value preserved through ``Literal.toPython()``.
    * ``BNode``     → bind the lexical ``_:`` form so the renderer
      can rehydrate it. Identical blank-node labels in the same
      template re-bind to distinct ``@_pN`` placeholders because
      each :meth:`AqlQueryBuilder.bind` call mints a fresh
      placeholder; the renderer then uses the lexical form to
      re-link the labels across triples that share the same
      BNode.
    """

    if isinstance(term, Variable):
        mapped = visitor.state.var_to_expr.get(str(term))
        if mapped is None:
            raise UnsupportedSparqlError(
                f"CONSTRUCT/DESCRIBE template {position} references "
                f"unbound variable ?{term}; the WHERE pattern did "
                f"not bind it"
            )
        # The template is the query's result, as a SELECT's RETURN is.
        return visitor._value_of(str(term), mapped)
    if isinstance(term, URIRef):
        return visitor.builder.bind(str(term), hint="uri")
    if isinstance(term, Literal):
        return visitor.builder.bind(term_to_python(term))
    if isinstance(term, BNode):
        return visitor.builder.bind(f"_:{term}", hint="bnode")
    raise UnsupportedSparqlError(
        f"CONSTRUCT/DESCRIBE template {position} term type {type(term).__name__!r} is not supported"
    )


def emit_describe(visitor: AlgebraVisitor, node: Any) -> Any:
    """Translate ``DESCRIBE`` queries.

    Two rdflib shapes — distinguished by ``node.p``:

    * ``p is None``   → bare ``DESCRIBE <iri> [<iri> ...]``.
      PV is the explicit IRI list; no WHERE pattern to drive.
      v1.0 fallback (matches legacy ``describe-query-helper.js``):
      open a FOR over :attr:`SchemaResolver.default_collection`
      and FILTER on ``_uri``. Multi-IRI bare DESCRIBE is supported
      by ``IN [...]`` rather than emitting multiple FORs.

    * ``p`` is a SELECT-shaped subtree → ``DESCRIBE ?s WHERE { … }``.
      PV is the projection (typically one variable). We drive the
      inner WHERE pattern so every PV variable lands in
      :attr:`BindingState.var_to_doc_alias` (PG/LPG) or
      :attr:`BindingState.var_to_rpt_class` (RPT), then emit a
      per-resource ATTRIBUTES expansion or triple-store scan.

    The emitted ``RETURN`` produces *lists of triple dicts* (one
    list per WHERE binding); the route layer flattens them via the
    same renderer CONSTRUCT uses. Mirrors the legacy
    ``rpt-translator.js#translateDescribeRPT`` and
    ``pgt-translator.js#translateDescribePGT`` semantics, except
    we attach the inferred ``rdf:type`` triple on the fly for
    PG/LPG entities so a ``DESCRIBE ?p WHERE { ?p a :Person }``
    round-trips the class membership the renderer otherwise
    couldn't reconstruct from a property-graph row.
    """

    # Prefer the upstream-captured resource list (declared source
    # order) over the algebra's ``PV`` field, which rdflib builds
    # from a set iteration and is therefore PYTHONHASHSEED-unstable
    # — same trick as :attr:`explicit_projection`.
    if visitor.describe_resources is not None:
        pv = list(visitor.describe_resources)
    else:
        pv = list(getattr(node, "PV", []) or [])
    if not pv:
        raise UnsupportedSparqlError("DESCRIBE without a resource list is not supported")

    inner = node.p
    if inner is None:
        _emit_describe_bare(visitor, pv)
        return

    # DESCRIBE ?var WHERE { ... } — peel off the SELECT-shaped
    # wrappers and drive the underlying pattern. Like CONSTRUCT,
    # we DON'T want the Project's ``RETURN { ... }`` so we strip
    # it before recursing.
    inner, slices = peel_solution_wrappers(inner)
    visitor.visit(inner)
    for s in slices:
        visitor._apply_slice(s)

    described: list[str] = []
    for term in pv:
        if isinstance(term, Variable):
            described.append(_describe_variable_subquery(visitor, term))
            continue
        if isinstance(term, URIRef):
            # ``DESCRIBE <iri> WHERE { … }`` is the legacy "describe
            # a constant in the context of a WHERE-derived alias
            # set". The inner pattern already opened a FOR; we
            # piggy-back its alias context.
            described.append(_describe_uri_subquery(visitor, term))
            continue
        raise UnsupportedSparqlError(f"DESCRIBE term type {type(term).__name__!r} is not supported")

    if len(described) == 1:
        visitor.builder.return_triples_subquery(described[0])
    else:
        # Multiple described resources in one query: one flat list per
        # binding row. ``APPEND(a, b, c)`` read ``c`` as its *unique*
        # flag and dropped the third resource's triples (#150).
        payload = "FLATTEN([" + ", ".join(f"({d})" for d in described) + "])"
        visitor.builder.return_triples_subquery(payload)


def _describe_variable_subquery(visitor: AlgebraVisitor, var: Variable) -> str:
    """Return the AQL sub-FOR that expands ``?var`` into triples.

    Dispatches on whether the variable was bound by a PG/LPG type
    pattern (we have a FOR alias and emit an ATTRIBUTES fan-out)
    or by an RPT type pattern (we re-scan the triples table
    filtered by ``subject_column == <subject_expr>``).
    """

    name = str(var)
    rpt_class = visitor.state.var_to_rpt_class.get(name)
    if rpt_class is not None:
        subj_expr = visitor.state.var_to_expr.get(name)
        if subj_expr is None:
            raise AqlEmitError(f"DESCRIBE ?{name} on an RPT-bound variable is missing its subject expression")
        return _describe_rpt_subquery(visitor, subj_expr, rpt_class)
    alias = visitor.state.var_to_doc_alias.get(name)
    if alias is None:
        raise UnsupportedSparqlError(
            f"DESCRIBE ?{name} is unbound; the WHERE pattern must "
            f"bind every described variable to a physical document"
        )
    return _describe_pg_attributes_subquery(visitor, alias)


def _describe_uri_subquery(visitor: AlgebraVisitor, uri: URIRef) -> str:
    """Return the AQL that expands ``<iri>`` into triples in the context
    of an already-open WHERE-derived FOR: :func:`_describe_constants`,
    a self-contained sub-query, so the WHERE's rows are not multiplied.
    """

    return _describe_constants(visitor, [uri])


def _describe_constants(visitor: AlgebraVisitor, uris: list[Any]) -> str:
    """Return an AQL expression for the list of every triple about the
    constant IRIs *uris*, wherever the mapping can store them (#150).

    Read the default collection only, they failed with "collection not
    found" in a mapping without one (the service's: strict subject
    resolution), and missed every IRI a class places elsewhere. Now:

    * documents, from every document collection
      (:meth:`SchemaResolver.store_sources`) at once, matched on
      their IRI in each collection's ``_uri`` index, held to the tenant
      as a document no class opened is (:func:`.tenant_scope.tenant_test`), and
      fanned out into their attributes as ``DESCRIBE ?s`` does;
    * triples tables (RPT), scanned on their subject column, under their
      class's tenant filter.

    A copy of an IRI in two collections describes both; the renderer
    reads the triples into one graph, so a shared one comes back once.
    """
    if not all(isinstance(u, URIRef) for u in uris):
        raise UnsupportedSparqlError("DESCRIBE without WHERE takes IRIs only")
    collections, tables = visitor.resolver.store_sources()
    if not collections and not tables:
        raise SchemaResolutionError(
            f"cannot DESCRIBE {', '.join(str(u) for u in uris)}: the mapping places no "
            f"class in a collection, and strict subject resolution is enabled (no "
            f"default-collection fallback)"
        )
    values = "[" + ", ".join(visitor.builder.bind(str(u), hint="uri") for u in uris) + "]"
    indexes = visitor.resolver.uri_indexes
    parts: list[str] = []
    if collections:
        child = visitor.builder.create_child()

        def scan(builder: AqlQueryBuilder, collection: str) -> str:
            # Each collection's ``_uri`` index serves the match; the
            # active named-graph scope applies as a type pattern's does.
            alias = builder.fresh_alias()
            builder.for_(alias, collection)
            builder.filter_raw(subject_in(alias, values))
            scope = graph_scope_test(visitor, alias)
            if scope is not None:
                builder.filter_raw(scope)
            if indexes is not None and indexes.scanned(collection, [collection]):
                visitor.resolver.warn_unindexed_uri(collection)
            return alias

        if len(collections) == 1:
            doc = scan(child, collections[0])
        else:
            arms: list[str] = []
            for collection in collections:
                arm = child.create_child()
                arm.return_scalar(scan(arm, collection))
                arms.append(child.absorb_child(arm))
            # After the arms, so the row's alias is not one of theirs.
            doc = child.fresh_alias()
            child.for_union(doc, arms, scans_documents=True)
        tenant = tenant_test(visitor, doc, builder=child)
        if tenant is not None:
            child.filter_raw(tenant)
        child.return_scalar(f"({_describe_pg_attributes_subquery(visitor, doc)})")
        parts.append(visitor.builder.absorb_child(child))
    for table in tables:
        # A table a tenant-scoped RPT class uses is refused, whichever
        # class reads it (PRD §6.5.1), as every other read of it is.
        refuse_tenant_scoped_triples(visitor, table.collection)
        child = visitor.builder.create_child()
        row = child.fresh_alias(prefix="d")
        child.for_(row, table.collection)
        child.filter_raw(f"{attribute_ref(row, table.subject_column)} IN {values}")
        scope = graph_scope_test(visitor, row)
        if scope is not None:
            child.filter_raw(scope)
        child.return_scalar(
            f"{{subject: {attribute_ref(row, table.subject_column)}, "
            f"predicate: {attribute_ref(row, table.predicate_column)}, "
            f"object: {triple_object_ref(row, table)}}}"
        )
        parts.append(f"[({visitor.builder.absorb_child(child)})]")
    # A document part is one triple list per document, a table part one
    # list of triples (wrapped once more): FLATTEN to depth 2 yields the
    # triples, whatever the mix.
    return "FLATTEN([" + ", ".join(f"({p})" for p in parts) + "], 2)"


def _describe_pg_attributes_subquery(visitor: AlgebraVisitor, alias: str) -> str:
    """Return ``(FOR k IN ATTRIBUTES(<alias>) FILTER k NOT IN [<sys>]
    RETURN { subject: <alias>._uri, predicate: k, object: <alias>[k] })``.

    Mirrors the legacy ``describe-query-helper.js#buildPropertyExtraction``
    loop. The system-attribute exclusion list is the same five fields
    the legacy used — they're ArangoDB-internal metadata that has
    no RDF analogue.
    """

    # Match the legacy: hide ``_id``/``_key``/``_rev`` (ArangoDB
    # internal metadata) plus our resolver-synthesised ``_uri`` and
    # ``_type`` (covered separately by the ``rdf:type`` triple when
    # the inner BGP carries one). Keep the literal list inline —
    # binding it would force five extra ``@_pN`` placeholders for
    # zero readability gain.
    return (
        f"FOR k IN ATTRIBUTES({alias}) "
        f"FILTER k NOT IN ['_id', '_key', '_rev', '_uri', '_type'] "
        f"RETURN {{subject: {subject_ref(alias)}, predicate: k, "
        f"object: {alias}[k]}}"
    )


def _describe_rpt_subquery(
    visitor: AlgebraVisitor,
    subject_expr: str,
    rpt_class: ResolvedClass,
) -> str:
    """Return the AQL sub-FOR that scans the RPT triples table for
    every row whose ``subject_column`` matches *subject_expr*.

    ``subject_expr`` is the AQL expression the outer WHERE already
    bound to the SPARQL subject — typically ``t1.subject_uri``
    from the type-pattern FOR. The sub-FOR opens a *second* alias
    over the same triples collection so it can scan every triple
    (not just the ``rdf:type`` row the type pattern keyed on).
    Mirrors ``rpt-translator.js#translateDescribeRPT``.
    """

    alias = visitor.builder.fresh_alias(prefix="d")
    coll_ref = visitor.builder.bind_collection(rpt_class.collection)
    coalesce = triple_object_ref(alias, rpt_class)
    return (
        f"FOR {alias} IN {coll_ref} "
        f"FILTER {attribute_ref(alias, rpt_class.subject_column)} == {subject_expr} "
        f"RETURN {{subject: {attribute_ref(alias, rpt_class.subject_column)}, "
        f"predicate: {attribute_ref(alias, rpt_class.predicate_column)}, "
        f"object: {coalesce}}}"
    )


def _emit_describe_bare(visitor: AlgebraVisitor, resources: list[Any]) -> None:
    """Emit AQL for ``DESCRIBE <iri> [<iri> ...]`` (no WHERE): one row,
    the triples of every described IRI wherever the mapping stores them
    (:func:`_describe_constants`, #150)."""

    payload = _describe_constants(visitor, resources)
    # One result row per triple, so the row count and the result-row cap
    # count triples, as one row per document did before.
    triple = visitor.builder.fresh_alias(prefix="t")
    visitor.builder.for_inline(triple, payload)
    visitor.builder.return_triples_subquery(f"[{triple}]")
