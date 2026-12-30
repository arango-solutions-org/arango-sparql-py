"""What the editors know of the search extensions (PRD §6.9, §10.2.1).

Each extension is described once here: its arguments, what an accepted
completion inserts, and the sentence a hover shows. Which properties one can be
used on differs by database, and :func:`extensions` fills it in.

A template is SPARQL with full IRIs, so it does not depend on the prefixes a
query declares: the editor core shortens each IRI with the query's own prefix,
or with the usual one, which it then declares. It has three placeholders:
``{property}``, ``{geometry}`` (a variable) and ``{caret}``.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from ..geometry_terms import WKT_LITERAL
from ..schema.vocabulary import PREFIXED_NAME_LOCAL
from ..translate.extension_iris import GEOSPARQL_FUNCTION_NAMESPACE, SEARCH_NAMESPACE
from ..translate.geo_functions import METRE

#: A class or property local name, writable as ``prefix:name``; the editor
#: core recognises exactly these characters.
LocalName = Annotated[str, StringConstraints(pattern=PREFIXED_NAME_LOCAL)]

#: An IRI's characters (SPARQL 1.1 IRIREF): IRIs are spliced into ``<…>`` in
#: completions, so one must not break out of the angle brackets.
IRI_CHARS = r'^[^\s<>"{}|^`\\]+$'
Iri = Annotated[str, StringConstraints(pattern=IRI_CHARS)]


class EditorArgumentV2(BaseModel):
    """One argument of an extension."""

    model_config = ConfigDict(extra="forbid")

    name: str
    optional: bool = False
    values: list[Iri] = Field(default_factory=list, description="The only IRIs it takes, if they are few.")


class EditorExtensionV2(BaseModel):
    """A search predicate or a function that SPARQL itself does not have."""

    model_config = ConfigDict(extra="forbid")

    name: LocalName
    prefix: LocalName = Field(description="The usual prefix of the namespace.")
    namespace: Iri
    kind: Literal["predicate", "function"]
    properties: list[str] = Field(
        description="The 'Class.property' names it can be used on. A predicate with none is not offered. "
        "For a function, the geometries known: others may be stored."
    )
    arguments: list[EditorArgumentV2]
    signature: str
    template: str = Field(description="What a completion inserts: SPARQL with full IRIs and placeholders.")
    doc: str


def _predicate(
    name: str, arguments: list[EditorArgumentV2], signature: str, template: str, doc: str
) -> EditorExtensionV2:
    return EditorExtensionV2(
        name=name,
        prefix="fn",
        namespace=SEARCH_NAMESPACE,
        kind="predicate",
        properties=[],
        arguments=arguments,
        signature=signature,
        template=f"<{SEARCH_NAMESPACE}{name}> {template}",
        doc=doc,
    )


def _function(name: str, constant: str, doc: str) -> EditorExtensionV2:
    unit = [EditorArgumentV2(name="unit", values=[METRE])] if name == "distance" else []
    return EditorExtensionV2(
        name=name,
        prefix="geof",
        namespace=GEOSPARQL_FUNCTION_NAMESPACE,
        kind="function",
        properties=[],
        arguments=[EditorArgumentV2(name="geometry"), EditorArgumentV2(name="constant"), *unit],
        signature=f'geof:{name}(?geometry, "{constant.format(caret="…")}"^^geo:wktLiteral'
        f"{', uom:metre' if unit else ''})",
        template=f"<{GEOSPARQL_FUNCTION_NAMESPACE}{name}>({{geometry}}, "
        f'"{constant}"^^<{WKT_LITERAL}>{f", <{METRE}>" if unit else ""})',
        doc=doc,
    )


_PREDICATES = (
    _predicate(
        "matchesText",
        [
            EditorArgumentV2(name="property"),
            EditorArgumentV2(name="words"),
            EditorArgumentV2(name="limit", optional=True),
        ],
        '(?entity ?score) fn:matchesText (:property "words" limit)',
        '({property} "{caret}")',
        "Finds the entities whose text has every one of the words. ?score and the limit are optional; a "
        "higher score is a better match. A limit keeps the best matches before the rest of the query applies.",
    ),
    _predicate(
        "nearText",
        [EditorArgumentV2(name="property"), EditorArgumentV2(name="text"), EditorArgumentV2(name="k")],
        '(?entity ?score) fn:nearText (:property "text" k)',
        '({property} "{caret}" 10)',
        "Finds the k entities whose text is nearest in meaning, before the rest of the query applies. "
        "?score is optional. The result is approximate: it can miss a near one.",
    ),
)

_FUNCTIONS = (
    _function(
        "distance",
        "POINT({caret})",
        "Metres between a stored point and a constant one. Write the longitude first, then the latitude.",
    ),
    _function("sfWithin", "POLYGON(({caret}))", "Whether the stored geometry is inside the polygon."),
    _function("sfIntersects", "POLYGON(({caret}))", "Whether the stored geometry and the polygon meet."),
    _function("sfContains", "POINT({caret})", "Whether the stored polygon holds the constant geometry."),
)


def extensions(
    searchable: Mapping[str, Collection[str]], geometries: Iterable[str]
) -> list[EditorExtensionV2]:
    """The search predicates in *searchable* (predicate IRI → the
    ``Class.property`` names it can search here, perhaps none), then the
    GeoSPARQL functions, with *geometries* as the ones known."""
    known = list(geometries)
    offered = [
        ext.model_copy(update={"properties": list(searchable[ext.namespace + ext.name])})
        for ext in _PREDICATES
        if ext.namespace + ext.name in searchable
    ]
    return offered + [ext.model_copy(update={"properties": known}) for ext in _FUNCTIONS]
