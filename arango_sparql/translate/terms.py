"""RDF term metadata carrying across SPARQL→AQL translation (issue #233).

ArangoDB stores RDF values as plain JSON scalars (``30`` and ``30.0`` are
the same JSON number; ``"Alice"`` and ``"Alice"@en`` and
``<http://example/Alice>`` are all JSON strings). SPARQL joins, however,
compare **RDF terms**, not JSON values (SPARQL 1.1 §18.3).

This module defines a single canonical term-tag representation that is
bijective with W3C / ``pyoxigraph`` term identity for all carried terms
and decodable 1-to-1 by the SPARQL protocol serialisers:

* ``"uri"`` — IRI (``URIRef``)
* ``"bnode"`` — blank node (``BNode``)
* ``"lit:<canonical_datatype>"`` — typed or plain literal (plain strings
  use ``http://www.w3.org/2001/XMLSchema#string``; integer subtypes
  normalise to ``xsd:integer`` to match ``pyoxigraph`` and SPARQL)
* ``"lang:<lowercase_lang>"`` — language-tagged literal (RFC 5646 tags
  lowercased to match ``pyoxigraph``)
* ``null`` — unbound

Each bound SPARQL variable carries a :data:`TermSpec` alongside its AQL
value expression in ``_BindingState.var_to_term``:

* :class:`StaticTerm` — single compile-time known tag. Comparing two
  matching static terms emits the original value-only AQL (zero runtime
  overhead, preserves indexes and golden stability); comparing two
  differing static terms folds statically to ``false``.
* :class:`StoredUntypedTerm` — value read from an ArangoDB attribute
  with no declared ``rdfs:range``. Its RDF term is determined by JSON
  type (boolean → ``xsd:boolean``, integer-valued number →
  ``xsd:integer``, fractional number → ``xsd:double``, string →
  ``xsd:string`` or ``uri`` when ``allow_iri=True`` and the string has
  IRI shape).
* :class:`DynamicTerm` — runtime AQL expression evaluating to a
  canonical tag string (or ``null`` when unbound), used for
  heterogeneous ``VALUES``, ``UNION``, ``OPTIONAL`` coalescing, ``IF``,
  and undeclared RPT objects.

All AQL tag constants and helper patterns are emitted through
:meth:`AqlQueryBuilder.bind_const` — never inline string literals.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from rdflib import RDF, RDFS, XSD, BNode, Literal, URIRef, Variable
from rdflib.namespace import OWL

from ..iri_shape import IRI_SHAPE_PATTERN, looks_like_iri
from .builder import AqlQueryBuilder, attribute_ref

#: Reserved top-level projection key for opt-in RDF term metadata
#: (``include_term_metadata=True``). Illegal as a SPARQL ``VARNAME``
#: (``$`` is only a grammar sigil, never part of the variable name), so
#: it can never collide with a projected variable.
TERM_METADATA_KEY = "$terms"

#: Prefix for flat per-variable metadata fields inside nested row objects
#: (``VALUES``, sub-SELECT, ``UNION``, ``OPTIONAL``). Flat fields work
#: identically in live ArangoDB and the lightweight in-memory interpreter.
NESTED_TERM_PREFIX = "$t_"

TAG_URI = "uri"
TAG_BNODE = "bnode"

XSD_STRING = str(XSD.string)
XSD_INTEGER = str(XSD.integer)
XSD_DECIMAL = str(XSD.decimal)
XSD_FLOAT = str(XSD.float)
XSD_DOUBLE = str(XSD.double)
XSD_BOOLEAN = str(XSD.boolean)
XSD_DATE = str(XSD.date)
XSD_DATETIME = str(XSD.dateTime)
XSD_ANY_URI = str(XSD.anyURI)

TAG_STRING = f"lit:{XSD_STRING}"
TAG_INTEGER = f"lit:{XSD_INTEGER}"
TAG_DECIMAL = f"lit:{XSD_DECIMAL}"
TAG_FLOAT = f"lit:{XSD_FLOAT}"
TAG_DOUBLE = f"lit:{XSD_DOUBLE}"
TAG_BOOLEAN = f"lit:{XSD_BOOLEAN}"
TAG_DATE = f"lit:{XSD_DATE}"
TAG_DATETIME = f"lit:{XSD_DATETIME}"
TAG_ANY_URI = f"lit:{XSD_ANY_URI}"

#: XSD derived integer types that ``pyoxigraph`` and SPARQL normalise
#: to ``xsd:integer`` for term identity.
INTEGER_SUBTYPES: frozenset[str] = frozenset(
    str(getattr(XSD, name))
    for name in (
        "integer",
        "int",
        "long",
        "short",
        "byte",
        "nonNegativeInteger",
        "positiveInteger",
        "nonPositiveInteger",
        "negativeInteger",
        "unsignedLong",
        "unsignedInt",
        "unsignedShort",
        "unsignedByte",
    )
)

#: Numeric promotion rank (SPARQL 1.1 / XPath §17.4): integer < decimal < float < double.
NUMERIC_RANK: dict[str, int] = {
    TAG_INTEGER: 0,
    TAG_DECIMAL: 1,
    TAG_FLOAT: 2,
    TAG_DOUBLE: 3,
}
RANK_TAG: tuple[str, ...] = (TAG_INTEGER, TAG_DECIMAL, TAG_FLOAT, TAG_DOUBLE)

_NUMERIC_DATATYPES: frozenset[str] = INTEGER_SUBTYPES | {XSD_DECIMAL, XSD_FLOAT, XSD_DOUBLE}

_BOOL_EXPRS: frozenset[str] = frozenset(
    {
        "RelationalExpression",
        "ConditionalAndExpression",
        "ConditionalOrExpression",
        "UnaryNot",
        "Builtin_BOUND",
        "Builtin_isIRI",
        "Builtin_isURI",
        "Builtin_isBLANK",
        "Builtin_isLITERAL",
        "Builtin_isNUMERIC",
        "Builtin_sameTerm",
        "Builtin_REGEX",
        "Builtin_CONTAINS",
        "Builtin_STRSTARTS",
        "Builtin_STRENDS",
        "Builtin_LANGMATCHES",
        "Builtin_EXISTS",
        "Builtin_NOTEXISTS",
    }
)
_INT_EXPRS: frozenset[str] = frozenset(
    {
        "Builtin_STRLEN",
        "Builtin_YEAR",
        "Builtin_MONTH",
        "Builtin_DAY",
        "Builtin_HOURS",
        "Builtin_MINUTES",
    }
)
_STRING_EXPRS: frozenset[str] = frozenset(
    {
        "Builtin_STR",
        "Builtin_LANG",
        "Builtin_ENCODE_FOR_URI",
        "Builtin_MD5",
        "Builtin_SHA1",
        "Builtin_SHA256",
        "Builtin_SHA384",
        "Builtin_SHA512",
        "Builtin_STRUUID",
        "Builtin_TZ",
    }
)
_IRI_EXPRS: frozenset[str] = frozenset(
    {
        "Builtin_IRI",
        "Builtin_URI",
        "Builtin_UUID",
        "Builtin_DATATYPE",
    }
)
_STRING_KEEPING_LANG_FIRST_ARG: frozenset[str] = frozenset(
    {
        "Builtin_UCASE",
        "Builtin_LCASE",
        "Builtin_SUBSTR",
        "Builtin_STRBEFORE",
        "Builtin_STRAFTER",
        "Builtin_REPLACE",
    }
)
_XSD_CAST_TAGS: dict[str, str] = {
    XSD_STRING: TAG_STRING,
    XSD_INTEGER: TAG_INTEGER,
    XSD_DECIMAL: TAG_DECIMAL,
    XSD_FLOAT: TAG_FLOAT,
    XSD_DOUBLE: TAG_DOUBLE,
    XSD_BOOLEAN: TAG_BOOLEAN,
    XSD_DATE: TAG_DATE,
    XSD_DATETIME: TAG_DATETIME,
    XSD_ANY_URI: TAG_ANY_URI,
}

# Short readable hints for common canonical tags so generated AQL bind
# variables remain easy to inspect in golden tests and logs.
_TAG_HINTS: dict[str, str] = {
    TAG_URI: "t_uri",
    TAG_BNODE: "t_bnode",
    TAG_STRING: "t_str",
    TAG_INTEGER: "t_int",
    TAG_DECIMAL: "t_dec",
    TAG_FLOAT: "t_flt",
    TAG_DOUBLE: "t_dbl",
    TAG_BOOLEAN: "t_bool",
    TAG_DATE: "t_date",
    TAG_DATETIME: "t_dt",
    TAG_ANY_URI: "t_anyuri",
}


@dataclass(frozen=True)
class StaticTerm:
    """A binding whose RDF term tag is known statically at compile time."""

    tag: str
    #: True when read from a stored document/triple identifier (subject
    #: ``_uri``/``_id``, edge vertex, RPT subject, ``GRAPH ?g``) rather than
    #: a SPARQL constant, ``VALUES`` cell, or ``BIND`` expression.
    stored: bool = False
    #: For constant/VALUES ``TAG_URI`` or ``TAG_STRING`` bindings, whether
    #: every constant value satisfies :func:`looks_like_iri` (``True``),
    #: none does (``False``), or unknown/mixed (``None``).
    iri_shaped: bool | None = None
    #: For constant/VALUES ``TAG_STRING`` bindings, whether any constant
    #: value contains ``:`` or ``/`` (and could therefore collide textually
    #: with a stored identifier or RPT ``object_uri``).
    ident_shaped: bool | None = None


@dataclass(frozen=True)
class StoredUntypedTerm:
    """A binding read from an ArangoDB attribute with no declared ``rdfs:range``.

    Its RDF term is derived from its runtime JSON type:
    * boolean → ``xsd:boolean``
    * integer-valued number (``FLOOR(v) == v``) → ``xsd:integer``
    * non-integer number → ``xsd:double``
    * string → ``uri`` if ``allow_iri`` and ``REGEX_TEST(v, IRI_SHAPE_PATTERN)``,
      else ``xsd:string``.
    """

    allow_iri: bool = False


@dataclass(frozen=True)
class StoredRptObjectTerm:
    """An undeclared or variable-predicate RPT object read via ``NOT_NULL(u, v)``.

    Lazily records the triples alias and column names without minting any
    bind variables until a runtime tag expression is actually required.
    """

    triples_alias: str
    uri_col: str
    val_col: str


@dataclass(frozen=True)
class DynamicTerm:
    """A binding whose RDF term tag is evaluated at runtime by *expr*."""

    expr: str


@dataclass(frozen=True)
class LazyDynamicTerm:
    """A dynamic term whose AQL tag expression is built lazily on first use.

    Avoids minting bind variables when a computed variable (e.g. ``IF`` or
    ``COALESCE``) is never joined against a conflicting term or projected
    with ``include_term_metadata=True``.
    """

    build: Callable[[AqlQueryBuilder], str]


TermSpec = StaticTerm | StoredUntypedTerm | StoredRptObjectTerm | DynamicTerm | LazyDynamicTerm


def is_dynamic_term(spec: TermSpec | None) -> bool:
    """True when *spec* requires runtime tag evaluation across row boundaries."""
    return isinstance(spec, (DynamicTerm, LazyDynamicTerm))


def static_term_for_constant(term: Any) -> StaticTerm | None:
    """Build a :class:`StaticTerm` with shape hints for an rdflib constant."""
    tag = rdflib_term_tag(term)
    if tag is None:
        return None
    if tag == TAG_URI:
        text = str(term)
        return StaticTerm(TAG_URI, iri_shaped=looks_like_iri(text), ident_shaped=True)
    if tag == TAG_STRING:
        text = str(term)
        return StaticTerm(
            TAG_STRING,
            iri_shaped=looks_like_iri(text),
            ident_shaped=(":" in text or "/" in text),
        )
    return StaticTerm(tag)


@dataclass(frozen=True)
class DecodedTermTag:
    """Structured view of a canonical term tag for protocol serialisers."""

    kind: str  # "uri" | "bnode" | "literal"
    datatype: str | None = None
    lang: str | None = None


def nested_term_field(var_name: str) -> str:
    """Return the flat nested-row attribute name for *var_name*'s term tag."""
    return f"{NESTED_TERM_PREFIX}{var_name}"


def canonical_datatype(datatype: str) -> str:
    """Normalise an XSD datatype IRI to match ``pyoxigraph`` term identity."""
    if datatype in INTEGER_SUBTYPES:
        return XSD_INTEGER
    return datatype


def tag_for_datatype(datatype: str) -> str:
    """Return the canonical term tag for a literal of *datatype*."""
    return f"lit:{canonical_datatype(datatype)}"


def tag_for_lang(lang: str) -> str:
    """Return the canonical term tag for a language-tagged literal."""
    return f"lang:{lang.lower()}"


def decode_term_tag(tag: str) -> DecodedTermTag:
    """Decode a canonical term tag string into kind, datatype, and language."""
    if tag == TAG_URI:
        return DecodedTermTag(kind="uri")
    if tag == TAG_BNODE:
        return DecodedTermTag(kind="bnode")
    if tag.startswith("lang:"):
        return DecodedTermTag(kind="literal", lang=tag[5:])
    if tag.startswith("lit:"):
        dt = tag[4:]
        if dt == XSD_STRING:
            return DecodedTermTag(kind="literal")
        return DecodedTermTag(kind="literal", datatype=dt)
    raise ValueError(f"invalid canonical RDF term tag: {tag!r}")


def split_term_row(row: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, str | None]]:
    """Separate a projected row's plain values from its ``$terms`` sidecar.

    Safe to call on rows produced with ``include_term_metadata=False`` (returns
    a shallow copy of *row* and an empty metadata dict).
    """
    raw_terms = row.get(TERM_METADATA_KEY)
    terms: dict[str, str | None] = dict(raw_terms) if isinstance(raw_terms, Mapping) else {}
    if TERM_METADATA_KEY not in row:
        return dict(row), terms
    values = {k: v for k, v in row.items() if k != TERM_METADATA_KEY}
    return values, terms


def _is_ill_typed_literal(lit: Literal) -> bool:
    """True when *lit* has a datatype whose lexical form fails rdflib validation."""
    if getattr(lit, "ill_typed", False):
        return True
    if lit.datatype is None:
        return False
    dt = str(lit.datatype)
    if dt in _NUMERIC_DATATYPES:
        try:
            float(str(lit))
        except ValueError:
            return True
    elif dt == XSD_BOOLEAN:
        if str(lit) not in ("true", "false", "1", "0"):
            return True
    return False


def rdflib_term_tag(term: Any) -> str | None:
    """Return the canonical term tag for an rdflib constant term, or ``None`` if UNDEF/ill-typed."""
    if isinstance(term, URIRef):
        return TAG_URI
    if isinstance(term, BNode):
        return TAG_BNODE
    if isinstance(term, Literal):
        if _is_ill_typed_literal(term):
            return None
        if term.language:
            return tag_for_lang(term.language)
        if term.datatype is not None:
            return tag_for_datatype(str(term.datatype))
        return TAG_STRING
    return None


def _single_xsd_range(ranges: Iterable[Any]) -> str | None:
    """Return the single XSD datatype IRI in *ranges*, or ``None``."""
    xsd_ns = str(XSD)
    found = {str(r) for r in ranges if str(r).startswith(xsd_ns)}
    if len(found) == 1:
        return next(iter(found))
    return None


def property_term_spec(prop: Any, ontology: Any) -> TermSpec:
    """Derive the :data:`TermSpec` for values read through a resolved *prop*."""
    if getattr(prop, "is_object_property", False):
        return StaticTerm(TAG_URI, stored=True)
    range_iris = getattr(prop, "range_iris", ()) or ()
    single = _single_xsd_range(range_iris)
    if single is not None:
        return StaticTerm(tag_for_datatype(single), stored=True)
    if ontology is not None:
        pred = URIRef(prop.iri)
        ont_single = _single_xsd_range(ontology.objects(pred, RDFS.range))
        if ont_single is not None:
            return StaticTerm(tag_for_datatype(ont_single), stored=True)
        if (pred, RDF.type, OWL.ObjectProperty) in ontology:
            return StaticTerm(TAG_URI, stored=True)
        if (pred, RDF.type, OWL.DatatypeProperty) in ontology:
            return StoredUntypedTerm(allow_iri=False)
    return StoredUntypedTerm(allow_iri=True)


def rpt_object_term_spec(
    predicate: Any,
    triples_alias: str,
    rpt_class: Any,
    ontology: Any,
    builder: AqlQueryBuilder | None = None,
) -> TermSpec:
    """Derive the :data:`TermSpec` for an RPT triple's object position."""
    del builder  # lazy StoredRptObjectTerm mints binds only on demand
    if isinstance(predicate, URIRef):
        if predicate == RDF.type:
            return StaticTerm(TAG_URI, stored=True)
        if ontology is not None:
            if (predicate, RDF.type, OWL.ObjectProperty) in ontology:
                return StaticTerm(TAG_URI, stored=True)
            ont_single = _single_xsd_range(ontology.objects(predicate, RDFS.range))
            if ont_single is not None:
                return StaticTerm(tag_for_datatype(ont_single), stored=True)
            if (predicate, RDF.type, OWL.DatatypeProperty) in ontology:
                return StoredUntypedTerm(allow_iri=False)
    return StoredRptObjectTerm(
        triples_alias=triples_alias,
        uri_col=rpt_class.object_uri_column,
        val_col=rpt_class.object_value_column,
    )


def bind_term_tag(builder: AqlQueryBuilder, tag: str) -> str:
    """Bind a canonical term tag string via *builder*'s constant cache."""
    return builder.bind_const(tag, hint=_TAG_HINTS.get(tag, "t_tag"))


def _bind_iri_pattern(builder: AqlQueryBuilder) -> str:
    return builder.bind_const(IRI_SHAPE_PATTERN, hint="iri_re")


def _untyped_tag_aql(builder: AqlQueryBuilder, value_expr: str, *, allow_iri: bool) -> str:
    """Emit an AQL expression classifying a JSON value read from an untyped column."""
    b_tag = bind_term_tag(builder, TAG_BOOLEAN)
    i_tag = bind_term_tag(builder, TAG_INTEGER)
    d_tag = bind_term_tag(builder, TAG_DOUBLE)
    s_tag = bind_term_tag(builder, TAG_STRING)
    if allow_iri:
        u_tag = bind_term_tag(builder, TAG_URI)
        iri_re = _bind_iri_pattern(builder)
        str_branch = f"(IS_STRING({value_expr}) && REGEX_TEST({value_expr}, {iri_re}) ? {u_tag} : {s_tag})"
    else:
        str_branch = s_tag
    return (
        f"({value_expr} == null ? null : "
        f"IS_BOOL({value_expr}) ? {b_tag} : "
        f"IS_NUMBER({value_expr}) ? (FLOOR({value_expr}) == {value_expr} ? {i_tag} : {d_tag}) : "
        f"{str_branch})"
    )


def _rpt_tag_aql(builder: AqlQueryBuilder, spec: StoredRptObjectTerm) -> str:
    """Emit an AQL tag expression for an undeclared RPT triple's object."""
    uri_col = attribute_ref(spec.triples_alias, spec.uri_col)
    val_col = attribute_ref(spec.triples_alias, spec.val_col)
    bnode_prefix = builder.bind_const("_:", hint="bnode_pfx")
    bnode_tag = bind_term_tag(builder, TAG_BNODE)
    uri_tag = bind_term_tag(builder, TAG_URI)
    val_tag = _untyped_tag_aql(builder, val_col, allow_iri=False)
    return (
        f"({uri_col} != null ? (STARTS_WITH({uri_col}, {bnode_prefix}) ? {bnode_tag} : {uri_tag}) : {val_tag})"
    )


def term_tag_aql(
    builder: AqlQueryBuilder,
    value_expr: str,
    spec: TermSpec | None,
    *,
    null_guard: bool = False,
) -> str:
    """Return an AQL expression evaluating to the canonical term tag of *value_expr*.

    When *null_guard* is ``True``, static specs wrap in
    ``(<value_expr> == null ? null : @tag)`` so an unbound row projects
    ``null`` metadata instead of a misleading static tag.
    """
    if spec is None:
        return _untyped_tag_aql(builder, value_expr, allow_iri=True)
    if isinstance(spec, StaticTerm):
        tag_bind = bind_term_tag(builder, spec.tag)
        if null_guard:
            return f"({value_expr} == null ? null : {tag_bind})"
        return tag_bind
    if isinstance(spec, StoredUntypedTerm):
        return _untyped_tag_aql(builder, value_expr, allow_iri=spec.allow_iri)
    if isinstance(spec, StoredRptObjectTerm):
        expr = _rpt_tag_aql(builder, spec)
        return f"({value_expr} == null ? null : {expr})" if null_guard else expr
    if isinstance(spec, LazyDynamicTerm):
        expr = spec.build(builder)
        return f"({value_expr} == null ? null : {expr})" if null_guard else expr
    if null_guard:
        return f"({value_expr} == null ? null : {spec.expr})"
    return spec.expr


def _static_vs_untyped_filter(
    builder: AqlQueryBuilder,
    static_spec: StaticTerm,
    untyped_spec: StoredUntypedTerm,
    scalar_val_expr: str,
    val_eq: str,
) -> str:
    """Compare a :class:`StaticTerm` against a :class:`StoredUntypedTerm`."""
    tag = static_spec.tag
    if tag == TAG_STRING:
        if not untyped_spec.allow_iri or static_spec.iri_shaped is False:
            return val_eq
        if static_spec.iri_shaped is True:
            return "false"
        iri_re = _bind_iri_pattern(builder)
        return f"({val_eq} && !(REGEX_TEST({scalar_val_expr}, {iri_re})))"
    if tag in (TAG_INTEGER, TAG_BOOLEAN):
        # AQL equality never equates across JSON types, and any JSON number
        # equal to an integer satisfies FLOOR(v) == v.
        return val_eq
    if tag == TAG_URI:
        if not untyped_spec.allow_iri:
            return "false"
        if static_spec.stored or static_spec.iri_shaped is True:
            return val_eq
        if static_spec.iri_shaped is False:
            return "false"
        iri_re = _bind_iri_pattern(builder)
        return f"({val_eq} && REGEX_TEST({scalar_val_expr}, {iri_re}))"
    if tag == TAG_DOUBLE:
        return f"({val_eq} && IS_NUMBER({scalar_val_expr}) && FLOOR({scalar_val_expr}) != {scalar_val_expr})"
    return "false"


def _static_vs_rpt_filter(
    builder: AqlQueryBuilder,
    static_spec: StaticTerm,
    rpt_spec: StoredRptObjectTerm,
    val_eq: str,
) -> str:
    """Compare a :class:`StaticTerm` against a :class:`StoredRptObjectTerm`."""
    tag = static_spec.tag
    uri_ref = attribute_ref(rpt_spec.triples_alias, rpt_spec.uri_col)
    val_ref = attribute_ref(rpt_spec.triples_alias, rpt_spec.val_col)
    if tag == TAG_URI:
        # In RPT, URIs and blank nodes live in ``object_uri`` while literals
        # live in ``object_value`` (``object_uri == null``). Requiring
        # ``object_uri != null`` rejects string literals whose text equals an
        # IRI, while still letting stored blank-node subjects join stored
        # blank-node objects (and no valid constant IRI starts with ``_:``).
        return f"({val_eq} && {uri_ref} != null)"
    if tag == TAG_BNODE:
        bnode_pfx = builder.bind_const("_:", hint="bnode_pfx")
        return f"({val_eq} && {uri_ref} != null && STARTS_WITH({uri_ref}, {bnode_pfx}))"
    if tag in (TAG_INTEGER, TAG_BOOLEAN):
        return val_eq
    if tag == TAG_STRING:
        if static_spec.ident_shaped is False:
            return val_eq
        return f"({val_eq} && {uri_ref} == null)"
    if tag == TAG_DOUBLE:
        return f"({val_eq} && {uri_ref} == null && IS_NUMBER({val_ref}) && FLOOR({val_ref}) != {val_ref})"
    return "false"


def same_term_filter(
    builder: AqlQueryBuilder,
    left_val: str,
    left_spec: TermSpec | None,
    right_val: str,
    right_spec: TermSpec | None,
    *,
    value_match: str | None = None,
    scalar_val: str | None = None,
) -> str:
    """Return an AQL boolean expression enforcing RDF term equality for a join.

    *value_match*, when provided, overrides ``f"{left_val} == {right_val}"``
    (e.g. ``subject_matches_value(...)`` or fan-out membership ``x IN FLATTEN(...)``).
    *scalar_val* supplies the scalar expression to inspect when *value_match*
    compares a scalar against a list attribute.
    """
    val_eq = value_match if value_match is not None else f"{left_val} == {right_val}"
    if left_spec is None or right_spec is None:
        return val_eq

    if isinstance(left_spec, StaticTerm) and isinstance(right_spec, StaticTerm):
        return val_eq if left_spec.tag == right_spec.tag else "false"

    if isinstance(left_spec, StaticTerm) and isinstance(right_spec, StoredUntypedTerm):
        return _static_vs_untyped_filter(
            builder, left_spec, right_spec, scalar_val or right_val, val_eq
        )

    if isinstance(left_spec, StoredUntypedTerm) and isinstance(right_spec, StaticTerm):
        return _static_vs_untyped_filter(
            builder, right_spec, left_spec, scalar_val or left_val, val_eq
        )

    if isinstance(left_spec, StaticTerm) and isinstance(right_spec, StoredRptObjectTerm):
        return _static_vs_rpt_filter(builder, left_spec, right_spec, val_eq)

    if isinstance(left_spec, StoredRptObjectTerm) and isinstance(right_spec, StaticTerm):
        return _static_vs_rpt_filter(builder, right_spec, left_spec, val_eq)

    if isinstance(left_spec, StoredUntypedTerm) and isinstance(right_spec, StoredUntypedTerm):
        if left_spec.allow_iri == right_spec.allow_iri:
            return val_eq
        probe = scalar_val or left_val
        iri_re = _bind_iri_pattern(builder)
        return f"({val_eq} && (!(IS_STRING({probe})) || !(REGEX_TEST({probe}, {iri_re}))))"

    if isinstance(left_spec, StoredRptObjectTerm) and isinstance(right_spec, StoredRptObjectTerm):
        l_uri = attribute_ref(left_spec.triples_alias, left_spec.uri_col)
        r_uri = attribute_ref(right_spec.triples_alias, right_spec.uri_col)
        return f"({val_eq} && ({l_uri} != null) == ({r_uri} != null))"

    if isinstance(left_spec, StoredRptObjectTerm) and isinstance(right_spec, StoredUntypedTerm):
        uri_ref = attribute_ref(left_spec.triples_alias, left_spec.uri_col)
        if not right_spec.allow_iri:
            return f"({val_eq} && {uri_ref} == null)"
        return val_eq

    if isinstance(right_spec, StoredRptObjectTerm) and isinstance(left_spec, StoredUntypedTerm):
        if not left_spec.allow_iri:
            uri_ref = attribute_ref(right_spec.triples_alias, right_spec.uri_col)
            return f"({val_eq} && {uri_ref} == null)"
        return val_eq

    # At least one side is DynamicTerm / LazyDynamicTerm.
    lt = term_tag_aql(builder, scalar_val or left_val, left_spec)
    rt = term_tag_aql(builder, scalar_val or right_val, right_spec)
    return f"({val_eq} && {lt} == {rt})"


def specs_disjoint(left: TermSpec | None, right: TermSpec | None) -> bool:
    """True when *left* and *right* can never denote the same RDF term."""
    if isinstance(left, StaticTerm) and isinstance(right, StaticTerm):
        return left.tag != right.tag
    if isinstance(left, StaticTerm) and isinstance(right, StoredUntypedTerm):
        return _static_disjoint_from_untyped(left, right.allow_iri)
    if isinstance(left, StoredUntypedTerm) and isinstance(right, StaticTerm):
        return _static_disjoint_from_untyped(right, left.allow_iri)
    if isinstance(left, StaticTerm) and isinstance(right, StoredRptObjectTerm):
        return _static_disjoint_from_rpt(left.tag)
    if isinstance(left, StoredRptObjectTerm) and isinstance(right, StaticTerm):
        return _static_disjoint_from_rpt(right.tag)
    return False


def _static_disjoint_from_untyped(static_spec: StaticTerm, allow_iri: bool) -> bool:
    tag = static_spec.tag
    if tag in (TAG_INTEGER, TAG_BOOLEAN, TAG_DOUBLE):
        return False
    if tag == TAG_STRING:
        return allow_iri and static_spec.iri_shaped is True
    if tag == TAG_URI:
        if not allow_iri:
            return True
        return static_spec.iri_shaped is False and not static_spec.stored
    return True


def _static_disjoint_from_rpt(tag: str) -> bool:
    return tag not in (TAG_URI, TAG_BNODE, TAG_STRING, TAG_INTEGER, TAG_BOOLEAN, TAG_DOUBLE)


def _merge_static(a: StaticTerm, b: StaticTerm) -> StaticTerm:
    """Combine two :class:`StaticTerm`s with the same tag, keeping shared hints."""
    return StaticTerm(
        a.tag,
        stored=a.stored and b.stored,
        iri_shaped=a.iri_shaped if a.iri_shaped == b.iri_shaped else None,
        ident_shaped=(
            a.ident_shaped
            if a.ident_shaped == b.ident_shaped
            else (True if (a.ident_shaped or b.ident_shaped) else None)
        ),
    )


def coalesce_term_spec(
    builder: AqlQueryBuilder,
    left_val: str,
    left_spec: TermSpec | None,
    right_val: str,
    right_spec: TermSpec | None,
) -> TermSpec | None:
    """Merge metadata for ``NOT_NULL(left_val, right_val)``.

    Selects the metadata branch from ``left_val != null`` (never independent
    ``NOT_NULL(left_tag, right_tag)``), so a static-tag left side that is
    unbound on the current row yields the right side's tag.
    """
    del builder  # built lazily when actually materialized
    if left_spec == right_spec:
        return left_spec
    if isinstance(left_spec, StaticTerm) and isinstance(right_spec, StaticTerm):
        if left_spec.tag == right_spec.tag:
            return _merge_static(left_spec, right_spec)
    if left_spec is None:
        return right_spec
    if right_spec is None:
        return left_spec

    def _build(b: AqlQueryBuilder) -> str:
        lt = term_tag_aql(b, left_val, left_spec)
        rt = term_tag_aql(b, right_val, right_spec)
        return f"({left_val} != null ? {lt} : {rt})"

    return LazyDynamicTerm(_build)


def static_consensus(specs: Iterable[TermSpec | None]) -> TermSpec | None:
    """If all non-``None`` *specs* agree on one non-dynamic spec, return it; else ``None``."""
    acc: TermSpec | None = None
    for spec in specs:
        if spec is None:
            continue
        if isinstance(spec, (DynamicTerm, LazyDynamicTerm)):
            return None
        if isinstance(spec, StoredRptObjectTerm):
            # Across a row boundary the RPT alias leaves scope; degrade to
            # StoredUntypedTerm(allow_iri=True) unless mixed with another spec.
            spec = StoredUntypedTerm(allow_iri=True)
        if acc is None:
            acc = spec
        elif isinstance(acc, StaticTerm) and isinstance(spec, StaticTerm) and acc.tag == spec.tag:
            acc = _merge_static(acc, spec)
        elif acc != spec:
            return None
    return acc


def needs_dynamic_term(specs: Iterable[TermSpec | None]) -> bool:
    """True when a variable crossing a row boundary needs a nested ``$t_<var>`` field."""
    non_none = [s for s in specs if s is not None]
    if not non_none:
        return False
    return static_consensus(non_none) is None


# ---------------------------------------------------------------------------
# Expression & aggregate term inference
# ---------------------------------------------------------------------------


def _promote_numeric_specs(
    specs: Iterable[TermSpec | None],
    *,
    divides: bool = False,
) -> TermSpec | None:
    """Apply SPARQL/XPath §17.4 numeric promotion over operand :data:`TermSpec`s."""
    spec_list = list(specs)
    if not spec_list:
        return None
    if any(s is None for s in spec_list):
        return None

    max_rank = 1 if divides else 0
    saw_untyped = False
    for spec in spec_list:
        if isinstance(spec, StaticTerm):
            rank = NUMERIC_RANK.get(spec.tag)
            if rank is None:
                return None
            if rank > max_rank:
                max_rank = rank
        elif isinstance(spec, StoredUntypedTerm):
            saw_untyped = True
        else:
            return None

    if saw_untyped:
        # Untyped arithmetic with only integer constants (no division) stays
        # StoredUntypedTerm (preserves W3C bind03: untyped int + 1 -> int,
        # untyped double + 1 -> double). Any higher rank or division cannot
        # be typed statically without runtime numeric-tag propagation.
        if not divides and max_rank == 0:
            return StoredUntypedTerm(allow_iri=False)
        return None
    return StaticTerm(RANK_TAG[max_rank])


def infer_expr_term_spec(
    expr: Any,
    var_to_term: Mapping[str, TermSpec],
    var_to_expr: Mapping[str, str],
    builder: AqlQueryBuilder,
    translate_expr: Callable[[Any], str] | None = None,
) -> TermSpec | None:
    """Infer the :data:`TermSpec` produced by evaluating a SPARQL *expr*."""
    if isinstance(expr, Variable):
        return var_to_term.get(str(expr))
    if isinstance(expr, (URIRef, BNode, Literal)):
        return static_term_for_constant(expr)

    name = getattr(expr, "name", "")
    if not name:
        return None

    if name in _BOOL_EXPRS:
        return StaticTerm(TAG_BOOLEAN)
    if name in _INT_EXPRS:
        return StaticTerm(TAG_INTEGER)
    if name in _STRING_EXPRS:
        return StaticTerm(TAG_STRING)
    if name in _IRI_EXPRS:
        return StaticTerm(TAG_URI)
    if name == "Builtin_SECONDS":
        return StaticTerm(TAG_DECIMAL)

    if name == "Builtin_STRLANG":
        lang_arg = expr.get("arg2")
        if isinstance(lang_arg, Literal):
            return StaticTerm(tag_for_lang(str(lang_arg)))
        if translate_expr is not None and lang_arg is not None:
            def _build_strlang(b: AqlQueryBuilder, _arg: Any = lang_arg) -> str:
                pfx = b.bind_const("lang:", hint="lang_pfx")
                return f"CONCAT({pfx}, LOWER({translate_expr(_arg)}))"

            return LazyDynamicTerm(_build_strlang)
        return None

    if name == "Builtin_STRDT":
        dt_arg = expr.get("arg2")
        if isinstance(dt_arg, URIRef):
            return StaticTerm(tag_for_datatype(str(dt_arg)))
        return None

    if name == "Function":
        iri = str(expr.get("iri", ""))
        cast_tag = _XSD_CAST_TAGS.get(iri)
        if cast_tag is not None:
            return StaticTerm(cast_tag)
        return None

    if name in ("AdditiveExpression", "MultiplicativeExpression"):
        ops = expr.get("op") or []
        divides = name == "MultiplicativeExpression" and "/" in ops
        operands = [expr.get("expr"), *(expr.get("other") or [])]
        operand_specs = [
            infer_expr_term_spec(op, var_to_term, var_to_expr, builder, translate_expr)
            for op in operands
        ]
        return _promote_numeric_specs(operand_specs, divides=divides)

    if name in ("UnaryMinus", "UnaryPlus"):
        inner = infer_expr_term_spec(expr.get("expr"), var_to_term, var_to_expr, builder, translate_expr)
        return _promote_numeric_specs([inner])

    if name in ("Builtin_ABS", "Builtin_ROUND", "Builtin_CEIL", "Builtin_FLOOR"):
        inner = infer_expr_term_spec(expr.get("arg"), var_to_term, var_to_expr, builder, translate_expr)
        return _promote_numeric_specs([inner])

    if name in _STRING_KEEPING_LANG_FIRST_ARG:
        first = expr.get("arg") if expr.get("arg") is not None else expr.get("arg1")
        first_spec = infer_expr_term_spec(first, var_to_term, var_to_expr, builder, translate_expr)
        if isinstance(first_spec, StaticTerm):
            if first_spec.tag.startswith("lang:") or first_spec.tag == TAG_STRING:
                return first_spec
            return StaticTerm(TAG_STRING)
        if isinstance(first_spec, (StoredUntypedTerm, StoredRptObjectTerm)):
            return StaticTerm(TAG_STRING)
        if is_dynamic_term(first_spec):
            return first_spec
        return None

    if name == "Builtin_CONCAT":
        args = expr.get("arg") or []
        if not args:
            return StaticTerm(TAG_STRING)
        arg_specs = [
            infer_expr_term_spec(a, var_to_term, var_to_expr, builder, translate_expr) for a in args
        ]
        if any(s is None or is_dynamic_term(s) for s in arg_specs):
            return None
        tags: set[str] = set()
        for s in arg_specs:
            if isinstance(s, (StoredUntypedTerm, StoredRptObjectTerm)):
                tags.add(TAG_STRING)
            elif isinstance(s, StaticTerm):
                tags.add(s.tag)
        # SPARQL §17.4.3.12: CONCAT preserves a language tag only when every
        # operand carries that identical language tag; otherwise xsd:string.
        if len(tags) == 1:
            only = next(iter(tags))
            if only.startswith("lang:"):
                return StaticTerm(only)
        return StaticTerm(TAG_STRING)

    if name == "Builtin_IF":
        then_spec = infer_expr_term_spec(expr.get("arg2"), var_to_term, var_to_expr, builder, translate_expr)
        else_spec = infer_expr_term_spec(expr.get("arg3"), var_to_term, var_to_expr, builder, translate_expr)
        if then_spec == else_spec:
            return then_spec
        if (
            isinstance(then_spec, StaticTerm)
            and isinstance(else_spec, StaticTerm)
            and then_spec.tag == else_spec.tag
        ):
            return _merge_static(then_spec, else_spec)
        if then_spec is not None and else_spec is not None and translate_expr is not None:
            cond_arg = expr.get("arg1")
            then_arg = expr.get("arg2")
            else_arg = expr.get("arg3")

            def _build_if(
                b: AqlQueryBuilder,
                _c: Any = cond_arg,
                _t: Any = then_arg,
                _e: Any = else_arg,
                _ts: TermSpec = then_spec,
                _es: TermSpec = else_spec,
            ) -> str:
                cond_aql = translate_expr(_c)
                t_val = translate_expr(_t)
                e_val = translate_expr(_e)
                t_tag = term_tag_aql(b, t_val, _ts)
                e_tag = term_tag_aql(b, e_val, _es)
                return f"({cond_aql} ? {t_tag} : {e_tag})"

            return LazyDynamicTerm(_build_if)
        return None

    if name == "Builtin_COALESCE":
        args = expr.get("arg") or []
        if not args:
            return None
        arg_specs = [
            infer_expr_term_spec(a, var_to_term, var_to_expr, builder, translate_expr) for a in args
        ]
        if all(s is not None for s in arg_specs):
            consensus = static_consensus(arg_specs)
            if consensus is not None:
                return consensus
            if translate_expr is not None:
                pairs = list(zip(args, arg_specs, strict=True))

                def _build_coalesce(
                    b: AqlQueryBuilder, _pairs: list[tuple[Any, TermSpec | None]] = pairs
                ) -> str:
                    chain = "null"
                    for a, s in reversed(_pairs):
                        val_aql = translate_expr(a)
                        tag_aql = term_tag_aql(b, val_aql, s)
                        chain = f"({val_aql} != null ? {tag_aql} : {chain})"
                    return chain

                return LazyDynamicTerm(_build_coalesce)
        return None

    return None


def infer_aggregate_term_spec(
    agg: Any,
    pattern_terms: Mapping[str, TermSpec],
    pattern_exprs: Mapping[str, str],
    builder: AqlQueryBuilder,
    translate_expr: Callable[[Any], str] | None = None,
) -> TermSpec | None:
    """Infer the :data:`TermSpec` produced by a SPARQL aggregate node."""
    name = getattr(agg, "name", "")
    if name == "Aggregate_Count":
        return StaticTerm(TAG_INTEGER)

    arg = getattr(agg, "vars", None)
    arg_spec = (
        infer_expr_term_spec(arg, pattern_terms, pattern_exprs, builder, translate_expr)
        if arg is not None and arg != "*"
        else None
    )

    if name == "Aggregate_GroupConcat":
        if isinstance(arg_spec, StaticTerm):
            if arg_spec.tag.startswith("lang:"):
                return None
            return StaticTerm(TAG_STRING)
        if isinstance(arg_spec, StoredUntypedTerm):
            return StaticTerm(TAG_STRING)
        return None

    if name == "Aggregate_Avg":
        # SPARQL 1.1 §18.5.1.4: AVG returns op:numeric-divide(SUM, COUNT),
        # so numeric promotion floors at xsd:decimal (int->dec, dec->dec,
        # float->float, double->double).
        return _promote_numeric_specs([arg_spec], divides=True)

    if name == "Aggregate_Sum":
        return _promote_numeric_specs([arg_spec], divides=False)

    if name in ("Aggregate_Min", "Aggregate_Max", "Aggregate_Sample"):
        if isinstance(arg_spec, StaticTerm):
            return StaticTerm(arg_spec.tag)
        if isinstance(arg_spec, StoredUntypedTerm):
            return arg_spec
        if isinstance(arg_spec, StoredRptObjectTerm):
            return StoredUntypedTerm(allow_iri=True)
        return None

    return None
