"""Prometheus metrics on their own port (PRD §9.5, §17.2; threat model §8.6 T14).

The service keeps its metrics in one :class:`~prometheus_client.CollectorRegistry`
and serves them from a separate listener, never from the API port: an operator
scrapes ``:METRICS_PORT/metrics`` from inside the cluster and must not expose
that port. :func:`start_metrics_server` opens the listener once, from the app's
startup (``app.py``), so every launcher (``main.py``, ``arango-sparql-py serve``,
the BYOC ``entrypoint``) gets it, and a test client that never starts the app
does not.

:class:`MetricsMiddleware` records every HTTP request:

* ``<ns>_requests_total{route, status_code[, tenant]}``
* ``<ns>_request_duration_seconds{route, status_code}`` (histogram)
* ``<ns>_errors_total{code, route}``: every response with status 400 or more,
  by the stable ``code`` its JSON body carries (``detail.code``, or ``code``
  in the SPARQL Protocol's flat body); ``HTTP_<status>`` when it has none.
  Only error bodies are read, and at most :data:`MAX_ERROR_BODY_BYTES` of one.

and the NL routes record each LLM call (``routes/nl.py``):

* ``<ns>_llm_calls_total{provider, model, outcome}``: ``ok`` for a first
  call, ``repair`` for a repair call, ``fail`` for one that raised
* ``<ns>_llm_cost_usd_total{provider, model}``: the estimated cost; an
  unpriced model adds 0 (``nl2sparql/cost.py``)

The query routes record each translation they answer with:

* ``<ns>_translate_aql_size_bytes{feature_set}`` (histogram): the AQL's size, by
  the SPARQL features the query uses (``translate/features.py``)
* ``<ns>_warnings_total{code}``: each advisory of the translation, of the NL
  pipeline, of a truncated result, of an OWL import, and of a schema analysis
  (once, when it runs, not each time its cached result is served)

and the schema routes each schema they read or build (``routes/schema.py``):

* ``<ns>_schema_acquisitions_total{outcome}``: ``hit`` for a request served
  from the cache; an analysis that ran is one of ``miss``,
  ``fallback_heuristic`` (the analyzer was unavailable) or ``fail``

besides ``<ns>_active_sessions`` and ``<ns>_schema_cache_size{tier}``
(gauges, read at scrape time), ``<ns>_llm_hourly_budget_usd`` (a gauge holding
``LLM_HOURLY_BUDGET_USD``, for the alert that compares spend with it) and
``<ns>_build_info{version, git_sha, python_version}`` (always 1).

``route`` is the matched route template (``/mapping/{name}``), never the raw
path, so a client cannot mint a series per URL: a request no route matched is
``unmatched``, and the bundled UI is ``ui``. The ``tenant`` label is off unless
``METRICS_LABEL_TENANT`` is true (§17.2). The tenant comes from the client's
``X-Tenant-Id`` header, so at most :data:`MAX_TENANT_LABEL_VALUES` distinct
values are labelled; the rest count as ``other``. No metric carries a session.
"""

from __future__ import annotations

import json
import logging
import math
import os
import platform
import re
import threading
import time
from collections.abc import Awaitable, Callable, Iterable
from typing import Any

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram

from .. import __version__
from .._env import read_flag

logger = logging.getLogger("arango_sparql.service.metrics")

DEFAULT_PORT = 9090
DEFAULT_NAMESPACE = "arango_sparql"

#: PRD §9.5: request-duration buckets, in seconds.
DURATION_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)

#: ``translate_aql_size_bytes`` buckets: 256 bytes to 256 KiB.
AQL_SIZE_BUCKETS = tuple(float(2**n) for n in range(8, 19))
#: The ``feature_set`` of a query that uses none of the named features.
NO_FEATURES = "none"

#: ``schema_acquisitions_total``'s ``outcome`` values.
SCHEMA_OUTCOMES = ("hit", "miss", "fail", "fallback_heuristic")
#: ``schema_cache_size``'s ``tier`` for the in-process cache.
L1_TIER = "l1_inproc"

DEFAULT_LLM_HOURLY_BUDGET_USD = 5.0

#: Distinct ``tenant`` label values kept when the label is on. The value is
#: client-supplied, so without a ceiling each new header value would be a new
#: series held for the scrape store's retention window.
MAX_TENANT_LABEL_VALUES = 100
OTHER_TENANT = "other"

#: The label value for a request no route matched, and for the bundled UI.
UNMATCHED_ROUTE = "unmatched"
UI_ROUTE = "ui"

#: The most bytes of one error response read for its ``code``. Error bodies are
#: small; a larger one is counted as ``HTTP_<status>``.
MAX_ERROR_BODY_BYTES = 64 * 1024
#: A stable error code. Anything else a body calls a code counts as ``other``.
_ERROR_CODE = re.compile(r"^E_[A-Z0-9_]{1,64}$")
#: A stable warning code. The service's start with ``W_``; the analyzer's need not,
#: and an NL answer can carry a refusal's ``E_`` code as a warning.
_WARNING_CODE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
OTHER_CODE = "other"

_PROMETHEUS_NAME = re.compile(r"^[a-zA-Z_:][a-zA-Z0-9_:]*$")


# ---------------------------------------------------------------------------
# Settings (Appendix A.7)
# ---------------------------------------------------------------------------


def metrics_enabled() -> bool:
    """``METRICS_ENABLED`` (default true): whether the metrics listener starts."""
    return read_flag(os.getenv("METRICS_ENABLED"), name="METRICS_ENABLED", default=True)


def label_tenant() -> bool:
    """``METRICS_LABEL_TENANT`` (default false): whether request counts carry ``tenant``."""
    return read_flag(os.getenv("METRICS_LABEL_TENANT"), name="METRICS_LABEL_TENANT", default=False)


def metrics_port() -> int:
    """``METRICS_PORT`` (default 9090)."""
    raw = os.getenv("METRICS_PORT", "").strip()
    if not raw:
        return DEFAULT_PORT
    try:
        port = int(raw)
    except ValueError:
        port = 0
    if 1 <= port <= 65535:
        return port
    logger.warning("METRICS_PORT=%r is not a port number; using the default, %d", raw, DEFAULT_PORT)
    return DEFAULT_PORT


def metrics_namespace() -> str:
    """``METRICS_NAMESPACE`` (default ``arango_sparql``): the metric-name prefix."""
    raw = os.getenv("METRICS_NAMESPACE", "").strip()
    if not raw:
        return DEFAULT_NAMESPACE
    if _PROMETHEUS_NAME.match(raw):
        return raw
    logger.warning(
        "METRICS_NAMESPACE=%r is not a Prometheus name; using the default, %s", raw, DEFAULT_NAMESPACE
    )
    return DEFAULT_NAMESPACE


def llm_hourly_budget_usd() -> float:
    """``LLM_HOURLY_BUDGET_USD`` (default 5.00): what alert ``SparqlLLMCostBudget`` allows an hour.

    Reporting only: the service never refuses a call for it. ``0`` alerts on any spend.
    """
    raw = os.getenv("LLM_HOURLY_BUDGET_USD", "").strip()
    if not raw:
        return DEFAULT_LLM_HOURLY_BUDGET_USD
    try:
        budget = float(raw)
    except ValueError:
        budget = math.nan
    if math.isfinite(budget) and budget >= 0:
        return budget
    logger.warning(
        "LLM_HOURLY_BUDGET_USD=%r is not an amount; using the default, %.2f",
        raw,
        DEFAULT_LLM_HOURLY_BUDGET_USD,
    )
    return DEFAULT_LLM_HOURLY_BUDGET_USD


# ---------------------------------------------------------------------------
# The registry
# ---------------------------------------------------------------------------


class ServiceMetrics:
    """The service's metrics, in a registry of their own.

    Built once at import (:data:`METRICS`) from the settings above; tests build
    their own with other settings.
    """

    def __init__(self, *, namespace: str, tenant_label: bool) -> None:
        self.registry = CollectorRegistry(auto_describe=True)
        self.namespace = namespace
        self.tenant_label = tenant_label
        self._tenants: set[str] = set()
        self._tenants_lock = threading.Lock()
        request_labels = ["route", "status_code", *(["tenant"] if tenant_label else [])]
        self.requests = Counter(
            "requests_total",
            "HTTP requests answered, by route template and status code.",
            request_labels,
            namespace=namespace,
            registry=self.registry,
        )
        self.duration = Histogram(
            "request_duration_seconds",
            "Time to answer an HTTP request, by route template and status code.",
            ["route", "status_code"],
            namespace=namespace,
            buckets=DURATION_BUCKETS,
            registry=self.registry,
        )
        self.active_sessions = Gauge(
            "active_sessions",
            "Sessions in this process's session table.",
            namespace=namespace,
            registry=self.registry,
        )
        self.build_info = Gauge(
            "build_info",
            "Always 1; labels name the build.",
            ["version", "git_sha", "python_version"],
            namespace=namespace,
            registry=self.registry,
        )
        # Nothing in a deployed image records its commit yet (PRD §9.5).
        self.build_info.labels(__version__, "unknown", platform.python_version()).set(1)
        self.errors = Counter(
            "errors_total",
            "Error responses (status 400 or more), by error code and route template.",
            ["code", "route"],
            namespace=namespace,
            registry=self.registry,
        )
        self.llm_calls = Counter(
            "llm_calls_total",
            "LLM calls made for NL routes, by provider, model and outcome (ok, repair, fail).",
            ["provider", "model", "outcome"],
            namespace=namespace,
            registry=self.registry,
        )
        self.llm_cost = Counter(
            "llm_cost_usd_total",
            "Estimated LLM spend in US dollars; an unpriced model adds 0.",
            ["provider", "model"],
            namespace=namespace,
            registry=self.registry,
        )

        self.embedding_calls = Counter(
            "embedding_calls_total",
            "Texts sent to the embedding provider for a vector search, by model and outcome (ok, fail).",
            ["model", "outcome"],
            namespace=namespace,
            registry=self.registry,
        )
        self.llm_hourly_budget = Gauge(
            "llm_hourly_budget_usd",
            "LLM_HOURLY_BUDGET_USD: the hourly LLM spend the cost alert allows, in US dollars.",
            namespace=namespace,
            registry=self.registry,
        )
        self.aql_size = Histogram(
            "translate_aql_size_bytes",
            "Size of the AQL a query was translated to, by the SPARQL features it uses.",
            ["feature_set"],
            namespace=namespace,
            buckets=AQL_SIZE_BUCKETS,
            registry=self.registry,
        )
        self.warnings = Counter(
            "warnings_total",
            "Warnings emitted, by code.",
            ["code"],
            namespace=namespace,
            registry=self.registry,
        )
        self.schema_acquisitions = Counter(
            "schema_acquisitions_total",
            "Schemas served from the cache (hit) and analyses run (miss, fallback_heuristic, fail).",
            ["outcome"],
            namespace=namespace,
            registry=self.registry,
        )
        for outcome in SCHEMA_OUTCOMES:
            # Present from the start, so a rate sees the first failure.
            self.schema_acquisitions.labels(outcome)
        self.schema_cache_size = Gauge(
            "schema_cache_size",
            "Database schemas held in this process's cache.",
            ["tier"],
            namespace=namespace,
            registry=self.registry,
        )

    def tenant_value(self, tenant: str | None) -> str:
        """The ``tenant`` label for *tenant*: ``""`` for none, ``other`` past the ceiling."""
        if not tenant:
            return ""
        with self._tenants_lock:
            if tenant in self._tenants:
                return tenant
            if len(self._tenants) < MAX_TENANT_LABEL_VALUES:
                self._tenants.add(tenant)
                return tenant
        return OTHER_TENANT

    def observe(self, *, route: str, status_code: int, seconds: float, tenant: str | None) -> None:
        status = str(status_code)
        if self.tenant_label:
            self.requests.labels(route, status, self.tenant_value(tenant)).inc()
        else:
            self.requests.labels(route, status).inc()
        self.duration.labels(route, status).observe(seconds)

    def observe_error(self, *, route: str, code: str) -> None:
        self.errors.labels(code, route).inc()

    def observe_llm_call(
        self, *, provider: str | None, model: str | None, outcome: str, cost_usd: float
    ) -> None:
        """One LLM call. *provider* and *model* come from server configuration, never a request."""
        provider, model = provider or "unknown", model or "unknown"
        self.llm_calls.labels(provider, model, outcome).inc()
        if cost_usd > 0:
            self.llm_cost.labels(provider, model).inc(cost_usd)
        else:
            # Keep the series present, so a rate over it reads 0 rather than nothing.
            self.llm_cost.labels(provider, model)

    def observe_embedding_call(self, *, model: str, outcome: str) -> None:
        """One call to the embedding provider; a cached embedding makes none. *model* is
        from server configuration, never a request."""
        self.embedding_calls.labels(model, outcome).inc()

    def observe_translation(self, result: Any) -> None:
        """One translation answered: a ``TranslateResult`` or an NL ``PipelineOutcome``.

        An outcome with no AQL (the translation failed) has only warnings to count.
        """
        if result.aql:
            feature_set = ",".join(result.features) or NO_FEATURES
            self.aql_size.labels(feature_set).observe(len(result.aql.encode("utf-8")))
        self.observe_warnings(result.warnings or ())

    def observe_warnings(self, warnings: Iterable[Any]) -> None:
        """Count *warnings*. One of severity ``info`` describes normal operation and is not one."""
        for warning in warnings:
            if isinstance(warning, dict) and warning.get("severity") != "info":
                self.observe_warning(warning.get("code"))

    def observe_warning(self, code: Any) -> None:
        known = isinstance(code, str) and _WARNING_CODE.match(code)
        self.warnings.labels(code if known else OTHER_CODE).inc()

    def observe_schema_acquisition(self, outcome: str) -> None:
        """*outcome* is one of :data:`SCHEMA_OUTCOMES`."""
        self.schema_acquisitions.labels(outcome).inc()


def _count_sessions() -> int:
    from .security import _sessions

    return len(_sessions)


def _count_cached_schemas() -> int:
    from .routes.schema import _resolve_schema_cache

    return len(_resolve_schema_cache())


METRICS = ServiceMetrics(namespace=metrics_namespace(), tenant_label=label_tenant())
METRICS.active_sessions.set_function(_count_sessions)
METRICS.schema_cache_size.labels(L1_TIER).set_function(_count_cached_schemas)
METRICS.llm_hourly_budget.set(llm_hourly_budget_usd())


# ---------------------------------------------------------------------------
# Recording requests
# ---------------------------------------------------------------------------


def route_label(scope: dict[str, Any]) -> str:
    """The route template the router matched for *scope*, or a fixed stand-in."""
    route = scope.get("route")
    if route is None:
        return UNMATCHED_ROUTE
    path = getattr(route, "path", None)
    if not path or path == "/":
        # The bundled UI is mounted at "/" (static.py); a root-path API route
        # would also land here, and there is none.
        return UI_ROUTE if getattr(route, "name", None) == "spa" else (path or UNMATCHED_ROUTE)
    return str(path)


class MetricsMiddleware:
    """ASGI middleware: count and time every HTTP request into :data:`METRICS`.

    Raw ASGI, like :class:`~.observability.CorrelationIdMiddleware`, so a
    streamed response is not buffered. It is the outermost middleware
    (``service/__init__.py``), so a request another middleware refuses is
    counted too; such a request never reaches the router and is ``unmatched``.
    The router writes the matched route into the shared scope, so it is read
    after the app has answered. A request that raises before sending a status
    counts as 500. The tenant is read from the headers the way the log context
    reads it, because the correlation middleware has reset that context by now.
    """

    def __init__(self, app: Callable[..., Awaitable[None]], *, metrics: ServiceMetrics | None = None) -> None:
        self.app = app
        self.metrics = metrics

    async def __call__(self, scope: dict[str, Any], receive: Callable, send: Callable) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        metrics = self.metrics or METRICS
        status = 500
        started = time.perf_counter()
        error_body: bytearray | None = None

        async def _send(message: dict[str, Any]) -> None:
            nonlocal status, error_body
            if message["type"] == "http.response.start":
                status = int(message["status"])
                if status >= 400 and _is_json(message.get("headers", [])):
                    error_body = bytearray()
            elif message["type"] == "http.response.body" and error_body is not None:
                chunk = message.get("body", b"")
                if len(error_body) + len(chunk) <= MAX_ERROR_BODY_BYTES:
                    error_body.extend(chunk)
                else:
                    error_body = None
            await send(message)

        try:
            await self.app(scope, receive, _send)
        finally:
            route = route_label(scope)
            metrics.observe(
                route=route,
                status_code=status,
                seconds=time.perf_counter() - started,
                tenant=_tenant(scope) if metrics.tenant_label else None,
            )
            if status >= 400:
                metrics.observe_error(route=route, code=error_code(status, error_body))


def _is_json(headers: list[tuple[bytes, bytes]]) -> bool:
    return any(name.lower() == b"content-type" and b"json" in value.lower() for name, value in headers)


def error_code(status: int, body: bytes | bytearray | None) -> str:
    """The stable code an error *body* carries, ``HTTP_<status>`` when none, ``other`` when malformed."""
    fallback = f"HTTP_{status}"
    if not body:
        return fallback
    try:
        payload = json.loads(bytes(body))
    except (ValueError, UnicodeDecodeError):
        return fallback
    if not isinstance(payload, dict):
        return fallback
    detail = payload.get("detail")
    code = detail.get("code") if isinstance(detail, dict) else payload.get("code")
    if code is None:
        return fallback
    return code if isinstance(code, str) and _ERROR_CODE.match(code) else OTHER_CODE


def _tenant(scope: dict[str, Any]) -> str | None:
    from .observability import _tenant_from_headers

    headers: dict[bytes, bytes] = {}
    for name, value in scope.get("headers", []):
        headers.setdefault(name, value)
    return _tenant_from_headers(headers)


# ---------------------------------------------------------------------------
# The listener
# ---------------------------------------------------------------------------

_server_lock = threading.Lock()
_server_started = False


def start_metrics_server() -> bool:
    """Open the metrics listener on ``METRICS_PORT``, once per process.

    Returns whether a listener is running. Never raises: a port already in use
    (a second worker, a reload) logs a warning and the API keeps serving.
    """
    global _server_started
    if not metrics_enabled():
        logger.info("metrics disabled (METRICS_ENABLED=false)")
        return False
    with _server_lock:
        if _server_started:
            return True
        port = metrics_port()
        try:
            from prometheus_client import start_http_server

            start_http_server(port, registry=METRICS.registry)
        except OSError as exc:
            logger.warning("metrics listener not started on port %d: %s", port, exc)
            return False
        _server_started = True
        logger.info("metrics listening on port %d at /metrics", port)
        return True
