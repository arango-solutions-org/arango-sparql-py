"""Pieces of AQL text that need no builder: names, attribute reads, identity and
type tests.

:class:`~.builder.AqlQueryBuilder` assembles clauses; these spell what goes in
them. A name reaches AQL only through :func:`attribute_ref` / :func:`object_key`,
which quote it or refuse it, and a value only as a bind parameter. A document's
identity is spelled in one place too (:func:`subject_ref`, issue #18), with
index-friendly forms of comparing it.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from ..errors import AqlEmitError, UnsupportedSparqlError

if TYPE_CHECKING:
    from .resolver import ResolvedClass

# What ArangoDB's lexer accepts as an unquoted name after a dot: a leading
# underscore must be followed by a letter (``_key``, ``__x``), so ``_2``, ``_``
# and ``_2a`` are syntax errors bare (ERR 1501) and have to be backtick-quoted.
# RDF container membership properties (``rdf:_1``, ``rdf:_2``) hit this.
_AQL_BARE_ATTRIBUTE_RE = re.compile(r"^([A-Za-z][A-Za-z0-9_]*|_+[A-Za-z][A-Za-z0-9_]*)\Z")


# AQL keywords ArangoDB rejects bare after a dot (``doc.filter``, ERR 1501),
# case-insensitively — validated one by one with ``db.aql.validate`` against
# ArangoDB 3.12.9, and re-validated live by ``tests/integration/
# test_aql_names_live.py`` (issue #76). As object keys (``{filter: 1}``) ArangoDB
# rejects a subset of these, so one set serves both: quoting a key that did not
# need it is harmless. Context words that stay usable bare (SEARCH, KEEP, COUNT,
# OPTIONS, PRUNE, TO, CURRENT, NEW, OLD, AT, LEAST) are deliberately absent, so
# common names like ``count`` keep their bare spelling and every golden holds.
AQL_RESERVED_NAMES = frozenset(
    {
        "aggregate",
        "all",
        "all_shortest_paths",
        "and",
        "any",
        "asc",
        "collect",
        "desc",
        "distinct",
        "false",
        "filter",
        "for",
        "graph",
        "in",
        "inbound",
        "insert",
        "into",
        "k_paths",
        "k_shortest_paths",
        "let",
        "like",
        "limit",
        "none",
        "not",
        "null",
        "or",
        "outbound",
        "remove",
        "replace",
        "return",
        "shortest_path",
        "sort",
        "true",
        "update",
        "upsert",
        "window",
        "with",
    }
)


def subject_ref(alias: str) -> str:
    """A document's RDF identity: its ``_uri`` when present, else its ``_id``.

    Issue #18: the translator used to read identity from ``_uri`` only — an
    RDF-import convention. Ordinary ArangoDB data has no ``_uri``, so every
    subject bound ``null`` and ``COUNT(DISTINCT ?s)`` collapsed to 1 (prod.demo
    IAM: 1 instead of 37,516 roles). ``_id`` (``collection/key``) is unique and
    stable within a database, needs no namespace to be invented, and is what
    the RDF results serializer already falls back to
    (``service/protocol/results_rdf.py``). Every emitter builds identity
    through this one function, so a join between a subject and an edge's
    target vertex compares the same expression on both sides. A constant IRI
    in a query (``<aws_iam_role/0123>``) round-trips: rdflib keeps it as written.
    """
    return f"NOT_NULL({alias}._uri, {alias}._id)"


def subject_matches(alias: str, rhs: str) -> str:
    """``subject_ref(alias) == rhs``, written so ArangoDB can still use an index.

    ``NOT_NULL(...)`` hides both attributes from the optimizer, which would
    turn an indexed ``_uri`` lookup (DESCRIBE, a constant subject) into a full
    scan on RDF-loaded data. This form is exactly equivalent — a document with
    a ``_uri`` is never matched by its ``_id`` — and leaves ``_uri`` and the
    primary ``_id`` index usable.
    """
    return f"({alias}._uri == {rhs} || ({alias}._uri == null && {alias}._id == {rhs}))"


def subject_matches_value(alias: str, value: str) -> str:
    """``subject_ref(alias) == value`` for a *value* computed at run time.

    Index-friendly like :func:`subject_matches`, and null-safe: the
    ``NOT_NULL(...)`` form never matches a null value (a document always
    has an ``_id``), while :func:`subject_matches` alone would match every
    document without a ``_uri`` when *value* is null (an unbound OPTIONAL
    column, say). Joining a fresh scan to a value-bound variable (a
    sub-select column, a VALUES row, a probe's outer row) in the
    ``NOT_NULL`` form scanned the whole collection for each outer row; LDBC
    IS2 exceeded the query memory cap that way.
    """
    return f"({value} != null && {subject_matches(alias, value)})"


def subject_in(alias: str, values: str) -> str:
    """``subject_ref(alias) IN values``, index-friendly like :func:`subject_matches`."""
    return f"({alias}._uri IN {values} || ({alias}._uri == null && {alias}._id IN {values}))"


def type_predicate(alias: str, field: str, value_bind: str, *, is_array: bool | None) -> str:
    """The type-discriminator test for a ``LABEL`` (multi-class) collection.

    Issue #10: r2g's LPG layout keeps a node's labels in an ARRAY
    (``labels: ["Person", "Customer"]``). ``doc.labels == @v`` is false for
    every such document — zero rows, no error. The form depends on the field's
    shape, because each form is served by a different index:

    * ``is_array=True``  → ``@v IN doc.labels`` (the ``labels[*]`` array index)
    * ``is_array=False`` → ``doc.type == @v``   (a plain persistent index)
    * ``is_array=None``  → ``(doc.f == @v || @v IN doc.f)`` — shape unknown
      (hand-written ontology, CSI without the flag). Correct for both shapes;
      it cannot use either index, which is the visible cost of not knowing,
      never a wrong answer. Live analysis records the shape
      (``schema/acquire.py``), so the Workbench/BYOC path never lands here.
    """
    ref = attribute_ref(alias, field)
    if is_array is True:
        return f"{value_bind} IN {ref}"
    if is_array is False:
        return f"{ref} == {value_bind}"
    return f"({ref} == {value_bind} || {value_bind} IN {ref})"


def parse_flag(value: str | None) -> bool | None:
    """A ``phys:`` boolean annotation (``true``/``false``, any case, ``1``/``0``)."""
    if value is None:
        return None
    lowered = str(value).strip().lower()
    if lowered in ("true", "1", "yes"):
        return True
    if lowered in ("false", "0", "no"):
        return False
    return None


def is_aql_identifier(name: str) -> bool:
    """Whether *name* can be written bare after a dot (``doc.name``) or as an
    object key (``{name: …}``): lexer-shaped and not an AQL keyword."""
    return bool(_AQL_BARE_ATTRIBUTE_RE.match(name or "")) and name.lower() not in AQL_RESERVED_NAMES


def _can_backtick_quote(name: str) -> bool:
    """Inside AQL backticks ``\\`` starts an escape and a backtick ends the
    quoting, so a name containing either (or an empty one) cannot be passed."""
    return bool(name) and "`" not in name and "\\" not in name


def object_key(name: str) -> str:
    """An object-literal key for *name* that is valid AQL: bare when it can be
    (``{name: …}``), backtick-quoted otherwise (``{`_2`: …}``, ``{`filter`: …}``).

    The returned document is keyed by the plain *name* either way, so a SPARQL
    variable like ``?_2`` or ``?desc`` binds under its own name (issues #75,
    #76). A name AQL cannot quote raises :class:`AqlEmitError`; SPARQL variable
    names never contain a backtick or backslash, so only a builder bug gets there.
    """
    if is_aql_identifier(name):
        return name
    if not _can_backtick_quote(name):
        raise AqlEmitError(f"invalid RETURN key: {name!r}")
    return f"`{name}`"


def attribute_ref(alias: str, name: str) -> str:
    """AQL attribute access ``alias.<name>`` that is valid for ANY attribute name.

    A plain identifier is emitted bare (``doc.name`` — every existing golden).
    Anything else (``phys:typeValue``, ``first name``, ``é``, ``_2``, or an AQL
    keyword such as ``filter``) is backtick-quoted: ``doc.`phys:typeValue```.
    Emitting it bare produced invalid AQL (``doc.phys:typeValue`` → ERR 1501),
    and an unquoted caller-influenced name is an injection shape.

    Inside AQL backticks ``\\`` starts an escape and a backtick ends the
    quoting, so a name containing either cannot be passed safely and is
    refused — never emitted as plausible-but-wrong AQL. Mirrors
    arango-cypher-py's ``_reject_unsafe_escaped_names`` rule.
    """
    if is_aql_identifier(name):
        return f"{alias}.{name}"
    if not _can_backtick_quote(name):
        shown = name if len(name) <= 80 else name[:80] + "…"
        raise UnsupportedSparqlError(
            f"attribute name {shown!r} contains a backtick or backslash (or is empty) "
            "and cannot be passed safely to AQL; rename the attribute or map the property "
            "to a different one in the ontology"
        )
    return f"{alias}.`{name}`"


def attribute_path_ref(alias: str, path: tuple[str, ...]) -> str:
    """AQL access to a value stored *path* levels down: ``alias.address.city``.

    Each segment goes through :func:`attribute_ref` on its own, so a dot
    inside one segment stays part of that name (``alias.meta.`x.y```) and a
    one-segment path is exactly ``attribute_ref(alias, name)`` (issue #72).
    AQL reads null through a missing or non-object level, so under OPTIONAL
    the value is unbound when any level is absent.
    """
    if not path:
        raise ValueError("attribute path must name at least one field")
    ref = alias
    for segment in path:
        ref = attribute_ref(ref, segment)
    return ref


def triple_object_ref(alias: str, table: ResolvedClass) -> str:
    """A triples-table (RPT) row's object as one value: the IRI column, else
    the literal column (``NOT_NULL(row.object_uri, row.object_value)``).

    The one spelling of a triples-table object, as :func:`subject_ref` is of
    a document's IRI, so every reader of a table binds ``?o`` to the same
    expression and a join between two of them compares like with like.
    """
    return (
        f"NOT_NULL({attribute_ref(alias, table.object_uri_column)}, "
        f"{attribute_ref(alias, table.object_value_column)})"
    )


def triple_object_is_iri(alias: str, table: ResolvedClass, iri: str) -> str:
    """Whether a triples-table row's object is the IRI *iri* (an AQL
    expression, usually a bind variable): either column matches, so a
    table that loaded IRIs into the literal column still binds (the legacy
    ``rpt-translator.js`` OR-filter)."""
    return (
        f"({attribute_ref(alias, table.object_uri_column)} == {iri} "
        f"|| {attribute_ref(alias, table.object_value_column)} == {iri})"
    )


def indent_aql(text: str) -> str:
    """Indent each line of *text* two spaces: a nested query inside ``(`` /
    ``)`` lines, kept readable in EXPLAIN output, and the layout the
    cross-test interpreter (``tests/helpers/aql_interp.py``) reads. Every
    nested block is indented through this, so they cannot drift apart."""
    return "\n".join("  " + line for line in text.splitlines())
