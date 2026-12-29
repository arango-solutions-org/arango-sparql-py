"""An embedding provider on localhost, answering OpenAI's ``POST /embeddings``.

A real server rather than a patched ``requests``, so that a timeout, a redirect
and a malformed answer are what the client would meet.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


@dataclass
class EmbeddingServer:
    embed: Callable[[str], Sequence[float]]
    url: str = ""
    status: int = 200
    body: bytes | None = None
    """Sent instead of an embedding."""
    headers: dict[str, str] = field(default_factory=dict)
    held: threading.Event | None = None
    """Answer only when this is set."""
    requests: list[dict[str, Any]] = field(default_factory=list)
    """Each request's JSON body, with its ``path`` and ``authorization``."""

    @property
    def texts(self) -> list[str]:
        return [r["input"] for r in self.requests]


@contextmanager
def embedding_server(embed: Callable[[str], Sequence[float]]) -> Iterator[EmbeddingServer]:
    state = EmbeddingServer(embed)

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 - the name http.server calls
            asked = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            state.requests.append(
                {**asked, "path": self.path, "authorization": self.headers.get("Authorization")}
            )
            if state.held is not None:
                state.held.wait(10)
            body = state.body
            if body is None:
                vector = list(state.embed(asked["input"]))
                answer = {
                    "object": "list",
                    "data": [{"index": 0, "embedding": vector}],
                    "model": asked["model"],
                }
                body = json.dumps(answer).encode()
            try:
                self.send_response(state.status)
                for name, value in state.headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass  # the client had given up

        def log_message(self, format: str, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    state.url = f"http://127.0.0.1:{server.server_address[1]}/v1"
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        yield state
    finally:
        if state.held is not None:
            state.held.set()
        server.shutdown()
        server.server_close()
