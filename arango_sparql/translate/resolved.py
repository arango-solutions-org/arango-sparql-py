"""What the resolver answers: a class or a property, as it is stored."""

from __future__ import annotations

from dataclasses import dataclass

from ..errors import AqlEmitError
from .mapping import GeometryMapping


@dataclass
class ResolvedClass:
    """An OWL class resolved to its ArangoDB physical collection.

    The four ``*_column`` defaults match the legacy Foxx RPT layout
    (``references/arango-sparql/src/lib/rpt-translator.js`` with
    ``constants.COLLECTIONS.TRIPLES`` columns ``subject_uri`` /
    ``predicate`` / ``object_uri`` / ``object_value``). Customers who
    renamed these columns can override via the corresponding
    ``phys:*Column`` annotations on the OWL class — see PRD §6.2.
    """

    iri: str
    collection: str
    type_field: str | None = None
    type_value: str | None = None
    type_field_is_array: bool | None = None
    """``phys:typeFieldIsArray``: whether ``type_field`` holds an array of
    labels (r2g's LPG ``labels``) rather than one value. ``None`` = unknown —
    the visitor then emits a test that is correct for both shapes (issue #10;
    ``builder.type_predicate``)."""
    style: str | None = None
    """One of :data:`CLASS_MAPPING_STYLES` (PRD §6.1) when the OWL ontology
    declared ``phys:mappingStyle``; ``None`` for legacy mappings that omit
    the explicit style. The visitor treats ``None`` as ``COLLECTION``
    (default PG) — keeps pre-existing ontologies working without
    mass-annotation. ``LABELS`` / ``MULTI_LABEL`` resolve to a label-array
    test (``type_field`` = ``phys:labelsField``); a ``UNION`` supertype has
    no collection of its own (``collection == ""``) and is read through
    :meth:`SchemaResolver.supertype_members`."""
    subject_column: str = "subject_uri"
    predicate_column: str = "predicate"
    object_uri_column: str = "object_uri"
    object_value_column: str = "object_value"
    tenant_field: str | None = None
    """Discriminator column the visitor uses to gate every read of
    this entity with ``FILTER doc.<tenant_field> == @tenant_id``.
    Sourced from ``phys:tenantField`` on the OWL class — see PRD
    §6.5.1. ``None`` means single-tenant deployment for this entity
    (no tenant FILTER emitted)."""
    tenant_entity: str | None = None
    """Name of the tenant root entity (e.g. ``"Org"``) this class
    is scoped under, sourced from ``phys:tenantEntity``. Two
    classes that resolve to *different* ``tenant_entity`` values
    must never be joined in the same BGP — the visitor raises
    ``E_TRANSLATE_CROSS_TENANT_JOIN`` (PRD §6.5.1) rather than
    emit AQL that could broadcast across tenants."""

    shard_family: tuple[str, ...] | None = None
    """Sorted tuple of physical collections this class's
    ``collection`` belongs to (per PRD §6.5.3 ``shardFamilies``), or
    ``None`` when the class is not part of any sharded family.

    When set, the visitor swaps the plain ``FOR doc IN @@coll`` into a
    ``FOR row IN UNION_DISTINCT((FOR a IN @@shard1 RETURN a), ...)``
    fan-out so every shard contributes rows, and the builder emits a
    leading ``WITH @@shard1, @@shard2, …`` so the cluster optimiser
    locks the family at parse time. Sourced from
    ``MappingBundle.physical_mapping.shardFamilies`` — there's no
    OWL ``phys:`` representation today because the analyzer attaches
    the family list to the mapping wire shape, not the per-class
    annotations.

    Stored sorted so two classes that resolve into the same family
    compare ``==`` regardless of declaration order — important for
    the resolver's cache and for the builder's de-duplication of the
    ``WITH`` clause."""

    @property
    def table_layout(self) -> tuple[str, str, str, str, str]:
        """A triples-table (RPT) class's collection and column names: two
        classes with the same layout read the same rows, so a read of every
        table reads each layout once (:meth:`SchemaResolver.store_sources`,
        :mod:`.mixed_store`)."""
        return (
            self.collection,
            self.subject_column,
            self.predicate_column,
            self.object_uri_column,
            self.object_value_column,
        )


@dataclass
class ResolvedProperty:
    """An OWL property resolved to its ArangoDB physical attribute or
    edge collection (depending on whether it is a datatype or object
    property).

    For ``owl:ObjectProperty`` resolutions, the additional
    ``mapping_style`` / ``type_field`` / ``type_value`` fields tell the
    visitor which AQL traversal pattern to emit (PRD §6.1):

    * ``DEDICATED_COLLECTION`` (the default when ``edge_collection`` is
      set but no discriminator) → ``FOR v, e IN OUTBOUND <s>
      @@edgeColl``.
    * ``GENERIC_WITH_TYPE`` → the same traversal plus
      ``FILTER e.<type_field> == @<type_value>`` so we don't bleed in
      sibling edge types riding the same shared collection.

    For a datatype property stored inside a nested object (issue #72,
    ``phys:attributePath``), ``nested_path`` holds one name per level and
    ``attribute`` is its first segment, the top-level attribute that
    contains the value. Readers use :attr:`field_path`, never
    ``attribute`` alone, so a nested value is never read from the top level.
    """

    iri: str
    attribute: str
    is_object_property: bool = False
    edge_collection: str | None = None
    mapping_style: str | None = None
    type_field: str | None = None
    type_value: str | None = None
    domain_iri: str | None = None
    range_iri: str | None = None
    """The first of :attr:`range_iris`; ``None`` when there is none."""
    range_iris: tuple[str, ...] = ()
    """Every class ``rdfs:range`` names: each value of a repeated
    ``rdfs:range`` (the shape the schema analyzer's ``owl_export`` writes for
    a relationship with several target classes), and each member of an
    ``owl:unionOf`` (issue #122)."""
    symmetric: bool = False
    """``owl:SymmetricProperty``: ``a p b`` holds exactly when ``b p a`` does.

    For an edge-backed property this means each pair is stored once, in
    either direction, and the visitor traverses ``ANY`` (LDBC's ``knows``
    stored once, read as the symmetric ``directKnows``; plan decision D10).
    An edge collection that stores both directions must not be declared
    symmetric: ``ANY`` would return each pair twice."""

    nested_path: tuple[str, ...] | None = None

    reified_edge: bool = False
    """``phys:reifiedEdge "true"``: the relationship's instances are edge
    documents (LDBC plan decision D8). In ``?s p ?k`` the object ``?k`` is the
    edge itself — the node that stands for the relationship and carries its
    data (``?k :creationDate ?d`` reads the edge's attribute) — not the vertex
    at its far end, which an exit predicate (:attr:`edge_target_of`) reaches."""

    edge_target_of: tuple[str, ...] = ()
    """``phys:edgeTargetOf <entry>`` (repeatable): in ``?k p ?o``, ``?k`` is an
    edge of one of these reified relationships and ``?o`` is the vertex at its
    ``_to`` end (LDBC's ``snvoc:hasPerson`` for ``knows`` and ``hasMember``)."""

    multi_valued: bool = False
    """``phys:multiValued "true"`` on a datatype property (CSI ``multiValued``):
    its attribute holds a list, and each element is one value, one triple. Read
    one element per row, and matched by membership, as
    :attr:`SchemaResolver.fan_out_list_values` reads every attribute; every other
    attribute keeps whole-value semantics (CDF #220). Use
    :meth:`SchemaResolver.fans_out`, which also honours the global flag."""

    geometry: GeometryMapping | None = None
    """``phys:geometry`` on a datatype property (CSI ``geometry``): how the
    stored geometry is encoded. Read the value through
    :mod:`.stored_geometry`, which knows the encodings, not :attr:`field_path`."""

    @property
    def is_field_pair(self) -> bool:
        """Whether the value is a point stored in two fields, so that no one
        attribute holds it."""
        return self.geometry is not None and self.geometry.encoding == "latLonPair"

    @property
    def field_path(self) -> tuple[str, ...]:
        """Where the value is stored: one name per level, top level first."""
        if self.is_field_pair:
            raise AqlEmitError(f"property {self.iri!r} is stored in two fields and has no single path")
        return self.nested_path if self.nested_path is not None else (self.attribute,)

    @property
    def field_name(self) -> str:
        """The innermost stored name, to name a bind parameter after."""
        return self.nested_path[-1] if self.nested_path is not None else self.attribute
