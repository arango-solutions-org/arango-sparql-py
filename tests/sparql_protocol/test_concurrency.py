"""``/sparql`` serves requests side by side (PRD §5.2). The parser's lock is
tested in ``tests/test_sparql_parse_lock.py``."""

from __future__ import annotations

import asyncio
import threading
from typing import Any

import httpx
import pytest
from fastapi.responses import PlainTextResponse

from arango_sparql.service import app
from arango_sparql.service.routes import protocol


def test_the_service_description_does_not_hold_up_another_request(monkeypatch: pytest.MonkeyPatch) -> None:
    """It asks ArangoDB what it has, which blocks."""
    started, answer = threading.Event(), threading.Event()

    def slow(request: Any) -> PlainTextResponse:
        started.set()
        assert answer.wait(10), "nothing else was served while this request worked"
        return PlainTextResponse("done")

    monkeypatch.setattr(protocol, "_service_description_response", slow)

    async def run() -> tuple[int, str]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            waiting = asyncio.create_task(client.get("/sparql"))
            while not started.is_set():
                await asyncio.sleep(0.01)
            health = await client.get("/health")
            answer.set()
            return health.status_code, (await waiting).text

    assert asyncio.run(run()) == (200, "done")


def test_first_requests_together_share_one_default_session(monkeypatch: pytest.MonkeyPatch) -> None:
    made: list[Any] = []

    class SlowClient:
        def __init__(self, hosts: str = "") -> None:
            made.append(self)
            threading.Event().wait(0.05)

        def db(self, name: str, username: str | None = None, password: str | None = None) -> object:
            return object()

    monkeypatch.setattr(protocol, "_env_default_session", None)
    monkeypatch.setattr(protocol, "_arango_client_class", lambda: SlowClient)
    threads = [threading.Thread(target=protocol._build_env_default_session) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(made) == 1
