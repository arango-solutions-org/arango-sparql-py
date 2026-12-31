"""What the Anthropic client sends to current and to older Claude models.

Claude models from Opus 4.7 on answer a non-default ``temperature`` with an
HTTP 400, and the client used to send ``0.0`` to all of them, to a default model
that was retired on 2026-11-30. No network: ``requests.post`` is replaced, as in
``test_client_per_call_timeout.py``, with a double that refuses what the API
refuses.
"""

from __future__ import annotations

from typing import Any

import pytest
import requests

from arango_sparql.nl2sparql import cost
from arango_sparql.nl2sparql.client import AnthropicClient, LLMReplyError, _is_older_claude
from arango_sparql.nl2sparql.engine_adapter import EngineProviderBridge

MESSAGES = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]
CURRENT = [
    "claude-opus-4-7",
    "claude-opus-4-8",
    "claude-opus-5-6",
    "claude-sonnet-5",
    "claude-sonnet-5-6",
    "claude-haiku-5-5",
    "claude-fable-5-2",
    "claude-opus-9",  # not released: an unknown model takes the current request
    "anthropic/claude-sonnet-5-6",
]
OLDER = [
    "claude-haiku-4-5",
    "claude-haiku-4-5-20251001",
    "claude-sonnet-4-5",
    "claude-sonnet-4-6",
    "claude-opus-4-5",
    "claude-opus-4-6",
    "claude-3-5-haiku-20241022",
    "Claude-Sonnet-4-6",
    "anthropic/claude-sonnet-4-6",
]


class _Api:
    """``POST /v1/messages``: records each request and gives ``reply``."""

    def __init__(self) -> None:
        self.bodies: list[dict[str, Any]] = []
        self.timeouts: list[float] = []
        self.reply: dict[str, Any] = {
            "content": [{"type": "thinking", "thinking": ""}, {"type": "text", "text": "SELECT"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 10, "output_tokens": 5},
        }

    def post(
        self, url: str, *, json: dict[str, Any], headers: dict[str, str], timeout: float
    ) -> requests.Response:
        self.bodies.append(json)
        self.timeouts.append(timeout)
        response = requests.Response()
        response.url = url
        refused = json["model"] in CURRENT and json.get("temperature", 1) != 1
        response.status_code = 400 if refused else 200
        response.json = lambda **_: self.reply  # type: ignore[method-assign]
        return response


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch) -> _Api:
    for name in ("NL2SPARQL_MODEL", "NL2SPARQL_BASE_URL", "NL2SPARQL_TIMEOUT"):
        monkeypatch.delenv(name, raising=False)
    fake = _Api()
    monkeypatch.setattr("requests.post", fake.post)
    return fake


@pytest.mark.parametrize("model", CURRENT)
def test_request_WhenTheModelIsCurrent_ShouldLeaveOutTemperatureAndMakeRoomToThink(
    model: str, api: _Api
) -> None:
    # ``temperature=0.0`` is what the ``mine-examples`` command passes.
    response = AnthropicClient(api_key="x", model=model, temperature=0.0).generate(MESSAGES)
    assert response.content == "SELECT"
    assert "temperature" not in api.bodies[0]
    assert api.bodies[0]["max_tokens"] == 16_000
    assert api.timeouts == [120.0]


@pytest.mark.parametrize("model", OLDER)
def test_request_WhenTheModelIsOlder_ShouldBeTheOneItAlwaysGot(model: str, api: _Api) -> None:
    assert _is_older_claude(model)
    AnthropicClient(api_key="x", model=model).generate(MESSAGES)
    assert api.bodies == [
        {
            "model": model,
            "max_tokens": 4096,
            "system": "s",
            "messages": [{"role": "user", "content": "u"}],
            "temperature": 0.0,
        }
    ]
    assert api.timeouts == [30.0]


def test_defaultModel_ShouldBeCurrentAndPriced(api: _Api) -> None:
    client = AnthropicClient(api_key="x")
    client.generate(MESSAGES)
    assert api.bodies[0]["model"] == "claude-sonnet-5-6"
    assert ("anthropic", client.model) in cost.known_pricing()


@pytest.mark.parametrize("model", ["claude-sonnet-5-6", "claude-haiku-4-5"])
def test_timeout_WhenSetInTheEnvironment_ShouldWinOverTheDefaultButNotAnArgument(
    model: str, api: _Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NL2SPARQL_TIMEOUT", "75")
    assert AnthropicClient(api_key="x", model=model).timeout == 75.0
    assert AnthropicClient(api_key="x", model=model, timeout=45.0).timeout == 45.0


def test_maxTokens_WhenGiven_ShouldBeSent(api: _Api) -> None:
    AnthropicClient(api_key="x", max_tokens=500).generate(MESSAGES)
    assert api.bodies[0]["max_tokens"] == 500


@pytest.mark.parametrize(
    ("stop_reason", "content", "message"),
    [
        ("refusal", [], "declined to answer"),
        ("refusal", [{"type": "text", "text": "SELECT ?s WH"}], "declined to answer"),
        ("max_tokens", [{"type": "thinking", "thinking": ""}], "used all 16000 output tokens"),
    ],
    ids=["refusal", "refusal-part-way", "only-thinking"],
)
def test_reply_WhenThereIsNoUsableAnswer_ShouldBeAFailedCallNotAWrongQuery(
    stop_reason: str, content: list[dict[str, Any]], message: str, api: _Api
) -> None:
    api.reply = {"content": content, "stop_reason": stop_reason, "usage": {}}
    bridge = EngineProviderBridge(AnthropicClient(api_key="x"))
    with pytest.raises(LLMReplyError, match=message):
        bridge.generate("s", "u")
    assert len(bridge.records) == 1 and message in (bridge.records[0].error or "")


def test_reply_WhenCutOffAfterSomeText_ShouldStillReturnTheText(api: _Api) -> None:
    api.reply = {"content": [{"type": "text", "text": "SELECT"}], "stop_reason": "max_tokens", "usage": {}}
    assert AnthropicClient(api_key="x").generate(MESSAGES).content == "SELECT"
