"""A per-call timeout on the model clients and the engine bridge (#246).

A caller answering under a request deadline needs to cap one model call at the
time its request has left, not only at the timeout fixed when the client was
built. ``generate(messages, timeout=...)`` can only shorten the client's own
timeout, and ``EngineProviderBridge(client, timeout=...)`` reads a callable before
each call so the engine's ``LLMProvider.generate(system, user)`` stays unchanged.

No network: ``requests.post`` is replaced with a recorder, as
``test_client_reasoning_model.py`` replaces ``_post_json``.
"""

from __future__ import annotations

from typing import Any

import pytest

from arango_sparql.nl2sparql.client import (
    AnthropicClient,
    LLMResponse,
    OpenAICompatibleClient,
    ScriptedLLMClient,
)
from arango_sparql.nl2sparql.engine_adapter import EngineProviderBridge

MESSAGES = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]


class _Response:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, Any]:
        return self._payload


_OPENAI = {"choices": [{"message": {"content": "SELECT"}}], "usage": {}}
_ANTHROPIC = {"content": [{"type": "text", "text": "SELECT"}], "usage": {}}


@pytest.fixture
def posted(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The ``timeout`` each ``requests.post`` was sent, in order."""
    timeouts: list[float] = []

    def _post(url: str, *, json: dict[str, Any], headers: dict[str, str], timeout: float) -> _Response:
        timeouts.append(timeout)
        return _Response(_ANTHROPIC if url.endswith("/messages") else _OPENAI)

    monkeypatch.setattr("requests.post", _post)
    return timeouts


def _clients() -> list[OpenAICompatibleClient | AnthropicClient]:
    return [
        OpenAICompatibleClient(api_key="x", base_url="http://model.test/v1", timeout=30.0),
        AnthropicClient(api_key="x", base_url="http://model.test/v1", timeout=30.0),
    ]


@pytest.mark.parametrize("client", _clients(), ids=["openai", "anthropic"])
def test_timeout_WhenNoneIsPassed_ShouldUseTheClientsOwn(client: Any, posted: list[float]) -> None:
    client.generate(MESSAGES)
    assert posted == [30.0]


@pytest.mark.parametrize("client", _clients(), ids=["openai", "anthropic"])
def test_timeout_WhenShorterIsPassed_ShouldCapThatCall(client: Any, posted: list[float]) -> None:
    client.generate(MESSAGES, timeout=4.5)
    client.generate(MESSAGES)
    assert posted == [4.5, 30.0]


@pytest.mark.parametrize("client", _clients(), ids=["openai", "anthropic"])
def test_timeout_WhenLongerIsPassed_ShouldNotExtendTheClientsOwn(client: Any, posted: list[float]) -> None:
    client.generate(MESSAGES, timeout=120.0)
    assert posted == [30.0]


@pytest.mark.parametrize("client", _clients(), ids=["openai", "anthropic"])
@pytest.mark.parametrize("bad", [0.0, -1.0, float("nan")], ids=["zero", "negative", "nan"])
def test_timeout_WhenNotPositive_ShouldRefuseWithoutARequest(
    client: Any, bad: float, posted: list[float]
) -> None:
    with pytest.raises(ValueError, match="positive"):
        client.generate(MESSAGES, timeout=bad)
    assert posted == []


def test_bridge_WhenGivenATimeout_ShouldReadItBeforeEachCall() -> None:
    client = ScriptedLLMClient([LLMResponse(content="SELECT")], latency_ms=0)
    left = iter([9.0, 2.5])
    bridge = EngineProviderBridge(client, timeout=lambda: next(left))
    bridge.generate("s", "u")
    bridge.generate("s", "u")
    assert client.timeouts == [9.0, 2.5]


def test_bridge_WhenTheTimeoutReadsNone_ShouldCallWithoutOne() -> None:
    class NoTimeoutClient:
        """A client whose ``generate`` takes no ``timeout`` (the protocol's minimum)."""

        provider, model = "openai", "gpt-4o-mini"

        def generate(self, messages: list[dict[str, str]]) -> LLMResponse:
            return LLMResponse(content="SELECT")

    content, _ = EngineProviderBridge(NoTimeoutClient(), timeout=lambda: None).generate("s", "u")
    assert content == "SELECT"
    content, _ = EngineProviderBridge(NoTimeoutClient()).generate("s", "u")
    assert content == "SELECT"


def test_bridge_WithoutATimeout_ShouldPassNone() -> None:
    client = ScriptedLLMClient([LLMResponse(content="SELECT")], latency_ms=0)
    EngineProviderBridge(client).generate("s", "u")
    assert client.timeouts == [None]


def test_bridge_WhenTheClientRefusesTheTimeout_ShouldRecordTheErrorAndReRaise(posted: list[float]) -> None:
    client = OpenAICompatibleClient(api_key="x", base_url="http://model.test/v1", timeout=30.0)
    bridge = EngineProviderBridge(client, timeout=lambda: 0.0)
    with pytest.raises(ValueError, match="positive"):
        bridge.generate("s", "u")
    assert posted == []
    assert len(bridge.records) == 1 and bridge.records[0].error.startswith("ValueError")
