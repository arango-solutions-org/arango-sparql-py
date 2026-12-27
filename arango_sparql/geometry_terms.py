"""Which RDF term a stored geometry is in the results (PRD §6.9.3, WP-EXT-GEO-OUT).

A geometry read from ArangoDB is a ``geo:geoJSONLiteral`` (GeoSPARQL 1.1). One
rule, read by the SELECT serialiser (``service/protocol/results.py``), the
CONSTRUCT/DESCRIBE one (``results_rdf.py``), the mapping
(``GeometryMapping.datatype``) and the translator's term-join check
(``translate/term_joins.py``), which must agree on what a stored value is, as
they do on :mod:`.iri_shape`.

``geo:geoJSONLiteral`` means longitude and latitude on WGS 84. A geometry the
mapping declares in other coordinates is therefore ``rdf:JSON``: its text, with
no claim about where it is.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

GEOJSON_LITERAL = "http://www.opengis.net/ont/geosparql#geoJSONLiteral"
WKT_LITERAL = "http://www.opengis.net/ont/geosparql#wktLiteral"
JSON_LITERAL = "http://www.w3.org/1999/02/22-rdf-syntax-ns#JSON"
XSD_STRING = "http://www.w3.org/2001/XMLSchema#string"

#: Datatypes whose stored value is a JSON object or array, not a string.
JSON_DATATYPES = frozenset({GEOJSON_LITERAL, JSON_LITERAL})

#: GeoJSON geometry type → how deep its positions lie in ``coordinates``.
_DEPTH = {
    "Point": 0,
    "MultiPoint": 1,
    "LineString": 1,
    "Polygon": 2,
    "MultiLineString": 2,
    "MultiPolygon": 3,
}


def is_geojson_geometry(value: Any) -> bool:
    """Whether *value* is a GeoJSON geometry (RFC 7946 §3.1). One with a
    ``crs`` member is not: it names coordinates of its own, which RFC 7946 no
    longer allows."""
    if not isinstance(value, Mapping) or "crs" in value:
        return False
    kind = value.get("type")
    if kind == "GeometryCollection":
        parts = value.get("geometries")
        return isinstance(parts, list) and all(is_geojson_geometry(part) for part in parts)
    if not isinstance(kind, str) or kind not in _DEPTH:
        return False
    return _positions(value.get("coordinates"), _DEPTH[kind])


def _positions(value: Any, depth: int) -> bool:
    if not isinstance(value, list):
        return False
    if depth:
        return all(_positions(item, depth - 1) for item in value)
    return len(value) >= 2 and all(isinstance(n, (int, float)) and not isinstance(n, bool) for n in value)


def json_text(value: Any) -> str:
    """The lexical form of a stored object or array. Keys are sorted, so that
    equal values, which ArangoDB joins, are one term."""
    return json.dumps(value, default=str, sort_keys=True)


__all__ = [
    "GEOJSON_LITERAL",
    "JSON_DATATYPES",
    "JSON_LITERAL",
    "WKT_LITERAL",
    "XSD_STRING",
    "is_geojson_geometry",
    "json_text",
]
