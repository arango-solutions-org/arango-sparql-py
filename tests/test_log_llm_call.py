"""``log_llm_call``'s cost field: computed from the pricing table only when not supplied.

Pins the ``cost_usd=None`` path, which now imports
:func:`arango_sparql.nl2sparql.cost.estimate_llm_cost_usd` directly instead of
going through a service-level re-export.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator

import pytest

from arango_sparql.nl2sparql.cost import estimate_llm_cost_usd
from arango_sparql.service import observability


class _ListHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.INFO)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


@pytest.fixture
def llm_records() -> Iterator[list[logging.LogRecord]]:
    logger = observability._llm_logger
    handler, old_level = _ListHandler(), logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    try:
        yield handler.records
    finally:
        logger.removeHandler(handler)
        logger.setLevel(old_level)


def _cost(records: list[logging.LogRecord]) -> float:
    assert len(records) == 1
    return records[0].__dict__["cost_usd"]


def test_log_llm_call_WhenCostOmitted_ShouldPriceFromTable(llm_records: list[logging.LogRecord]) -> None:
    observability.log_llm_call(provider="openai", model="gpt-4o", prompt_tokens=1000, completion_tokens=500)
    expected = estimate_llm_cost_usd("openai", "gpt-4o", 1000, 500)
    assert expected > 0
    assert _cost(llm_records) == pytest.approx(expected)


def test_log_llm_call_WhenCostGiven_ShouldKeepIt(llm_records: list[logging.LogRecord]) -> None:
    observability.log_llm_call(
        provider="openai", model="gpt-4o", prompt_tokens=1000, completion_tokens=500, cost_usd=0.5
    )
    assert _cost(llm_records) == 0.5


@pytest.mark.parametrize(("provider", "model"), [(None, "gpt-4o"), ("openai", None), (None, None)])
def test_log_llm_call_WhenProviderOrModelMissing_ShouldLogZeroCost(
    llm_records: list[logging.LogRecord], provider: str | None, model: str | None
) -> None:
    observability.log_llm_call(provider=provider, model=model, prompt_tokens=1000, completion_tokens=500)
    assert _cost(llm_records) == 0.0


def test_service_package_WhenImported_ShouldNotExposeRemovedDeadNames() -> None:
    import arango_sparql.service as service
    from arango_sparql.service import security

    for name in ("time_endpoint", "estimate_llm_cost_usd", "_COLLECTION_NAME_RE"):
        assert not hasattr(service, name), name
    assert not hasattr(observability, "_EndpointTimer")
    assert not hasattr(security, "_COLLECTION_NAME_RE")


def test_service_package_WhenImported_ShouldHaveNoExtensionRegistryStub() -> None:
    import importlib.util

    import arango_sparql.service as service

    assert importlib.util.find_spec("arango_sparql.service.registry") is None
    for name in ("_build_registry", "_default_registry"):
        assert not hasattr(service, name), name
