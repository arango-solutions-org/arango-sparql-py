"""A ``MappingBundle`` as the ontology graph the resolver reads.

A mapping that carries no OWL is given one: an ``owl:Class`` per entity and an
``owl:ObjectProperty`` per relationship, under synthetic IRIs, with the bundle's
physical mapping as ``phys:*`` annotations. The spellings of the ``phys:``
namespace live here for the same reason.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from rdflib import OWL, RDF, RDFS, Graph, Literal, Namespace, URIRef

from .mapping import property_field_path
from .stored_geometry import geometry_annotation

if TYPE_CHECKING:
    from .mapping import MappingBundle

# Every physical-IRI spelling seen in the wild. The FIRST entry is the
# canonical one the analyzers emit by default (``arango-schema-analyzer``
# ``DEFAULT_OWL_PHYSICAL_IRI``); it must lead so the synthesizer (which
# uses ``_PHYS_NAMESPACES[0]``) aligns with real analyzer output. The
# remaining spellings are accepted so ontologies from older mappers still
# resolve.
_PHYS_NAMESPACES = (
    Namespace("http://arangodb.com/schema/physical#"),
    Namespace("https://arango.solutions/phys#"),
    Namespace("https://arango-schema-mapper.example.org/phys#"),
)


# Synthetic-IRI namespace used by :meth:`SchemaResolver.from_mapping_bundle`
# when a :class:`~arango_sparql.translate.mapping.MappingBundle` carries no
# inline OWL ontology. The choice of ``urn:`` rather than a resolvable
# ``https:`` IRI is deliberate — the synthesized concepts are not meant to
# be dereferenced, only to give the resolver a stable IRI per entity/
# relationship label.
_SYNTHETIC_CONCEPT_NS = Namespace("urn:arango-sparql:concept#")


# Canonical ``phys:*`` namespace used by the synthesizer. Matches the
# first entry in :data:`_PHYS_NAMESPACES` so the resolver's lookup logic
# (which accepts either spelling) finds the annotations on the first
# probe.
_SYNTHETIC_PHYS_NS = _PHYS_NAMESPACES[0]


# Physical-annotation predicates we project from MappingBundle entity- and
# relationship-spec dicts into the synthesized graph. The mapping is
# intentionally explicit (not a generic `for k, v in spec.items()`) so a
# future bundle field with the same camelCase shape but a different
# semantic does not accidentally leak into the ontology. Add a row here
# when extending the bundle wire shape.
_BUNDLE_ENTITY_ANNOTATIONS: tuple[tuple[str, str], ...] = (
    ("typeField", "typeField"),
    ("typeValue", "typeValue"),
    ("typeFieldIsArray", "typeFieldIsArray"),
    ("triplesCollection", "triplesCollection"),
    ("subjectColumn", "subjectColumn"),
    ("predicateColumn", "predicateColumn"),
    ("objectUriColumn", "objectUriColumn"),
    ("objectValueColumn", "objectValueColumn"),
    ("tenantField", "tenantField"),
    ("tenantEntity", "tenantEntity"),
    # ``LABELS`` / ``MULTI_LABEL``: ``labelValue IN doc[labelsField]`` (#94, #126).
    ("labelsField", "labelsField"),
    ("labelValue", "labelValue"),
)


_BUNDLE_RELATIONSHIP_ANNOTATIONS: tuple[tuple[str, str], ...] = (
    ("typeField", "typeField"),
    ("typeValue", "typeValue"),
    ("triplesCollection", "triplesCollection"),
)


def project_shard_families(
    physical_mapping: dict[str, Any],
) -> tuple[tuple[str, ...], ...]:
    """Project ``physicalMapping.shardFamilies`` onto a deterministic
    immutable view (PRD §6.5.3).

    Each inner tuple is the sorted member-collection names of one
    family; the outer tuple is sorted by the first member of each
    family so two semantically-equal bundles produce two
    ``==``-equal resolver shard-family lists.

    A non-list / non-string entry is dropped silently — the
    :mod:`arango_sparql.translate.mapping` wire-shape validator is
    responsible for refusing malformed bundles; this projector
    operates defensively on already-normalised data so a
    forward-compat analyzer that adds a future field type cannot
    crash the translate path.
    """

    raw = physical_mapping.get("shardFamilies") if physical_mapping else None
    if not raw or not isinstance(raw, list):
        return ()
    families: list[tuple[str, ...]] = []
    for family in raw:
        if not isinstance(family, list):
            continue
        members = tuple(sorted(str(m) for m in family if isinstance(m, str)))
        if members:
            families.append(members)
    families.sort(key=lambda f: (f[0], f))
    return tuple(families)


def is_synthetic_iri(iri: URIRef | str) -> bool:
    """Whether *iri* is one :func:`_synthetic_iri` invents for a mapping label."""
    return str(iri).startswith(str(_SYNTHETIC_CONCEPT_NS))


def triples_tables(bundle: MappingBundle | None) -> tuple[str, ...]:
    """The triples tables of *bundle*'s RPT entities, sorted, each once.

    An RPT entity reads its ``collectionName`` when it has one, else its
    ``triplesCollection``, else the legacy ``_triples`` (the same order
    :func:`synthesize_graph_from_bundle` applies).
    """
    if bundle is None:
        return ()
    tables = {
        str(spec.get("collectionName") or spec.get("triplesCollection") or "_triples")
        for spec in bundle.entities().values()
        if isinstance(spec, dict) and spec.get("style") == "RPT"
    }
    return tuple(sorted(tables))


def _synthetic_iri(label: str) -> URIRef:
    """Return a stable ``urn:arango-sparql:concept#<Label>`` IRI.

    Percent-encodes characters that are not valid in an IRI fragment so
    labels with spaces, slashes, or other punctuation (rare but possible
    when the analyzer surfaces a customer's literal label) still produce
    a round-trippable IRI.
    """

    return URIRef(str(_SYNTHETIC_CONCEPT_NS) + quote(label, safe=""))


def synthesize_graph_from_bundle(bundle: MappingBundle) -> Graph:
    """Build a minimal rdflib graph carrying the bundle's physical
    mapping as ``phys:*`` annotations on synthesized ``owl:Class`` and
    ``owl:ObjectProperty`` resources.

    The output is *not* a faithful OWL ontology — it carries no
    ``rdfs:label`` strings and no domain/range axioms beyond what the
    bundle itself declares. Its sole purpose is to give the resolver a
    graph it can read using its existing lookup paths.
    """

    g = Graph()
    # A ``UNION`` supertype's members: the physical ``members`` list or, failing
    # that, the conceptual entity's ``subtypes`` (arango-query-core's mapping
    # contract). The resolver reads them as ``rdfs:subClassOf`` (#94, #126).
    conceptual = bundle.conceptual_schema or {}
    concept_entities = [
        e for e in conceptual.get("entities", []) or [] if isinstance(e, dict) and e.get("name")
    ]
    subtypes = {str(e["name"]): e.get("subtypes") or [] for e in concept_entities}
    # A relationship's endpoints live in the conceptual schema in
    # arango-query-core's contract (its ``turtle_to_mapping`` writes none in
    # the physical block); the physical spec's own, when given, wins (#126).
    endpoints = {
        str(r["type"]): (r.get("fromEntity"), r.get("toEntity"))
        for r in conceptual.get("relationships", []) or []
        if isinstance(r, dict) and r.get("type")
    }
    geometries = {
        name
        for spec in bundle.entities().values()
        if isinstance(spec.get("properties"), dict)
        for name, prop_spec in spec["properties"].items()
        if isinstance(prop_spec, dict) and "geometry" in prop_spec
    }
    for label, spec in bundle.entities().items():
        if not isinstance(label, str) or not label:
            continue
        iri = _synthetic_iri(label)
        g.add((iri, RDF.type, OWL.Class))

        style = str(spec.get("style") or "COLLECTION")
        # For RPT entities the resolver-visible "collection" is the
        # triples table itself — that is where the engine reads rows.
        collection = spec.get("collectionName")
        if style == "RPT" and not collection:
            collection = spec.get("triplesCollection") or "_triples"
        if collection:
            g.add((iri, _SYNTHETIC_PHYS_NS["collectionName"], Literal(str(collection))))
        g.add((iri, _SYNTHETIC_PHYS_NS["mappingStyle"], Literal(style)))

        for src_key, phys_local in _BUNDLE_ENTITY_ANNOTATIONS:
            value = spec.get(src_key)
            if value is None:
                continue
            g.add((iri, _SYNTHETIC_PHYS_NS[phys_local], Literal(str(value))))
        for member in spec.get("members") or subtypes.get(label) or []:
            if isinstance(member, str) and member:
                g.add((_synthetic_iri(member), RDFS.subClassOf, iri))

        # Per-property conceptual→physical mapping (CDF CC-12): CSI producers
        # emit OWL-style conceptual property names (``accountId``) with the
        # stored field recorded under ``properties.<name>.field``
        # (``account_id``). Declare each as an ``owl:DatatypeProperty`` with a
        # ``phys:attributeName`` annotation so :meth:`resolve_property` reads
        # the stored name instead of degrading to the IRI local name.
        prop_map = spec.get("properties")
        if isinstance(prop_map, dict):
            for prop_name, prop_spec in prop_map.items():
                if not isinstance(prop_name, str) or not prop_name:
                    continue
                p_iri = _synthetic_iri(prop_name)
                g.add((p_iri, RDF.type, OWL.DatatypeProperty))
                g.add((p_iri, RDFS.domain, iri))
                if prop_name in geometries:
                    # Every class that has it says how it is stored there, so
                    # that two answers are refused, not one of them picked.
                    g.add((p_iri, _SYNTHETIC_PHYS_NS["geometry"], Literal(geometry_annotation(prop_spec))))
                # ``field`` is one literal name; ``path`` names a value inside
                # a nested object, one segment per level (issue #72).
                location = property_field_path(prop_name, prop_spec)
                if location is None:
                    continue
                if len(location) > 1:
                    g.add((p_iri, _SYNTHETIC_PHYS_NS["attributePath"], Literal(json.dumps(list(location)))))
                elif location[0] != prop_name:
                    g.add((p_iri, _SYNTHETIC_PHYS_NS["attributeName"], Literal(location[0])))
                # The attribute holds a list, one value per element (CSI 1.2
                # ``multiValued``, CDF #220). One entity holding a list is
                # enough: a scalar read as a one-element list loses nothing.
                if isinstance(prop_spec, dict) and prop_spec.get("multiValued") is True:
                    g.add((p_iri, _SYNTHETIC_PHYS_NS["multiValued"], Literal("true")))

    # A conceptual entity's properties are its datatype properties, as
    # arango-query-core's ``mapping_to_turtle`` declares them, so a subject
    # read by one is routed by its domain (#126).
    for entity in concept_entities:
        for prop in entity.get("properties") or []:
            name = prop.get("name") if isinstance(prop, dict) else None
            if isinstance(name, str) and name:
                p_iri = _synthetic_iri(name)
                g.add((p_iri, RDF.type, OWL.DatatypeProperty))
                g.add((p_iri, RDFS.domain, _synthetic_iri(str(entity["name"]))))

    for rtype, spec in bundle.relationships().items():
        if not isinstance(rtype, str) or not rtype:
            continue
        iri = _synthetic_iri(rtype)
        g.add((iri, RDF.type, OWL.ObjectProperty))

        edge_collection = spec.get("edgeCollectionName")
        style = str(spec.get("style") or "DEDICATED_COLLECTION")
        # RPT_EDGE relationships ride the entity's triples table; if no
        # explicit edge collection is provided, fall back to the
        # bundle's triples collection (if any).
        if style == "RPT_EDGE" and not edge_collection:
            edge_collection = spec.get("triplesCollection") or "_triples"
        if edge_collection:
            g.add(
                (
                    iri,
                    _SYNTHETIC_PHYS_NS["edgeCollectionName"],
                    Literal(str(edge_collection)),
                )
            )
        g.add((iri, _SYNTHETIC_PHYS_NS["mappingStyle"], Literal(style)))

        concept_from, concept_to = endpoints.get(rtype, (None, None))
        from_entity = spec.get("fromEntity") or concept_from
        to_entity = spec.get("toEntity") or concept_to
        if isinstance(from_entity, str) and from_entity:
            g.add((iri, RDFS.domain, _synthetic_iri(from_entity)))
        if isinstance(to_entity, str) and to_entity:
            g.add((iri, RDFS.range, _synthetic_iri(to_entity)))

        for src_key, phys_local in _BUNDLE_RELATIONSHIP_ANNOTATIONS:
            value = spec.get(src_key)
            if value is None:
                continue
            g.add((iri, _SYNTHETIC_PHYS_NS[phys_local], Literal(str(value))))

    # A relationship only the conceptual schema declares has nothing stored
    # behind it. Undeclared here, its predicate read as an attribute of that
    # name, from ``Document`` when the subject had no class: ERR 1203, or a
    # silent empty answer (#321). As an object property with no edge
    # collection it is refused where it is read. A name an entity also
    # declares as a property stays that property.
    for rtype, ends in endpoints.items():
        iri = _synthetic_iri(rtype)
        if rtype in bundle.relationships() or (iri, RDF.type, OWL.DatatypeProperty) in g:
            continue
        g.add((iri, RDF.type, OWL.ObjectProperty))
        for axiom, end in zip((RDFS.domain, RDFS.range), ends, strict=True):
            if isinstance(end, str) and end:
                g.add((iri, axiom, _synthetic_iri(end)))

    return g
