"""Check ontology query templates against an ArangoDB source (ADR-0018 D4/D5).

The fabric's ``ontology-query-templates`` library owns reading, plan compile,
and SHACL static rules. This module is the ArangoDB half of D4/D5:

1. Refuse SPARQL Update (templates are read-only).
2. Translate with SHACL blanks filled as AQL bind parameters
   (:func:`arango_sparql.api.translate` ``bindings=``).
3. Optionally test-run under the same row/time caps used for query mining.
4. Skip and log failures the way a broken override is skipped today, recording
   the layout version the check ran against.

Relational / Ontop checks stay in the fabric.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from .api import translate
from .errors import SparqlError
from .query_mining.binding import SourceRejected, run_read_only
from .service.protocol.update_detect import is_sparql_update
from .translate.resolver import SchemaResolver

logger = logging.getLogger(__name__)

__all__ = [
    "TemplateCheckOutcome",
    "TemplateToCheck",
    "check_arango_template",
    "check_arango_templates",
]


@dataclass(frozen=True)
class TemplateToCheck:
    """One template handed to :func:`check_arango_template`."""

    template_id: str
    sparql: str
    sample_bindings: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class TemplateCheckOutcome:
    """Result of checking one template against one ArangoDB source layout."""

    template_id: str
    ok: bool
    reason: str | None = None
    aql: str | None = None
    bind_vars: dict[str, Any] | None = None
    layout_version: str | None = None
    rows: int | None = None


def check_arango_template(
    item: TemplateToCheck,
    *,
    resolver: SchemaResolver,
    db: Any | None = None,
    layout_version: str | None = None,
    tenant_id: str | None = None,
) -> TemplateCheckOutcome:
    """Translate (and optionally sample-run) one template against *resolver*.

    When *db* is ``None``, only the read-only and translate steps run — enough
    for unit tests and for a dry startup before a database is attached. When
    *db* is set, the translated AQL is executed read-only under mining caps
    (:func:`~arango_sparql.query_mining.binding.run_read_only`).

    Failures are not raised: the outcome carries ``ok=False`` and a reason, and
    a warning is logged naming the template — callers skip it the way a broken
    override is skipped.
    """
    tid = item.template_id
    if is_sparql_update(item.sparql):
        reason = "refused: SPARQL Update (templates are read-only)"
        logger.warning("template %s skipped: %s", tid, reason)
        return TemplateCheckOutcome(
            template_id=tid,
            ok=False,
            reason=reason,
            layout_version=layout_version,
        )

    try:
        result = translate(
            item.sparql,
            resolver=resolver,
            bindings=dict(item.sample_bindings or {}),
            tenant_id=tenant_id,
        )
    except (SparqlError, ValueError) as exc:
        reason = f"translate failed: {exc}"
        logger.warning("template %s skipped: %s", tid, reason)
        return TemplateCheckOutcome(
            template_id=tid,
            ok=False,
            reason=reason,
            layout_version=layout_version,
        )

    if db is None:
        return TemplateCheckOutcome(
            template_id=tid,
            ok=True,
            aql=result.aql,
            bind_vars=dict(result.bind_vars),
            layout_version=layout_version,
        )

    try:
        rows = run_read_only(db, result.aql, result.bind_vars)
    except SourceRejected as exc:
        reason = f"sample run failed: {exc}"
        logger.warning("template %s skipped: %s", tid, reason)
        return TemplateCheckOutcome(
            template_id=tid,
            ok=False,
            reason=reason,
            aql=result.aql,
            bind_vars=dict(result.bind_vars),
            layout_version=layout_version,
        )

    return TemplateCheckOutcome(
        template_id=tid,
        ok=True,
        aql=result.aql,
        bind_vars=dict(result.bind_vars),
        layout_version=layout_version,
        rows=len(rows),
    )


def check_arango_templates(
    items: Iterable[TemplateToCheck],
    *,
    resolver: SchemaResolver,
    db: Any | None = None,
    layout_version: str | None = None,
    tenant_id: str | None = None,
) -> list[TemplateCheckOutcome]:
    """Check each template; return every outcome (ok and skipped) in order."""
    return [
        check_arango_template(
            item,
            resolver=resolver,
            db=db,
            layout_version=layout_version,
            tenant_id=tenant_id,
        )
        for item in items
    ]
