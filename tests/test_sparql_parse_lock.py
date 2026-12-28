"""rdflib's SPARQL grammar is used by one thread at a time (#80).

Two threads that overlap on a grammar element's first use can leave it failing
every later parse until the process restarts, so the race is tried in fresh
interpreters, where every element is still unused.
"""

from __future__ import annotations

import ast
import asyncio
import inspect
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest
from rdflib.plugins.sparql import prepareQuery
from rdflib.plugins.sparql.algebra import translateQuery
from rdflib.plugins.sparql.parser import parseQuery

import arango_sparql
from arango_sparql import sparql_parse
from arango_sparql.service.app import app
from arango_sparql.service.routes import protocol

PACKAGE = Path(arango_sparql.__file__).parent
ROOT = PACKAGE.parent

_QUERY = "PREFIX c: <urn:c#> SELECT ?name WHERE { ?a a c:Account ; c:name ?name FILTER(?name != 'x') }"

#: Two threads parse at once in a new process; the parse after them must work.
#: Without the lock 40-55% of processes failed it, so 20 clean ones are no accident.
_RACE = """
import sys, threading
from arango_sparql.sparql_parse import prepare_query
from arango_sparql.translate.parser import parse_sparql
QUERY, SECOND = sys.argv[1], sys.argv[2]
second = {"parse_sparql": parse_sparql, "prepare_query": prepare_query}[SECOND]
barrier = threading.Barrier(2)
failed = []
def work(parse):
    barrier.wait()
    try:
        parse(QUERY)
    except Exception as exc:
        failed.append(repr(exc))
threads = [threading.Thread(target=work, args=(p,)) for p in (parse_sparql, second)]
for t in threads: t.start()
for t in threads: t.join()
parse_sparql(QUERY)
if failed: sys.exit("; ".join(failed))
"""
_PROCESSES = 20


@pytest.mark.parametrize("second", ["parse_sparql", "prepare_query"])
def test_overlapping_first_parses_leave_every_process_working(second: str) -> None:
    def run(_: int) -> str:
        done = subprocess.run(
            [sys.executable, "-c", _RACE, _QUERY, second],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        return done.stderr.strip()[-300:] if done.returncode else ""

    with ThreadPoolExecutor(4) as pool:
        broken = [error for error in pool.map(run, range(_PROCESSES)) if error]
    assert not broken, f"{len(broken)}/{_PROCESSES} processes failed: {broken[:3]}"


@pytest.mark.parametrize(
    "use",
    [
        lambda: sparql_parse.parse_query(_QUERY),
        lambda: sparql_parse.translate_query(parseQuery(_QUERY)),
        lambda: sparql_parse.prepare_query(_QUERY),
    ],
    ids=["parse_query", "translate_query", "prepare_query"],
)
def test_each_function_waits_for_the_lock_and_may_be_called_while_holding_it(use) -> None:
    done = threading.Event()
    other = threading.Thread(target=lambda: (use(), done.set()))
    with sparql_parse.PARSE_LOCK:
        use()  # reentrant: the holder does not wait for itself
        other.start()
        assert not done.wait(0.2)
    assert done.wait(10)
    other.join()


def test_the_functions_take_rdflibs_arguments_and_give_its_results() -> None:
    for ours, theirs in (
        (sparql_parse.parse_query, parseQuery),
        (sparql_parse.translate_query, translateQuery),
        (sparql_parse.prepare_query, prepareQuery),
    ):
        # By position after the first; the later ones may also be given by name.
        assert list(inspect.signature(ours).parameters)[1:] == list(inspect.signature(theirs).parameters)[1:]
    bare = "SELECT ?n WHERE { ?a c:name ?n ; <rel> ?b }"
    ours, theirs = (
        prepare(bare, {"c": "urn:c#"}, base="http://example.org/")
        for prepare in (sparql_parse.prepare_query, prepareQuery)
    )
    assert repr(ours.algebra) == repr(theirs.algebra)


def test_no_module_uses_rdflibs_parser_without_the_lock() -> None:
    """A direct import would race every locked parse, and nothing else would show it."""
    unlocked = {
        "parseQuery",
        "parseUpdate",
        "translateQuery",
        "translateUpdate",
        "prepareQuery",
        "prepareUpdate",
    }
    found = [
        f"{path.relative_to(ROOT)}:{node.lineno}"
        for path in sorted(PACKAGE.rglob("*.py"))
        if path.name != "sparql_parse.py"
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if (isinstance(node, ast.ImportFrom) and unlocked & {name.name for name in node.names})
        or (isinstance(node, ast.Attribute) and node.attr in unlocked)
    ]
    assert not found, f"use arango_sparql.sparql_parse instead: {found}"


@pytest.mark.parametrize("method", ["GET", "POST"])
def test_a_protocol_query_waiting_to_parse_does_not_stop_the_event_loop(
    method: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lock was reverted once because ``/sparql`` waited for it on the event loop."""
    monkeypatch.setattr(protocol, "_check_compute_rate_limit", lambda request: None)
    waiting = threading.Event()
    parse = protocol.parse_sparql

    def announced(query: str):
        waiting.set()
        return parse(query)

    monkeypatch.setattr(protocol, "parse_sparql", announced)

    async def ask() -> int:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            bad = "SELECT WHERE {"
            sent = (
                client.get("/sparql", params={"query": bad})
                if method == "GET"
                else client.post("/sparql", data={"query": bad})
            )
            request = asyncio.create_task(sent)
            assert await asyncio.to_thread(waiting.wait, 10)
            for _ in range(20):  # the loop turns while the query waits for the lock
                await asyncio.sleep(0.005)
            assert not request.done()
            release.set()
            return (await request).status_code

    release, held = threading.Event(), threading.Event()

    def hold() -> None:
        with sparql_parse.PARSE_LOCK:
            held.set()
            release.wait(10)

    holder = threading.Thread(target=hold)
    holder.start()
    assert held.wait(10)
    try:
        assert asyncio.run(ask()) == 400
    finally:
        release.set()
        holder.join()
