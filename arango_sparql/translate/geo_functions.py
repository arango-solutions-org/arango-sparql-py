"""GeoSPARQL's functions as AQL (PRD §6.9.2, WP-EXT-GEO-FN).

``geof:distance``, ``geof:sfWithin``, ``geof:sfIntersects`` and
``geof:sfContains`` take a variable bound to a stored geometry and a WKT
constant. Every other use is refused (``E_GEO``): :func:`check_geo_functions`
runs on the whole query before anything is translated.

A call is emitted in one of two forms, because ArangoDB's geo index and
SPARQL's rules for errors want different things:

- **As a value** (:attr:`_GeoCall.value`), anywhere an expression may stand:
  ``(<guard> ? <call> : null)``. The guard is false for a stored value the
  function is not defined for, so the result is null, which the translator
  reads as SPARQL's error (:mod:`three_valued`). The ternary also hides the
  call from the optimizer, and must: with a geo index, ArangoDB takes
  ``GEO_CONTAINS(...) == false`` or ``!= null`` for ``GEO_CONTAINS(...)``
  itself and answers with the wrong rows (F23 in
  ``docs/architecture/search_extensions_plan.md``).
- **As a condition a FILTER requires** (:func:`filter_conditions`): the guard
  and the call side by side. Only this form is served from the index. It drops
  the same rows, since a FILTER drops an error and a false alike. It is used
  only for a document the query's first loop scans: ArangoDB answers a geo
  index scan wrongly when it runs again for each row of an outer loop (F24).
  It finds no rows after the first run, and on 3.11 a containment test never
  returns. Anywhere else the value form gives the right rows, with no index.

A distance a FILTER requires can also serve nearest-first order from the index
(:func:`order_key`).
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from decimal import Decimal
from functools import lru_cache
from typing import TYPE_CHECKING, Any

from arango_query_core import GeometryError, geometry_from_wkt
from rdflib import RDF, Literal, URIRef, Variable
from rdflib.plugins.sparql.parserutils import CompValue

from ..errors import SchemaResolutionError, UnsupportedSparqlError
from ..geometry_terms import JSON_DATATYPES, WKT_LITERAL
from .paths import path_iris
from .stored_geometry import GEO_ERROR, StoredPoint

if TYPE_CHECKING:
    from .resolver import SchemaResolver
    from .visitor import AlgebraVisitor

GEOSPARQL_FUNCTION_NAMESPACE = "http://www.opengis.net/def/function/geosparql/"
METRE = "http://www.opengis.net/def/uom/OGC/1.0/metre"

#: Positions allowed in all the geometry constants of one query. Checking them
#: costs more than linear time, and a query may come from anyone.
MAX_POSITIONS = 5000

_POLYGONS = ("Polygon", "MultiPolygon")

DISTANCE = "distance"
#: Function → the constant's geometry types, or ``None`` for any.
_CONSTANT_TYPES: dict[str, tuple[str, ...] | None] = {
    DISTANCE: ("Point",),
    "sfWithin": _POLYGONS,
    "sfIntersects": _POLYGONS,
    "sfContains": None,
}


#: The IRI of every function answered here, for a caller that lists them.
GEO_FUNCTION_IRIS = tuple(GEOSPARQL_FUNCTION_NAMESPACE + name for name in _CONSTANT_TYPES)


def is_geo_function(node: Any) -> bool:
    """Whether *node* calls a function in GeoSPARQL's namespace."""
    return getattr(node, "name", None) == "Function" and str(node.iri).startswith(
        GEOSPARQL_FUNCTION_NAMESPACE
    )


def result_datatype(node: Any) -> str:
    """The XSD type, by local name, of what the geo call *node* gives."""
    return "double" if _name(node) == DISTANCE else "boolean"


# -- checks, before translation ------------------------------------------------


def check_geo_functions(algebra: Any, resolver: SchemaResolver) -> None:
    """Refuse (``E_GEO``) the first GeoSPARQL call in *algebra* that cannot be
    answered: an unknown function, wrong arguments, a bad constant, or a
    geometry stored in a way ArangoDB's geo functions do not read."""
    calls = [node for node in _nodes(algebra) if is_geo_function(node)]
    if not calls:
        return
    constants = _constant_geometries(algebra)
    texts: set[str] = set()
    for node in calls:
        variable, text = _arguments(node)
        if str(variable) in constants:
            raise _refused(
                node,
                f"?{variable} is a geometry constant here, and the first argument must be a stored geometry",
            )
        texts.add(text)
    # Every position but a ring's or part's last is followed by a comma, so
    # this counts no fewer than there are.
    if len(texts) > 1 and sum(text.count(",") + 1 for text in texts) > MAX_POSITIONS:
        raise UnsupportedSparqlError(
            f"the geometry constants of one query may hold at most {MAX_POSITIONS} positions together",
            code=GEO_ERROR,
        )
    for node in calls:
        _constant(node)
    triples = list(_triples(algebra))
    origins = _origins(algebra)
    for node in calls:
        _check_stored(node, resolver, triples, origins)


def check_geojson_constants(algebra: Any, resolver: SchemaResolver) -> None:
    """Refuse (``E_GEO``) a JSON constant compared with stored data, such as a
    geometry pasted back from a result. The store holds an object and the
    constant is text, so it would match nothing and not say why. One in
    ``VALUES`` is judged where it is joined (:mod:`.term_joins`)."""
    if resolver.triple_store_class() is not None:
        return  # a triples table holds a geometry as text
    compared = [end for s, _, o in _triples(algebra) for end in (s, o)]
    for node in _nodes(algebra):
        if node.name == "RelationalExpression":
            others = node.other if isinstance(node.other, (list, tuple)) else [node.other]
            compared += [node.expr, *others]
        elif node.name == "Builtin_sameTerm":
            compared += [node.arg1, node.arg2]
    for term in compared:
        if isinstance(term, Literal) and str(term.datatype) in JSON_DATATYPES:
            raise UnsupportedSparqlError(
                f"the constant {term.n3()} cannot be compared with a stored geometry; test where it "
                "is with a geof: function, or name the resource it belongs to",
                code=GEO_ERROR,
            )


def _triples(algebra: Any) -> Iterator[tuple[Any, Any, Any]]:
    """Every triple pattern in *algebra*."""
    for node in _nodes(algebra):
        for row in vars(node).get("triples", node.get("triples")) or ():
            # One in an EXISTS pattern may still be as parsed: several, flat.
            for start in range(0, len(row) - 2, 3):
                yield row[start], row[start + 1], row[start + 2]


def _origins(algebra: Any) -> dict[str, set[str]]:
    """Variable → the variables its value may be, or be computed from: those
    of its ``BIND``, ``AS`` or aggregate."""
    direct: dict[str, set[str]] = {}
    for node in _nodes(algebra):
        if node.name in ("Extend", "Bind"):
            target, source = node.var, node.get("expr")
        elif node.name.startswith("Aggregate_"):
            target, source = node.res, node.get("vars")
        else:
            continue
        direct.setdefault(str(target), set()).update(_variables(source))
    return direct


def _variables(node: Any) -> Iterator[str]:
    if isinstance(node, Variable):
        yield str(node)
    elif isinstance(node, (list, tuple)):
        for item in node:
            yield from _variables(item)
    elif isinstance(node, CompValue):
        for item in node.values():
            yield from _variables(item)


def _check_stored(
    node: Any, resolver: SchemaResolver, triples: list[tuple[Any, Any, Any]], origins: dict[str, set[str]]
) -> None:
    """Refuse the call *node* when its geometry is read, directly or through a
    ``BIND`` or a sub-select, from a property ArangoDB cannot read as one.
    Without this the call would have no value for any row, and no message."""
    variable, _ = _arguments(node)
    reached = {str(variable)}
    pending = [str(variable)]
    while pending:
        new = origins.get(pending.pop(), set()) - reached
        reached |= new
        pending.extend(new)
    for subject, predicate, obj in triples:
        if not isinstance(obj, Variable) or str(obj) not in reached:
            continue
        # A variable predicate can be any property the mapping declares.
        named = (
            resolver.unanswerable_geometries() if isinstance(predicate, Variable) else path_iris(predicate)
        )
        for iri in named:
            geometry = resolver.resolve_property(iri).geometry
            if geometry is not None and geometry.unanswerable is not None:
                raise _refused(node, f"?{variable} is read from <{iri}>, and {geometry.unanswerable}")
        if str(obj) != str(variable) and _in_triples_table(resolver, triples, subject):
            raise _triples_table(node, variable)


def _in_triples_table(resolver: SchemaResolver, triples: list[tuple[Any, Any, Any]], subject: Any) -> bool:
    """Whether the type patterns put *subject* in a triples table (RPT)."""
    if resolver.triple_store_class() is not None:
        return True
    for other, predicate, cls in triples:
        if other == subject and predicate == RDF.type and isinstance(cls, URIRef):
            try:
                if resolver.resolve_class(cls).style == "RPT":
                    return True
            except SchemaResolutionError:
                continue  # the translation reports it
    return False


def _nodes(node: Any) -> Iterator[Any]:
    """Every algebra node in *node*, itself included."""
    if isinstance(node, (list, tuple)):
        for item in node:
            yield from _nodes(item)
    elif isinstance(node, CompValue):
        yield node
        for key, parsed in node.items():
            # As in ``extension_iris._uses``: an EXISTS pattern once translated
            # is an attribute, and the key still holds its parse tree.
            yield from _nodes(vars(node).get(key, parsed))


def _constant_geometries(algebra: Any) -> set[str]:
    """Variables a ``BIND`` or ``VALUES`` gives a WKT constant."""
    found: set[str] = set()
    for node in _nodes(algebra):
        if node.name in ("Extend", "Bind") and _is_wkt(node.get("expr")):
            found.add(str(node.var))
        elif node.name == "values":
            for row in node.res:
                found.update(str(var) for var, term in row.items() if _is_wkt(term))
        elif node.name == "InlineData":  # VALUES in an EXISTS pattern, as parsed
            for row in node.value:
                cells = row if isinstance(row, list) else [row]
                found.update(str(var) for var, term in zip(node.var, cells, strict=False) if _is_wkt(term))
    return found


def _is_wkt(term: Any) -> bool:
    return isinstance(term, Literal) and str(term.datatype) == WKT_LITERAL


def _name(node: Any) -> str:
    return str(node.iri).removeprefix(GEOSPARQL_FUNCTION_NAMESPACE)


def _refused(node: Any, why: str) -> UnsupportedSparqlError:
    return UnsupportedSparqlError(f"geof:{_name(node)}: {why}", code=GEO_ERROR)


def _arguments(node: Any) -> tuple[Variable, str]:
    """The variable and the WKT text of the call *node*, whose form is checked."""
    name = _name(node)
    if name not in _CONSTANT_TYPES:
        listed = ", ".join(f"geof:{known}" for known in _CONSTANT_TYPES)
        raise _refused(node, f"this GeoSPARQL function is not supported; use one of {listed}")
    args = list(node.expr) if isinstance(node.expr, list) else []
    usage = f'geof:{name}(?geometry, "…"^^geo:wktLiteral{", uom:metre" if name == DISTANCE else ""})'
    if len(args) != (3 if name == DISTANCE else 2):
        raise _refused(node, f"wrong number of arguments; write {usage}")
    stored, constant = args[0], args[1]
    if isinstance(stored, Literal):
        raise _refused(node, f"the stored geometry comes first and the constant second; write {usage}")
    if not isinstance(stored, Variable):
        raise _refused(node, f"the first argument must be a variable; write {usage}")
    if isinstance(constant, Variable):
        raise _refused(
            node, f"the second argument must be a constant in the call, not ?{constant}; write {usage}"
        )
    if not _is_wkt(constant):
        raise _refused(node, f"the second argument must be a geo:wktLiteral constant; write {usage}")
    if name == DISTANCE and not (isinstance(args[2], URIRef) and str(args[2]) == METRE):
        raise _refused(node, "the only supported unit is uom:metre")
    return stored, str(constant)


def _constant(node: Any) -> dict[str, Any]:
    """The checked GeoJSON of the call *node*'s constant."""
    _, text = _arguments(node)
    try:
        geometry: dict[str, Any] = json.loads(_geojson(text))
    except GeometryError as exc:
        raise _refused(node, str(exc)) from exc
    allowed = _CONSTANT_TYPES[_name(node)]
    if allowed is not None and geometry["type"] not in allowed:
        wanted = " or ".join(kind.upper() for kind in allowed)
        raise _refused(node, f"the constant must be a {wanted}, not a {geometry['type'].upper()}")
    return geometry


@lru_cache(maxsize=32)
def _geojson(text: str) -> str:
    """The constant *text* as GeoJSON text. Cached because the check, each
    translation pass and each repeated use read it again; as text, so that no
    caller can change another's."""
    return json.dumps(geometry_from_wkt(text, max_positions=MAX_POSITIONS))


# -- emission ------------------------------------------------------------------


@dataclass(frozen=True)
class _GeoCall:
    """The AQL of one call, in the scope that emits it."""

    function: str
    geometry: str
    """The stored geometry: ``doc1.location``."""
    guard: str
    """Whether the function is defined for the stored value's type."""
    call: str
    """The bare AQL function call. Never compare it, except a distance (F23)."""
    attributes: tuple[str, ...]
    """What a geo index would have to cover: the geometry's attribute, or the
    latitude's and the longitude's."""

    @property
    def value(self) -> str:
        """The call as an expression: null where the function has no value."""
        return f"({self.guard} ? {self.call} : null)"


@dataclass
class GeoScope:
    """What one scope of the translation knows about its geo calls."""

    placeholders: dict[str, str] = field(default_factory=dict)
    """Bind placeholder of each constant, by its JSON text."""
    stored: dict[str, StoredPoint] = field(default_factory=dict)
    """The points this scope read from bare numbers, by their AQL value."""
    variables: dict[str, tuple[str, _GeoCall]] = field(default_factory=dict)
    """Variable a ``BIND`` gave a call's value → its AQL alias and the call."""
    points: set[str] = field(default_factory=set)
    """Stored geometries every row of the scope holds as a point with a
    distance, because a FILTER required it."""


def translate_geo_function(visitor: AlgebraVisitor, expr: Any) -> str:
    """The AQL value of the GeoSPARQL call *expr*; null where it has none."""
    variable, _ = _arguments(expr)
    return _emit(visitor, expr, visitor._translate_expr(variable)).value


def _emit(visitor: AlgebraVisitor, expr: Any, geometry: str) -> _GeoCall:
    variable, _ = _arguments(expr)
    _refuse_triples_table(visitor, expr, variable)
    name = _name(expr)
    constant = _bind(visitor, _constant(expr), "geometry")
    point = visitor.state.geo.stored.get(geometry)
    if point is not None and name != "sfContains":  # a point contains nothing
        return _GeoCall(
            name, geometry, point.present, _aql(name, constant, point.coordinates), point.attributes
        )
    if name == DISTANCE:
        guard = f"{geometry}.type == {_bind(visitor, 'Point', 'geo_type')}"
    elif name == "sfContains":
        guard = f"{geometry}.type IN {_bind(visitor, list(_POLYGONS), 'geo_types')}"
    else:
        # An array of two numbers is a point to ArangoDB. Without a mapping
        # nothing says which of them is the longitude (PRD §6.9.5).
        guard = f"IS_OBJECT({geometry})"
    return _GeoCall(name, geometry, guard, _aql(name, constant, geometry), (geometry,))


def _aql(name: str, constant: str, geometry: str) -> str:
    """The AQL function call for ``geof:<name>(geometry, constant)``."""
    if name == "sfContains":
        return f"GEO_CONTAINS({geometry}, {constant})"
    function = {DISTANCE: "GEO_DISTANCE", "sfWithin": "GEO_CONTAINS", "sfIntersects": "GEO_INTERSECTS"}[name]
    return f"{function}({constant}, {geometry})"


def _bind(visitor: AlgebraVisitor, value: Any, hint: str) -> str:
    placeholders = visitor.state.geo.placeholders
    key = json.dumps(value)
    if key not in placeholders:
        placeholders[key] = visitor.builder.bind(value, hint=hint)
    return placeholders[key]


def _refuse_triples_table(visitor: AlgebraVisitor, expr: Any, variable: Variable) -> None:
    """A triples table holds a geometry as a string, which no AQL geo function reads."""
    state = visitor.state
    for subject, _, obj in visitor.query_triples or ():
        if obj != variable:
            continue
        if (
            visitor.resolver.triple_store_class() is not None
            or (isinstance(subject, Variable) and str(subject) in state.var_to_rpt_class)
            or (isinstance(subject, URIRef) and str(subject) in state.const_subject_rpt_class)
        ):
            raise _triples_table(expr, variable)


def _triples_table(node: Any, variable: Variable) -> UnsupportedSparqlError:
    return _refused(
        node,
        f"?{variable} is read from a triples table (RPT), which holds a geometry as text; "
        "ArangoDB's geo functions need a GeoJSON object",
    )


def record_bind(visitor: AlgebraVisitor, name: str, alias: str, expr: Any) -> None:
    """Remember that ``BIND(expr AS ?name)`` gave a geo call's value the AQL
    variable *alias*, so that a FILTER or ORDER BY on it can use the index."""
    if is_geo_function(expr):
        variable, _ = _arguments(expr)
        call = _emit(visitor, expr, visitor._translate_expr(variable))
        visitor.state.geo.variables[name] = (alias, call)


def _known_call(visitor: AlgebraVisitor, node: Any) -> _GeoCall | None:
    """The call whose value *node* is: a call, or a variable bound to one."""
    if is_geo_function(node):
        variable, _ = _arguments(node)
        if visitor.state.var_to_expr.get(str(variable)) is None:
            return None  # an error in every row, which the visitor reports
        return _emit(visitor, node, visitor._translate_expr(variable))
    if isinstance(node, Variable):
        alias, call = visitor.state.geo.variables.get(str(node), (None, None))
        # Bound to something else since (a GROUP BY, a UNION): not that call.
        if alias is not None and visitor.state.var_to_expr.get(str(node)) == alias:
            return call
    return None


def filter_conditions(visitor: AlgebraVisitor, expr: Any) -> list[str]:
    """The AQL conditions of ``FILTER(expr)``: *expr* as one, unless part of it
    is a geo test an index can serve, which then stands alone.

    SPARQL keeps a row when every operand of a top-level ``&&`` is true, and
    so does a run of AQL ``FILTER``s, whatever the others are (false or an
    error).
    """
    operands = list(_conjuncts(expr))
    served = [_index_condition(visitor, operand) for operand in operands]
    if not any(served):
        return [visitor._translate_expr(expr)]
    return [
        condition or visitor._translate_expr(operand)
        for operand, condition in zip(operands, served, strict=True)
    ]


def _conjuncts(expr: Any) -> Iterator[Any]:
    if getattr(expr, "name", None) == "ConditionalAndExpression":
        for operand in (expr.expr, *expr.other):
            yield from _conjuncts(operand)
    else:
        yield expr


def _index_condition(visitor: AlgebraVisitor, node: Any) -> str | None:
    """*node* as a condition ArangoDB can answer from a geo index, or ``None``."""
    name = getattr(node, "name", None)
    if name == "RelationalExpression":
        return _distance_condition(visitor, node)
    if name == "Builtin_BOUND":
        call = _known_call(visitor, node.arg)
        if call is None or call.function != DISTANCE or not _index_usable(visitor, call):
            return None
        visitor.state.geo.points.add(call.geometry)
        return f"({call.guard} && {call.call} != null)"
    call = _known_call(visitor, node)
    if call is None or call.function not in ("sfWithin", "sfIntersects") or not _index_usable(visitor, call):
        return None
    _warn_unindexed(visitor, call)
    return f"({call.guard} && {call.call})"


def _distance_condition(visitor: AlgebraVisitor, node: Any) -> str | None:
    """``distance < n``, ``<=``, or either written the other way round."""
    if node.op in ("<", "<="):
        distance, limit, op = node.expr, node.other, node.op
    elif node.op in (">", ">="):
        distance, limit, op = node.other, node.expr, node.op.replace(">", "<")
    else:
        return None
    if not _is_number(limit):
        return None
    call = _known_call(visitor, distance)
    if call is None or call.function != DISTANCE or not _index_usable(visitor, call):
        return None
    visitor.state.geo.points.add(call.geometry)
    _warn_unindexed(visitor, call)
    bound = visitor._translate_expr(limit)
    # ``null <= n`` is true in AQL: a malformed point has no distance.
    return f"({call.guard} && {call.call} != null && {call.call} {op} {bound})"


def _is_number(term: Any) -> bool:
    if not isinstance(term, Literal):
        return False
    value = term.toPython()
    return isinstance(value, (int, float, Decimal)) and not isinstance(value, bool) and math.isfinite(value)


#: A plain attribute of a document: ``doc1.location``, ``doc1.geo.`the point```.
_ATTRIBUTE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)((?:\.(?:[A-Za-z_][A-Za-z0-9_]*|`[^`]*`))+)")


def _index_usable(visitor: AlgebraVisitor, call: _GeoCall) -> bool:
    """Whether a geo index may serve the geometry: stored on the document the
    query's first loop scans. That loop stays first in every plan, since the
    condition moves up to it and ArangoDB only swaps loops with nothing in
    between.

    Not when the analysis found an index ArangoDB would use and answer wrongly
    from (:meth:`.index_records.GeoIndexes.misreads`). An array is safe from
    it: :attr:`.stored_geometry.StoredPoint.coordinates`.
    """
    stored = _stored_at(call)
    if stored is None or stored[0] != visitor.builder.outermost_scan():
        return False
    alias, paths = stored
    indexes, collection = visitor.resolver.geo_indexes, visitor.state.doc_to_collection.get(alias)
    if indexes is None or collection is None or call.geometry in visitor.state.geo.stored:
        return True
    if indexes.misreads(collection, paths[0]):
        visitor.resolver.warn_unindexed_geometry(collection, paths, latitude_first=True)
        return False
    return True


def _stored_at(call: _GeoCall) -> tuple[str, tuple[str, ...]] | None:
    """The document alias and the attribute paths the geometry is read from;
    ``None`` for a computed one."""
    found = [_ATTRIBUTE.fullmatch(attribute) for attribute in call.attributes]
    paths = [m[2].removeprefix(".").replace("`", "") for m in found if m is not None]
    if found[0] is None or len(paths) != len(found):
        return None
    return found[0][1], tuple(paths)


def _warn_unindexed(visitor: AlgebraVisitor, call: _GeoCall) -> None:
    indexes, stored = visitor.resolver.geo_indexes, _stored_at(call)
    if indexes is None or stored is None:
        return
    alias, paths = stored
    collection = visitor.state.doc_to_collection.get(alias)
    if collection is not None and indexes.missing(collection, paths):
        visitor.resolver.warn_unindexed_geometry(collection, paths)


def order_key(visitor: AlgebraVisitor, node: Any) -> str | None:
    """The bare distance to sort by, where a FILTER already required it to have
    a value; ``None`` to sort by *node* as it is translated anywhere else.

    ArangoDB reads the nearest first from the index only for the bare call.
    Without that FILTER the rows with no distance come first (SPARQL 1.1
    §15.1), and the bare call would give a polygon its centroid's.
    """
    call = _known_call(visitor, node)
    if call is None or call.function != DISTANCE or call.geometry not in visitor.state.geo.points:
        return None
    return call.call


__all__ = [
    "GEO_FUNCTION_IRIS",
    "GEOSPARQL_FUNCTION_NAMESPACE",
    "GEO_ERROR",
    "GeoScope",
    "check_geo_functions",
    "check_geojson_constants",
    "filter_conditions",
    "is_geo_function",
    "order_key",
    "record_bind",
    "result_datatype",
    "translate_geo_function",
]
