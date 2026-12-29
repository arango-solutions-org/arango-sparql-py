"""Parsed SPARQL → AQL: the steps every translation runs, in their one order.

:func:`arango_sparql.api.translate` and
:func:`arango_sparql.partition.translate_partition` differ in what they accept
and in what they return; what they do to a parsed query is this. A check added
here reaches both.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from .bgp_order import collect_query_triples
from .builder import AqlQueryBuilder
from .dataset_clause import warn_ignored_dataset
from .extension_iris import check_extension_iris
from .parser import ParsedSparql
from .resolver import SchemaResolver
from .search_limits import narrowed_searches
from .term_joins import check_term_joins
from .visitor import AlgebraVisitor

_SCHEMA_WARNING_CODE_PREFIX = "W_SCHEMA_"


@dataclass(frozen=True)
class TranslatedQuery:
    """One translated query, before a caller shapes its own result from it."""

    aql: str
    bind_vars: dict[str, Any]
    warnings: list[dict[str, Any]]
    """The resolver's schema advisories, then the builder's: an operator
    usually fixes the mapping first, and the AQL warnings often go with it."""
    terms: dict[str, dict[str, str]]
    bound_variables: tuple[str, ...]
    """The variables the pattern bound, in binding order (``SELECT *``)."""

    @property
    def schema_warnings(self) -> list[dict[str, Any]]:
        """The subset of :attr:`warnings` about the schema mapping."""
        return [w for w in self.warnings if str(w.get("code", "")).startswith(_SCHEMA_WARNING_CODE_PREFIX)]


def translate_parsed(
    parsed: ParsedSparql,
    *,
    resolver: SchemaResolver,
    params: dict[str, Any] | None = None,
    tenant_id: str | None = None,
    extra_projection: Sequence[str] = (),
    keep_boxes: bool = False,
) -> TranslatedQuery:
    """Translate *parsed* against *resolver*.

    *params* are the caller's own bind variables, *extra_projection* the
    variables to return besides the query's, and *keep_boxes* leaves a constant
    carried as an RDF term boxed in the rows (``term_boxes.py``).
    """
    check_extension_iris(parsed.algebra, resolver)
    # A join on terms its AQL would compare by value alone is answered with
    # the constants it needs boxed, or refused (#233).
    term_plan = check_term_joins(parsed.algebra, resolver.ontology, resolver.geometry_datatype)
    builder = AqlQueryBuilder(seed_params=params or {})
    warn_ignored_dataset(parsed.algebra, builder)
    # A traversal on a cluster must name what it may reach (ERR 1521).
    builder.declare_traversal_vertices(resolver.vertex_collections(), resolver.traversal_reach())
    # This translation's advisories only, even on a resolver reused across
    # translations (#157).
    with resolver.collecting_warnings() as resolver_warnings:
        visitor = AlgebraVisitor(
            builder=builder,
            resolver=resolver,
            explicit_projection=parsed.explicit_projection,
            describe_resources=parsed.describe_resources,
            base_iri=parsed.base_iri,
            tenant_id=tenant_id,
            extra_projection=list(extra_projection),
            query_triples=collect_query_triples(parsed.algebra),
            unbox_results=not keep_boxes,
        )
        visitor.state.term_plan = term_plan
        visitor.state.narrowed_searches = narrowed_searches(parsed.algebra, resolver.predicates)
        visitor.visit(parsed.algebra)
        aql, bind_vars = builder.finalize()
    return TranslatedQuery(
        aql=aql,
        bind_vars=bind_vars,
        warnings=[*resolver_warnings, *builder.warnings],
        terms={var: term.as_json() for var, term in term_plan.column_terms(boxes_kept=keep_boxes).items()},
        bound_variables=tuple(visitor.state.var_to_expr),
    )
