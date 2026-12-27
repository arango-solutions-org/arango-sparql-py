"""``/sparql`` renders exact RDF terms for a SELECT (#233 part 2, phase 2).

The route translates a SELECT with ``keep_boxes`` and hands the translation's
``terms`` map to the serialiser, so a boxed constant and a column of one
literal datatype come back as their terms. Other forms keep their rows as
before. The serialiser itself is tested in ``tests/protocol/test_results_terms.py``
and the terms against pyoxigraph in ``tests/cross/test_output_terms_cross.py``.
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient

from arango_sparql.api import translate
from arango_sparql.service.routes import protocol as _protocol
from arango_sparql.translate.resolver import SchemaResolver
from arango_sparql.translate.term_boxes import BOX_TAG

from .conftest import CONSTRUCT_QUERY, set_aql_rows

_XSD = "http://www.w3.org/2001/XMLSchema#"
_LANG_STRING = "http://www.w3.org/1999/02/22-rdf-syntax-ns#langString"


@pytest.fixture
def translations(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The keyword arguments of each translation the route makes (the real
    :func:`~arango_sparql.api.translate` still runs)."""
    seen: list[dict[str, Any]] = []

    def spy(sparql: str, **kwargs: Any) -> Any:
        seen.append(kwargs)
        return translate(sparql, **kwargs)

    monkeypatch.setattr(_protocol, "_translate", spy)
    return seen


def test_a_select_keeps_its_boxes_and_renders_its_terms(
    client: TestClient, session_token: str, translations: list[dict[str, Any]]
) -> None:
    query = 'SELECT ?d ?n WHERE { VALUES ?d { 2.5 } VALUES ?n { "A"@en } ?p a <http://ex.org/Person> }'
    # A decimal column read back as the JSON number 2, and a box the route kept.
    set_aql_rows(session_token, [{"d": 2, "n": [BOX_TAG, "A", _LANG_STRING, "en"]}])
    resp = client.get(
        "/sparql",
        params={"query": query},
        headers={"X-Arango-Session": session_token, "Accept": "application/sparql-results+json"},
    )
    assert resp.status_code == 200, resp.text
    assert translations[-1]["keep_boxes"] is True
    assert resp.json()["results"]["bindings"] == [
        {
            "d": {"type": "typed-literal", "value": "2", "datatype": _XSD + "decimal"},
            "n": {"type": "literal", "value": "A", "xml:lang": "en"},
        }
    ]


def test_a_construct_does_not_keep_boxes(
    client: TestClient, session_token: str, translations: list[dict[str, Any]]
) -> None:
    set_aql_rows(session_token, [])
    resp = client.get(
        "/sparql",
        params={"query": CONSTRUCT_QUERY},
        headers={"X-Arango-Session": session_token, "Accept": "text/turtle"},
    )
    assert resp.status_code == 200, resp.text
    assert translations[-1]["keep_boxes"] is False


@pytest.mark.parametrize("projected", [False, True])
@pytest.mark.parametrize(
    ("query", "accept"),
    [
        (
            "SELECT ?g WHERE { ?p a <http://ex.org/Person> ; <http://ex.org/at> ?g }",
            "text/tab-separated-values",
        ),
        (CONSTRUCT_QUERY, "application/n-triples"),
    ],
)
def test_a_geometry_is_a_geojson_literal_unless_the_mapping_says_otherwise(
    client: TestClient,
    session_token: str,
    monkeypatch: pytest.MonkeyPatch,
    query: str,
    accept: str,
    projected: bool,
) -> None:
    """WP-EXT-GEO-OUT: the route tells both serialisers what the mapping holds."""
    monkeypatch.setattr(SchemaResolver, "holds_projected_geojson", lambda self: projected)
    point = {"type": "Point", "coordinates": [13.4, 52.5]}
    triple = {"subject": "http://ex.org/s", "predicate": "http://ex.org/p", "object": point}
    set_aql_rows(session_token, [{"g": point}] if query.startswith("SELECT") else [[triple]])
    resp = client.get(
        "/sparql",
        params={"query": query},
        headers={"X-Arango-Session": session_token, "Accept": accept},
    )
    assert resp.status_code == 200, resp.text
    assert "Point" in resp.text
    assert ("^^<http://www.opengis.net/ont/geosparql#geoJSONLiteral>" in resp.text) is not projected
