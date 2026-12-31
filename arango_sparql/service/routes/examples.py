"""What the Workbench offers a user to start from in the connected database.

``GET /examples`` — verified examples mined from it.
Ported from arango-cypher-py's ``service/routes/examples.py`` (PRD §7.7).
Written offline by ``arango-sparql-py mine-examples`` into the database's
``arango_sparql_examples`` collection; served here without an LLM, so a
deployment with no API key still shows them. Scoped to the session's database
and, when one is bound, its named graph.

``GET /sample-queries`` — SPARQL written from its schema (PRD §10.7), so that
there is a query that works before anything has been mined. arango-cypher-py's
route of that name reads its test corpora, which fit only their own data.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from arango.exceptions import ArangoError
from fastapi import Depends, HTTPException, Query, Request

from ...api import TranslateResult, translate
from ...errors import SparqlError
from ...query_mining.harvest import harvest_saved_queries, suggestion_prompts
from ...query_mining.store import MAX_LIST, collection_name, list_examples
from ...schema.acquire import AnalyzerNotInstalledError
from ...schema.sample_queries import sample_queries
from ...schema.vocabulary import default_namespace
from ...translate.mapping import MappingError
from ...translate.owl import mapping_to_turtle
from ..app import app
from ..execution import execute_capped
from ..mapping import _resolver_or_422
from ..models import SampleQueriesResponse, SampleQueryModel, TranslateRequest
from ..observability import log_endpoint_timing
from ..security import _check_compute_rate_limit, _get_session, _sanitize_error, _Session, _typed_refusal
from ..tenant import resolve_tenant_id
from .schema import _analyzer_503, _session_schema
from .sparql import _analyzer_bundle_for_session

logger = logging.getLogger("arango_sparql.service.routes.examples")


@app.get("/examples")
def mined_examples(
    limit: int = Query(50, ge=1, le=MAX_LIST),
    session: _Session = Depends(_get_session),
) -> dict[str, Any]:
    """The session database's verified examples, plus prompts for the saved
    queries mining has not verified yet.

    A prompt is the saved query's name. The description, the query text
    and its bind values are not returned. ``prompts`` is empty when the
    visualizer collections cannot be read; the verified examples still are.
    """
    t0 = time.perf_counter()
    graph = getattr(session, "graph_name", None)
    try:
        examples = list_examples(session.db, graph=graph, limit=limit)
    except ArangoError as exc:
        logger.warning("listing mined examples from %s failed: %s", collection_name(), exc)
        log_endpoint_timing("/examples", round((time.perf_counter() - t0) * 1000, 1), status="error")
        raise HTTPException(
            status_code=502,
            detail={
                "error": _sanitize_error(f"Could not read {collection_name()}: {exc}"),
                "code": "E_EXAMPLES_UNAVAILABLE",
            },
        ) from exc
    prompts: list[dict[str, str | None]] = []
    try:
        # One read per connection. The workbench filters by the selected
        # graph, so a graph switch does not wait on another read. Harvest
        # every graph here; scoping to the session graph would hide the
        # others after the user changes the picker.
        report = harvest_saved_queries(session.db, graph=None)
        covered: set[tuple[str, str]] = set()
        for example in examples:
            src = example.get("source")
            if not isinstance(src, dict):
                continue
            col, key = src.get("collection"), src.get("key")
            if isinstance(col, str) and isinstance(key, str):
                covered.add((col, key))
        prompts = suggestion_prompts(report.queries, covered=covered)
    except ArangoError as exc:
        logger.warning("listing saved-query prompts failed: %s", exc)
    log_endpoint_timing(
        "/examples",
        round((time.perf_counter() - t0) * 1000, 1),
        examples=len(examples),
        prompts=len(prompts),
        graph=graph or "",
    )
    return {"examples": examples, "prompts": prompts}


#: How long one try of a sample may run in the database.
_TRY_SECONDS = 1.0


@app.get("/sample-queries", response_model=SampleQueriesResponse)
def sample_queries_endpoint(
    request: Request,
    _: None = Depends(_check_compute_rate_limit),
    session: _Session = Depends(_get_session),
) -> SampleQueriesResponse:
    """SPARQL samples on the session database's own classes and relationships.

    Each one is translated here first, as ``/translate`` would for this
    request, and left out if that refuses it. The one that follows two
    relationships is also run, for at most a second a try, since the schema
    cannot say that they meet. ``status="pending"`` while the
    database has not been analyzed yet, as in ``GET /schema/introspect``.
    """
    t0 = time.perf_counter()
    try:
        bundle, _cache_hit, _warming = _session_schema(session, strategy="auto", include_owl=True)
    except AnalyzerNotInstalledError as exc:
        raise _analyzer_503(exc) from exc
    except MappingError as exc:
        raise _typed_refusal(exc) from exc
    if bundle is None:
        log_endpoint_timing(
            "/sample-queries", round((time.perf_counter() - t0) * 1000, 1), status="pending", samples=0
        )
        return SampleQueriesResponse(status="pending")
    ontology = bundle.owl_turtle or mapping_to_turtle(bundle)
    namespace = default_namespace(ontology)
    samples = []
    if namespace:
        tenant_id = resolve_tenant_id(request)
        resolver = _resolver_or_422(
            # Not validated: our own ontology may be longer than a request's may be.
            TranslateRequest.model_construct(sparql="", ontology_ttl=ontology),
            analyzer_bundle=_analyzer_bundle_for_session(session),
            tenant_id=tenant_id,
        )

        def translated(sparql: str) -> TranslateResult | None:
            try:
                return translate(sparql, resolver=resolver, tenant_id=tenant_id)
            except SparqlError as exc:
                # The code only: the message can name a collection (PRD §17.3).
                logger.info("a sample query was left out: %s", exc.code)
                return None

        def answers(sparql: str) -> bool:
            query = translated(sparql)
            if query is None:
                return False
            try:
                cursor = execute_capped(
                    session.db, query.aql, query.bind_vars, route="/sample-queries", timeout_s=_TRY_SECONDS
                )
                return any(True for _ in cursor)
            except (ArangoError, HTTPException) as exc:  # refused, or stopped at the time limit
                logger.info("a sample query was left out: %s", type(exc).__name__)
                return False

        samples = sample_queries(
            bundle,
            namespace=namespace,
            translates=lambda sparql: translated(sparql) is not None,
            answers=answers,
        )
    log_endpoint_timing(
        "/sample-queries",
        round((time.perf_counter() - t0) * 1000, 1),
        status="ready",
        samples=len(samples),
    )
    return SampleQueriesResponse(
        queries=[
            SampleQueryModel(id=s.id, description=s.description, category=s.category, sparql=s.sparql)
            for s in samples
        ]
    )
