"""rdflib's SPARQL parser under one process-wide lock (#80).

rdflib builds its SPARQL grammar once, as module-level pyparsing elements that
every thread shares. pyparsing works out how many arguments each parse action
takes on the element's first use, and keeps the answer in state nothing locks.
Two threads that overlap on that first use can leave the element calling its
action with too few arguments, and from then on every parse that reaches it
fails until the process restarts. Neither rdflib nor pyparsing claims thread
safety here (pyparsing/pyparsing#89), so the caller has to lock.

The grammar belongs to the process, so the lock must too: a program that parses
SPARQL with rdflib itself, beside this library, still races it unless both use
the same lock. Such a program calls these functions in place of rdflib's:

- :func:`parse_query` for ``rdflib.plugins.sparql.parser.parseQuery``;
- :func:`translate_query` for ``rdflib.plugins.sparql.algebra.translateQuery``;
- :func:`prepare_query` for ``rdflib.plugins.sparql.prepareQuery``.

They take rdflib's arguments, return what it returns and raise what it raises.
:data:`PARSE_LOCK` is for any other use of rdflib's SPARQL grammar, such as
``Graph.query`` with a query given as text. It is reentrant, so holding it
around a call into this library is safe.

Parsing is pure Python, so threads gain nothing from doing it at once: a waiting
parse queues for a few milliseconds. Waiting still blocks the thread, so an
``async`` caller parses in a worker thread, as the ``/sparql`` routes do.

Importing this module loads rdflib's SPARQL modules and nothing else of this
library.
"""

from __future__ import annotations

import threading
from collections.abc import Mapping
from typing import Any, BinaryIO, TextIO

from pyparsing import ParseResults
from rdflib.plugins.sparql.algebra import translateQuery as _translate_query
from rdflib.plugins.sparql.parser import parseQuery as _parse_query
from rdflib.plugins.sparql.processor import prepareQuery as _prepare_query
from rdflib.plugins.sparql.sparql import Query

__all__ = ["PARSE_LOCK", "parse_query", "prepare_query", "translate_query"]

#: Held around every use of rdflib's SPARQL grammar in the process. Reentrant.
# upstream: pyparsing/pyparsing#89 — remove when two threads may use a grammar element for the first time at once
PARSE_LOCK = threading.RLock()


def parse_query(query: str | bytes | TextIO | BinaryIO) -> ParseResults:
    """rdflib's ``parseQuery``, holding :data:`PARSE_LOCK`."""
    with PARSE_LOCK:
        return _parse_query(query)


def translate_query(
    parsed: ParseResults,
    base: str | None = None,
    initNs: Mapping[str, Any] | None = None,  # noqa: N803 - rdflib's name, so a call can move here as it is
) -> Query:
    """rdflib's ``translateQuery``, holding :data:`PARSE_LOCK`."""
    with PARSE_LOCK:
        return _translate_query(parsed, base, initNs)


def prepare_query(
    query: str,
    initNs: Mapping[str, Any] | None = None,  # noqa: N803 - as above
    base: str | None = None,
) -> Query:
    """rdflib's ``prepareQuery`` (parse, then translate), holding :data:`PARSE_LOCK`."""
    with PARSE_LOCK:
        return _prepare_query(query, initNs, base)
