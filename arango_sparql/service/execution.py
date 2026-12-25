"""Running a caller's AQL: one runtime cap and one row cap for every route (PRD §8.6 T8).

Every route that runs AQL for a caller (``/sparql``, ``/execute``,
``/execute-aql``, ``/profile``, ``/nl-execute``) goes through
:func:`execute_capped` and :func:`materialise`, so a runaway query is stopped
the same way wherever it arrives:

* ArangoDB kills the query once it has run ``SPARQL_PROTOCOL_TIMEOUT_SECONDS``
  (default 30; passed as ``max_runtime``). :func:`execute_capped` turns the kill
  (ArangoDB error 1500) into a 504 ``E_TIMEOUT``.
* At most ``EXECUTE_RESULT_TRUNCATE_ROWS`` rows (default 10,000) are read into
  the response. :func:`materialise` reports when there were more, and closes
  the server-side cursor so the rest is not held until the cursor's TTL.

Neither cap can be switched off: a value that is not a positive number logs a
warning and the default applies. Internal AQL the service runs for itself
(schema sampling, query mining) keeps its own, tighter limits.
"""

from __future__ import annotations

import logging
import os
from itertools import islice
from typing import Any

from fastapi import HTTPException

from . import metrics

logger = logging.getLogger("arango_sparql.service.execution")

QUERY_TIMEOUT_ENV = "SPARQL_PROTOCOL_TIMEOUT_SECONDS"
DEFAULT_QUERY_TIMEOUT_S = 30.0
RESULT_ROW_CAP_ENV = "EXECUTE_RESULT_TRUNCATE_ROWS"
DEFAULT_RESULT_ROW_CAP = 10_000

#: The warning code a truncated result carries, on every route.
TRUNCATED_WARNING = "W_RESULT_TRUNCATED"

#: ArangoDB's "query killed" error number: what ``max_runtime`` produces
#: (checked against ArangoDB 3.12: ``[HTTP 410][ERR 1500] AQL: query killed``).
ARANGO_ERROR_QUERY_KILLED = 1500

# (variable, raw value) pairs already warned about, so a bad setting read on
# every request is logged once rather than per request.
_warned: set[tuple[str, str]] = set()


def _warn_once(name: str, raw: str, default: float | int) -> None:
    if (name, raw) in _warned:
        return
    _warned.add((name, raw))
    logger.warning("%s=%r is not a positive number; using the default, %s", name, raw, default)


def query_timeout_seconds() -> float:
    """The runtime, in seconds, after which ArangoDB kills a caller's query.

    Read on every call, so a test or an operator can change it without a restart.
    """
    raw = os.getenv(QUERY_TIMEOUT_ENV, "")
    if not raw.strip():
        return DEFAULT_QUERY_TIMEOUT_S
    try:
        value = float(raw)
    except ValueError:
        value = 0.0
    if value > 0 and value != float("inf"):
        return value
    _warn_once(QUERY_TIMEOUT_ENV, raw, DEFAULT_QUERY_TIMEOUT_S)
    return DEFAULT_QUERY_TIMEOUT_S


def result_row_cap() -> int:
    """The most rows a response materialises. Bound once at startup (``models._MAX_RESULT_DOCS``)."""
    raw = os.getenv(RESULT_ROW_CAP_ENV, "")
    if not raw.strip():
        return DEFAULT_RESULT_ROW_CAP
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if value > 0:
        return value
    _warn_once(RESULT_ROW_CAP_ENV, raw, DEFAULT_RESULT_ROW_CAP)
    return DEFAULT_RESULT_ROW_CAP


def _is_query_killed(exc: BaseException) -> bool:
    code = getattr(exc, "error_code", None)
    return code == ARANGO_ERROR_QUERY_KILLED or "query killed" in str(exc).lower()


def execute_capped(
    db: Any,
    aql: str,
    bind_vars: dict[str, Any] | None,
    *,
    route: str,
    timeout_s: float | None = None,
    **execute_kwargs: Any,
) -> Any:
    """Run *aql* with ``max_runtime`` set; return the python-arango cursor.

    *timeout_s* defaults to :func:`query_timeout_seconds`. Extra keyword
    arguments (``profile=2``) go to ``db.aql.execute`` unchanged. A query
    ArangoDB kills for running too long raises ``HTTPException(504)`` with
    ``{"error", "code": "E_TIMEOUT", "timeout_s"}``; every other error
    propagates for the route's ``_translate_errors`` block to shape.
    """
    limit = query_timeout_seconds() if timeout_s is None else timeout_s
    try:
        return db.aql.execute(aql, bind_vars=bind_vars, max_runtime=limit, **execute_kwargs)
    except Exception as exc:
        if not _is_query_killed(exc):
            raise
        logger.warning(
            "%s: query killed after the %ss runtime limit (aql_len=%d)", route, limit, len(aql or "")
        )
        raise HTTPException(
            status_code=504,
            detail={
                "error": f"Query exceeded max runtime ({limit:g}s). Refine the query or raise {QUERY_TIMEOUT_ENV}.",
                "code": "E_TIMEOUT",
                "timeout_s": limit,
            },
        ) from exc


def materialise(cursor: Any, cap: int) -> tuple[list[Any], bool]:
    """Read at most *cap* rows from *cursor*; return ``(rows, truncated)``.

    ``truncated`` is ``True`` when the cursor had a row past the cap. Rows are
    taken one at a time (``islice``), never ``list(cursor)``, so a runaway
    result cannot fill the worker's memory. A truncated cursor is closed so
    ArangoDB frees the rows nobody will read, and counted as a
    ``W_RESULT_TRUNCATED`` warning (``warnings_total``, PRD §9.5): every route
    that runs a caller's AQL reports truncation, and every one reads here.
    """
    rows: list[Any] = list(islice(cursor, cap))
    try:
        next(iter(cursor))
    except StopIteration:
        return rows, False
    except Exception as exc:
        # Some python-arango versions raise CursorEmptyError on a probe past an
        # exhausted cursor. The islice above has already raised if the cursor
        # itself was broken, so a failed probe means "no more rows".
        logger.debug("cursor probe past the row cap failed (%s); treating as exhausted", type(exc).__name__)
        return rows, False
    _close_quietly(cursor)
    metrics.METRICS.observe_warning(TRUNCATED_WARNING)
    return rows, True


def _close_quietly(cursor: Any) -> None:
    close = getattr(cursor, "close", None)
    if not callable(close):
        return
    try:
        close(ignore_missing=True)
    except Exception as exc:
        # The rows are already read; ArangoDB drops the cursor at its TTL anyway.
        logger.info(
            "closing a truncated cursor failed (%s); ArangoDB frees it at its TTL", type(exc).__name__
        )
