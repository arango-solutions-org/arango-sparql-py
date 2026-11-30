"""Unit tests for :mod:`arango_sparql.translate.terms`."""

from __future__ import annotations

import pytest
from rdflib import XSD, BNode, Graph, Literal, URIRef, Variable
from rdflib.namespace import OWL, RDF, RDFS
from rdflib.plugins.sparql.algebra import translateQuery
from rdflib.plugins.sparql.parser import parseQuery

from arango_sparql.translate.builder import AqlQueryBuilder
from arango_sparql.translate.terms import (
    TAG_BNODE,
    TAG_BOOLEAN,
    TAG_DATE,
    TAG_DECIMAL,
    TAG_DOUBLE,
    TAG_FLOAT,
    TAG_INTEGER,
    TAG_STRING,
    TAG_URI,
    TERM_METADATA_KEY,
    DecodedTermTag,
    DynamicTerm,
    StaticTerm,
    StoredUntypedTerm,
    coalesce_term_spec,
    decode_term_tag,
    infer_expr_term_spec,
    is_dynamic_term,
    needs_dynamic_term,
    nested_term_field,
    property_term_spec,
    rdflib_term_tag,
    same_term_filter,
    specs_disjoint,
    split_term_row,
    static_consensus,
    tag_for_datatype,
    tag_for_lang,
    term_tag_aql,
)


class TestTagEncodingDecoding:
    def test_canonical_integer_subtypes_collapse_to_integer(self) -> None:
        for dt in (XSD.integer, XSD.int, XSD.long, XSD.short, XSD.nonNegativeInteger):
            assert tag_for_datatype(str(dt)) == TAG_INTEGER

    def test_lang_tag_is_lowercased(self) -> None:
        assert tag_for_lang("en-US") == "lang:en-us"
        decoded = decode_term_tag(tag_for_lang("EN"))
        assert decoded == DecodedTermTag(kind="literal", lang="en")

    def test_decode_all_tag_kinds(self) -> None:
        assert decode_term_tag(TAG_URI) == DecodedTermTag(kind="uri")
        assert decode_term_tag(TAG_BNODE) == DecodedTermTag(kind="bnode")
        assert decode_term_tag(TAG_STRING) == DecodedTermTag(kind="literal")
        assert decode_term_tag(TAG_DECIMAL) == DecodedTermTag(
            kind="literal", datatype=str(XSD.decimal)
        )
        assert decode_term_tag("lit:http://example/custom") == DecodedTermTag(
            kind="literal", datatype="http://example/custom"
        )

    def test_decode_rejects_unknown_tag(self) -> None:
        with pytest.raises(ValueError, match="invalid canonical RDF term tag"):
            decode_term_tag("bogus")

    def test_rdflib_term_tag_handles_all_terms_and_ill_typed(self) -> None:
        assert rdflib_term_tag(URIRef("http://example/a")) == TAG_URI
        assert rdflib_term_tag(BNode("b1")) == TAG_BNODE
        assert rdflib_term_tag(Literal("hi")) == TAG_STRING
        assert rdflib_term_tag(Literal("hi", lang="EN")) == "lang:en"
        assert rdflib_term_tag(Literal("30", datatype=XSD.int)) == TAG_INTEGER
        assert rdflib_term_tag(Literal("30.0", datatype=XSD.decimal)) == TAG_DECIMAL
        assert rdflib_term_tag(Literal("notanint", datatype=XSD.integer)) is None
        assert rdflib_term_tag(Literal("maybe", datatype=XSD.boolean, normalize=False)) is None
        assert rdflib_term_tag("UNDEF") is None


class TestSplitTermRow:
    def test_splits_sidecar_cleanly(self) -> None:
        row = {"x": 30, "y": "Alice", TERM_METADATA_KEY: {"x": TAG_INTEGER, "y": TAG_STRING}}
        values, terms = split_term_row(row)
        assert values == {"x": 30, "y": "Alice"}
        assert terms == {"x": TAG_INTEGER, "y": TAG_STRING}
        assert TERM_METADATA_KEY not in values

    def test_plain_row_without_sidecar(self) -> None:
        row = {"x": 30}
        values, terms = split_term_row(row)
        assert values == {"x": 30}
        assert terms == {}

    def test_nested_term_field_prefix(self) -> None:
        assert nested_term_field("age") == "$t_age"


class TestSameTermFilter:
    def test_matching_static_terms_emit_plain_equality(self) -> None:
        b = AqlQueryBuilder()
        cond = same_term_filter(
            b, "doc1.age", StaticTerm(TAG_INTEGER), "row2.x", StaticTerm(TAG_INTEGER)
        )
        assert cond == "doc1.age == row2.x"
        assert b._bind_vars == {}

    def test_mismatching_static_terms_fold_to_false(self) -> None:
        b = AqlQueryBuilder()
        assert (
            same_term_filter(
                b, "doc1.age", StaticTerm(TAG_INTEGER), "row2.x", StaticTerm(TAG_DECIMAL)
            )
            == "false"
        )
        assert specs_disjoint(StaticTerm(TAG_INTEGER), StaticTerm(TAG_DECIMAL))

    def test_static_vs_untyped_declared_datatype_property(self) -> None:
        b = AqlQueryBuilder()
        ut = StoredUntypedTerm(allow_iri=False)
        assert same_term_filter(b, "doc1.v", ut, "row2.x", StaticTerm(TAG_STRING)) == "doc1.v == row2.x"
        assert same_term_filter(b, "doc1.v", ut, "row2.x", StaticTerm(TAG_INTEGER)) == "doc1.v == row2.x"
        assert same_term_filter(b, "doc1.v", ut, "row2.x", StaticTerm(TAG_BOOLEAN)) == "doc1.v == row2.x"
        assert same_term_filter(b, "doc1.v", ut, "row2.x", StaticTerm(TAG_URI)) == "false"
        assert same_term_filter(b, "doc1.v", ut, "row2.x", StaticTerm(TAG_DECIMAL)) == "false"
        assert same_term_filter(b, "doc1.v", ut, "row2.x", StaticTerm("lang:en")) == "false"
        dbl = same_term_filter(b, "doc1.v", ut, "row2.x", StaticTerm(TAG_DOUBLE))
        assert "FLOOR(doc1.v) != doc1.v" in dbl

    def test_static_vs_untyped_undeclared_property_checks_iri_shape(self) -> None:
        b = AqlQueryBuilder()
        ut = StoredUntypedTerm(allow_iri=True)
        uri_cond = same_term_filter(b, "doc1.v", ut, "row2.x", StaticTerm(TAG_URI))
        str_cond = same_term_filter(b, "doc1.v", ut, "row2.x", StaticTerm(TAG_STRING))
        assert "REGEX_TEST(doc1.v," in uri_cond
        assert "!(REGEX_TEST(doc1.v," in str_cond
        # Reuses one cached bind variable for IRI_SHAPE_PATTERN.
        assert len(b._bind_vars) == 1

    def test_dynamic_term_compares_bound_tag_expression(self) -> None:
        b = AqlQueryBuilder()
        cond = same_term_filter(
            b, "doc1.age", StaticTerm(TAG_INTEGER), "row2.x", DynamicTerm("row2.`$t_x`")
        )
        assert cond.startswith("(doc1.age == row2.x && @")
        assert cond.endswith(" == row2.`$t_x`)")
        assert TAG_INTEGER in b._bind_vars.values()


class TestCoalesceAndConsensus:
    def test_coalesce_identical_specs_stays_static(self) -> None:
        b = AqlQueryBuilder()
        merged = coalesce_term_spec(
            b, "opt1", StaticTerm(TAG_INTEGER), "doc2.age", StaticTerm(TAG_INTEGER)
        )
        assert merged == StaticTerm(TAG_INTEGER)

    def test_coalesce_different_specs_branches_on_value_not_tag(self) -> None:
        b = AqlQueryBuilder()
        merged = coalesce_term_spec(
            b, "opt1", StaticTerm(TAG_INTEGER), "doc2.score", StaticTerm(TAG_DECIMAL)
        )
        assert is_dynamic_term(merged)
        assert term_tag_aql(b, "x", merged).startswith("(opt1 != null ? ")

    def test_consensus_and_dynamic_detection(self) -> None:
        assert static_consensus([StaticTerm(TAG_URI), StaticTerm(TAG_URI)]) == StaticTerm(TAG_URI)
        assert not needs_dynamic_term([StaticTerm(TAG_URI), None, StaticTerm(TAG_URI)])
        assert needs_dynamic_term([StaticTerm(TAG_INTEGER), StaticTerm(TAG_DECIMAL)])
        assert needs_dynamic_term([StaticTerm(TAG_INTEGER), DynamicTerm("row1.`$t_x`")])

    def test_term_tag_aql_null_guard(self) -> None:
        b = AqlQueryBuilder()
        expr = term_tag_aql(b, "opt1", StaticTerm(TAG_INTEGER), null_guard=True)
        assert expr.startswith("(opt1 == null ? null : @")


class TestPropertyAndExprInference:
    def test_property_term_spec_reads_ontology_ranges(self) -> None:
        g = Graph()
        ex = "http://example/"
        g.add((URIRef(ex + "age"), RDF.type, OWL.DatatypeProperty))
        g.add((URIRef(ex + "age"), RDFS.range, XSD.integer))
        g.add((URIRef(ex + "note"), RDF.type, OWL.DatatypeProperty))
        g.add((URIRef(ex + "knows"), RDF.type, OWL.ObjectProperty))

        class _Prop:
            def __init__(self, iri: str, obj: bool = False, ranges: tuple[str, ...] = ()) -> None:
                self.iri = iri
                self.is_object_property = obj
                self.range_iris = ranges

        assert property_term_spec(_Prop(ex + "age", ranges=(str(XSD.integer),)), g) == StaticTerm(
            TAG_INTEGER, stored=True
        )
        assert property_term_spec(_Prop(ex + "note"), g) == StoredUntypedTerm(allow_iri=False)
        assert property_term_spec(_Prop(ex + "knows", obj=True), g) == StaticTerm(TAG_URI, stored=True)
        assert property_term_spec(_Prop(ex + "unknown"), g) == StoredUntypedTerm(allow_iri=True)

    def test_expr_numeric_promotion_and_strlang(self) -> None:
        b = AqlQueryBuilder()
        alg = translateQuery(
            parseQuery(
                "PREFIX xsd: <http://www.w3.org/2001/XMLSchema#> "
                "SELECT ?y WHERE { BIND(?d / 2 AS ?y) }"
            )
        ).algebra
        expr = alg.p.p.expr
        assert (
            infer_expr_term_spec(expr, {"d": StaticTerm(TAG_DOUBLE)}, {"d": "doc1.d"}, b)
            == StaticTerm(TAG_DOUBLE)
        )
        assert (
            infer_expr_term_spec(expr, {"d": StaticTerm(TAG_INTEGER)}, {"d": "doc1.d"}, b)
            == StaticTerm(TAG_DECIMAL)
        )
        assert (
            infer_expr_term_spec(expr, {"d": StaticTerm(TAG_FLOAT)}, {"d": "doc1.d"}, b)
            == StaticTerm(TAG_FLOAT)
        )

        alg2 = translateQuery(
            parseQuery('SELECT ?y WHERE { BIND(STRLANG("Alice", "EN") AS ?y) }')
        ).algebra
        assert infer_expr_term_spec(alg2.p.p.expr, {}, {}, b) == StaticTerm("lang:en")

        alg3 = translateQuery(
            parseQuery(
                'PREFIX xsd: <http://www.w3.org/2001/XMLSchema#> '
                'SELECT ?y WHERE { BIND(xsd:date("2000-01-01") AS ?y) }'
            )
        ).algebra
        assert infer_expr_term_spec(alg3.p.p.expr, {}, {}, b) == StaticTerm(TAG_DATE)
        assert infer_expr_term_spec(Variable("x"), {"x": StaticTerm(TAG_URI)}, {}, b) == StaticTerm(
            TAG_URI
        )
