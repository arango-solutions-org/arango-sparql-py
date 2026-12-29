"""The embedding provider behind ``fn:nearText`` (PRD §6.9.4, §17.4).

A vector search by text needs the text embedded by the model that made the
stored embeddings. That sends the search text to another server, so it is off
unless an operator turns it on (``EMBEDDING_ENABLED``) and names the server
(``EMBEDDING_BASE_URL``). None of these settings falls back to the language
model's: enabling one feature never sends data for the other.

The provider is anything that answers OpenAI's ``POST /embeddings``: OpenAI, or
Ollama, vLLM and others inside the operator's own network.

``EMBEDDING_SPACES`` says what the database cannot: which model made a
property's embeddings, and from which text (PRD §6.9.5)::

    {"tickets-v1": {"model": "text-embedding-3-small",
                    "texts": {"support": {"Ticket.body": "bodyEmbedding"}}}}

Here ``support`` is a database, and ``Ticket``, ``body`` and ``bodyEmbedding``
are a class and its properties, as ``/schema/introspect`` names them. A space
may also give ``dimensions``, to ask a model for shortened embeddings.

The text and its embedding never reach a log line, a metric or an error.
"""

from __future__ import annotations

import json
import logging
import os
import time
from array import array
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field, replace
from functools import lru_cache
from typing import Any
from urllib.parse import urlsplit

import requests

from .._env import read_flag, read_number
from ..errors import EmbeddingUnavailableError
from ..translate.mapping import MappingBundle
from ..translate.near_text import VectorIndex
from . import metrics

logger = logging.getLogger("arango_sparql.service.embeddings")

DEFAULT_TIMEOUT_S = 10.0
#: 1,000 embeddings of 1,536 numbers take about 12 MB.
DEFAULT_CACHE_SIZE = 1000

_SPACE_KEYS = {"model", "dimensions", "texts"}


@dataclass(frozen=True)
class Link:
    """In *database*, *cls*'s property *embedding* holds the embeddings of its *text*."""

    database: str
    cls: str
    text: str
    embedding: str


@dataclass(frozen=True)
class Space:
    """An embedding space: the model whose embeddings can be compared."""

    name: str
    model: str
    dimensions: int | None = None
    """Sent to the provider, for a model that can shorten its embeddings."""
    links: tuple[Link, ...] = ()


@dataclass(frozen=True)
class EmbeddingProvider:
    """The configured provider, and what it can embed."""

    base_url: str
    spaces: Mapping[str, Space]
    api_key: str = field(default="", repr=False)
    timeout: float = DEFAULT_TIMEOUT_S
    """Seconds to connect, and to wait for data each time."""
    cache_size: int = DEFAULT_CACHE_SIZE

    def __post_init__(self) -> None:
        # Failures are not kept: lru_cache holds no call that raised.
        object.__setattr__(self, "_embed", lru_cache(maxsize=self.cache_size)(self._request))

    def embed(self, text: str, index: VectorIndex) -> array[float]:
        """*text* in the embedding space of *index*
        (:data:`~arango_sparql.translate.near_text.Embed`)."""
        space = self.spaces.get(index.space or "")
        if space is None:
            named = f"embedding space {index.space!r}" if index.space else "the embeddings' space"
            raise EmbeddingUnavailableError(f"no model is configured for {named} (EMBEDDING_SPACES)")
        vector: array[float] = self._embed(space.model, space.dimensions, text)  # type: ignore[attr-defined]
        if len(vector) != index.dimensions:
            raise EmbeddingUnavailableError(
                f"the model configured for embedding space {space.name!r} gives {len(vector)} dimensions, "
                f"and the stored embeddings have {index.dimensions}: it is not the model that made them"
            )
        return vector

    def _request(self, model: str, dimensions: int | None, text: str) -> array[float]:
        started = time.perf_counter()
        body: dict[str, Any] = {"model": model, "input": text}
        if dimensions is not None:
            body["dimensions"] = dimensions
        problem = ""
        try:
            response = requests.post(
                f"{self.base_url}/embeddings",
                json=body,
                headers={"Authorization": f"Bearer {self.api_key}"} if self.api_key else {},
                timeout=self.timeout,
                # The text goes to the server the operator named, and to no other.
                allow_redirects=False,
            )
            if response.status_code == 200:
                return array("d", response.json()["data"][0]["embedding"])
            problem = f"answered with HTTP {response.status_code}"
        except requests.Timeout:
            problem = f"did not answer within {self.timeout:g} s"
        except requests.JSONDecodeError:
            problem = "gave an answer that is not an embedding"
        except requests.RequestException:
            problem = "could not be reached"
        except (KeyError, IndexError, TypeError, ValueError, OverflowError):
            problem = "gave an answer that is not an embedding"
        finally:
            metrics.METRICS.observe_embedding_call(model=model, outcome="fail" if problem else "ok")
            logger.log(
                logging.WARNING if problem else logging.INFO,
                "embedding_call",
                extra={
                    "model": model,
                    "status": problem or "ok",
                    "latency_ms": round((time.perf_counter() - started) * 1000, 1),
                },
            )
        raise EmbeddingUnavailableError(f"the embedding provider {problem}, so the text cannot be searched")

    def link(self, bundle: MappingBundle, database: str) -> MappingBundle:
        """*bundle*, the schema of *database*, with the embeddings the operator
        linked to their texts. The one given is cached, so it is not changed."""
        entities = bundle.entities()
        linked: dict[str, dict[str, Any]] = {}
        for space in self.spaces.values():
            for link in space.links:
                if link.database != database:
                    continue
                spec = linked.get(link.cls) or entities.get(link.cls)
                properties = spec.get("properties") if isinstance(spec, dict) else None
                if not isinstance(properties, dict) or not {link.text, link.embedding} <= properties.keys():
                    _warn_unknown(link)
                    continue
                holder = properties[link.embedding]
                holder = dict(holder) if isinstance(holder, dict) else {}
                stated = holder.get("embedding")
                stated = stated if isinstance(stated, dict) else {}
                holder["embedding"] = {**stated, "of": link.text, "space": space.name}
                linked[link.cls] = {**(spec or {}), "properties": {**properties, link.embedding: holder}}
        if not linked:
            return bundle
        physical = {**bundle.physical_mapping, "entities": {**entities, **linked}}
        return replace(bundle, physical_mapping=physical)


@lru_cache(maxsize=256)
def _warn_unknown(link: Link) -> None:
    """Once for each link, since a schema is read on every request."""
    logger.warning(
        "EMBEDDING_SPACES links %s.%s to %s, which the schema analysis did not find; "
        "/schema/introspect lists each class and its properties",
        link.cls,
        link.text,
        link.embedding,
    )


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


def embedding_provider() -> EmbeddingProvider:
    """The provider the environment configures, or :class:`EmbeddingUnavailableError`
    saying why there is none. Read on every call, as the other switches are;
    the provider, with its cache, is made once per configuration."""
    enabled = read_flag(
        os.getenv("EMBEDDING_ENABLED"), name="EMBEDDING_ENABLED", default=False, unreadable=False
    )
    if not enabled:
        raise EmbeddingUnavailableError(
            "vector search by text is turned off in this deployment (EMBEDDING_ENABLED)"
        )
    timeout = read_number(
        os.getenv("EMBEDDING_TIMEOUT_SECONDS"), name="EMBEDDING_TIMEOUT_SECONDS", default=DEFAULT_TIMEOUT_S
    )
    cache_size = read_number(
        os.getenv("EMBEDDING_CACHE_SIZE"), name="EMBEDDING_CACHE_SIZE", default=DEFAULT_CACHE_SIZE, zero=True
    )
    provider = _configured(
        os.getenv("EMBEDDING_BASE_URL", "").strip(),
        os.getenv("EMBEDDING_API_KEY", "").strip(),
        os.getenv("EMBEDDING_SPACES", "").strip(),
        timeout,
        int(cache_size),
    )
    if provider is None:
        raise EmbeddingUnavailableError(
            "vector search by text is not set up correctly in this deployment; the service's log says why"
        )
    return provider


@lru_cache(maxsize=4)
def _configured(
    base_url: str, api_key: str, spaces: str, timeout: float, cache_size: int
) -> EmbeddingProvider | None:
    """The provider, or ``None`` where the settings are wrong (logged once)."""
    try:
        address = urlsplit(base_url)
        if address.scheme not in ("http", "https") or not address.hostname:
            raise ValueError(
                "EMBEDDING_BASE_URL must be an http or https address, such as http://ollama:11434/v1"
            )
        return EmbeddingProvider(
            base_url=base_url.rstrip("/"),
            spaces={space.name: space for space in _spaces(spaces)},
            api_key=api_key,
            timeout=timeout,
            cache_size=cache_size,
        )
    except ValueError as exc:
        logger.error("vector search by text is off: %s", exc)
        return None


def _spaces(raw: str) -> Iterator[Space]:
    """``EMBEDDING_SPACES``. A mistake in it is a :class:`ValueError`, never a
    setting left out: a search by the wrong model gives wrong answers."""
    try:
        spaces = json.loads(raw or "{}")
    except json.JSONDecodeError as exc:
        raise ValueError(f"EMBEDDING_SPACES is not JSON (line {exc.lineno}, column {exc.colno})") from None
    if not isinstance(spaces, dict) or not spaces:
        raise ValueError('EMBEDDING_SPACES must name at least one space: {"name": {"model": "..."}}')
    holders: set[tuple[str, str, str]] = set()
    texts: set[tuple[str, str, str]] = set()
    for name, spec in spaces.items():
        where = f"EMBEDDING_SPACES[{name!r}]"
        if not name or not isinstance(spec, dict) or not spec.keys() <= _SPACE_KEYS:
            raise ValueError(f"{where} must be an object with only {sorted(_SPACE_KEYS)}")
        model, dimensions = spec.get("model"), spec.get("dimensions")
        if not isinstance(model, str) or not model.strip():
            raise ValueError(f"{where} needs a 'model'")
        if dimensions is not None and (type(dimensions) is not int or dimensions < 1):
            raise ValueError(f"{where} 'dimensions' must be a positive integer")
        links = tuple(_links(where, spec.get("texts", {})))
        for link in links:
            holder, text = (link.database, link.cls, link.embedding), (link.database, link.cls, link.text)
            if holder in holders or text in texts:
                raise ValueError(f"{where} links {link.cls}.{link.text} or {link.embedding} a second time")
            holders.add(holder)
            texts.add(text)
        yield Space(name, model.strip(), dimensions, links)


def _links(where: str, texts: Any) -> Iterator[Link]:
    shape = f'{where} \'texts\' must be {{database: {{"Class.text": "embedding property"}}}}'
    if not isinstance(texts, dict):
        raise ValueError(shape)
    for database, by_text in texts.items():
        if not isinstance(by_text, dict):
            raise ValueError(shape)
        for name, embedding in by_text.items():
            cls, _, text = name.partition(".")
            if not (database and cls and text and isinstance(embedding, str) and embedding):
                raise ValueError(shape)
            if text == embedding:
                raise ValueError(f"{where} links {name} to itself")
            yield Link(database, cls, text, embedding)


def with_links(bundle: MappingBundle, database: str) -> MappingBundle:
    """*bundle* as :meth:`EmbeddingProvider.link` gives it, or unchanged where
    there is no provider: the search itself then says why."""
    try:
        return embedding_provider().link(bundle, database)
    except EmbeddingUnavailableError:
        return bundle


__all__ = ["EmbeddingProvider", "Link", "Space", "embedding_provider", "with_links"]
