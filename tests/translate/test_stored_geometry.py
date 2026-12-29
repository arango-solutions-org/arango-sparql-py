"""A mapping's ``geometry``: what is accepted, how each encoding is read, and
what is refused (PRD §6.2 and §6.9.5, WP-EXT-GEO-MAP).

What the queries answer on ArangoDB is tested in
``tests/integration/test_stored_geometry_live.py``.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from arango_sparql.api import TranslateResult, translate
from arango_sparql.errors import SchemaResolutionError, UnsupportedSparqlError
from arango_sparql.translate.csi import mapping_bundle_from_csi
from arango_sparql.translate.index_records import GeoIndexes
from arango_sparql.translate.mapping import (
    GeometryMapping,
    MappingError,
    mapping_from_wire_dict,
    mapping_to_wire_dict,
    property_geometry,
)
from arango_sparql.translate.resolver import SchemaResolver

_PREFIX = """
PREFIX : <urn:arango-sparql:concept#>
PREFIX geo: <http://www.opengis.net/ont/geosparql#>
PREFIX geof: <http://www.opengis.net/def/function/geosparql/>
PREFIX uom: <http://www.opengis.net/def/uom/OGC/1.0/>
"""
_NEAR = 'geof:distance(?l, "POINT(13.4 52.5)"^^geo:wktLiteral, uom:metre) < 5'
_WITHIN = 'geof:sfWithin(?l, "POLYGON((0 0, 2 0, 2 2, 0 2, 0 0))"^^geo:wktLiteral)'
_PAIR = {"encoding": "latLonPair", "fields": ["lat", "lon"]}
_ARRAY = {"encoding": "lonLatArray"}
_WKT = {"encoding": "wkt"}


def _entity(properties: dict[str, Any], collection: str = "sites") -> dict[str, Any]:
    return {"style": "COLLECTION", "collectionName": collection, "properties": properties}


def _csi(version: str = "1.3", **entities: dict[str, Any]) -> dict[str, Any]:
    return {
        "csiVersion": version,
        "conceptualModel": {"entities": [{"name": name} for name in entities], "relationships": []},
        "arangoPhysicalMapping": {"entities": entities, "relationships": {}},
        "provenance": {},
    }


def _resolver(**properties: dict[str, Any]) -> SchemaResolver:
    return SchemaResolver.from_mapping_bundle(mapping_bundle_from_csi(_csi(Site=_entity(properties))))


def _translate(query: str, resolver: SchemaResolver) -> TranslateResult:
    return translate(_PREFIX + query, resolver=resolver)


def _filtered(condition: str, geometry: dict[str, Any], indexes: GeoIndexes | None = None) -> TranslateResult:
    resolver = _resolver(loc={"geometry": geometry})
    resolver.geo_indexes = indexes
    return _translate(f"SELECT ?x WHERE {{ ?x a :Site ; :loc ?l FILTER({condition}) }}", resolver)


# -- the declaration -----------------------------------------------------------


@pytest.mark.parametrize(
    ("geometry", "read"),
    [
        ({"encoding": "geojson"}, GeometryMapping()),
        ({"encoding": "geojson", "model": "geography", "srid": 4326}, GeometryMapping()),
        (_PAIR, GeometryMapping("latLonPair", (("lat",), ("lon",)))),
        (
            {"encoding": "latLonPair", "fields": [["at", "lat"], "a.lon"]},
            GeometryMapping("latLonPair", (("at", "lat"), ("a.lon",))),
        ),
        (_ARRAY, GeometryMapping("lonLatArray")),
        ({**_WKT, "model": "planar", "srid": 25833}, GeometryMapping("wkt", (), "planar", 25833)),
        ({"encoding": "geojson", "x-source": "index"}, GeometryMapping()),
    ],
)
def test_a_csi_document_may_declare_a_geometry(geometry: Any, read: GeometryMapping) -> None:
    bundle = mapping_bundle_from_csi(_csi(Site=_entity({"loc": {"geometry": geometry}})))
    prop = SchemaResolver.from_mapping_bundle(bundle).resolve_property("urn:arango-sparql:concept#loc")
    assert prop.geometry == read
    # The declaration survives the wire format a client sends back.
    assert mapping_from_wire_dict(mapping_to_wire_dict(bundle)).physical_mapping == bundle.physical_mapping


@pytest.mark.parametrize("version", ["1", "1.1", "1.2"])
def test_a_geometry_needs_csi_1_3(version: str) -> None:
    with pytest.raises(MappingError, match="'loc'.*'geometry', which needs csiVersion '1.3'"):
        mapping_bundle_from_csi(_csi(version, Site=_entity({"loc": {"geometry": _ARRAY}})))


@pytest.mark.parametrize(
    ("spec", "says"),
    [
        ({"geometry": None}, "must be an object"),
        ({"geometry": "geojson"}, "must be an object"),
        ({"geometry": {}}, "encoding None"),
        ({"geometry": {"encoding": "GeoJSON"}}, "encoding 'GeoJSON'"),
        ({"geometry": {"encoding": ["wkt"]}}, "encoding ['wkt']"),
        ({"geometry": {"encoding": "geojson", "crs": 1}}, "unknown key(s) ['crs']"),
        ({"geometry": {"encoding": "geojson", "model": "flat"}}, "model 'flat'"),
        ({"geometry": {"encoding": "geojson", "srid": "4326"}}, "srid '4326'"),
        ({"geometry": {"encoding": "geojson", "srid": True}}, "srid True"),
        ({"geometry": {"encoding": "geojson", "fields": ["lat", "lon"]}}, "'fields' belongs to"),
        ({"geometry": {"encoding": "latLonPair"}}, "the latitude's, then the longitude's"),
        ({"geometry": {"encoding": "latLonPair", "fields": ["lat"]}}, "the latitude's, then the longitude's"),
        ({"geometry": {"encoding": "latLonPair", "fields": "xy"}}, "the latitude's, then the longitude's"),
        ({"geometry": {"encoding": "latLonPair", "fields": ["lat", ""]}}, "not a valid field name"),
        ({"geometry": {"encoding": "latLonPair", "fields": ["lat", []]}}, "non-empty list"),
        ({"geometry": {"encoding": "latLonPair", "fields": ["at", "at"]}}, "same field"),
        ({"geometry": _PAIR, "field": "loc"}, "takes no 'field' or 'path'"),
        ({"geometry": _PAIR, "path": ["a", "b"]}, "takes no 'field' or 'path'"),
        ({"geometry": _PAIR, "multiValued": True}, "'multiValued'"),
        ({"geometry": _ARRAY, "multiValued": True}, "'multiValued'"),
    ],
)
def test_a_malformed_declaration_is_refused_at_import(spec: dict[str, Any], says: str) -> None:
    with pytest.raises(MappingError) as refusal:
        mapping_bundle_from_csi(_csi(Site=_entity({"loc": spec})))
    assert says in str(refusal.value) and "'loc'" in str(refusal.value)


def test_a_property_without_the_key_declares_nothing() -> None:
    assert property_geometry("loc", {"field": "loc"}) is None
    assert property_geometry("loc", None) is None
    assert _resolver(loc={}).resolve_property("urn:arango-sparql:concept#loc").geometry is None


_TTL = """
@prefix :     <urn:arango-sparql:concept#> .
@prefix owl:  <http://www.w3.org/2002/07/owl#> .
@prefix phys: <https://arango.solutions/phys#> .
:Site a owl:Class ; phys:collectionName "sites" .
:loc  a owl:DatatypeProperty ; %s .
"""


def test_an_ontology_declares_it_as_an_annotation() -> None:
    resolver = SchemaResolver.from_turtle(_TTL % f"phys:geometry '{json.dumps(_PAIR)}'")
    assert "doc1.lon, doc1.lat" in _translate("SELECT ?l { ?x a :Site ; :loc ?l }", resolver).aql


@pytest.mark.parametrize(
    "annotation",
    [
        "phys:geometry 'latLonPair'",
        "phys:geometry '[1]'",
        f"phys:geometry '{json.dumps(_PAIR)}' ; phys:attributeName \"loc\"",
        f"phys:geometry '{json.dumps(_ARRAY)}' ; phys:multiValued \"true\"",
    ],
)
def test_a_malformed_annotation_is_refused(annotation: str) -> None:
    resolver = SchemaResolver.from_turtle(_TTL % annotation)
    with pytest.raises(SchemaResolutionError, match="malformed phys:geometry"):
        _translate("SELECT ?l { ?x a :Site ; :loc ?l }", resolver)


@pytest.mark.parametrize("other", [{"geometry": {"encoding": "geojson"}}, {}])
def test_two_classes_that_store_one_property_differently_are_refused(other: dict[str, Any]) -> None:
    document = _csi(Site=_entity({"loc": {"geometry": _ARRAY}}), Truck=_entity({"loc": other}, "trucks"))
    resolver = SchemaResolver.from_mapping_bundle(mapping_bundle_from_csi(document))
    with pytest.raises(SchemaResolutionError, match=r"different geometries .*\(geojson, lonLatArray\)"):
        _translate("SELECT ?l { ?x a :Site ; :loc ?l }", resolver)


def test_two_classes_that_store_it_alike_are_fine() -> None:
    spec = {"loc": {"geometry": _ARRAY}}
    document = _csi(Site=_entity(spec), Truck=_entity(spec, "trucks"))
    resolver = SchemaResolver.from_mapping_bundle(mapping_bundle_from_csi(document))
    assert "GEO_POINT" in _translate("SELECT ?l { ?x a :Site ; :loc ?l }", resolver).aql


# -- reading -------------------------------------------------------------------

_PAIR_PRESENT = "IS_NUMBER(doc1.lat) && IS_NUMBER(doc1.lon)"
_ARRAY_PRESENT = (
    "IS_ARRAY(doc1.loc) && LENGTH(doc1.loc) == 2 && IS_NUMBER(doc1.loc[0]) && IS_NUMBER(doc1.loc[1])"
)


@pytest.mark.parametrize(
    ("geometry", "present", "coordinates"),
    [(_PAIR, _PAIR_PRESENT, "doc1.lon, doc1.lat"), (_ARRAY, _ARRAY_PRESENT, "doc1.loc[0], doc1.loc[1]")],
)
def test_bare_numbers_are_read_as_a_geojson_point(
    geometry: dict[str, Any], present: str, coordinates: str
) -> None:
    resolver = _resolver(loc={"geometry": geometry})
    value = f"({present} ? GEO_POINT({coordinates}) : null)"
    required = _translate("SELECT ?l { ?x a :Site ; :loc ?l }", resolver)
    assert required.aql.splitlines()[1:] == [f"FILTER {present}", f"RETURN {{ l: {value} }}"]
    optional = _translate("SELECT ?l { ?x a :Site OPTIONAL { ?x :loc ?l } }", resolver)
    assert optional.aql.splitlines()[1:] == [f"RETURN {{ l: {value} }}"]


@pytest.mark.parametrize(
    ("geometry", "present", "point"),
    [(_PAIR, _PAIR_PRESENT, "[doc1.lon, doc1.lat]"), (_ARRAY, _ARRAY_PRESENT, "[doc1.loc[0], doc1.loc[1]]")],
)
def test_a_required_test_uses_the_bare_coordinates_an_index_serves(
    geometry: dict[str, Any], present: str, point: str
) -> None:
    call = f"GEO_DISTANCE(@_p1_geometry, {point})"
    assert f"FILTER ({present} && {call} != null && {call} < @_p2)" in _filtered(_NEAR, geometry).aql
    within = _filtered(_WITHIN, geometry).aql
    assert f"FILTER ({present} && GEO_CONTAINS(@_p1_geometry, {point}))" in within


def test_fanning_lists_out_leaves_a_point_whole() -> None:
    resolver = _resolver(loc={"geometry": _ARRAY}, tags={})
    resolver.fan_out_list_values = True
    aql = _translate("SELECT ?l ?t { ?x a :Site ; :loc ?l ; :tags ?t }", resolver).aql
    assert "FLATTEN([doc1.tags])" in aql and "FLATTEN([doc1.loc])" not in aql


def test_a_variable_predicate_reads_an_array_as_the_same_point() -> None:
    result = _translate("SELECT ?p ?o { ?x a :Site ; ?p ?o }", _resolver(loc={"geometry": _ARRAY}, name={}))
    assert "GEO_POINT(doc1[k2][0], doc1[k2][1]) : doc1[k2])" in result.aql
    assert result.bind_vars["_p3_point_arrays"] == ["loc"]


def test_a_variable_predicate_refuses_a_pair_it_would_leave_out() -> None:
    with pytest.raises(UnsupportedSparqlError, match="in two fields"):
        _translate("SELECT ?p ?o { ?x a :Site ; ?p ?o }", _resolver(loc={"geometry": _PAIR}, name={}))


# -- refusals ------------------------------------------------------------------

_REFUSED = [
    (_WKT, "WKT text"),
    ({"encoding": "geojson", "model": "planar"}, "planar"),
    ({"encoding": "geojson", "srid": 25833}, "SRID 25833"),
    ({**_ARRAY, "srid": 25833}, "SRID 25833"),
    ({**_PAIR, "srid": 25833}, "SRID 25833"),
]


@pytest.mark.parametrize("condition", [_NEAR, _WITHIN, f"!{_WITHIN}"])
@pytest.mark.parametrize(("geometry", "says"), _REFUSED)
def test_a_geometry_arangodb_cannot_read_is_refused(
    geometry: dict[str, Any], says: str, condition: str
) -> None:
    with pytest.raises(UnsupportedSparqlError, match=says) as refusal:
        _filtered(condition, geometry)
    assert refusal.value.code == "E_GEO"


@pytest.mark.parametrize(
    "where",
    [
        "?x a :Site ; :loc ?w BIND(?w AS ?l) FILTER(@)",
        "{ SELECT ?x (?w AS ?l) { ?x a :Site ; :loc ?w } } FILTER(@)",
        "{ SELECT ?x (SAMPLE(?w) AS ?l) { ?x a :Site ; :loc ?w } GROUP BY ?x } FILTER(@)",
        "?x a :Site OPTIONAL { ?x :loc ?w } BIND(COALESCE(?w, ?x) AS ?l) FILTER(@)",
        "?x a :Site FILTER EXISTS { ?x :loc ?l FILTER(@) }",
        "?x a :Site ; (:name|:loc) ?l FILTER(@)",
        "?x a :Site ; ?p ?l FILTER(@)",
    ],
)
def test_it_is_refused_however_the_geometry_reaches_the_function(where: str) -> None:
    resolver = _resolver(loc={"geometry": _WKT}, name={})
    with pytest.raises(UnsupportedSparqlError, match="WKT text"):
        _translate(f"SELECT ?x {{ {where.replace('@', _NEAR)} }}", resolver)


def test_a_triples_table_is_refused_through_a_bind_too() -> None:
    entity = {"style": "RPT", "triplesCollection": "triples", "properties": {"loc": {}}}
    resolver = SchemaResolver.from_mapping_bundle(mapping_bundle_from_csi(_csi(Site=entity)))
    with pytest.raises(UnsupportedSparqlError, match="triples table") as refusal:
        _translate(f"SELECT ?x {{ ?x a :Site ; :loc ?w BIND(?w AS ?l) FILTER({_NEAR}) }}", resolver)
    assert refusal.value.code == "E_GEO"


def test_such_a_geometry_can_still_be_read() -> None:
    aql = _translate("SELECT ?l { ?x a :Site ; :loc ?l }", _resolver(loc={"geometry": _WKT})).aql
    assert "RETURN { l: doc1.loc }" in aql


def test_a_pair_in_another_reference_system_has_no_geojson_value() -> None:
    with pytest.raises(UnsupportedSparqlError, match="SRID 25833") as refusal:
        _translate(
            "SELECT ?l { ?x a :Site ; :loc ?l }", _resolver(loc={"geometry": {**_PAIR, "srid": 25833}})
        )
    assert refusal.value.code == "E_GEO"


# -- indexes -------------------------------------------------------------------

_SITES = frozenset({"sites"})
_GEOJSON = {"encoding": "geojson"}


@pytest.mark.parametrize(
    ("geometry", "indexed", "attribute", "remedy"),
    [
        (_PAIR, ("lat", "lon"), "lat, lon", "no geo index on the fields ['lat', 'lon'], in that order"),
        (_ARRAY, ("loc",), "loc", "Add a geo index with geoJson: true on 'loc'"),
        (_GEOJSON, ("loc",), "loc", "Add a geo index with geoJson: true on 'loc'"),
    ],
)
def test_the_advisory_asks_for_the_index_that_serves_the_encoding(
    geometry: dict[str, Any], indexed: tuple[str, ...], attribute: str, remedy: str
) -> None:
    [warning] = _filtered(_NEAR, geometry, GeoIndexes(_SITES)).schema_warnings
    assert (warning["code"], warning["attribute"]) == ("W_SCHEMA_GEO_INDEX_MISSING", attribute)
    assert remedy in warning["message"]
    served = GeoIndexes(_SITES, frozenset({("sites", indexed)}))
    assert _filtered(_NEAR, geometry, served).schema_warnings == []
    # Longitude first is another index, which ArangoDB does not use for it.
    turned = GeoIndexes(_SITES, frozenset({("sites", ("lon", "lat"))}))
    assert _filtered(_NEAR, geometry, turned).schema_warnings


@pytest.mark.parametrize("condition", [_NEAR, _WITHIN])
def test_geojson_keeps_clear_of_an_index_that_would_misread_it(condition: str) -> None:
    bad = GeoIndexes(_SITES, latitude_first=frozenset({("sites", "loc")}))
    result = _filtered(condition, _GEOJSON, bad)
    assert " : null)" in result.aql  # the form no index serves
    [warning] = result.schema_warnings
    assert "without geoJson: true, which finds no GeoJSON" in warning["message"]
    # Even beside a good one: ArangoDB may pick either.
    both = GeoIndexes(_SITES, frozenset({("sites", ("loc",))}), frozenset({("sites", "loc")}))
    assert _filtered(condition, _GEOJSON, both).aql == result.aql


def test_an_array_needs_no_protection_from_it() -> None:
    bad = GeoIndexes(_SITES, latitude_first=frozenset({("sites", "loc")}))
    result = _filtered(_NEAR, _ARRAY, bad)
    assert result.aql == _filtered(_NEAR, _ARRAY).aql
    [warning] = result.schema_warnings
    assert "has no geo index on 'loc'" in warning["message"]
