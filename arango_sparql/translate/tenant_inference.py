"""Tenant fields an analysis found, applied to a resolver (PRD §6.5.1, #335).

The analyzer marks each entity with a nested ``tenantScope`` block. Nothing
read it: the translator filters on ``phys:tenantField``, which the analyzer's
OWL export leaves out. :func:`apply_inferred_tenants` adds that annotation to
the classes of an already built :class:`~.resolver.SchemaResolver`, so every
route gets it whichever ontology the resolver holds.

An inferred field is weaker than a declared one (the analyzer goes by names),
so it never refuses a query: with a tenant it filters, without one the class
is read as before and an advisory says so.
"""

from __future__ import annotations

from typing import Any

from rdflib import Literal, URIRef
from rdflib.namespace import OWL, RDF

from .bundle_graph import _PHYS_NAMESPACES, _SYNTHETIC_PHYS_NS
from .mapping import MappingBundle, property_field_path
from .resolver import SchemaResolver, local_name

NOT_FILTERED = "W_SCHEMA_TENANT_NOT_FILTERED"


def _stored_field(spec: dict[str, Any], scope: dict[str, Any]) -> str | None:
    """The attribute holding the tenant. The analyzer names the *property*,
    whose value may be stored under another name. ``None`` when it names none,
    or one nested in an object, which a tenant filter cannot test."""
    name = scope.get("tenantField")
    if not isinstance(name, str) or not name:
        return None
    properties = spec.get("properties")
    path = property_field_path(name, properties.get(name)) if isinstance(properties, dict) else None
    if path is None:
        return name
    return path[0] if len(path) == 1 else None


def _discriminator(spec: dict[str, Any]) -> str | None:
    value = spec.get("typeValue") or spec.get("labelValue")
    return str(value) if value else None


def _marked_by_collection(bundle: MappingBundle) -> dict[str, list[dict[str, Any]]]:
    """Every entity stored as documents, by collection, when any is marked."""
    found: dict[str, list[dict[str, Any]]] = {}
    marked = False
    for spec in bundle.entities().values():
        if not isinstance(spec, dict) or str(spec.get("style", "")).startswith("RPT"):
            continue  # a triples table has no column for the tenant
        collection = spec.get("collectionName")
        if isinstance(collection, str) and collection:
            found.setdefault(collection, []).append(spec)
            marked = marked or isinstance(spec.get("tenantScope"), dict)
    return found if marked else {}


def _advisory(cls: str, why: str) -> dict[str, Any]:
    return {"code": NOT_FILTERED, "iri": cls, "message": f"class {cls!r} {why}"}


def apply_inferred_tenants(
    resolver: SchemaResolver, bundle: MappingBundle | None, tenant_id: str | None
) -> None:
    """Hold *resolver*'s classes to the tenant fields *bundle*'s analysis found.

    A class is matched by where its documents are, not by name: a second class
    on the same collection reads the same rows. An ontology that declares any
    ``phys:tenantField`` has said which classes are scoped, and is left alone.
    Must run before *resolver* resolves anything (it caches what it resolved).
    """
    if bundle is None:
        return
    stored = _marked_by_collection(bundle)
    graph = resolver.ontology
    if not stored or any((None, ns["tenantField"], None) in graph for ns in _PHYS_NAMESPACES):
        return
    for cls in list(graph.subjects(RDF.type, OWL.Class)):
        if not isinstance(cls, URIRef):
            continue
        specs = stored.get(resolver._physical_string(cls, "collectionName") or local_name(cls), [])
        label = resolver._physical_string(cls, "typeValue") or resolver._physical_string(cls, "labelValue")
        if label:
            specs = [s for s in specs if _discriminator(s) in (None, label)]
        scopes = [(s, s["tenantScope"]) for s in specs if isinstance(s.get("tenantScope"), dict)]
        scoped = [(s, t) for s, t in scopes if t.get("role") == "tenant_scoped"]
        if not scoped:
            continue
        fields = {_stored_field(s, t) for s, t in scoped}
        key = str(cls)
        if len(scoped) != len(specs) or len(fields) != 1:
            if tenant_id is not None:
                resolver.class_advisories[key] = _advisory(
                    key,
                    "covers documents that keep their tenant differently, so its rows are not filtered by "
                    "tenant; give it the phys:typeValue of one kind of document, or declare phys:tenantField",
                )
            continue
        field = fields.pop()
        if field is None:
            # Reached only through links. The analyzer marks these widely (five
            # links either way), so this is said only to a caller who named a tenant.
            if tenant_id is not None:
                resolver.class_advisories[key] = _advisory(
                    key,
                    "belongs to a tenant only through its links, so its rows are not filtered by tenant",
                )
        elif tenant_id is None:
            resolver.class_advisories[key] = _advisory(
                key,
                f"is marked as holding tenants' rows (field {field!r}), and the request names no tenant, so they "
                "are not filtered: send X-Tenant-Id to read one tenant's",
            )
        else:
            graph.add((cls, _SYNTHETIC_PHYS_NS["tenantField"], Literal(field)))
            roots = {t.get("tenantEntity") for _s, t in scoped} - {None}
            if len(roots) == 1:
                graph.add((cls, _SYNTHETIC_PHYS_NS["tenantEntity"], Literal(str(roots.pop()))))
