"""The JSON value an RDF term is bound as."""

from __future__ import annotations

import datetime
import decimal
from typing import Any

from rdflib import Literal, URIRef

from ..errors import UnsupportedSparqlError
from .date_arithmetic import is_duration_literal


def term_to_python(term: Any) -> Any:
    """Convert an rdflib Literal/URIRef into a JSON-safe Python value.

    Literals use ``Literal.toPython()`` so xsd:integer/xsd:decimal/
    xsd:dateTime round-trip through ArangoDB as the right primitive
    type rather than as their lexical form.

    A duration has no JSON form AQL can compare or return with SPARQL's
    semantics (``P1D`` equals ``PT24H``); it is supported only as the
    operand of ``date ± duration`` (:meth:`AlgebraVisitor._date_shift`),
    and refused anywhere else rather than bound as a ``timedelta`` the
    driver cannot serialise.
    """
    if is_duration_literal(term):
        raise UnsupportedSparqlError(
            f"an xsd:duration value ({term}) is supported only when added to or "
            "subtracted from a date or dateTime"
        )
    if isinstance(term, Literal):
        value = term.toPython()
        # ``xsd:decimal`` round-trips through rdflib as
        # ``decimal.Decimal``, which neither ``json`` nor python-arango
        # can serialize as a bind value (live-execution failure:
        # "Object of type Decimal is not JSON serializable"). AQL has
        # no decimal type anyway — degrade to float, the same precision
        # ArangoDB stores.
        if isinstance(value, decimal.Decimal):
            return float(value)
        if isinstance(value, datetime.date | datetime.time):
            # python-arango JSON-encodes bind values. rdflib converts XSD
            # date/time literals to Python temporal objects, which are not
            # JSON serializable; the physical document model stores their
            # lexical RDF form and the expression layer parses it as needed.
            return str(term)
        return value
    if isinstance(term, URIRef):
        return str(term)
    return term
