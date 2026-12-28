"""One IRI stored in several member collections is one subject (#124, #147–#149).

A PG entity of two classes is a document in each class's collection, with
the same ``_uri``. A union of a class's member collections (a supertype, a
domain spanning collections) returned it once per document, so a query gave
a solution per copy, and a read of one copy missed a value stored on another.

When no triple on the subject depends on which copy the row holds
(:func:`copies_interchangeable`), the union drops a later copy of an IRI an
earlier member holds in the same graph, once the BGP that opened it has
filtered the rows (:func:`drop_repeated_copies`). Its attribute reads
(:func:`emit_attribute_across_copies`, :class:`CopyRow`):

* in that BGP, the first attribute read whose declared domain names only
  members (or none) is read from the row's own document, as before, and
  compared by the probe: every copy that can hold it is a row of its own, so
  a copy with another value, or none, is another solution and stays (#124).
  One triple only: a second read from the row's own document (another
  attribute, or the same one again) would have to be on the same copy as
  the first;
* any other read — an attribute whose domain names a collection outside the
  members, or any read after the probe (an OPTIONAL body, a later group), a
  compared attribute's too — is read from every copy in the members and the
  domain: its distinct values, so a value on two copies is one triple, as in
  RDF, and the rows of one IRI read the same (#147). An indexed ``_uri``
  lookup per collection per row, guarded so a row with no ``_uri`` starts
  none; so only where the row's own document is not enough: LDBC's messages
  read ``content`` from their own document.

An edge walked back into such a row starts from every copy in the range and
the members (``AlgebraVisitor._every_copy``); with no range, the members. So
does a property path into it (:func:`path_into_subject`, #242), whose other
arms meet it forwards by IRI.

A list is one triple per element when the attribute fans out
(:meth:`~.resolver.SchemaResolver.fans_out`). Comparing whole lists would keep
two copies whose lists differ but share an element, which then came back once
per copy (#170). So an attribute the mapping declares multi-valued
(``phys:multiValued``, CSI ``multiValued``) is never the one compared: it is
read from every copy, its distinct elements, like any read after the probe.
Known limit: under ``fan_out_list_values`` alone, an attribute not declared
multi-valued is still compared as a whole list, so #170 stays there; reading
every copy's elements for every attribute would cost those lookups on every
row (LDBC's PG layout fans out). Declaring its list attributes fixes it.

Otherwise every copy is kept, as before.

Module functions taking the visitor, as :mod:`.paths` and
:mod:`.optional_subquery` do, so ``visitor.py`` does not grow
(``.cursor/rules/modularity-and-structure.mdc``).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from rdflib import RDF, Literal, URIRef, Variable
from rdflib.paths import AlternativePath, InvPath, MulPath, Path, SequencePath

from ..errors import UnsupportedSparqlError
from .builder import (
    AqlQueryBuilder,
    attribute_ref,
    indent_aql,
    is_aql_identifier,
)
from .class_ranges import class_tests, range_classes, usable_range
from .resolver import ResolvedClass, ResolvedProperty
from .scan_scope import graph_scope_test
from .stored_geometry import stored_exists, stored_value
from .tenant_scope import enforce_classes_tenant_scope
from .unbound_join import join_maybe_unbound, record_var_expr

if TYPE_CHECKING:
    from .visitor import AlgebraVisitor


@dataclass
class CopyRow:
    """A union row that stands for every copy of its IRI (``copy_members``)."""

    members: dict[str, list[ResolvedClass]]
    #: The attribute read from the row's own document before the probe,
    #: which compares it (one at most), and the triple that read it.
    compared: list[ResolvedProperty] = field(default_factory=list)
    compared_by: Any = None
    #: Whether the probe is emitted: a read from the own document now would
    #: not be compared, so every later read is from every copy.
    probed: bool = False


def copies_interchangeable(visitor: AlgebraVisitor, subject: Any) -> bool:
    """Whether a union of *subject*'s class's collections may drop a
    repeated copy: no triple on it depends on which copy the row holds.

    Every triple pattern of the query (``query_triples``: every group,
    OPTIONAL, UNION arm and sub-select) that names the subject must be a type
    pattern, an attribute read (compared, or read from every copy), an edge
    into it whose property declares its range, or a property path into it
    (:func:`path_into_subject`): the walk back starts from every copy in the
    range and the members (``AlgebraVisitor._every_copy``), and a walk
    forward joins on the IRI. A walk out of the subject, a path out of it, a
    variable predicate, an edge into it with no usable range, a symmetric
    edge (walked out of it too), a DESCRIBE of it, or an unbound
    ``GRAPH ?g`` (bound per copy) depends on which copy the row holds: then
    every copy is kept.

    An edge into it with no usable range keeps every copy, and is right
    that way: each copy's row walks back from its own document, so each edge
    is the triple of the one row whose document it points at. A path cannot
    be split by copy like that (#242): its zero-length arm (``:p*``) matches
    the IRI, not a document, and ``:p+`` answers a pair once however many
    copies its walks end at. So a path needs one row per IRI, and the row's
    walk back looks in its members, range or not.
    """
    if visitor.query_triples is None:
        return False
    if any(str(r) == str(subject) for r in visitor.describe_resources or ()):
        # DESCRIBE reads every attribute of every copy.
        return False
    graph = visitor.state.graph_scope[-1] if visitor.state.graph_scope else None
    if isinstance(graph, Variable) and str(graph) not in visitor.state.var_to_expr:
        return False
    for s, p, o in visitor.query_triples:
        if isinstance(p, InvPath) and isinstance(p.arg, URIRef):
            # ``?s ^:p ?x`` is the edge ``?x :p ?s``.
            s, p, o = o, p.arg, s
        if isinstance(p, Path):
            if (s == subject and not path_into_subject(visitor, p, at_object=False)) or (
                o == subject and not path_into_subject(visitor, p, at_object=True)
            ):
                return False
            continue
        if s == subject:
            if not isinstance(p, URIRef):
                return False
            if p == RDF.type:
                continue
            prop = visitor.resolver.resolve_property(p)
            if prop.is_object_property or prop.edge_target_of or prop.edge_collection:
                return False
            continue
        if o != subject or p == RDF.type:
            continue
        if not isinstance(p, URIRef):
            return False
        prop = visitor.resolver.resolve_property(p)
        if prop.edge_target_of or prop.symmetric:
            return False
        if prop.is_object_property and not usable_range(visitor, prop):
            return False
    return True


def path_into_subject(visitor: AlgebraVisitor, path: Path, *, at_object: bool) -> bool:
    """Whether every walk of *path* meets the subject, at its object end
    (*at_object*) or its subject end, by an edge into it, so it never reads
    which copy the row holds (#242).

    The step next to that end decides. An edge into the subject (``:p`` at
    the object end, ``^:p`` at the subject end) is walked back from every
    copy of a union row (``AlgebraVisitor._every_copy``: the members, and
    the range when one is declared) or walked forward to a vertex compared
    by IRI; the steps further away never touch the subject's document, and a
    zero-length arm (``:p*``) binds its IRI. An edge out of it (walked from
    the row's own document), a negated set (any predicate) or a symmetric
    or exit property (walked out of it too) depends on the copy.
    """
    steps = _end_steps(path, at_object)
    if steps is None:
        return False
    for iri, into in steps:
        if not into:
            return False
        if iri == RDF.type:
            continue
        prop = visitor.resolver.resolve_property(iri)
        if prop.edge_target_of or prop.symmetric:
            return False
    return True


def _end_steps(path: Any, at_object: bool) -> list[tuple[URIRef, bool]] | None:
    """The predicates of *path* whose triples can touch its object end
    (*at_object*) or subject end, each with whether that end is the
    triple's object; ``None`` for a step that is not one predicate."""
    if isinstance(path, URIRef):
        return [(path, at_object)]
    if isinstance(path, InvPath):
        # ``^q``'s object end is ``q``'s subject end; each triple is ``q``'s.
        return _end_steps(path.arg, not at_object)
    if isinstance(path, SequencePath):
        # From that end inwards, up to the first step that cannot be empty:
        # with ``:b*`` empty, ``?x :a/:b* ?s`` meets ``?s`` by ``:a``.
        found: list[tuple[URIRef, bool]] = []
        for step in reversed(path.args) if at_object else path.args:
            steps = _end_steps(step, at_object)
            if steps is None:
                return None
            found.extend(steps)
            if not _can_be_empty(step):
                break
        return found
    if isinstance(path, MulPath):
        # Its zero-length arm binds the IRI; every other arm ends with the
        # repeated path's step.
        return _end_steps(path.path, at_object)
    if isinstance(path, AlternativePath):
        out: list[tuple[URIRef, bool]] = []
        for arm in path.args:
            steps = _end_steps(arm, at_object)
            if steps is None:
                return None
            out.extend(steps)
        return out
    return None


def _can_be_empty(path: Any) -> bool:
    """Whether *path* matches a zero-length path (``:p*``, ``:p?``)."""
    if isinstance(path, MulPath):
        return path.mod in ("*", "?") or _can_be_empty(path.path)
    if isinstance(path, InvPath):
        return _can_be_empty(path.arg)
    if isinstance(path, SequencePath):
        return all(_can_be_empty(step) for step in path.args)
    if isinstance(path, AlternativePath):
        return any(_can_be_empty(arm) for arm in path.args)
    return False


def read_from_own_copy(
    visitor: AlgebraVisitor, prop: ResolvedProperty, members: dict[str, list[ResolvedClass]]
) -> bool:
    """Whether every collection of *prop*'s domain is a member (or it declares
    none), so every copy that can hold the attribute is a union row of its
    own, read from its own document: comparing them keeps each value
    (review of #171: a domain collection outside the members, ``Employee``,
    held a value no row read)."""
    domain = range_classes(visitor, visitor.resolver.domain_classes(prop.iri))
    return not domain or set(domain) <= set(members)


def _operand(test: str) -> str:
    """*test* as an operand of ``==``, which binds tighter than ``&&``."""
    return f"({test})" if " && " in test else test


def drop_repeated_copies(visitor: AlgebraVisitor) -> None:
    """Drop a union row whose IRI an earlier member already holds (#124).

    For a row of member collection *k* (in name order), each earlier member
    *j* is probed for a document with the same IRI, of its classes in the
    active graph scope and tenant (so the copy kept is one the union keeps),
    in the same graph (a copy in another named graph is another quad, as
    pyoxigraph's union default graph reads it), with the same value or the
    same absence for every attribute read from the row's own document
    (:attr:`CopyRow.compared`).
    Emitted once the BGP's triples have filtered the rows: every other read
    is the same from any copy, so the rows of one IRI that agree on the
    compared attributes pass or fail together. The row's collection and
    ``_uri`` guard the probe in a ternary, so a row no probe concerns starts
    no subquery.
    """
    checks, visitor.state.pending_copy_checks = visitor.state.pending_copy_checks, []
    builder = visitor.builder
    for alias, by_collection, what in checks:
        row = visitor.state.copy_members[alias]
        row.probed = True
        fields = row.compared
        order = sorted(by_collection)
        for j, earlier in enumerate(order[:-1]):
            indexes = visitor.resolver.uri_indexes
            if indexes is not None and indexes.scanned(earlier, order[j + 1 :]):
                visitor.resolver.warn_unindexed_uri(earlier)
            probe = builder.create_child()
            other = probe.fresh_alias()
            probe.for_(other, earlier)
            later = " || ".join(
                f"IS_SAME_COLLECTION({probe.bind(c, hint='coll')}, {alias})" for c in order[j + 1 :]
            )
            # Only an IRI names a copy in another collection (an ``_id``
            # includes the collection), so a row with no ``_uri`` is never
            # probed. The test guards the subquery itself, not a FILTER
            # inside it: ArangoDB skips a subquery in the branch a ternary
            # does not take, so such a row starts no lookup.
            guard = f"({later}) && {alias}._uri != null"
            # Implied by the guard, but the optimizer cannot see it inside
            # the subquery: without it a sparse ``_uri`` index is not used.
            probe.filter_raw(f"{other}._uri != null")
            probe.filter_raw(f"{other}._uri == {alias}._uri")
            graph = visitor.resolver.graph_field
            probe.filter_raw(f"{attribute_ref(other, graph)} == {attribute_ref(alias, graph)}")
            for test in class_tests(visitor, probe, other, by_collection[earlier], what):
                probe.filter_raw(test)
            scope = graph_scope_test(visitor, other)
            if scope is not None:
                probe.filter_raw(scope)
            # Class-tested just above: an unlisted class cannot reach the probe.
            enforce_classes_tenant_scope(visitor, other, by_collection[earlier], builder=probe)
            for prop in fields:
                probe.filter_raw(
                    f"{_operand(stored_exists(probe, other, prop))}"
                    f" == {_operand(stored_exists(probe, alias, prop))}"
                    f" && {stored_value(other, prop)} == {stored_value(alias, prop)}"
                )
            probe.limit(1)
            probe.return_scalar("1")
            text = builder.absorb_child(probe)
            repeated = builder.fresh_alias(prefix="repeated")
            builder.let(repeated, f"({guard}) ? LENGTH((\n{indent_aql(text)}\n)) : 0")
            builder.filter_raw(f"{repeated} == 0")


def emit_attribute_across_copies(
    visitor: AlgebraVisitor, alias: str, prop: ResolvedProperty, obj: Any, triple: Any
) -> bool:
    """Emit the attribute triple ``(alias, prop, obj)`` from every copy of the
    subject's IRI, when *alias* is a union row that stands for all of them
    (``copy_members``); ``False`` (nothing emitted) when the row's own
    document is read: before the probe, *prop* is compared, or it is the
    first attribute read and every copy that can hold it is a union row
    (then it is compared from now on). After
    the probe every read is from every copy, a compared attribute's too: the
    rows kept differ on it, and each pairs with every copy's value (review
    of #171).

    The copies are the documents with the row's IRI, in the same graph, in
    the union's members and the collections of *prop*'s ``rdfs:domain``
    (where the attribute is declared; a member outside it can still hold a
    value, which a read of the bound document finds, review of #171), each
    read as a document of its class would be: its tenant FILTER and the
    active graph scope. The triple's values are their distinct values of the
    attribute, so a value two copies hold is one triple (``UNIQUE``). Only an
    IRI names a copy in another collection, so a row with no ``_uri`` reads
    its own document, and the lookup is guarded as the probe is: ArangoDB
    starts no subquery in the branch a ternary does not take, and the
    lookup's ``_uri != null`` lets a sparse index serve it (review of #171:
    an unguarded ``_uri``-or-``_id`` match scanned every collection per row)::

        LET vals = (row._uri != null) ? UNIQUE((
          FOR c IN UNION((FOR c1 IN Org FILTER c1._uri != null
                          FILTER c1._uri == row._uri … RETURN c1), …)
          FILTER HAS(c, "name")
          RETURN c.name
        )) : (HAS(row, "name") ? [row.name] : [])
        FOR n IN vals                          -- ?n unbound
        FILTER <bound value> IN vals           -- ?n bound, or a constant
    """
    row = visitor.state.copy_members.get(alias)
    if row is None:
        return False
    members = row.members
    if not row.probed:
        if triple == row.compared_by:
            return False
        # A declared list is never compared whole: two copies whose lists
        # differ but share an element would both stay, and the element come
        # back once per copy (#170). It is read from every copy below.
        if not row.compared and not prop.multi_valued and read_from_own_copy(visitor, prop, members):
            # One triple only: a row reads it from its own document, so a
            # second one read that way would have to be on the same copy
            # (review of #171: ``name "O"`` on Org/s and ``nick`` on Person/s
            # matched no row; ``:name ?a ; :name ?b`` paired only one copy's
            # names). The others are read from every copy.
            row.compared.append(prop)
            row.compared_by = triple
            return False
    builder = visitor.builder
    sources: dict[str, list[ResolvedClass]] = {c: list(cs) for c, cs in members.items()}
    for collection, classes in range_classes(visitor, visitor.resolver.domain_classes(prop.iri)).items():
        sources.setdefault(collection, classes)
    sub = builder.create_child()

    def scan(into: AqlQueryBuilder, collection: str) -> str:
        """Open *collection*'s copies of the row's IRI in *into*."""
        inner = into.fresh_alias()
        into.for_(inner, collection)
        # Implied by the guard, but the optimizer cannot see it inside the
        # subquery: without it a sparse ``_uri`` index is not used.
        into.filter_raw(f"{inner}._uri != null")
        into.filter_raw(f"{inner}._uri == {alias}._uri")
        graph = visitor.resolver.graph_field
        into.filter_raw(f"{attribute_ref(inner, graph)} == {attribute_ref(alias, graph)}")
        scope = graph_scope_test(visitor, inner)
        if scope is not None:
            into.filter_raw(scope)
        enforce_classes_tenant_scope(visitor, inner, sources[collection], builder=into, class_tested=False)
        # An indexed ``_uri`` lookup per row, as the probe's (§6.1).
        indexes = visitor.resolver.uri_indexes
        if indexes is not None and indexes.scanned(collection, members):
            visitor.resolver.warn_unindexed_uri(collection)
        return inner

    # A union has two members or more, so there are always two arms.
    arms = []
    for collection in sorted(sources):
        arm = sub.create_child()
        arm.return_scalar(scan(arm, collection))
        arms.append(sub.absorb_child(arm))
    copy = sub.fresh_alias()
    sub.for_union(copy, arms, scans_documents=True)
    sub.filter_raw(stored_exists(sub, copy, prop))
    sub.return_scalar(stored_value(copy, prop))
    values = builder.fresh_alias(prefix="vals")
    own = f"({stored_exists(builder, alias, prop)} ? [{stored_value(alias, prop)}] : [])"
    builder.let(
        values, f"({alias}._uri != null) ? UNIQUE((\n{indent_aql(builder.absorb_child(sub))}\n)) : {own}"
    )
    # When the attribute fans out (``fan_out_list_values``, or declared
    # multi-valued) a list value is one triple per element, as a one-document
    # read fans it out (``FLATTEN([attr])``).
    elements = f"UNIQUE(FLATTEN({values}))" if visitor.resolver.fans_out(prop) else values
    if isinstance(obj, Variable):
        existing = visitor.state.var_to_expr.get(str(obj))
        if existing is None:
            value = builder.fresh_alias(prefix="lv")
            builder.for_inline(value, elements)
            record_var_expr(visitor, obj, value)
        elif str(obj) in visitor.state.maybe_unbound:
            # An earlier OPTIONAL can leave it unbound (SPARQL 1.1 §18.3):
            # each distinct value joins where it is null, the equal one where
            # it is bound, and the variable takes it. A membership FILTER
            # never bound it (review of #196).
            value = builder.fresh_alias(prefix="lv")
            builder.for_inline(value, elements)
            join_maybe_unbound(visitor, str(obj), existing, value, f"{value} == {existing}")
        else:
            builder.filter_raw(f"{existing} IN {elements}")
        return True
    if isinstance(obj, (Literal, URIRef)):
        from .visitor import _term_to_python

        bind = builder.bind(
            _term_to_python(obj),
            hint=prop.field_name if is_aql_identifier(prop.field_name) else None,
        )
        builder.filter_raw(f"{bind} IN {elements}")
        return True
    raise UnsupportedSparqlError(
        f"object term type {type(obj).__name__!r} is not supported in triple {triple!r}"
    )
