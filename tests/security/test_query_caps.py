"""A runaway query is stopped the same way on every route: PRD §8.6 T8.

:mod:`arango_sparql.service.execution` holds the two caps every query route
uses: ArangoDB's ``max_runtime`` (``SPARQL_PROTOCOL_TIMEOUT_SECONDS``, a killed
query is a 504 ``E_TIMEOUT``) and the materialised-row cap
(``EXECUTE_RESULT_TRUNCATE_ROWS``). These tests pin the module; that each route
uses it is asserted in ``tests/test_service_sparql_routes.py`` and
``tests/test_service_nl_routes.py``.
"""

from __future__ import annotations

import inspect
import logging
from typing import Any

import pytest
from arango.aql import AQL
from arango.cursor import Cursor
from fastapi import HTTPException

from arango_sparql import _env
from arango_sparql.service import execution
from arango_sparql.service.execution import (
    DEFAULT_QUERY_TIMEOUT_S,
    DEFAULT_RESULT_ROW_CAP,
    execute_capped,
    materialise,
    query_timeout_seconds,
    result_row_cap,
)
from tests.test_service_sparql_routes import _make_aql_execute_error

pytestmark = pytest.mark.security


@pytest.fixture(autouse=True)
def _fresh_warnings() -> None:
    execution._warned.clear()
    _env._reset_warning_state_for_tests()


class _Aql:
    """Records ``execute`` calls; its signature is python-arango's, checked below."""

    def __init__(self, result: Any = None, error: BaseException | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self._result = result
        self._error = error

    def execute(self, query: str, bind_vars: dict[str, Any] | None = None, **kwargs: Any) -> Any:
        self.calls.append({"query": query, "bind_vars": bind_vars, **kwargs})
        if self._error is not None:
            raise self._error
        return self._result


class _Db:
    def __init__(self, aql: _Aql) -> None:
        self.aql = aql


class _Cursor:
    """An iterator over rows with python-arango's ``Cursor.close(ignore_missing=False)``."""

    def __init__(self, rows: list[Any], close_error: BaseException | None = None) -> None:
        self._it = iter(rows)
        self.closed_with: list[bool] = []
        self._close_error = close_error

    def __iter__(self) -> _Cursor:
        return self

    def __next__(self) -> Any:
        return next(self._it)

    def close(self, ignore_missing: bool = False) -> bool | None:
        self.closed_with.append(ignore_missing)
        if self._close_error is not None:
            raise self._close_error
        return True


def test_the_fakes_match_python_arango() -> None:
    real_execute = inspect.signature(AQL.execute).parameters
    assert {"query", "bind_vars", "max_runtime", "profile"} <= set(real_execute)
    assert list(inspect.signature(Cursor.close).parameters) == list(
        inspect.signature(_Cursor.close).parameters
    )


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"), [("", 30.0), ("  ", 30.0), ("5", 5.0), ("0.25", 0.25), ("120", 120.0)]
)
def test_query_timeout_reads_its_variable(monkeypatch: pytest.MonkeyPatch, raw: str, expected: float) -> None:
    monkeypatch.setenv("SPARQL_PROTOCOL_TIMEOUT_SECONDS", raw)
    assert query_timeout_seconds() == expected


@pytest.mark.parametrize("raw", ["0", "-1", "abc", "nan", "inf", "1e999"])
def test_a_bad_query_timeout_cannot_switch_the_limit_off(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, raw: str
) -> None:
    monkeypatch.setenv("SPARQL_PROTOCOL_TIMEOUT_SECONDS", raw)
    with caplog.at_level(logging.WARNING, logger="arango_sparql.service.execution"):
        assert query_timeout_seconds() == DEFAULT_QUERY_TIMEOUT_S
        assert query_timeout_seconds() == DEFAULT_QUERY_TIMEOUT_S
    warnings = [r for r in caplog.records if "SPARQL_PROTOCOL_TIMEOUT_SECONDS" in r.getMessage()]
    assert len(warnings) == 1, "a bad value read on every request is logged once"


@pytest.mark.parametrize(("raw", "expected"), [("", 10_000), ("1", 1), ("250", 250), ("50000", 50_000)])
def test_row_cap_reads_its_variable(monkeypatch: pytest.MonkeyPatch, raw: str, expected: int) -> None:
    monkeypatch.setenv("EXECUTE_RESULT_TRUNCATE_ROWS", raw)
    assert result_row_cap() == expected


@pytest.mark.parametrize("raw", ["0", "-5", "ten", "2.5"])
def test_a_bad_row_cap_cannot_switch_the_cap_off(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, raw: str
) -> None:
    monkeypatch.setenv("EXECUTE_RESULT_TRUNCATE_ROWS", raw)
    with caplog.at_level(logging.WARNING, logger="arango_sparql.service.execution"):
        assert result_row_cap() == DEFAULT_RESULT_ROW_CAP
    assert any("EXECUTE_RESULT_TRUNCATE_ROWS" in r.getMessage() for r in caplog.records)


def test_the_routes_row_cap_is_bound_from_the_variable() -> None:
    from arango_sparql.service import models

    assert models._MAX_RESULT_DOCS == result_row_cap()


# ---------------------------------------------------------------------------
# execute_capped
# ---------------------------------------------------------------------------


def test_execute_capped_sets_max_runtime_and_passes_other_options(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SPARQL_PROTOCOL_TIMEOUT_SECONDS", "4")
    aql = _Aql(result="cursor")
    assert execute_capped(_Db(aql), "RETURN @x", {"x": 1}, route="/profile", profile=2) == "cursor"
    assert aql.calls == [{"query": "RETURN @x", "bind_vars": {"x": 1}, "max_runtime": 4.0, "profile": 2}]


def test_execute_capped_takes_an_explicit_limit() -> None:
    aql = _Aql(result="cursor")
    execute_capped(_Db(aql), "RETURN 1", None, route="/sparql", timeout_s=1.5)
    assert aql.calls[0]["max_runtime"] == 1.5


def test_a_killed_query_is_a_504(caplog: pytest.LogCaptureFixture) -> None:
    killed = _make_aql_execute_error(
        1500, 410, "AQL: query killed [node #2: CalculationNode] (while executing)"
    )
    with caplog.at_level(logging.WARNING, logger="arango_sparql.service.execution"):
        with pytest.raises(HTTPException) as info:
            execute_capped(_Db(_Aql(error=killed)), "RETURN SLEEP(60)", None, route="/execute", timeout_s=2)
    assert info.value.status_code == 504
    assert info.value.detail == {
        "error": "Query exceeded max runtime (2s). Refine the query or raise SPARQL_PROTOCOL_TIMEOUT_SECONDS.",
        "code": "E_TIMEOUT",
        "timeout_s": 2,
    }
    assert info.value.__cause__ is killed
    assert any("/execute" in r.getMessage() and "killed" in r.getMessage() for r in caplog.records)
    assert not any("SLEEP" in r.getMessage() for r in caplog.records), "the log line never quotes the query"


def test_other_execution_errors_pass_through_unchanged() -> None:
    missing = _make_aql_execute_error(1203, 404, "AQL: collection or view not found: Nope")
    with pytest.raises(type(missing)) as info:
        execute_capped(_Db(_Aql(error=missing)), "FOR d IN Nope RETURN d", None, route="/execute")
    assert info.value is missing


def test_a_type_error_is_not_retried_without_the_limit() -> None:
    """The old helper re-ran the query uncapped on any ``TypeError``; that path is gone."""
    aql = _Aql(error=TypeError("bad bind value"))
    with pytest.raises(TypeError):
        execute_capped(_Db(aql), "RETURN 1", None, route="/execute")
    assert len(aql.calls) == 1


# ---------------------------------------------------------------------------
# materialise
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("n", "cap", "rows", "truncated"), [(0, 3, 0, False), (3, 3, 3, False), (4, 3, 3, True)]
)
def test_materialise_reads_at_most_the_cap(n: int, cap: int, rows: int, truncated: bool) -> None:
    cursor = _Cursor(list(range(n)))
    got, was_truncated = materialise(cursor, cap)
    assert got == list(range(rows))
    assert was_truncated is truncated
    assert cursor.closed_with == ([True] if truncated else [])


def test_a_truncated_cursor_whose_close_fails_still_answers() -> None:
    cursor = _Cursor(list(range(10)), close_error=RuntimeError("cursor gone"))
    assert materialise(cursor, 2) == ([0, 1], True)


def test_a_failed_probe_past_the_cap_reads_as_exhausted() -> None:
    class _ProbeFails(_Cursor):
        def __next__(self) -> Any:
            row = next(self._it)
            if row == 2:
                raise RuntimeError("CursorEmptyError")
            return row

    assert materialise(_ProbeFails(list(range(5))), 2) == ([0, 1], False)
