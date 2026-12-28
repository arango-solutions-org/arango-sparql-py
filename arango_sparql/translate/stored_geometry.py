"""How a stored geometry is read (PRD §6.9.5, WP-EXT-GEO-MAP).

A property mapping's ``geometry`` (:class:`.mapping.GeometryMapping`,
``phys:geometry``) says how the value is encoded. GeoJSON, the default, is read
as it stands. A latitude and a longitude in two fields, and a ``[longitude,
latitude]`` array, are turned into a GeoJSON point *where they are read*, so
that everything after it (a join, a sub-select, a ``UNION``, the results) sees
one kind of geometry whatever the storage. Only the read site knows the
encoding: past a sub-select, nothing but the value is left.

A geo index does not serve a computed point, so each read is remembered with
its bare coordinates (:class:`StoredPoint`), which a ``geof:`` test in the same
scope uses instead (:mod:`.geo_functions`).

A geometry ArangoDB's geo functions cannot read (WKT text, planar coordinates,
another SRID) is returned as it is stored, and refused in a ``geof:`` function.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ..errors import SchemaResolutionError, UnsupportedSparqlError
from .aql_text import attribute_path_ref
from .builder import AqlQueryBuilder
from .mapping import GeometryMapping, MappingError, property_geometry

if TYPE_CHECKING:
    from .resolver import ResolvedProperty
    from .visitor import AlgebraVisitor

#: The error code of a geometry refusal (PRD §6.9.6).
GEO_ERROR = "E_GEO"


@dataclass(frozen=True)
class StoredPoint:
    """A point read from bare numbers."""

    longitude: str
    latitude: str
    attributes: tuple[str, ...]
    """The AQL attributes a geo index covers: ``(doc1.lat, doc1.lon)``, or
    ``(doc1.loc,)`` for an array."""
    present: str
    """Whether both numbers are there. An array of any other length is not a
    ``[longitude, latitude]``, and a geo index leaves it out."""

    @property
    def value(self) -> str:
        """The point as GeoJSON, or null."""
        return f"({self.present} ? GEO_POINT({self.longitude}, {self.latitude}) : null)"

    @property
    def coordinates(self) -> str:
        """The form a geo index serves. For an array this is also the only
        safe one: ``doc.loc`` itself would be read from an index made with
        ``geoJson: false``, which takes the latitude first."""
        return f"[{self.longitude}, {self.latitude}]"


def _array_point(ref: str) -> StoredPoint:
    longitude, latitude = f"{ref}[0]", f"{ref}[1]"
    present = f"LENGTH({ref}) == 2 && IS_NUMBER({longitude}) && IS_NUMBER({latitude})"
    return StoredPoint(longitude, latitude, (ref,), f"IS_ARRAY({ref}) && {present}")


def stored_point(alias: str, prop: ResolvedProperty) -> StoredPoint | None:
    """The point *prop* stores as bare numbers on the document at *alias*;
    ``None`` when its value is read as it stands."""
    geometry = prop.geometry
    if geometry is None or not geometry.is_point_of_numbers:
        return None
    if geometry.encoding == "lonLatArray":
        return _array_point(attribute_path_ref(alias, prop.field_path))
    if geometry.unanswerable is not None:
        # GeoJSON means longitude and latitude, so there is no value to give.
        raise UnsupportedSparqlError(f"property {prop.iri!r}: {geometry.unanswerable}", code=GEO_ERROR)
    latitude, longitude = (attribute_path_ref(alias, path) for path in geometry.fields)
    present = f"IS_NUMBER({latitude}) && IS_NUMBER({longitude})"
    return StoredPoint(longitude, latitude, (latitude, longitude), present)


def stored_value(alias: str, prop: ResolvedProperty) -> str:
    """The AQL value of datatype property *prop* on the document at *alias*;
    null where it is absent."""
    point = stored_point(alias, prop)
    return attribute_path_ref(alias, prop.field_path) if point is None else point.value


def stored_exists(builder: AqlQueryBuilder, alias: str, prop: ResolvedProperty) -> str:
    """The AQL test that the document at *alias* has a value for *prop*. A
    point needs both its numbers."""
    point = stored_point(alias, prop)
    return builder.attribute_exists(alias, prop.field_path) if point is None else point.present


def read_property(visitor: AlgebraVisitor, alias: str, prop: ResolvedProperty) -> str:
    """:func:`stored_value`, remembered for the geo calls of this scope."""
    point = stored_point(alias, prop)
    if point is None:
        return stored_value(alias, prop)
    visitor.state.geo.stored[point.value] = point
    return point.value


def scanned_value(visitor: AlgebraVisitor, builder: AqlQueryBuilder, alias: str, key: str) -> str:
    """The value of the attribute *key* in an ``ATTRIBUTES()`` scan of the
    document at *alias*, which knows the attribute's name only at run time.

    An attribute declared a ``[longitude, latitude]`` array gives its point, as
    :func:`stored_value` does, and one that holds something else gives no row.
    """
    value = f"{alias}[{key}]"
    arrays = visitor.resolver.point_array_attributes()
    if not arrays:
        return value
    declared = f"{key} IN {builder.bind(list(arrays), hint='point_arrays')}"
    point = _array_point(value)
    builder.filter_raw(f"(!({declared}) || ({point.present}))")
    return f"({declared} ? GEO_POINT({point.longitude}, {point.latitude}) : {value})"


# -- the mapping ---------------------------------------------------------------


def geometry_annotation(prop_spec: Any) -> str:
    """The ``phys:geometry`` literal of a property mapping; a property that
    declares no geometry is GeoJSON to a ``geof:`` function."""
    raw = prop_spec.get("geometry") if isinstance(prop_spec, dict) else None
    return json.dumps(raw if raw is not None else {"encoding": "geojson"}, sort_keys=True)


def read_geometry_annotations(
    key: str, values: Iterable[str], other: dict[str, Any]
) -> GeometryMapping | None:
    """The geometry the ``phys:geometry`` literals *values* of property *key*
    declare, or ``None`` when there are none. *other* is the rest of its
    mapping, as a property spec."""
    found: set[GeometryMapping] = set()
    for raw in values:
        try:
            geometry = property_geometry(key, {**other, "geometry": json.loads(raw)})
        except (ValueError, MappingError) as exc:
            raise SchemaResolutionError(
                f"property {key!r} has a malformed phys:geometry {raw!r}: expected a JSON object "
                f'such as {{"encoding": "latLonPair", "fields": ["lat", "lon"]}} ({exc})'
            ) from exc
        assert geometry is not None  # one was given
        found.add(geometry)
    if len(found) > 1:
        raise SchemaResolutionError(
            f"property {key!r} is stored as different geometries by the classes that share it "
            f"({', '.join(sorted(g.encoding for g in found))}); a property has one encoding, so "
            f"give it a different name in each"
        )
    return found.pop() if found else None


__all__ = [
    "GEO_ERROR",
    "StoredPoint",
    "geometry_annotation",
    "read_geometry_annotations",
    "read_property",
    "scanned_value",
    "stored_exists",
    "stored_point",
    "stored_value",
]
