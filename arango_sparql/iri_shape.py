"""Which stored strings the results serialisers render as IRIs.

A string read from ArangoDB carries no RDF term: the serialisers render it
as an IRI when it has a leading scheme, ``://`` and at least one
non-whitespace character, and as a plain literal otherwise. Deliberately
permissive: ``urn:`` and ``mailto:`` style URIs do not match, because every
IRI an ArangoDB document or literal carries is either an ``http(s)://``
namespace IRI or a synthesised ``arango://`` URI from the resolver.

One rule, read by the SELECT/ASK serialiser (``service/protocol/results.py``),
the CONSTRUCT/DESCRIBE one (``results_rdf.py``) and the translator's term-join
check (``translate/term_joins.py``), which must agree on what a stored string
is (issue #233).
"""

from __future__ import annotations

import re

IRI_SHAPE_PATTERN = r"^[A-Za-z][A-Za-z0-9+\-.]*://\S+$"
_IRI_SHAPE_RE = re.compile(IRI_SHAPE_PATTERN)


def looks_like_iri(value: str) -> bool:
    """Whether a stored string *value* is rendered as an IRI."""
    return bool(_IRI_SHAPE_RE.match(value))
