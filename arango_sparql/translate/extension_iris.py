"""Refuse a search-extension IRI nothing answers (WP-EXT-SAFE).

An unknown predicate IRI is an ordinary predicate: its triple reads a stored
attribute of that name. For a misspelt search predicate that is never what was
meant, and its argument list makes it worse: each list cell becomes a scan of
its own, and the query answers nothing without saying why. So two namespaces
are reserved, since no stored property belongs in either:

* :data:`SEARCH_NAMESPACE` (``fn:``), this project's search predicates. The
  library registers none; a caller does
  (``SchemaResolver(predicates={iri: handler})``, :mod:`.predicates`).
* :data:`GEOSPARQL_FUNCTION_NAMESPACE` (``geof:``), GeoSPARQL's functions. A
  call is checked by :mod:`.geo_functions`.

A *registered* predicate, whatever its namespace, is refused inside a property
path, which would read it as an attribute too: the seam sees only a predicate
that stands alone.

:func:`check_extension_iris` runs on the whole query before anything is
translated, so a name is refused wherever it is written. A ``CONSTRUCT``
template is not checked: it writes triples and reads none.
"""

from __future__ import annotations

import difflib
from collections.abc import Collection, Iterator
from typing import Any

from rdflib import URIRef
from rdflib.paths import Path
from rdflib.plugins.sparql.parserutils import CompValue

from ..errors import UnsupportedSparqlError
from .geo_functions import GEO_ERROR, GEOSPARQL_FUNCTION_NAMESPACE, check_geo_functions
from .predicates import PREDICATE_ERROR

SEARCH_NAMESPACE = "urn:arango-sparql:fn#"


def check_extension_iris(algebra: Any, registered: Collection[str]) -> None:
    """Raise :class:`~arango_sparql.errors.UnsupportedSparqlError` for the first
    reserved IRI in *algebra* that nothing answers, or registered predicate
    inside a property path. *registered* holds the registered predicates' IRIs."""
    for kind, iri in _uses(algebra):
        if kind == "path" and iri in registered:
            raise UnsupportedSparqlError(
                f"<{iri}>: a registered predicate cannot be part of a property path; "
                "write it as a triple pattern of its own",
                code=PREDICATE_ERROR,
            )
        if iri.startswith(GEOSPARQL_FUNCTION_NAMESPACE) and kind != "function" and iri not in registered:
            raise UnsupportedSparqlError(
                f"<{iri}>: this namespace names GeoSPARQL functions, which are called in FILTER or "
                "BIND; it cannot be used as a predicate",
                code=GEO_ERROR,
            )
        if iri.startswith(SEARCH_NAMESPACE) and (kind == "function" or iri not in registered):
            raise UnsupportedSparqlError(_search_message(kind, iri, registered), code=PREDICATE_ERROR)
    check_geo_functions(algebra)


def _search_message(kind: str, iri: str, registered: Collection[str]) -> str:
    if kind == "function" and iri in registered:
        return f"<{iri}>: this is a predicate, not a function; write it as `?entity <{iri}> (…)`"
    known = sorted(name for name in registered if name.startswith(SEARCH_NAMESPACE))
    if not known:
        return f"<{iri}>: no search predicate is available here"
    by_name = {name.removeprefix(SEARCH_NAMESPACE).casefold(): name for name in known}
    close = difflib.get_close_matches(iri.removeprefix(SEARCH_NAMESPACE).casefold(), by_name, n=1)
    if close:
        return f"<{iri}>: there is no such search predicate; did you mean <{by_name[close[0]]}>?"
    listed = ", ".join(f"<{name}>" for name in known)
    return f"<{iri}>: there is no such search predicate; available here: {listed}"


def _uses(node: Any) -> Iterator[tuple[str, str]]:
    """Every IRI *node* uses as a ``predicate``, in a property ``path``, or as
    a ``function``. rdflib drops the IRI of an inverse step in a negated set
    (``!(^p)``), so that one is not seen; the visitor refuses the form."""
    if isinstance(node, (list, tuple)):
        for item in node:
            yield from _uses(item)
        return
    if not isinstance(node, CompValue):
        return
    if node.name == "Function":
        yield "function", str(node.iri)
    for key, parsed in node.items():
        # rdflib sets a translated EXISTS pattern as an attribute, and leaves
        # under the key the parse tree it took the pattern's FILTERs out of.
        child = vars(node).get(key, parsed)
        if key == "triples":
            for row in child or ():
                predicate = row[1]
                if isinstance(predicate, URIRef):
                    yield "predicate", str(predicate)
                else:
                    for iri in _path_iris(predicate):
                        yield "path", iri
        else:
            yield from _uses(child)


def _path_iris(path: Any) -> Iterator[str]:
    if isinstance(path, URIRef):
        yield str(path)
    elif isinstance(path, (list, tuple)):
        for item in path:
            yield from _path_iris(item)
    elif isinstance(path, Path):
        # Each path class keeps its steps in ``arg``, ``args`` or ``path``.
        for name in ("arg", "args", "path"):
            yield from _path_iris(getattr(path, name, None))


__all__ = [
    "GEOSPARQL_FUNCTION_NAMESPACE",
    "GEO_ERROR",
    "SEARCH_NAMESPACE",
    "check_extension_iris",
]
