"""Repair budget and repair hint for the NL → SPARQL pipeline.

The generate → validate → repair loop itself runs in the shared engine
(``arango_query_core.nl.engine.NLQueryEngine``). This module keeps the two
pieces of it that are SPARQL's own:

* :class:`RepairLoop` — the repair budget. :class:`NlPipeline` reads
  ``RepairLoop.max_repairs`` (clamped to ``[0, NL2SPARQL_MAX_REPAIRS_CAP]``,
  itself at most ``MAX_REPAIRS_CEILING``) and hands it to the engine as
  ``max_retries``.
* :func:`format_repair_context` — the ``[CODE] message`` hint the engine
  sends back to the model after the translator refuses a candidate.

:meth:`RepairLoop.run`, the loop the pipeline ran before the engine, has no
caller left and is deprecated; it and :class:`RepairOutcome` go in the next
minor release.
"""

from __future__ import annotations

import logging
import os
import warnings
from collections.abc import Callable
from dataclasses import dataclass

from ..errors import SparqlError, UnsupportedSparqlError

logger = logging.getLogger(__name__)


def _env_default_max_repairs() -> int:
    """Read ``NL2SPARQL_MAX_REPAIRS`` once per call, with a safe fallback.

    Read at call time (not import time) so an operator can flip the
    knob in tests via ``monkeypatch.setenv`` without re-importing the
    module. Invalid values fall back to the static default and emit a
    warning — never crash the request.
    """
    raw = os.getenv("NL2SPARQL_MAX_REPAIRS")
    if raw is None:
        return DEFAULT_MAX_REPAIRS
    try:
        value = int(raw)
    except ValueError:
        logger.warning(
            "NL2SPARQL_MAX_REPAIRS=%r is not an integer; using default %d", raw, DEFAULT_MAX_REPAIRS
        )
        return DEFAULT_MAX_REPAIRS
    if value < 0:
        return 0
    return min(value, MAX_REPAIRS_CEILING)


def _env_repair_cap() -> int:
    """Read the operator's cap on repairs, ``NL2SPARQL_MAX_REPAIRS_CAP``.

    The request models accept ``max_repairs`` up to ``MAX_REPAIRS_CEILING``
    (5), so without a cap a client chooses up to 6 LLM calls per request.
    The cap lets an operator lower that bound for every caller (PRD §7.3,
    §8.6 T10). Unset means ``MAX_REPAIRS_CEILING``, so the default changes
    nothing. Read at call time, like ``NL2SPARQL_MAX_REPAIRS``. A value that
    is not an integer logs a warning and leaves the ceiling in force — the
    same posture as ``NL2SPARQL_MAX_REPAIRS``, never a crashed request.
    """
    raw = os.getenv("NL2SPARQL_MAX_REPAIRS_CAP")
    if raw is None or not raw.strip():
        return MAX_REPAIRS_CEILING
    try:
        value = int(raw)
    except ValueError:
        logger.warning(
            "NL2SPARQL_MAX_REPAIRS_CAP=%r is not an integer; using the ceiling %d",
            raw,
            MAX_REPAIRS_CEILING,
        )
        return MAX_REPAIRS_CEILING
    return max(0, min(value, MAX_REPAIRS_CEILING))


DEFAULT_MAX_REPAIRS = 2
MAX_REPAIRS_CEILING = 5


@dataclass
class RepairOutcome:
    """Result envelope returned from the deprecated :meth:`RepairLoop.run`.

    ``attempts`` is ``0`` when the first attempt succeeds, ``N`` when
    the loop fired N repair iterations before succeeding, or
    ``max_repairs`` when every attempt failed (in which case
    ``last_error`` is set to the most recent ``SparqlError`` and
    ``sparql`` is the last attempted query).
    """

    sparql: str
    attempts: int
    succeeded: bool
    last_error: SparqlError | None = None


# Translator callable: takes a SPARQL string, returns "ok" or raises a SparqlError.
_TranslatorFn = Callable[[str], object]
# Generator callable: takes a repair-context message, returns the next SPARQL string.
_GeneratorFn = Callable[[str], str]


class RepairLoop:
    """The NL pipeline's repair budget: ``max_repairs``, clamped to ``[0, cap]``.

    ``cap`` is ``NL2SPARQL_MAX_REPAIRS_CAP`` (default and maximum
    ``MAX_REPAIRS_CEILING``). With no ``max_repairs``, the budget is read
    from ``NL2SPARQL_MAX_REPAIRS``. ``requested_repairs`` keeps what the
    caller asked for, so a budget the cap lowered can be reported
    (``capped``) instead of applied silently.
    :meth:`run` is the pre-engine loop, kept only until its removal.
    """

    def __init__(self, *, max_repairs: int | None = None) -> None:
        if max_repairs is None:
            max_repairs = _env_default_max_repairs()
        self.requested_repairs = max(0, max_repairs)
        self.cap = _env_repair_cap()
        self.max_repairs = min(self.requested_repairs, self.cap)
        if self.capped:
            logger.warning(
                "NL repair budget lowered from %d to %d by the server cap",
                self.requested_repairs,
                self.max_repairs,
            )

    @property
    def capped(self) -> bool:
        """True when the cap lowered the budget the caller asked for."""
        return self.requested_repairs > self.max_repairs

    def capped_warning(self) -> dict[str, str] | None:
        """The ``W_NL_REPAIRS_CAPPED`` response warning, or None when not capped."""
        if not self.capped:
            return None
        return {
            "code": "W_NL_REPAIRS_CAPPED",
            "message": (
                f"Asked for max_repairs={self.requested_repairs}; this server allows at most "
                f"{self.cap}, so {self.max_repairs} were allowed."
            ),
        }

    def run(
        self,
        *,
        first_sparql: str,
        translator: _TranslatorFn,
        generator: _GeneratorFn,
    ) -> RepairOutcome:
        """Deprecated: try ``first_sparql`` against ``translator``; on failure, repair.

        ``generator(repair_context)`` is called for each retry with the
        formatted error message. Nothing in the library calls this since the
        pipeline moved to the shared engine; use :class:`NlPipeline` or
        ``arango_query_core.nl.engine.NLQueryEngine``.
        """
        warnings.warn(
            "RepairLoop.run() is deprecated; NlPipeline runs the shared engine's loop. "
            "RepairLoop keeps only the max_repairs budget.",
            DeprecationWarning,
            stacklevel=2,
        )
        sparql = first_sparql
        last_error: SparqlError | None = None
        for attempt in range(self.max_repairs + 1):
            try:
                translator(sparql)
                return RepairOutcome(sparql=sparql, attempts=attempt, succeeded=True)
            except SparqlError as exc:
                last_error = exc
                if attempt == self.max_repairs:
                    logger.warning(
                        "RepairLoop exhausted budget (%d repairs); surfacing %s: %s",
                        self.max_repairs,
                        exc.code,
                        exc,
                    )
                    return RepairOutcome(
                        sparql=sparql,
                        attempts=attempt,
                        succeeded=False,
                        last_error=exc,
                    )
                logger.info(
                    "RepairLoop attempt %d/%d failed (%s); re-prompting LLM",
                    attempt + 1,
                    self.max_repairs + 1,
                    exc.code,
                )
                repair_msg = format_repair_context(exc)
                sparql = generator(repair_msg)
        # Unreachable — the loop always returns inside the body. The
        # guard is here because static analysis on a try/except inside
        # a for/range can't always prove control flow.
        return RepairOutcome(
            sparql=sparql,
            attempts=self.max_repairs,
            succeeded=False,
            last_error=last_error,
        )


def format_repair_context(error: SparqlError) -> str:
    """Render a repair message for the LLM that includes the stable error code.

    Includes the ``code`` so the LLM can disambiguate parse-shape vs.
    semantic-shape failures. Length-bounded to keep the second prompt
    from blowing past the model's context window when the underlying
    error message is itself a giant traceback. Unsupported-feature
    errors get a hint nudging the model toward SPARQL 1.1 alternatives.
    """
    msg = str(error)
    if len(msg) > 600:
        msg = msg[:600] + " …"
    suffix = ""
    if isinstance(error, UnsupportedSparqlError):
        suffix = (
            "\n\nThis SPARQL feature is not yet supported by the deterministic "
            "translator. Try a SPARQL 1.1 alternative that uses BGPs, OPTIONAL, "
            "FILTER, UNION, GROUP BY, ORDER BY, or LIMIT instead."
        )
    return f"[{error.code}] {msg}{suffix}"
