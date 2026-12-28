"""Which classes a property's object, or a document, can belong to.

Reads the mapping only (a declared ``rdfs:range``, a class's concrete
subclasses, a class's label test), so every emitter can ask without going
through another.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..errors import SchemaResolutionError, UnsupportedSparqlError
from .aql_text import is_aql_identifier, type_predicate
from .builder import AqlQueryBuilder
from .resolver import ResolvedClass, ResolvedProperty

if TYPE_CHECKING:
    from .visitor import AlgebraVisitor


def range_classes(visitor: AlgebraVisitor, range_iris: tuple[str, ...]) -> dict[str, list[ResolvedClass]]:
    """The document classes of a declared ``rdfs:range`` (each of a
    repeated range, a supertype's members), by the collection each is
    stored in (a sharded class in each member of its family); empty when
    there is no range or it is not stored as documents (RPT)."""
    if not range_iris or not _declared_range(visitor, range_iris, "an rdfs:range"):
        return {}
    try:
        classes = concrete_classes(visitor, range_iris)
    except SchemaResolutionError:
        return {}
    if not classes or any(c.style == "RPT" for c in classes):
        return {}
    out: dict[str, list[ResolvedClass]] = {}
    for c in classes:
        for name in c.shard_family or (c.collection,):
            out.setdefault(name, []).append(c)
    return dict(sorted(out.items()))


def usable_range(visitor: AlgebraVisitor, prop: ResolvedProperty) -> tuple[str, ...]:
    """*prop*'s range classes, or none when the range names an undeclared
    class (:func:`_declared_range`)."""
    if prop.range_iris and _declared_range(visitor, prop.range_iris, f"the rdfs:range of {prop.iri!r}"):
        return prop.range_iris
    return ()


def _declared_range(visitor: AlgebraVisitor, range_iris: tuple[str, ...], where: str) -> bool:
    """Whether every class of a range is declared. One that is not says
    nothing about where the objects are, so the range is not used to look
    them up (#126): the walk starts from the bound document, as with no
    range. Looking in the default collection instead, as a domain does,
    would read a collection the database may not have (ERR 1203, #109)."""
    if visitor.resolver.permissive_class_resolution:
        return True
    undeclared = [iri for iri in range_iris if not visitor.resolver.declares_class(iri)]
    for iri in undeclared:
        visitor.resolver.warn_undeclared_range(iri, where)
    return not undeclared


def concrete_classes(
    visitor: AlgebraVisitor, class_iris: tuple[str, ...] | list[str], *, domain_of: str | None = None
) -> list[ResolvedClass]:
    """Resolve *class_iris*, without duplicates: a ``UNION`` supertype
    stands for its members (:meth:`SchemaResolver.supertype_members`), a
    reified relationship for its edges
    (:meth:`SchemaResolver.relationship_edge_class`, plan D8).

    *domain_of* (a property IRI) reads *class_iris* as its ``rdfs:domain``:
    an undeclared class there stands for the default collection
    (:meth:`SchemaResolver.undeclared_class_fallback`, #126), unless strict
    subject resolution refuses that fallback; then it raises, as a type
    pattern on it does."""
    out: list[ResolvedClass] = []
    for iri in class_iris:
        if (
            domain_of is not None
            and not visitor.resolver.strict_subject_resolution
            and not visitor.resolver.permissive_class_resolution
            and not visitor.resolver.declares_class(iri)
        ):
            fallback = visitor.resolver.undeclared_class_fallback(iri, f"the rdfs:domain of {domain_of!r}")
            if fallback not in out:
                out.append(fallback)
            continue
        if visitor.resolver.is_reified_entry(iri):
            # A reified relationship in a domain (D8): its edges.
            edge_class = visitor.resolver.relationship_edge_class(iri)
            if edge_class not in out:
                out.append(edge_class)
            continue
        resolved = visitor.resolver.resolve_class(iri)
        members = visitor.resolver.supertype_members(iri) if resolved.style == "UNION" else (resolved,)
        out.extend(m for m in members if m not in out)
    return out


def class_tests(
    visitor: AlgebraVisitor, builder: AqlQueryBuilder, alias: str, classes: list[ResolvedClass], what: str
) -> list[str]:
    """The class test for a document of *classes*, all in one collection.

    Nothing when the collection holds only those classes (PG); an any-of
    label test when they are LABEL classes sharing a type field (LPG).
    """
    labelled = [c for c in classes if c.type_field and c.type_value]
    if not labelled:
        return []
    if len(labelled) != len(classes) or len({(c.type_field, c.type_field_is_array) for c in labelled}) != 1:
        raise UnsupportedSparqlError(
            f"{what} mixes classes with different type fields in "
            f"collection {classes[0].collection!r}; cannot test the subject's class"
        )
    tests = []
    for c in labelled:
        assert c.type_field is not None and c.type_value is not None
        bind = builder.bind(c.type_value, hint=c.type_field if is_aql_identifier(c.type_field) else None)
        tests.append(type_predicate(alias, c.type_field, bind, is_array=c.type_field_is_array))
    return [tests[0] if len(tests) == 1 else "(" + " || ".join(tests) + ")"]
