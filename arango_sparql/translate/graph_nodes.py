"""Every node of the graph: the range of a zero-length path between two free
variables (SPARQL 1.1 §18.4, #243).

``eval(Path(?x, ZeroOrMorePath(p), ?y))`` (and ``ZeroOrOnePath``) pairs
every term of ``nodes(G)`` with itself, where ``nodes(G)`` is every subject
and object of a triple of the active graph, literals included. The zero-length
arm read the default collection's documents instead, so it missed every
literal (``?s :next* ?o`` had no ``("L0", "L0")``), every IRI known only as an
object stored elsewhere, and every subject of another collection.

The graph a mapping holds, store by store:

* **Documents** (:meth:`SchemaResolver.store_sources`: each class's
  collection, its whole shard family, and the default collection on the
  non-strict resolver). A document's triples are those a variable predicate
  reads on it (``?s ?p ?o``): its attributes (the declared datatype
  properties when the ontology declares any, every attribute otherwise; a
  list fanned out where the mapping says it holds several values) and one
  triple per edge of each edge-backed object property. So its IRI is a node
  when it has a triple, and each attribute value and each edge's far vertex
  is a node, wherever that vertex is stored: an IRI known only as an object
  is reached through the edge, a literal through the attribute.
* **Class membership.** ``?s a :C`` answers from a class's documents (with
  its type test in a shared collection), so each member is a subject and the
  class IRI an object: both are nodes. A ``UNION`` supertype's members are its
  members too (plan D9).
* **Triples tables** (RPT): each row's subject and object.

Each read is held to what the arms of the path already apply: the active
named-graph scope (:func:`.scan_scope.graph_scope_test`; inside ``GRAPH
?g`` each node carries its graph and binds ``?g``, as :mod:`.mixed_store`'s
reads do), and the tenant. A document is held to the tenant as a walked
document is (:func:`.tenant_scope.tenant_test`, #118), a class's members to
that class's own tenant filter (which commits the query to its tenant root, as
``?s a :C`` does; without a tenant context a tenant-scoped class's members are
not visible, as a walked document is not), and a tenant-scoped triples table
is refused, as every read of one is.

Refused (:class:`UnsupportedSparqlError`), since the nodes could not be listed
exactly:

* reified relationships (plan D8: ``phys:reifiedEdge`` / ``phys:edgeTargetOf``),
  whose relationship nodes are edge documents with triples of their own that
  a document's triples above do not include;
* a property stored in a nested object (issue #72), which the attribute scan
  does not see (:func:`.variable_predicates.refuse_nested_attribute_scan`);
* a collection holding classes scoped by different tenant fields, or some
  tenant-scoped and some not: a document there can be visible through one
  class's membership and hidden as a document, so its attribute values would
  be in the graph through some readers and not through others;
* a supertype with a triples-table member, which ``?s a :Super`` refuses.

Cost: one pass over every store of the mapping (each document's attributes,
one edge lookup per edge-backed property, each table row) and over each
class's members, deduplicated as a set. It does not depend on the query
outside the ``GRAPH`` variable, so it is computed once per query
(:meth:`AqlQueryBuilder.let_root`) rather than once per outer row.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from rdflib import OWL, RDF, URIRef, Variable

from ..errors import UnsupportedSparqlError
from .aql_text import attribute_ref, indent_aql, subject_ref, triple_object_ref
from .class_ranges import class_tests
from .scan_scope import graph_scope_test
from .tenant_scope import enforce_classes_tenant_scope, refuse_tenant_scoped_triples, tenant_test
from .union_paths import _spawn_child
from .variable_predicates import attribute_triple_loop, document_triple_arms, refuse_nested_attribute_scan

if TYPE_CHECKING:
    from .resolver import ResolvedClass, ResolvedProperty
    from .visitor import AlgebraVisitor

#: How refusals name the pattern that needs the nodes.
WHAT = "a zero-length property path between two unbound variables (?s :p* ?o), which ranges over every node of the graph,"


def graph_var_in_scope(visitor: AlgebraVisitor) -> bool:
    """Whether the innermost scope is ``GRAPH ?g``: each node then carries its graph."""
    scope = visitor.state.graph_scope
    return bool(scope) and isinstance(scope[-1], Variable)


def emit_graph_nodes(visitor: AlgebraVisitor) -> str:
    """Iterate every node of the active graph once; return the node's expression.

    Inside ``GRAPH ?g`` each node comes once per named graph it is in, and
    binds ``?g`` (:func:`.mixed_store._bind_graph_variable`).
    """
    from .mixed_store import _bind_graph_variable

    builder = visitor.builder
    row = builder.fresh_alias(prefix="row")
    if graph_var_in_scope(visitor):
        # Correlated with ``?g`` when it is already bound: read in place.
        arms = node_arms(visitor)
        if arms:
            builder.for_union(row, arms, distinct=True)
        else:
            builder.for_inline(row, "[]")
        _bind_graph_variable(visitor, f"{row}.g")
        return f"{row}.n"
    builder.for_inline(row, node_list(visitor))
    return row


def node_list(visitor: AlgebraVisitor) -> str:
    """Every node of the active graph (outside ``GRAPH ?g``), as one list
    computed once per query; returns its AQL name."""
    builder = visitor.builder
    arms = node_arms(visitor)
    if not arms:
        return "[]"
    child = builder.create_child()
    row = child.fresh_alias(prefix="row")
    child.for_union(row, arms, distinct=True)
    child.return_scalar(f"{row}.n")
    nodes = builder.fresh_alias(prefix="nodes")
    builder.let_root(nodes, f"(\n{indent_aql(builder.absorb_child(child))}\n)")
    return nodes


def node_arms(visitor: AlgebraVisitor) -> list[str]:
    """One sub-query per store and per class, each returning its nodes as
    ``{n}`` (``{n, g}`` inside ``GRAPH ?g``), distinct."""
    _refuse_unlisted_nodes(visitor)
    resolver = visitor.resolver
    collections, tables = resolver.store_sources()
    # An object property stored in a triples table (RPT_EDGE) is a row of it.
    edges = tuple(p for p in resolver.edge_properties() if p.mapping_style != "RPT_EDGE")
    arms = [_table_arm(visitor, table) for table in tables]
    arms += [_document_arm(visitor, collection, edges) for collection in collections]
    for cls, iris in resolver.class_memberships():
        if cls.style == "RPT":
            continue  # its rdf:type triples are rows of its table, read above
        if cls.tenant_field and visitor.tenant_id is None:
            continue  # not visible without a tenant, as a walked document is not
        arms += [
            _membership_arm(visitor, cls, collection, iris)
            for collection in cls.shard_family or (cls.collection,)
        ]
    return arms


def _refuse_unlisted_nodes(visitor: AlgebraVisitor) -> None:
    """Refuse a mapping whose nodes the arms below cannot list exactly."""
    resolver = visitor.resolver
    ontology = resolver.ontology
    reified = sorted(
        str(p)
        for p in ontology.subjects(RDF.type, OWL.ObjectProperty)
        if isinstance(p, URIRef) and (resolver.is_reified_entry(p) or resolver.is_edge_exit(p))
    )
    if reified:
        raise UnsupportedSparqlError(
            f"{WHAT} is not supported when the mapping stores reified relationships "
            f"({', '.join(reified[:3])}{', …' if len(reified) > 3 else ''}): their relationship "
            f"nodes are edge documents whose triples are not listed (plan D8)"
        )
    refuse_nested_attribute_scan(visitor, WHAT.rstrip(","))
    memberships = resolver.class_memberships()
    by_collection: dict[str, list[ResolvedClass]] = {}
    for cls, iris in memberships:
        if cls.style == "RPT":
            if len(iris) > 1:
                raise UnsupportedSparqlError(
                    f"{WHAT} is not supported when supertype {iris[1]!r} has a member stored as "
                    f"RDF triples ({cls.iri!r}); reading a supertype from the triples table is "
                    f"not supported"
                )
            continue
        for collection in cls.shard_family or (cls.collection,):
            by_collection.setdefault(collection, []).append(cls)
    for collection, classes in sorted(by_collection.items()):
        fields = {cls.tenant_field for cls in classes}
        if len(fields) > 1:
            names = ", ".join(repr(cls.iri) for cls in classes)
            raise UnsupportedSparqlError(
                f"{WHAT} is not supported when collection {collection!r} holds classes scoped by "
                f"different tenant fields, or some by none ({names}): a document there can be "
                f"visible as a member of one class and not as a document, so the nodes cannot "
                f"be listed exactly (PRD §6.5.1)"
            )


def _nodes_return(arm: AlgebraVisitor, node: str, alias: str) -> None:
    """``FILTER node != null`` and ``RETURN DISTINCT {n[, g]}`` for an arm."""
    arm.builder.filter_raw(f"{node} != null")
    fields = [("n", node)]
    if graph_var_in_scope(arm):
        fields.append(("g", attribute_ref(alias, arm.resolver.graph_field)))
    arm.builder.return_object(fields, distinct=True)


def _scope(arm: AlgebraVisitor, alias: str) -> None:
    scope = graph_scope_test(arm, alias)
    if scope is not None:
        arm.builder.filter_raw(scope)


def _table_arm(visitor: AlgebraVisitor, table: ResolvedClass) -> str:
    """A triples table's subjects and objects."""
    arm = _spawn_child(visitor)
    builder = arm.builder
    refuse_tenant_scoped_triples(arm, table.collection)
    row = builder.fresh_alias(prefix="doc")
    builder.for_(row, table.collection)
    _scope(arm, row)
    node = builder.fresh_alias(prefix="n")
    builder.for_inline(node, f"[{attribute_ref(row, table.subject_column)}, {triple_object_ref(row, table)}]")
    _nodes_return(arm, node, row)
    return visitor.builder.absorb_child(builder)


def _document_arm(visitor: AlgebraVisitor, collection: str, edges: tuple[ResolvedProperty, ...]) -> str:
    """A collection's documents with a triple, and their triples' objects."""
    arm = _spawn_child(visitor)
    builder = arm.builder
    doc = builder.fresh_alias(prefix="doc")
    builder.for_(doc, collection)
    _scope(arm, doc)
    tenant = tenant_test(arm, doc, builder=builder)
    if tenant is not None:
        builder.filter_raw(tenant)
    if edges:
        # The arms first: the sub-query is seeded with the names they took.
        triples = document_triple_arms(arm, doc, edges)
        objects_query = builder.create_child()
        triple = objects_query.fresh_alias(prefix="row")
        objects_query.for_union(triple, triples)
        objects_query.return_scalar(f"{triple}.object")
    else:
        objects_query = builder.create_child()
        _predicate, value = attribute_triple_loop(arm, objects_query, doc)
        objects_query.return_scalar(value)
    objects = builder.fresh_alias(prefix="objects")
    builder.let(objects, f"(\n{indent_aql(builder.absorb_child(objects_query))}\n)")
    # A document with no triple is no node (its IRI is in no triple).
    builder.filter_raw(f"LENGTH({objects}) > 0")
    node = builder.fresh_alias(prefix="n")
    builder.for_inline(node, f"APPEND([{subject_ref(doc)}], {objects})")
    _nodes_return(arm, node, doc)
    return visitor.builder.absorb_child(builder)


def _membership_arm(
    visitor: AlgebraVisitor, cls: ResolvedClass, collection: str, iris: tuple[str, ...]
) -> str:
    """A class's members, and the class IRIs they are members of."""
    arm = _spawn_child(visitor)
    builder = arm.builder
    doc = builder.fresh_alias(prefix="doc")
    builder.for_(doc, collection)
    for test in class_tests(arm, builder, doc, [cls], f"class {cls.iri!r}"):
        builder.filter_raw(test)
    _scope(arm, doc)
    enforce_classes_tenant_scope(arm, doc, [cls], builder)
    classes = ", ".join(builder.bind(iri, hint="class") for iri in iris)
    node = builder.fresh_alias(prefix="n")
    builder.for_inline(node, f"[{subject_ref(doc)}, {classes}]")
    _nodes_return(arm, node, doc)
    return visitor.builder.absorb_child(builder)
