"""Parameterized AQL query builder.

This is the **only** place AQL strings are assembled. Visitors call into
the builder; the builder owns alias minting, bind-variable naming, and
clause ordering. Direct string concatenation of AQL is forbidden — see
``.cursor/rules/100-backend-python.mdc``.

The clause set here is intentionally narrow — it covers what the BGP
+ SELECT path needs (FOR / FILTER / SORT / LIMIT / RETURN). Additional
clauses (LET, COLLECT, nested sub-queries) are added as the matching
visitor methods are ported via the SPARQL→AQL skill recipe.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any

from ..errors import AqlEmitError, UnsupportedSparqlError

if TYPE_CHECKING:
    from .resolver import ResolvedClass

_AQL_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# What ArangoDB's lexer accepts as an unquoted name after a dot: a leading
# underscore must be followed by a letter (``_key``, ``__x``), so ``_2``, ``_``
# and ``_2a`` are syntax errors bare (ERR 1501) and have to be backtick-quoted.
# RDF container membership properties (``rdf:_1``, ``rdf:_2``) hit this.
_AQL_BARE_ATTRIBUTE_RE = re.compile(r"^([A-Za-z][A-Za-z0-9_]*|_+[A-Za-z][A-Za-z0-9_]*)$")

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

# A collection name only ever reaches AQL as a ``@@`` bind parameter, so it
# needs to be a valid ArangoDB name, not an AQL identifier. ArangoDB's
# traditional names allow letters, digits, ``_`` and ``-`` (max 256 bytes);
# ``IAM-TERRAFORM-DOCS-DEMO_Relations`` on prod.demo is one. Extended names
# (3.11+) may hold more, so anything printable without ``/`` is accepted and
# the server stays the authority on what exists.
_MAX_COLLECTION_NAME_BYTES = 256
_BIND_NAME_UNSAFE = re.compile(r"[^A-Za-z0-9_]")


def _valid_collection_name(name: str) -> bool:
    if not name or "/" in name or len(name.encode("utf-8")) > _MAX_COLLECTION_NAME_BYTES:
        return False
    return all(ch.isprintable() for ch in name)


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


# Sentinel for distinguishing "bind name absent" from "bind value is None"
# in :meth:`AqlQueryBuilder.absorb_child`'s collision check. A bare
# ``in`` test would conflate the two; a sentinel object makes the
# branch unambiguous and the error message precise.
_MISSING = object()


def indent_aql(text: str) -> str:
    """Indent each line of *text* two spaces: a nested query inside ``(`` /
    ``)`` lines, kept readable in EXPLAIN output, and the layout the
    cross-test interpreter (``tests/helpers/aql_interp.py``) reads. Every
    nested block is indented through this, so they cannot drift apart."""
    return "\n".join("  " + line for line in text.splitlines())


def _union_expression(arm_aqls: list[str], op: str) -> str:
    """``<op>((<arm1>), …)``, each arm's lines indented two spaces inside its
    own ``(`` / ``)`` lines (EXPLAIN-readable, and the layout the cross-test
    interpreter reads). AQL's ``UNION`` functions take at least two arrays,
    so a single arm is paired with ``[]``."""
    arm_blocks = ",\n".join("(\n" + indent_aql(arm) + "\n)" for arm in arm_aqls)
    if len(arm_aqls) == 1:
        arm_blocks += ",\n[]"
    return f"{op}(\n{arm_blocks}\n)"


def _union_clause(alias: str, arm_aqls: list[str], op: str) -> str:
    """``FOR <alias> IN <op>((<arm1>), …)`` (see :func:`_union_expression`)."""
    return f"FOR {alias} IN {_union_expression(arm_aqls, op)}"


class _ClauseKind(Enum):
    FOR = 1
    FILTER = 2
    LET = 3
    SORT = 4
    LIMIT = 5
    RETURN = 6
    COLLECT = 7
    RAW = 99


@dataclass
class _Clause:
    kind: _ClauseKind
    text: str


@dataclass
class AqlQueryBuilder:
    """Fluent, parameter-safe AQL builder.

    Mirrors the surface of the legacy
    ``references/arango-sparql/src/lib/aql-query-builder.js`` so the
    porting recipe stays mechanical, while emitting bind-safe AQL using
    ArangoDB's standard ``@var`` (value) and ``@@coll`` (collection)
    placeholder conventions.
    """

    seed_params: dict[str, Any] = field(default_factory=dict)

    _alias_counter: int = 0
    _bind_counter: int = 0
    _coll_counter: int = 0
    _coll_bind_by_name: dict[str, str] = field(default_factory=dict)
    _bind_vars: dict[str, Any] = field(default_factory=dict)
    _body_clauses: list[_Clause] = field(default_factory=list)
    """FOR / FILTER / LET / RAW clauses, in the order the visitor adds them."""
    _root_lets: list[_Clause] = field(default_factory=list)
    """LETs for the top of the whole query (:meth:`let_root`): a child's are
    passed up by :meth:`absorb_child`, and the root builder renders them."""
    _is_child: bool = False
    """Spawned by :meth:`create_child`; its root LETs wait for absorption."""
    _scanned_aliases: list[str] = field(default_factory=list)
    """Aliases bound by a collection scan in *this* builder's body
    (:meth:`for_` / :meth:`for_sharded`); see :meth:`scanned_aliases`."""
    _with_collections: list[str] = field(default_factory=list)
    """Sharded-family member collection names whose ``@@coll`` bind
    references must appear in the leading ``WITH`` clause that
    :meth:`finalize` prepends (PRD §6.5.3). Order-preserving and
    de-duplicated by string equality — two triples that both
    reference the ``[us, eu, apac]`` family produce one ``WITH`` line."""
    _traversal_vertices: tuple[str, ...] = ()
    """Every vertex collection of the mapping
    (:meth:`declare_traversal_vertices`): what a walk may reach when the
    mapping leaves the end it walks to open."""
    _traversal_reach: Mapping[str, tuple[tuple[str, ...] | None, tuple[str, ...] | None]] = field(
        default_factory=dict
    )
    """Per edge collection, the ``(domain, range)`` collections its edges'
    ends are stored in, ``None`` for an open end
    (:meth:`declare_traversal_vertices`)."""
    _reached: list[str] = field(default_factory=list)
    """The vertex collections this builder's walks, and those of children it
    absorbed, may reach. A cluster refuses a traversal that reaches a
    collection the query's leading ``WITH`` does not name (ERR 1521), and
    every collection a ``WITH`` names must exist (ERR 1203), so
    :meth:`finalize` names these and no others."""
    _sort_keys: list[str] = field(default_factory=list)
    """Pending ``SORT`` keys, joined into a single comma-separated clause
    by :meth:`finalize`. Each entry is a ``"<expr> <ASC|DESC>"`` string
    appended in visit order."""
    _limit_clause: _Clause | None = None
    _return_clause: _Clause | None = None
    _return_distinct: bool = False
    """Set by :meth:`return_object` for a ``RETURN DISTINCT``, so
    :meth:`finalize` de-duplicates *before* a ``LIMIT`` rather than after."""
    _return_unwrapped: tuple[str, str] | None = None
    """``(row alias, object body)`` set by :meth:`return_object` for a
    ``RETURN DISTINCT`` with values to unwrap: :meth:`finalize` reads the
    de-duplicated rows as the alias and returns the body, so de-duplication
    compares the values before they are unwrapped (#233)."""
    _ask_mode: bool = False
    """When set, :meth:`finalize` wraps the assembled body in
    ``RETURN LENGTH(<body>) > 0`` so an ASK query produces a single
    boolean row rather than a SELECT-style projection."""
    _empty_result_fallback: bool = False
    """Emit one empty binding when a grouped aggregate has no input rows."""
    warnings: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        for k, v in self.seed_params.items():
            if k.startswith("_") or k.startswith("@"):
                raise ValueError(f"reserved bind-var name: {k!r}")
            self._bind_vars[k] = v

    # ------------------------------------------------------------------
    # Aliases & bind variables
    # ------------------------------------------------------------------
    def fresh_alias(self, prefix: str = "doc") -> str:
        """Return a unique FOR-loop variable name."""
        if not _AQL_IDENT_RE.match(prefix):
            raise ValueError(f"invalid alias prefix: {prefix!r}")
        self._alias_counter += 1
        return f"{prefix}{self._alias_counter}"

    def bind(self, value: Any, *, hint: str | None = None) -> str:
        """Register *value* as a bind variable and return its placeholder.

        Always use this for any literal or caller-supplied value — never
        inline a Python value into an AQL string.
        """
        self._bind_counter += 1
        suffix = ""
        if hint:
            if not _AQL_IDENT_RE.match(hint):
                raise ValueError(f"invalid bind hint: {hint!r}")
            suffix = f"_{hint}"
        name = f"_p{self._bind_counter}{suffix}"
        self._bind_vars[name] = value
        return f"@{name}"

    def bind_collection(self, collection_name: str) -> str:
        """Register a collection name as a ``@@coll`` bind variable.

        Reuses the same bind name for repeated occurrences of the same
        collection in a single query so ArangoDB plans them as the same
        relation instead of two separate references.
        """
        if not _valid_collection_name(collection_name):
            # A translation error (not ValueError): routes and the NL repair
            # loop map SparqlError; a bare ValueError escaped as a 500 / an
            # "LLM transport failure".
            raise AqlEmitError(f"invalid ArangoDB collection name: {collection_name!r}")
        cached = self._coll_bind_by_name.get(collection_name)
        if cached is not None:
            return f"@@{cached}"
        self._coll_counter += 1
        # The bind-parameter NAME must be an identifier even when the
        # collection name is not (``IAM-TERRAFORM…`` → ``c1_IAM_TERRAFORM…``);
        # the counter keeps two names that sanitize alike distinct.
        name = f"c{self._coll_counter}_{_BIND_NAME_UNSAFE.sub('_', collection_name)}"
        # AQL collection bind-var names must not start with a digit; the
        # ``c`` prefix above already guarantees that, but we double-check
        # via the ident regex on the full name to catch typos.
        if not _AQL_IDENT_RE.match(name):  # pragma: no cover - defensive
            raise AqlEmitError(f"generated invalid collection bind name {name!r}")
        self._coll_bind_by_name[collection_name] = name
        self._bind_vars[f"@{name}"] = collection_name
        return f"@@{name}"

    def collection_bound_to(self, placeholder: str) -> str | None:
        """The collection or view a ``@@name`` placeholder from
        :meth:`bind_collection` stands for; ``None`` for anything else."""
        if not placeholder.startswith("@@"):
            return None
        value = self._bind_vars.get(placeholder[1:])
        return value if isinstance(value, str) else None

    # ------------------------------------------------------------------
    # Clause emission
    # ------------------------------------------------------------------
    def for_(self, alias: str, collection: str) -> AqlQueryBuilder:
        """Emit ``FOR <alias> IN <collection>``.

        The collection is registered as a ``@@coll`` bind variable so
        the collection name never gets concatenated into the query
        string directly.
        """
        if not _AQL_IDENT_RE.match(alias):
            raise ValueError(f"invalid FOR alias: {alias!r}")
        coll_ref = self.bind_collection(collection)
        self._body_clauses.append(_Clause(_ClauseKind.FOR, f"FOR {alias} IN {coll_ref}"))
        self._scanned_aliases.append(alias)
        return self

    def for_source(
        self,
        alias: str,
        source_bind: str,
        *,
        search: str | None = None,
        options: str | None = None,
    ) -> AqlQueryBuilder:
        """Emit ``FOR <alias> IN @@<source> [SEARCH …] [OPTIONS …]``.

        For a loop a registered predicate shapes
        (:mod:`arango_sparql.translate.predicates`): *source_bind* is an
        ``@@`` placeholder from :meth:`bind_collection` (a view or a
        collection); *search* and *options* reference only bind parameters.
        """
        if not _AQL_IDENT_RE.match(alias):
            raise ValueError(f"invalid FOR alias: {alias!r}")
        if not source_bind.startswith("@@"):
            raise ValueError(f"expected a collection bind placeholder (@@name), got: {source_bind!r}")
        text = f"FOR {alias} IN {source_bind}"
        if search is not None:
            text += f" SEARCH {search}"
        if options is not None:
            text += f" OPTIONS {options}"
        self._body_clauses.append(_Clause(_ClauseKind.FOR, text))
        self._scanned_aliases.append(alias)
        return self

    def split_scan_on_value(
        self,
        alias: str,
        value: str,
        match: Callable[[str], str],
        *,
        attribute: bool = False,
        structural_fields: frozenset[str] = frozenset(),
    ) -> bool:
        """Join the scan ``FOR <alias> IN @@coll`` to *value*, which can be null.

        An unbound variable is compatible with any value (SPARQL 1.1 §18.3),
        so where *value* is null every document joins, and where it is not,
        only those passing ``match(<doc alias>)``. Written as one FILTER,
        ``(value == null || match)``, the ``OR`` hides the match from the
        optimizer and every row scans the collection, bound or not (review
        of #196: 0.07 s became 4.8 s at 4,000 documents). Instead the scan
        becomes two sub-queries, each written so ArangoDB plans it on its
        own: an index lookup that runs only where *value* is bound, and a
        scan that runs only where it is null (the loop-invariant guard is
        evaluated before the loop)::

            FOR <alias> IN UNION(
              (FOR hit IN @@coll FILTER value != null && match(hit) RETURN hit),
              (FOR any IN @@coll FILTER value == null RETURN any))

        (one clause per line, as :meth:`for_union` writes its arms).

        Returns ``False``, changing nothing, when *alias* is not a plain
        collection scan of this builder (a traversal vertex, a union row,
        a view search, a sharded family), or when *value* reads a variable
        this builder defines after that scan, which the scan could not see
        (an attribute joined to a value computed from the same document,
        #226): the caller then filters instead.
        """
        pattern = re.compile(rf"FOR {re.escape(alias)} IN (@@\w+)")
        for index, clause in enumerate(self._body_clauses):
            if clause.kind != _ClauseKind.FOR:
                continue
            found = pattern.fullmatch(clause.text)
            if found is None:
                continue
            if self._defined_after(index, value) or re.search(rf"(?<![@.\w]){re.escape(alias)}\b", value):
                # The value reads a variable defined after the scan, or the
                # scanned document itself (``doc1.email`` joined to doc1's
                # own attribute: ERR 1203 on the split; recheck of #236).
                return False
            if self._anchored_after(index, alias, attribute=attribute, structural_fields=structural_fields):
                return False
            collection = found.group(1)
            hit = self.fresh_alias()
            free = self.fresh_alias()
            if attribute:
                # The null test before the FOR: written in one FILTER with the
                # match, ArangoDB planned the attribute's index lookup on
                # ``attr == null`` for a null value, which every document
                # lacking the attribute satisfies (11 s against 2.5 s; recheck
                # of #236). Here a null value never enters the lookup.
                hit_arm = (
                    f"FILTER {value} != null\nFOR {hit} IN {collection}\nFILTER {match(hit)}\nRETURN {hit}"
                )
            else:
                hit_arm = f"FOR {hit} IN {collection}\nFILTER ({value} != null && {match(hit)})\nRETURN {hit}"
            arms = [hit_arm, f"FOR {free} IN {collection}\nFILTER {value} == null\nRETURN {free}"]
            self._body_clauses[index] = _Clause(_ClauseKind.FOR, _union_clause(alias, arms, "UNION"))
            return True
        return False

    def _anchored_after(
        self,
        index: int,
        alias: str,
        *,
        attribute: bool = False,
        structural_fields: frozenset[str] = frozenset(),
    ) -> bool:
        """Whether a FILTER after clause *index* already pins *alias* by an
        equality its index can serve: its IRI (``alias._uri == …``), and for
        an attribute split a plain ``FILTER alias.<field> == <value>`` on a
        data field. That lookup is kept as it is, which a split around the
        scan would lose (0.05 s became 0.20 s for ``_uri``, 0.01 s became
        0.28 s for an attribute; rechecks of #236). The mapping's graph,
        tenant and type fields (*structural_fields*) narrow the scan but are
        not such a lookup, and an ``OR`` (a compatible join, an LPG label
        test) is no pin: counted, they turned the split off and left one
        FILTER that scans per row."""
        iri = re.compile(rf"(?<![@.\w]){re.escape(alias)}\._(?:uri|id) == ")
        plain = re.compile(rf"FILTER {re.escape(alias)}\.(`[^`]+`|\w+) == (@\w+|[A-Za-z_]\w*(?:\.\w+)*)")
        for clause in self._body_clauses[index + 1 :]:
            if clause.kind != _ClauseKind.FILTER:
                continue
            if iri.search(clause.text):
                return True
            found = plain.fullmatch(clause.text) if attribute else None
            if found and found.group(1).strip("`") not in structural_fields:
                return True
        return False

    def _defined_after(self, index: int, expression: str) -> bool:
        """Whether *expression* reads a variable that a ``FOR`` or ``LET`` of
        this builder after clause *index* defines."""
        names = set(re.findall(r"(?<![@.\w])([A-Za-z_]\w*)", expression))
        for clause in self._body_clauses[index + 1 :]:
            defined = re.match(r"(?:FOR|LET) ([A-Za-z_]\w*)(?:, ([A-Za-z_]\w*))?", clause.text)
            if defined and names & {name for name in defined.groups() if name}:
                return True
        return False

    def sort_here(self, expression: str, *, descending: bool) -> AqlQueryBuilder:
        """Emit ``SORT <expression>`` at this point of the body, unlike
        :meth:`sort`, which collects the query's final SORT."""
        self._body_clauses.append(
            _Clause(_ClauseKind.SORT, f"SORT {expression}{' DESC' if descending else ''}")
        )
        return self

    def limit_here(self, count_bind: str) -> AqlQueryBuilder:
        """Emit ``LIMIT <count>`` at this point of the body; *count_bind* is a
        value bind placeholder."""
        if not count_bind.startswith("@") or count_bind.startswith("@@"):
            raise ValueError(f"expected a value bind placeholder (@name), got: {count_bind!r}")
        self._body_clauses.append(_Clause(_ClauseKind.LIMIT, f"LIMIT {count_bind}"))
        return self

    def scanned_aliases(self) -> tuple[str, ...]:
        """Aliases of the documents this builder's own body scans.

        Each one is a document in every row the body produces, never null:
        it is bound by a top-level ``FOR`` over a collection (or a shard
        family), and every subquery — OPTIONAL, MINUS / EXISTS, sub-select,
        UNION arm — is built in a child builder (:meth:`create_child`), so
        its scans are not listed here. ``COUNT`` relies on this to know when
        counting rows equals counting bound values (issue #46).
        """
        return tuple(self._scanned_aliases)

    def outermost_scan(self) -> str | None:
        """Alias of the document the whole query's first loop scans, the one
        loop that runs once; ``None`` in a subquery, or where the query starts
        with another kind of loop (a traversal, ``VALUES`` rows, a union, a
        search)."""
        if self._is_child or not self._scanned_aliases:
            return None
        alias = self._scanned_aliases[0]
        first = next(clause for clause in self._body_clauses if clause.kind == _ClauseKind.FOR)
        return alias if re.fullmatch(rf"FOR {alias} IN @@\w+", first.text) else None

    def declare_traversal_vertices(
        self,
        collections: Iterable[str],
        reach: Mapping[str, tuple[tuple[str, ...] | None, tuple[str, ...] | None]] | None = None,
    ) -> AqlQueryBuilder:
        """Record the vertex collections a traversal of this query may reach.

        *reach* maps an edge collection to the collections its edges'
        ``_from`` and ``_to`` ends are stored in
        (:meth:`SchemaResolver.traversal_reach`); *collections* is every
        document collection of the mapping, used for an end *reach* leaves
        open (``None``) and for an edge collection it does not list. A walk
        (:meth:`for_traversal` other than ``ANY``, :meth:`for_reachable`)
        names the collections at the end it walks to in the leading
        ``WITH``; a query that walks no edge is unchanged. Children spawned
        afterwards inherit both.
        """
        names = tuple(collections)
        ends = dict(reach or {})
        for name in (*names, *(n for pair in ends.values() for end in pair for n in end or ())):
            if not isinstance(name, str) or not name:
                raise ValueError(f"invalid vertex collection name: {name!r}")
        self._traversal_vertices = tuple(dict.fromkeys(names))
        self._traversal_reach = ends
        return self

    def _record_walk(self, edge_collection: str, direction: str) -> None:
        domain, range_ = self._traversal_reach.get(edge_collection, (None, None))
        if direction == "OUTBOUND":
            ends = [range_]
        elif direction == "INBOUND":
            ends = [domain]
        else:
            ends = [domain, range_]
        for end in ends:
            for name in self._traversal_vertices if end is None else end:
                if name not in self._reached:
                    self._reached.append(name)

    def for_traversal(
        self,
        vertex_alias: str,
        edge_alias: str,
        start_alias: str,
        edge_collection: str,
        *,
        direction: str = "OUTBOUND",
    ) -> AqlQueryBuilder:
        """Emit ``FOR <vertex>, <edge> IN <DIRECTION> <start> @@<edgeColl>``.

        The 1..1 single-step traversal pattern AQL prefers for
        SPARQL-style "follow one edge per triple" walks. ``start_alias``
        is the AQL identifier of the FOR-loop alias whose document is
        the traversal source — typically the subject of the SPARQL
        triple. ``vertex_alias`` and ``edge_alias`` are minted by the
        caller via :meth:`fresh_alias` so they're guaranteed unique.

        ``direction`` is one of ``OUTBOUND`` / ``INBOUND`` / ``ANY``
        (``ANY`` is emitted as an edge lookup, not a traversal: see below);
        the SPARQL→AQL visitor uses ``OUTBOUND`` for plain
        ``?s :rel ?o`` triples and would route ``INBOUND`` for inverse
        property paths once those land. We validate the literal here so
        a typo can never silently degrade traversal semantics — an
        invalid direction produces an empty result set in AQL with no
        error.
        """
        if not _AQL_IDENT_RE.match(vertex_alias):
            raise ValueError(f"invalid traversal vertex alias: {vertex_alias!r}")
        if not _AQL_IDENT_RE.match(edge_alias):
            raise ValueError(f"invalid traversal edge alias: {edge_alias!r}")
        if not _AQL_IDENT_RE.match(start_alias):
            raise ValueError(f"invalid traversal start alias: {start_alias!r}")
        if direction not in ("OUTBOUND", "INBOUND", "ANY"):
            raise ValueError(f"invalid traversal direction: {direction!r}")
        coll_ref = self.bind_collection(edge_collection)
        if direction == "ANY":
            # An owl:SymmetricProperty: each stored edge is one pair, read in
            # both directions. ArangoDB's ``ANY`` reaches a self-loop once per
            # direction, so ``a :knows a`` came back twice (#121). Read each
            # edge touching the start once instead: the edge index answers
            # ``_from == id || _to == id`` as one lookup per end, with no
            # duplicates. A UNION of an OUTBOUND and an INBOUND walk did the
            # same but held each step's rows in memory, which on a path of
            # several steps ran LDBC IC1/IC6 out of their memory limit.
            start_id = f"{start_alias}._id"
            self._body_clauses.append(_Clause(_ClauseKind.FOR, f"FOR {edge_alias} IN {coll_ref}"))
            self.filter_raw(f"{edge_alias}._from == {start_id} || {edge_alias}._to == {start_id}")
            self.let(
                vertex_alias,
                f"DOCUMENT({edge_alias}._from == {start_id} ? {edge_alias}._to : {edge_alias}._from)",
            )
            return self
        self._body_clauses.append(
            _Clause(
                _ClauseKind.FOR,
                f"FOR {vertex_alias}, {edge_alias} IN {direction} {start_alias} {coll_ref}",
            )
        )
        self._record_walk(edge_collection, direction)
        return self

    def for_reachable(
        self,
        vertex_alias: str,
        edge_alias: str,
        start_alias: str,
        edge_collection: str,
        *,
        direction: str,
        min_depth: int,
        max_depth: str,
        order: str,
        unique_vertices: str,
        prune: str | None = None,
    ) -> AqlQueryBuilder:
        """Emit a breadth-first walk that reaches each vertex once::

            FOR <v>, <e> IN <min>..<max> <DIRECTION> <start> @@<edgeColl>
              [PRUNE <prune>] OPTIONS { order: <order>, uniqueVertices: <unique> }

        For ``:p+`` / ``:p*`` over an edge collection
        (:func:`arango_sparql.translate.paths._emit_edge_closure_arm`):
        *order* and *unique_vertices* are the bind placeholders of ``"bfs"``
        and ``"global"``, *max_depth* the placeholder of the depth bound (AQL
        takes only a constant there), and *prune* an expression of *vertex_alias*
        and *edge_alias* whose placeholders the caller bound. ``ANY`` is a
        real traversal here, unlike :meth:`for_traversal`: each vertex is
        reached once, so a self-loop's two directions cannot repeat it.
        """
        for name, alias in (("vertex", vertex_alias), ("edge", edge_alias), ("start", start_alias)):
            if not _AQL_IDENT_RE.match(alias):
                raise ValueError(f"invalid traversal {name} alias: {alias!r}")
        if direction not in ("OUTBOUND", "INBOUND", "ANY"):
            raise ValueError(f"invalid traversal direction: {direction!r}")
        if isinstance(min_depth, bool) or not isinstance(min_depth, int) or min_depth < 0:
            raise ValueError(f"traversal min depth must be a non-negative int, got {min_depth!r}")
        for name, placeholder in (
            ("max depth", max_depth),
            ("order", order),
            ("uniqueVertices", unique_vertices),
        ):
            if not placeholder.startswith("@") or placeholder.startswith("@@"):
                raise ValueError(
                    f"traversal {name} must be a value bind placeholder (@name), got {placeholder!r}"
                )
        coll_ref = self.bind_collection(edge_collection)
        text = f"FOR {vertex_alias}, {edge_alias} IN {min_depth}..{max_depth} {direction} {start_alias} {coll_ref}"
        if prune is not None:
            text += f" PRUNE {prune}"
        text += f" OPTIONS {{ order: {order}, uniqueVertices: {unique_vertices} }}"
        self._body_clauses.append(_Clause(_ClauseKind.FOR, text))
        self._record_walk(edge_collection, direction)
        return self

    def for_sharded(
        self,
        alias: str,
        shard_collections: tuple[str, ...] | list[str],
    ) -> AqlQueryBuilder:
        """Emit a sharded FOR — a UNION_DISTINCT over per-shard scans.

        Renders as::

            FOR <alias> IN UNION_DISTINCT(
              (FOR <inner1> IN @@<shard1> RETURN <inner1>),
              (FOR <inner2> IN @@<shard2> RETURN <inner2>),
              ...
            )

        Downstream ``FILTER`` / ``RETURN`` clauses reference ``alias``
        (the union row) the same way they would a plain FOR — every
        per-shard ``inner_k`` is a private alias confined to its
        sub-scan. This is the PRD §6.5.3 cross-shard broadcast: the
        cluster optimiser sees one row stream over the union of all
        family members.

        The ``@@coll`` bind names are minted via
        :meth:`bind_collection` so two triples that target the same
        family share the same bind variables (one ``@@c<n>_<name>``
        per shard, regardless of how many triples touch it). Each
        member collection is also recorded for the leading ``WITH``
        clause :meth:`finalize` prepends — ArangoDB cluster mode
        requires the optimiser to know about every collection the
        query reads at parse time, not at execution.

        ``shard_collections`` must be non-empty and contain unique
        members; the resolver guarantees both of these invariants in
        :meth:`SchemaResolver.__post_init__`, but we re-assert here
        so a hand-rolled call site can't slip through.
        """

        if not _AQL_IDENT_RE.match(alias):
            raise ValueError(f"invalid FOR alias: {alias!r}")
        if not shard_collections:
            raise AqlEmitError("for_sharded requires at least one member collection")
        members = list(shard_collections)
        if len(set(members)) != len(members):
            raise AqlEmitError(f"for_sharded members must be unique, got {members!r}")
        sub_scans: list[str] = []
        for member in members:
            inner = self.fresh_alias()
            coll_ref = self.bind_collection(member)
            sub_scans.append(f"(FOR {inner} IN {coll_ref} RETURN {inner})")
            if member not in self._with_collections:
                self._with_collections.append(member)
        # Indent the inner scans for readability — the AQL planner is
        # whitespace-agnostic, but a multi-shard family is one of the
        # rare clauses that genuinely benefits from line breaks in
        # the rendered query (the operator reading EXPLAIN output
        # should be able to spot each shard at a glance).
        body = ",\n  ".join(sub_scans)
        clause = f"FOR {alias} IN UNION_DISTINCT(\n  {body}\n)"
        self._body_clauses.append(_Clause(_ClauseKind.FOR, clause))
        self._scanned_aliases.append(alias)
        return self

    def filter_eq(self, lhs: str, rhs_bind_placeholder: str) -> AqlQueryBuilder:
        """Emit ``FILTER <lhs> == <bind>``.

        ``lhs`` is a builder-emitted attribute path (e.g. ``doc1.name``);
        ``rhs_bind_placeholder`` must be the result of a prior
        :meth:`bind` call (i.e. ``@_pN``).
        """
        if not rhs_bind_placeholder.startswith("@"):
            raise AqlEmitError(f"filter_eq RHS must be a bind placeholder, got {rhs_bind_placeholder!r}")
        self._body_clauses.append(_Clause(_ClauseKind.FILTER, f"FILTER {lhs} == {rhs_bind_placeholder}"))
        return self

    def collect(
        self,
        *,
        keys: list[tuple[str, str]] | None = None,
        aggregates: list[tuple[str, str]] | None = None,
        count_into: str | None = None,
    ) -> AqlQueryBuilder:
        """Emit a ``COLLECT`` clause.

        Three idiomatic AQL forms:

        * ``COLLECT k1 = e1, k2 = e2``                  (group only)
        * ``COLLECT [k1 = e1] WITH COUNT INTO c``        (count shorthand)
        * ``COLLECT [k1 = e1] AGGREGATE a = f(e), …``    (full form)

        ``keys`` is the GROUP BY key list — pairs of ``(alias,
        expression)`` — emitted in declaration order. ``aggregates``
        likewise pairs ``(alias, "<AGG>(<expr>)")``. Pass ``count_into``
        for the ``WITH COUNT INTO`` shorthand (only valid when
        ``aggregates`` is empty); pass ``aggregates`` for the full form
        (which can also include ``COUNT``).

        Validation:
        * a query may have at most one ``COLLECT`` (AQL also forbids
          multiples without a sub-query wrapper).
        * post-COLLECT, every prior FOR alias is out of scope — callers
          that emit FILTER / LET / SORT / RETURN after a COLLECT must
          reference only the COLLECT's own output aliases.

        Mirrors the legacy ``aql-query-builder.js#collect`` shape that
        the SPARQL ``AggregateJoin`` visitor needs.
        """
        if any(c.kind == _ClauseKind.COLLECT for c in self._body_clauses):
            raise AqlEmitError("COLLECT already emitted; only one per query")
        if count_into is not None and aggregates:
            raise AqlEmitError("COLLECT cannot combine WITH COUNT INTO and AGGREGATE in the same clause")
        keys = keys or []
        aggregates = aggregates or []
        for alias, _ in keys:
            if not _AQL_IDENT_RE.match(alias):
                raise ValueError(f"invalid COLLECT key alias: {alias!r}")
        for alias, _ in aggregates:
            if not _AQL_IDENT_RE.match(alias):
                raise ValueError(f"invalid COLLECT aggregate alias: {alias!r}")
        if count_into is not None and not _AQL_IDENT_RE.match(count_into):
            raise ValueError(f"invalid COLLECT count_into alias: {count_into!r}")
        parts: list[str] = ["COLLECT"]
        if keys:
            parts.append(", ".join(f"{a} = {e}" for a, e in keys))
        if count_into is not None:
            parts.append(f"WITH COUNT INTO {count_into}")
        elif aggregates:
            parts.append("AGGREGATE " + ", ".join(f"{a} = {expr}" for a, expr in aggregates))
        self._body_clauses.append(_Clause(_ClauseKind.COLLECT, " ".join(parts)))
        return self

    def let(self, alias: str, expression: str) -> AqlQueryBuilder:
        """Emit ``LET <alias> = <expression>``.

        Used by ``visit_Extend`` (BIND) to introduce a SPARQL-bound
        variable as a first-class AQL identifier so subsequent FILTER /
        SORT / RETURN clauses can refer to it by name. Mirrors the
        legacy ``aql-query-builder.js#let``.

        ``expression`` is intentionally raw — callers must pre-bind any
        literals it references via :meth:`bind` before calling.
        """
        if not _AQL_IDENT_RE.match(alias):
            raise ValueError(f"invalid LET alias: {alias!r}")
        self._body_clauses.append(_Clause(_ClauseKind.LET, f"LET {alias} = {expression}"))
        return self

    def filter_raw(self, expression: str) -> AqlQueryBuilder:
        """Emit a raw ``FILTER <expression>``.

        Reserved for visitor methods that compose multi-operand filter
        expressions (FILTER NOT EXISTS, regex, complex boolean trees).
        Callers are responsible for binding every literal that appears
        in *expression* via :meth:`bind` first.
        """
        self._body_clauses.append(_Clause(_ClauseKind.FILTER, f"FILTER {expression}"))
        return self

    def merge_last_filters(self) -> AqlQueryBuilder:
        """Join the run of ``FILTER`` clauses the body ends with into one.

        The answer is the same. ArangoDB serves a vector ``SORT`` from its
        index with at most one ``FILTER`` between the loop and the ``SORT``,
        and fails the query (ERR 1554) with two.
        """
        start = len(self._body_clauses)
        while start and self._body_clauses[start - 1].kind == _ClauseKind.FILTER:
            start -= 1
        tests = [clause.text.removeprefix("FILTER ") for clause in self._body_clauses[start:]]
        if len(tests) > 1:
            joined = " && ".join(f"({test})" for test in tests)
            self._body_clauses[start:] = [_Clause(_ClauseKind.FILTER, f"FILTER {joined}")]
        return self

    def attribute_exists(self, alias: str, path: tuple[str, ...]) -> str:
        """Return the AQL test that the value at *path* is a triple of *alias*.

        A stored ``null`` is no triple, like a missing attribute (the direct
        mapping makes none for a NULL), so the test is ``!= null``. ``HAS()``
        would admit it: ``FILTER(?age < 1)`` then kept a null age, because AQL
        orders null below every number. AQL reads null through a missing or
        non-object level, so a nested path needs no test per level (issue #72)::

            ("name",)            -> doc.name != null
            ("address", "city")  -> VALUE(doc, @path) != null
            ("address.city",)    -> VALUE(doc, @path) != null

        A nested path or a name holding a dot goes through ``VALUE()``, which
        keeps the segments apart. ArangoDB's ``remove-redundant-calculations``
        rule (seen on 3.12.10) takes ``doc.address.city != null`` and
        ``doc.`address.city` != null`` for one expression and drops the second.
        """
        value = attribute_path_ref(alias, path)
        if len(path) > 1 or "." in path[0]:
            value = f"VALUE({alias}, {self.bind(list(path), hint='path')})"
        return f"{value} != null"

    def create_child(self) -> AqlQueryBuilder:
        """Spawn a child builder seeded with this builder's counter state.

        Used for sub-SELECT emission (PRD §6.6 ToMultiSet row): the
        child accumulates the inner query's clauses + binds + return
        independently, then :meth:`absorb_child` merges the binds back
        and advances this builder's counters past the child's.

        Why counter seeding matters: bind-variable names
        (``_p<N>``), document aliases (``doc<N>``), and collection
        binds (``c<N>_<coll>``) all use a per-builder counter. If
        the child started at 1, its first bind would be ``_p1`` —
        but the parent's ``_p1`` is already taken. Seeding the
        child's counters with the parent's CURRENT values
        guarantees disjoint names, so the merge is safe and the
        AQL bind-vars dict never has a collision.

        Per-builder state that's *not* shared:

        * ``_coll_bind_by_name`` — the parent's cache of "this
          collection is already bound under this name". Sharing
          would let the child reuse parent's name and elide its
          own ``@@c<N>_<coll>``, which is a minor efficiency
          improvement but introduces a subtle invariant
          (parent's coll cache leaks into child's bind dict
          when the child wins a race). Easier to leave each
          builder with its own cache; ArangoDB collapses two
          binds to the same collection name into a single
          collection lock at execution time, so the only cost
          is one extra entry in the bind-vars dict.
        * ``_root_lets`` — LETs for the top of the whole query
          (:meth:`let_root`); :meth:`absorb_child` moves them up, and
          only the root (``_is_child`` false) renders them.
        * ``_body_clauses`` / ``_sort_keys`` / ``_limit_clause`` /
          ``_return_clause`` — the child's clauses live in the
          child's own ``finalize()`` output, not in the parent's
          assembled body. That's the whole point of spawning a
          child.
        """
        child = AqlQueryBuilder()
        child._is_child = True
        child._bind_counter = self._bind_counter
        child._alias_counter = self._alias_counter
        child._coll_counter = self._coll_counter
        child._traversal_vertices = self._traversal_vertices
        child._traversal_reach = self._traversal_reach
        return child

    def absorb_child(self, child: AqlQueryBuilder) -> str:
        """Merge *child*'s bind-vars into this builder and return the
        child's finalized AQL string.

        Counters are advanced to the child's final state so any
        further parent-side mints don't repeat names the child used.
        Bind-name collisions are treated as a hard error — they can
        only happen if the caller didn't use :meth:`create_child`
        to seed the child, or if some downstream code reset a
        counter behind the builder's back. The defensive check is
        cheap (a dict ``in`` per child bind) and the bug it catches
        is silent corruption of the bind-vars dict (last-write-wins
        with no warning), which is worth catching loudly.
        """
        inner_aql, child_binds = child.finalize()
        # Root LETs travel with the child's binds: a child that is discarded
        # (a UNION arm's first pass, a probe tried and dropped) is never
        # absorbed, so neither its binds nor its root LETs reach the query.
        self._root_lets.extend(child._root_lets)
        child._root_lets = []  # absorbing the same child again adds none twice
        for name, value in child_binds.items():
            existing = self._bind_vars.get(name, _MISSING)
            if existing is _MISSING:
                self._bind_vars[name] = value
                continue
            if existing != value:
                raise AqlEmitError(
                    f"bind-var name collision while absorbing child "
                    f"sub-query builder: {name!r} = {existing!r} "
                    f"(parent) vs {value!r} (child). Counter seeding "
                    f"broke — make sure create_child() was used to "
                    f"spawn the child builder."
                )
        # Never backwards: the parent can mint while a child is open (the
        # tenant guard of an edge OPTIONAL's subquery binds into the parent),
        # and taking the child's lower counter then let a later child reuse
        # a parent name (`_pN_tenant_colls`, review of #214). A parent and an
        # open child minting the same number with the same hint is still
        # possible in principle; the collision check above refuses it loudly.
        self._bind_counter = max(self._bind_counter, child._bind_counter)
        self._alias_counter = max(self._alias_counter, child._alias_counter)
        self._coll_counter = max(self._coll_counter, child._coll_counter)
        # WITH is legal only as the first clause of the whole query (ERR 1501
        # inside a subquery, #231): a child names its collections here, and
        # the root's finalize() writes them.
        for name in child._with_collections:
            if name not in self._with_collections:
                self._with_collections.append(name)
        for name in child._reached:
            if name not in self._reached:
                self._reached.append(name)
        return inner_aql

    def for_union(
        self,
        row_alias: str,
        arm_aqls: list[str],
        *,
        distinct: bool = False,
        scans_documents: bool = False,
    ) -> AqlQueryBuilder:
        """Emit ``FOR <row_alias> IN UNION[|_DISTINCT]((<arm1>), …)``.

        Used by :mod:`arango_sparql.translate.union_paths` for SPARQL
        ``UNION`` (multiset — ``distinct=False``) and for property-path
        ``AlternativePath`` / ``MulPath`` expansions (set — ``distinct=True``).
        Each arm is a complete AQL block (its own FOR / FILTER / SORT /
        LIMIT / RETURN) that the union helper produced via a child
        builder; wrapping each in ``(...)`` makes it an expression
        that evaluates to a list, which is what AQL's ``UNION`` /
        ``UNION_DISTINCT`` consume.

        Why the ``distinct`` switch:

        * SPARQL 1.1 §18.5 defines pattern ``UNION`` over multisets —
          duplicate solutions are preserved. ``UNION_DISTINCT`` would
          collapse them.
        * SPARQL 1.1 §9 / §18.4 property paths evaluate to **sets of
          nodes** (ALP); a path of length two that matches several
          walks must contribute each endpoint only once. MulPath /
          AlternativePath therefore pass ``distinct=True``.

        ``scans_documents`` says every arm returns whole documents, never
        null — a subject read from several collections (plan D9) — so
        ``row_alias`` counts as a scanned document (:meth:`scanned_aliases`).

        Indentation is two spaces per arm line for EXPLAIN-output
        readability, matching :meth:`for_subquery`.
        """
        if not _AQL_IDENT_RE.match(row_alias):
            raise ValueError(f"invalid FOR alias: {row_alias!r}")
        # One arm de-duplicated is a set (a ``:p+`` walked as a traversal,
        # :mod:`arango_sparql.translate.paths`): paired with ``[]``.
        minimum = 1 if distinct else 2
        if len(arm_aqls) < minimum:
            raise AqlEmitError(f"for_union requires at least {minimum} arm(s), got {len(arm_aqls)}")
        for i, arm in enumerate(arm_aqls):
            if not arm or not arm.strip():
                raise AqlEmitError(
                    f"for_union arm {i} is empty; every UNION arm must be a non-empty AQL block"
                )
        op = "UNION_DISTINCT" if distinct else "UNION"
        self._body_clauses.append(_Clause(_ClauseKind.FOR, _union_clause(row_alias, arm_aqls, op)))
        if scans_documents:
            self._scanned_aliases.append(row_alias)
        return self

    def let_union(self, alias: str, arm_aqls: list[str], *, distinct: bool) -> AqlQueryBuilder:
        """Emit ``LET <alias> = UNION[|_DISTINCT]((<arm1>), …)``.

        The :meth:`for_union` arms bound to a list instead of iterated, for a
        caller that reads the rows twice: the property-path depth guard
        (:mod:`arango_sparql.translate.paths`) compares them with the next
        repetition's rows before iterating them. One arm is allowed (it is
        paired with ``[]``, as AQL's ``UNION`` needs two arrays).
        """
        if not _AQL_IDENT_RE.match(alias):
            raise ValueError(f"invalid LET alias: {alias!r}")
        if not arm_aqls:
            raise AqlEmitError("let_union requires at least 1 arm")
        for i, arm in enumerate(arm_aqls):
            if not arm or not arm.strip():
                raise AqlEmitError(
                    f"let_union arm {i} is empty; every UNION arm must be a non-empty AQL block"
                )
        op = "UNION_DISTINCT" if distinct else "UNION"
        self._body_clauses.append(
            _Clause(_ClauseKind.LET, f"LET {alias} = {_union_expression(arm_aqls, op)}")
        )
        return self

    def has_for_clause(self) -> bool:
        """``True`` iff at least one FOR clause has been emitted into
        the current body.

        Used by :meth:`AlgebraVisitor.visit_BGP` to decide whether
        an empty BGP needs to open a degenerate one-row FOR
        (SPARQL §18.5 says the empty BGP is join's identity, so
        if a sibling pattern already opened a FOR the empty BGP
        is a no-op; only when the empty BGP is the WHOLE pattern
        do we need to manufacture a scope opener).
        """
        return any(c.kind == _ClauseKind.FOR for c in self._body_clauses)

    def for_inline(
        self,
        row_alias: str,
        inline_expr: str,
    ) -> AqlQueryBuilder:
        """Emit ``FOR <row_alias> IN <inline_expr>``.

        Used by :meth:`AlgebraVisitor.visit_BGP` to honour SPARQL's
        empty-BGP semantic (a single empty solution mapping) by
        opening a degenerate one-row FOR over a constant list
        like ``[1]``. The row alias is never referenced
        downstream — it's purely a scope opener so subsequent
        Extend / Filter / Project clauses have a FOR to attach
        to, satisfying AQL's "every body clause needs an
        enclosing FOR" invariant.

        Unlike :meth:`for_values` (which binds a list-of-objects
        via ``@<name>`` parameter), this method splices the AQL
        expression directly — so the caller is responsible for
        constructing a literal AQL value that's safe to inline.
        The single intended use is empty-BGP opening with the
        literal ``[1]``; do not use this for user-controlled
        data (the bind-vars path via :meth:`for_values` or
        :meth:`bind` is the safe one).
        """
        if not _AQL_IDENT_RE.match(row_alias):
            raise ValueError(f"invalid FOR alias: {row_alias!r}")
        if not inline_expr or not inline_expr.strip():
            raise AqlEmitError("for_inline requires a non-empty AQL expression")
        self._body_clauses.append(
            _Clause(
                _ClauseKind.FOR,
                f"FOR {row_alias} IN {inline_expr}",
            )
        )
        return self

    def let_root(self, alias: str, expression: str) -> AqlQueryBuilder:
        """Emit ``LET <alias> = <expression>`` at the top of the whole query.

        For a value that reads nothing of any enclosing scope: computed once
        per query even when emitted inside a subquery (an OPTIONAL body, an
        EXISTS probe, a UNION arm), where :meth:`let_first` would recompute
        it once per outer row (#234). The LET waits in this builder until
        :meth:`absorb_child` hands it to the parent; the root renders it
        first. *expression* may use bind variables minted in this builder
        or its children, which reach the root the same way.
        """
        if not _AQL_IDENT_RE.match(alias):
            raise ValueError(f"invalid LET alias: {alias!r}")
        self._root_lets.append(_Clause(_ClauseKind.LET, f"LET {alias} = {expression}"))
        return self

    def let_first(self, alias: str, expression: str) -> AqlQueryBuilder:
        """Emit ``LET <alias> = <expression>`` before every clause.

        For a value that does not depend on any loop: ArangoDB's
        ``sort-in-values`` rule pre-sorts an ``IN`` list only when the
        list is a variable computed outside the loops that test it
        (see :func:`arango_sparql.translate.subselect._emit_semi_join`).
        """
        if not _AQL_IDENT_RE.match(alias):
            raise ValueError(f"invalid LET alias: {alias!r}")
        self._body_clauses.insert(0, _Clause(_ClauseKind.LET, f"LET {alias} = {expression}"))
        return self

    def open_one_row_scope_first(self, row_alias: str) -> AqlQueryBuilder:
        """Put ``FOR <row_alias> IN [1]`` before every clause, if there is no FOR.

        A sub-query body whose patterns only read an outer document (a
        UNION arm ``{ ?s :p ?o }`` with ``?s`` bound outside: ``FILTER
        doc1.p != null`` and ``doc1.p``) opens no FOR of its own. The
        one-row scope goes first so those FILTERs sit inside it.
        """
        if self.has_for_clause():
            return self
        if not _AQL_IDENT_RE.match(row_alias):
            raise ValueError(f"invalid FOR alias: {row_alias!r}")
        self._body_clauses.insert(0, _Clause(_ClauseKind.FOR, f"FOR {row_alias} IN [1]"))
        return self

    def for_values(self, row_alias: str, values_bind: str) -> AqlQueryBuilder:
        """Emit ``FOR <row_alias> IN <values_bind>`` for SPARQL VALUES.

        ``values_bind`` is the ``@<name>`` placeholder returned by
        :meth:`bind` when the visitor binds a Python list-of-dicts
        representing the VALUES rows. Mirrors :meth:`for_` but the
        source is a bind variable holding a list, not a collection.

        Used by :meth:`AlgebraVisitor.visit_ToMultiSet` when the
        inner pattern is rdflib's ``values`` algebra node (inline
        binding data — SPARQL 1.1 §10.2). The list rows already
        carry per-variable values as Python primitives (via
        :func:`_term_to_python`), so the FOR-loop alias's dotted
        access (``row.<var>``) yields a value with the correct
        Python type without any AQL-side coercion.
        """
        if not _AQL_IDENT_RE.match(row_alias):
            raise ValueError(f"invalid FOR alias: {row_alias!r}")
        if not values_bind.startswith("@") or values_bind.startswith("@@"):
            raise ValueError(f"expected a value bind placeholder (@name), got: {values_bind!r}")
        self._body_clauses.append(_Clause(_ClauseKind.FOR, f"FOR {row_alias} IN {values_bind}"))
        return self

    def for_subquery(self, row_alias: str, inner_aql: str) -> AqlQueryBuilder:
        """Emit ``FOR <row_alias> IN (<indented inner AQL>)``.

        Used by :meth:`AlgebraVisitor.visit_ToMultiSet` for SPARQL
        sub-SELECTs. The inner AQL block is rendered exactly as the
        child builder finalized it (its own FOR / FILTER / SORT /
        LIMIT / RETURN), wrapped in parentheses so ArangoDB treats
        the result as a list expression the outer FOR can iterate.

        Indentation is two spaces per line — purely cosmetic, but
        it makes the AQL readable when emitted into EXPLAIN output
        or written to a log. The bind-vars dict is unaffected
        (binds were merged in :meth:`absorb_child`).
        """
        if not _AQL_IDENT_RE.match(row_alias):
            raise ValueError(f"invalid FOR alias: {row_alias!r}")
        if not inner_aql or not inner_aql.strip():
            raise AqlEmitError("for_subquery requires a non-empty inner AQL block")
        indented = indent_aql(inner_aql)
        self._body_clauses.append(
            _Clause(
                _ClauseKind.FOR,
                f"FOR {row_alias} IN (\n{indented}\n)",
            )
        )
        return self

    def for_attributes(
        self,
        key_alias: str,
        document_alias: str,
    ) -> AqlQueryBuilder:
        """Emit ``FOR <key_alias> IN ATTRIBUTES(<document_alias>, true)``.

        The ``true`` second argument tells ATTRIBUTES to **skip the
        ArangoDB system attributes** (``_id``, ``_key``, ``_rev``,
        ``_from``, ``_to``) so we don't need a separate FILTER to
        exclude them. The visitor's variable-predicate dispatcher
        uses this to fan an unbound predicate variable out across
        every attribute of a document — the AQL analog of "every
        triple in the dataset whose subject is this document".

        Two visitor-side caveats live with this primitive (not
        enforced here — the caller decides):

        * ``_uri`` is **not** a system attribute — it's our own
          synthetic "subject IRI" column the schema-mapper writes.
          A caller that wants triple-like semantics ``RETURN {s, p, o}``
          should filter ``key NOT IN @sys_attrs`` to exclude it
          (otherwise we'd emit a triple whose predicate is ``"_uri"``).
        * Until per-class attribute→URI mapping lands, ``key`` is the
          raw attribute name (a string). SPARQL's ``?p`` is supposed
          to bind to an IRI; the harness counts translation as a
          pass regardless, but live-execution cross-validation
          against a W3C-conformant store will diverge for any query
          that depends on ``?p`` being an IRI. PRD §6.6 row tracks
          this carve-out.
        """
        if not _AQL_IDENT_RE.match(key_alias):
            raise ValueError(f"invalid FOR alias: {key_alias!r}")
        if not _AQL_IDENT_RE.match(document_alias):
            raise ValueError(f"invalid document alias: {document_alias!r}")
        self._body_clauses.append(
            _Clause(
                _ClauseKind.FOR,
                f"FOR {key_alias} IN ATTRIBUTES({document_alias}, true)",
            )
        )
        return self

    def sort(self, expression: str, *, descending: bool = False) -> AqlQueryBuilder:
        """Append one ORDER-BY key to the next ``SORT`` clause.

        Multiple consecutive ``sort()`` calls collapse into a single
        comma-separated AQL ``SORT a DESC, b ASC`` statement (the
        idiomatic form, matching the legacy
        ``aql-query-builder.js#sort`` behavior). Two separate ``SORT``
        clauses would also be valid AQL but they read as if the second
        re-sorts the first's output, so we prefer the canonical join.
        """
        direction = "DESC" if descending else "ASC"
        self._sort_keys.append(f"{expression} {direction}")
        return self

    def limit(self, count: int, *, offset: int = 0) -> AqlQueryBuilder:
        if not isinstance(count, int) or count < 0:
            raise ValueError(f"LIMIT count must be a non-negative int, got {count!r}")
        if not isinstance(offset, int) or offset < 0:
            raise ValueError(f"LIMIT offset must be a non-negative int, got {offset!r}")
        if self._limit_clause is not None:
            raise AqlEmitError("LIMIT already emitted; only one LIMIT per query")
        clause = f"LIMIT {offset}, {count}" if offset else f"LIMIT {count}"
        self._limit_clause = _Clause(_ClauseKind.LIMIT, clause)
        return self

    def return_object(
        self,
        mapping: list[tuple[str, str]],
        *,
        distinct: bool = False,
        unwrap: Mapping[str, Callable[[str], str]] | None = None,
    ) -> AqlQueryBuilder:
        """Emit a ``RETURN { key: expr, ... }`` clause.

        ``mapping`` is a list of ``(key, expression)`` tuples in the
        order the SPARQL projection requested them. The order is
        preserved deterministically so golden-test diffs stay readable.

        ``unwrap`` maps a key to how its value is read for the result: given
        an expression, the expression to return (a boxed term is unboxed,
        ``translate/term_boxes.py``, #233). It is applied to the key's
        expression, except under ``distinct``: there it is applied to the
        de-duplicated row in :meth:`finalize`, since unwrapping first would
        merge rows SPARQL keeps apart (a stored ``30`` and a boxed ``30.0``).
        """
        if self._return_clause is not None:
            raise AqlEmitError("RETURN already emitted; only one RETURN per query")
        unwrap = dict(unwrap or {})
        if distinct and unwrap:
            row = self.fresh_alias(prefix="row")
            read = ", ".join(
                f"{object_key(k)}: {unwrap[k](attribute_ref(row, k)) if k in unwrap else attribute_ref(row, k)}"
                for k, _ in mapping
            )
            self._return_unwrapped = (row, read)
        else:
            mapping = [(k, unwrap[k](expr) if k in unwrap else expr) for k, expr in mapping]
        # Keys are SPARQL variable names: quoted where AQL cannot take them
        # bare (``?_2``, ``?desc``), refused where AQL cannot quote them.
        body = ", ".join(f"{object_key(k)}: {expr}" for k, expr in mapping)
        keyword = "RETURN DISTINCT" if distinct else "RETURN"
        self._return_clause = _Clause(_ClauseKind.RETURN, f"{keyword} {{ {body} }}")
        self._return_distinct = distinct
        return self

    def return_scalar(self, expression: str) -> AqlQueryBuilder:
        """Emit ``RETURN <expression>`` — used by AskQuery (returns ``1``)
        and the future ConstructQuery / ValuesQuery emitters.
        """
        if self._return_clause is not None:
            raise AqlEmitError("RETURN already emitted; only one RETURN per query")
        self._return_clause = _Clause(_ClauseKind.RETURN, f"RETURN {expression}")
        return self

    def return_triples(
        self,
        triple_exprs: list[tuple[str, str, str]],
    ) -> AqlQueryBuilder:
        """Emit ``RETURN [ {subject: …, predicate: …, object: …}, … ]``.

        Used by :meth:`AlgebraVisitor.visit_ConstructQuery` and
        :meth:`AlgebraVisitor.visit_DescribeQuery`. The route layer
        flattens the per-row list of triple dicts into an RDF graph
        before serialising into Turtle / N-Triples / RDF/XML / JSON-LD.

        ``triple_exprs`` is a list of ``(s_expr, p_expr, o_expr)`` AQL
        expressions; one inner dict is emitted per template triple.
        Repeated subjects across template entries are perfectly fine —
        each row of the WHERE-binding result expands into the full set
        of template triples. The RDF renderer dedupes via rdflib's
        ``Graph.add`` set semantics so duplicate triples collapse the
        way RDF set semantics require.
        """

        if self._return_clause is not None:
            raise AqlEmitError("RETURN already emitted; only one RETURN per query")
        if not triple_exprs:
            raise AqlEmitError("return_triples requires at least one triple template entry")
        items = ", ".join(f"{{subject: {s}, predicate: {p}, object: {o}}}" for s, p, o in triple_exprs)
        self._return_clause = _Clause(_ClauseKind.RETURN, f"RETURN [{items}]")
        return self

    def return_triples_subquery(self, subquery: str) -> AqlQueryBuilder:
        """Emit ``RETURN ( <subquery> )`` for DESCRIBE attribute fan-out.

        ``subquery`` must be a complete AQL expression that produces a
        list of ``{subject, predicate, object}`` dicts (typically the
        ``FOR k IN ATTRIBUTES(doc) FILTER k NOT IN [...] RETURN
        {subject: doc._uri, predicate: k, object: doc[k]}`` shape that
        :meth:`AlgebraVisitor.visit_DescribeQuery` builds). The
        outer FOR-loop's binding row therefore expands into the full
        set of attribute triples for the described resource.

        Reserved for DESCRIBE; CONSTRUCT uses the simpler
        :meth:`return_triples` because its template is a static list.
        """

        if self._return_clause is not None:
            raise AqlEmitError("RETURN already emitted; only one RETURN per query")
        if not subquery or not subquery.strip():
            raise AqlEmitError("return_triples_subquery requires a non-empty subquery")
        self._return_clause = _Clause(_ClauseKind.RETURN, f"RETURN ({subquery})")
        return self

    def set_ask_mode(self) -> AqlQueryBuilder:
        """Flip the builder into ASK-output mode.

        The next :meth:`finalize` will wrap the whole assembled query in
        ``RETURN LENGTH(<inner>) > 0`` — the legacy
        ``aql-translator.js`` recipe for ``ASK`` (``ASK is essentially
        SELECT LIMIT 1``).
        """
        self._ask_mode = True
        return self

    def set_empty_result_fallback(self) -> AqlQueryBuilder:
        """Preserve SPARQL's empty solution for grouped aggregates.

        AQL ``COLLECT key = expr`` produces no row when its input is empty;
        SPARQL's grouped aggregate evaluation retains one empty solution.
        Finalization wraps the complete grouped query once and substitutes
        ``{}`` only when its result list is empty.
        """

        self._empty_result_fallback = True
        return self

    def clear_empty_result_fallback(self) -> AqlQueryBuilder:
        """Disable the grouped fallback when a later HAVING may remove rows."""

        self._empty_result_fallback = False
        return self

    def warn(self, *, code: str, message: str, **extra: Any) -> None:
        self.warnings.append({"code": code, "message": message, **extra})

    # ------------------------------------------------------------------
    # Finalization
    # ------------------------------------------------------------------
    def finalize(self) -> tuple[str, dict[str, Any]]:
        """Render the assembled clauses into a single AQL string.

        Decouples visitor traversal order from AQL clause order: body
        clauses (FOR/FILTER/LET/RAW) come out in insertion order, then
        SORT, LIMIT, and finally RETURN — regardless of what order the
        Algebra visitor walked them in. This is what lets
        ``visit_Slice`` (which receives LIMIT after the inner Project
        already emitted RETURN) work without contortions.

        The exception is a ``RETURN DISTINCT`` with a LIMIT: the body
        and ``RETURN DISTINCT`` go into a subquery and the LIMIT slices
        its result, so duplicates are removed before rows are counted.
        """
        if self._return_clause is None:
            raise AqlEmitError("finalize() called without a RETURN; every query must terminate in RETURN")
        if not any(c.kind == _ClauseKind.FOR for c in self._body_clauses):
            raise AqlEmitError("query has no FOR clause; every BGP/SELECT translation needs at least one")
        with_clause: str | None = None
        with_names = list(self._with_collections)
        with_names += [n for n in self._reached if n not in with_names]
        if with_names and not self._is_child:
            # ArangoDB cluster mode: ``WITH`` must be the FIRST clause
            # so the planner knows which collections to lock at parse
            # time (PRD §6.5.3). Bind every member as a ``@@coll``
            # placeholder — :meth:`bind_collection` is idempotent so
            # we always end up referencing the SAME bind name that
            # the per-shard FOR sub-scans use, never a new one.
            refs = ", ".join(self.bind_collection(name) for name in with_names)
            with_clause = f"WITH {refs}"
        ordered: list[_Clause] = []
        if not self._is_child:
            ordered.extend(self._root_lets)
        ordered.extend(self._body_clauses)
        if self._sort_keys:
            ordered.append(_Clause(_ClauseKind.SORT, "SORT " + ", ".join(self._sort_keys)))
        if self._empty_result_fallback:
            ordered.append(self._return_clause)
            inner = "\n".join(c.text for c in ordered)
            if self._return_unwrapped is not None:
                row, read = self._return_unwrapped
                inner = f"FOR {row} IN (\n{indent_aql(inner)}\n)\nRETURN {{ {read} }}"
            indented = indent_aql(inner)
            results_alias = self.fresh_alias(prefix="results")
            result_alias = self.fresh_alias(prefix="result")
            wrapper = [
                f"LET {results_alias} = (\n{indented}\n)",
                (f"FOR {result_alias} IN (LENGTH({results_alias}) == 0 ? [{{}}] : {results_alias})"),
            ]
            if self._limit_clause is not None:
                wrapper.append(self._limit_clause.text)
            wrapper.append(f"RETURN {result_alias}")
            body = "\n".join(wrapper)
        elif self._return_distinct and (self._limit_clause is not None or self._return_unwrapped is not None):
            # SPARQL de-duplicates before it slices: the algebra is
            # Slice(Distinct(Project(…))) (SPARQL 1.1 §18.2.5). AQL runs a
            # LIMIT where it is written, so ``LIMIT n RETURN DISTINCT`` would
            # take n rows and then de-duplicate those — too few rows whenever
            # a duplicate falls inside the first n (issue #39). So
            # de-duplicate in a subquery and slice outside it, as the grouped
            # fallback above already does. ``RETURN DISTINCT`` keeps the order
            # of its input (ArangoDB manual, RETURN operation), so a SORT
            # inside still decides which rows the slice keeps.
            #
            # Deliberately not the legacy shape (``pgt-translator.js`` emits
            # LIMIT before RETURN DISTINCT, the same bug) and not
            # arango-cypher-py's ``COLLECT k = … SORT … LIMIT``: SPARQL may
            # ORDER BY a variable it does not project, which COLLECT drops.
            #
            # The same subquery de-duplicates a projection with values to
            # unwrap, which the outer RETURN then unwraps (#233).
            ordered.append(self._return_clause)
            inner = "\n".join(c.text for c in ordered)
            indented = indent_aql(inner)
            rows_alias = self.fresh_alias(prefix="deduped")
            if self._return_unwrapped is not None:
                row_alias, read = self._return_unwrapped
                final = f"RETURN {{ {read} }}"
            else:
                row_alias = self.fresh_alias(prefix="row")
                final = f"RETURN {row_alias}"
            body = "\n".join(
                [
                    f"LET {rows_alias} = (\n{indented}\n)",
                    f"FOR {row_alias} IN {rows_alias}",
                    *([self._limit_clause.text] if self._limit_clause is not None else []),
                    final,
                ]
            )
        else:
            if self._limit_clause is not None:
                ordered.append(self._limit_clause)
            ordered.append(self._return_clause)
            body = "\n".join(c.text for c in ordered)
        if self._ask_mode:
            # Wrap the assembled body in a LENGTH() probe so the executor
            # gets a single-row boolean result rather than a SPARQL-shaped
            # projection. Mirrors the legacy
            # ``aql-translator.js#translateQuery`` ASK branch.
            indented = indent_aql(body)
            aql = f"RETURN LENGTH(\n{indented}\n) > 0"
        else:
            aql = body
        if with_clause is not None:
            # After the ASK wrapper: inside it, WITH is a syntax error (ERR 1501).
            aql = f"{with_clause}\n{aql}"
        return aql, dict(self._bind_vars)
