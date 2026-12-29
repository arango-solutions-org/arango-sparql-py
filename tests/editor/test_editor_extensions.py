"""The editors' help with the search extensions (PRD §6.9, §10.2.1).

The core and the translator must agree: what the editor inserts translates, and
what it calls an error is refused. Both are asked here, on one mapping.
"""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from arango_sparql.api import translate
from arango_sparql.editor import (
    EDITOR_VOCAB_CONTRACT,
    EDITOR_VOCAB_CONTRACT_V2,
    EditorVocabV2,
    editor_vocab,
    editor_vocab_v2,
)
from arango_sparql.errors import UnsupportedSparqlError
from arango_sparql.translate.geo_functions import GEO_FUNCTION_IRIS
from arango_sparql.translate.mapping import MappingBundle
from arango_sparql.translate.near_text import near_text_handler
from arango_sparql.translate.predicates import TextIndex, text_match_handler
from arango_sparql.translate.resolver import SchemaResolver
from tests.helpers import field_service as fs

from .core_runner import call

FN = "urn:arango-sparql:fn#"
MATCHES, NEAR = FN + "matchesText", FN + "nearText"
SEARCHABLE = {MATCHES: ["Ticket.body", "Customer.name"], NEAR: ["Ticket.body"]}
LAYOUT = fs.COLLECTIONS


def _bundle() -> MappingBundle:
    entities = [
        {"name": cls, "properties": [{"name": p} for p in props]} for cls, props in fs.PROPERTIES.items()
    ]
    relationships = [
        {"type": rel, "fromEntity": "Ticket", "toEntity": target} for rel, (_, target) in fs.RELATIONS.items()
    ]
    site = {
        "collectionName": "s",
        "properties": {"location": {"field": "location", "geometry": {"encoding": "geojson"}}},
    }
    return MappingBundle(
        conceptual_schema={"entities": entities, "relationships": relationships},
        physical_mapping={"entities": {"Site": site}},
        metadata={},
    )


def _vocab(searchable: dict[str, list[str]] | None = None) -> dict[str, Any]:
    names = SEARCHABLE if searchable is None else searchable
    return editor_vocab_v2(_bundle(), namespace=fs.EX, source="arangodb:x", searchable=names).model_dump()


VOCAB = _vocab()
DEFAULT = {"conceptPrefixes": [""]}


def _at(doc: str) -> tuple[str, int]:
    """*doc* without its ``|``, and where that was."""
    return doc.replace("|", "", 1), doc.index("|")


def _suggest(doc: str, vocab: dict[str, Any] = VOCAB) -> dict[str, Any] | None:
    text, caret = _at(doc)
    return call("suggest", text, caret, vocab, DEFAULT)


def _labels(doc: str, vocab: dict[str, Any] = VOCAB) -> list[str]:
    result = _suggest(doc, vocab)
    return [item["label"] for item in result["items"]] if result else []


def _accept(doc: str, label: str) -> str:
    """The document after choosing *label*, with ``|`` at the caret."""
    text, _ = _at(doc)
    result = _suggest(doc)
    assert result is not None
    [item] = [i for i in result["items"] if i["label"] == label]
    insert, caret = item["insert"], item["caret"]
    lines = "".join(call("prefixLine", p["prefix"], p["iri"]) + "\n" for p in item["prefixes"])
    return lines + text[: result["from"]] + insert[:caret] + "|" + insert[caret:] + text[result["to"] :]


def _translate(sparql: str) -> Any:
    names = {LAYOUT.classes["Customer"]: TextIndex("names", fs.ANALYZER, ("name",))}
    handlers = {
        MATCHES: text_match_handler({**fs.text_indexes(LAYOUT), **names}),
        NEAR: near_text_handler(fs.vector_indexes(LAYOUT), lambda text, index: [1.0] * index.dimensions),
    }
    return translate(sparql, resolver=SchemaResolver.from_turtle(fs.ontology(LAYOUT), predicates=handlers))


def _diagnose(sparql: str, vocab: dict[str, Any] = VOCAB) -> list[tuple[str, str, str]]:
    found = call("diagnose", sparql, vocab, DEFAULT)
    return [(d["severity"], sparql[d["from"] : d["to"]], d["message"]) for d in found]


# ---------------------------------------------------------------------------
# The vocabulary
# ---------------------------------------------------------------------------


def test_version_2_is_version_1_and_the_extensions() -> None:
    v1 = editor_vocab(_bundle(), namespace=fs.EX, source="arangodb:x").model_dump()
    assert {k: v for k, v in VOCAB.items() if k != "extensions"} == v1
    by_name = {f"{e['prefix']}:{e['name']}": e for e in VOCAB["extensions"]}
    assert by_name["fn:matchesText"]["properties"] == ["Ticket.body", "Customer.name"]
    assert by_name["geof:distance"]["properties"] == ["Site.location"]


def test_every_function_the_translator_has_is_described() -> None:
    described = {e["namespace"] + e["name"] for e in VOCAB["extensions"] if e["kind"] == "function"}
    assert described == set(GEO_FUNCTION_IRIS)


def test_a_name_the_vocabulary_does_not_list_is_left_out() -> None:
    vocab = _vocab({MATCHES: ["Ticket.body", "Ticket.first name", "Ghost.body"]})
    assert vocab["extensions"][0]["properties"] == ["Ticket.body"]
    assert "nearText" not in {e["name"] for e in vocab["extensions"]}  # not registered: not described


def test_the_core_names_both_contracts() -> None:
    from .core_runner import CORE, run_node

    script = "process.stdout.write(require(process.argv[1]).VOCAB_CONTRACTS.join(' '))"
    assert run_node(script, str(CORE)).split() == [EDITOR_VOCAB_CONTRACT, EDITOR_VOCAB_CONTRACT_V2]


def test_an_iri_that_would_break_out_of_its_brackets_is_refused() -> None:
    bad = {**VOCAB, "extensions": [{**VOCAB["extensions"][0], "namespace": "urn:x> ?p ?o . <"}]}
    with pytest.raises(ValidationError):
        EditorVocabV2.model_validate(bad)


# ---------------------------------------------------------------------------
# Suggestions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("typed", ["fn:|", "fn:m|", "matc|", "|"])
def test_a_search_is_offered_where_a_predicate_goes(typed: str) -> None:
    labels = _labels("SELECT * WHERE { ?t a :Ticket ; " + typed)
    assert "fn:matchesText (:body …)" in labels
    assert "fn:matchesText (:name …)" not in labels  # a Customer's


def test_a_class_with_nothing_to_search_is_offered_no_search() -> None:
    assert _labels("SELECT * WHERE { ?s a :Site ; fn:|") == []
    assert _labels("SELECT * WHERE { ?t a :Ticket ; fn:|", _vocab({MATCHES: []})) == []


def test_without_a_class_every_searchable_property_is_offered_with_its_class() -> None:
    result = _suggest("SELECT * WHERE { (?t ?score) fn:m|")
    assert result is not None
    assert [(i["label"], i["hint"]) for i in result["items"]] == [
        ("fn:matchesText (:body …)", "Ticket"),
        ("fn:matchesText (:name …)", "Customer"),
    ]


def test_the_subject_of_a_scored_search_has_a_class_too() -> None:
    assert _labels("SELECT * WHERE { ?t a :Ticket . (?t ?score) fn:m|") == ["fn:matchesText (:body …)"]


@pytest.mark.parametrize(
    "doc",
    [
        "SELECT * WHERE { fn:|",
        "SELECT * WHERE { ?t fn:matchesText (:body fn:|",
        "SELECT * WHERE { ?t a :Ticket . FILTER(fn:|",
        "SELECT * WHERE { ?t a :Ticket ; geof:|",
    ],
)
def test_an_extension_is_not_offered_where_it_cannot_go(doc: str) -> None:
    assert _labels(doc) == []


def test_a_searchs_first_argument_is_a_property_it_can_search() -> None:
    query = "SELECT * WHERE { ?t a :Ticket ; fn:matchesText ("
    for typed in ("|", ":|", ":b|", "bo|"):
        assert _labels(query + typed) == [":body"], typed
    assert _labels(query + ":s|") == []  # :status has no index
    assert _labels(query + ':body "late" |') == []
    assert _labels(f"SELECT * WHERE {{ ?t a :Ticket ; fn:matchesText (<{fs.EX}|") == [f"<{fs.EX}body>"]


def test_the_functions_are_offered_in_an_expression_on_the_geometries_in_the_query() -> None:
    query = "SELECT * WHERE { ?s a :Site ; :location ?where . FILTER("
    everything = [f"geof:{n}(?where)" for n in ("distance", "sfWithin", "sfIntersects", "sfContains")]
    assert _labels(query + "geof:|") == everything
    assert "geof:sfWithin(?where)" in _labels(query + "sfw|")
    assert _labels("SELECT * WHERE { FILTER(geof:d|") == ["geof:distance(?…)"]


@pytest.mark.parametrize("typed", ["|", "u|", "uom:|", "uom:m|"])
def test_the_unit_of_a_distance_is_metres(typed: str) -> None:
    query = 'SELECT * WHERE { FILTER(geof:distance(?g, "POINT(1, 2)"^^geo:wktLiteral, '
    assert _labels(query + typed) == ["uom:metre"]


def test_a_version_1_vocabulary_offers_no_extension() -> None:
    v1 = {k: v for k, v in VOCAB.items() if k != "extensions"}
    assert _labels("SELECT * WHERE { ?t a :Ticket ; fn:|", v1) == []
    assert _suggest("SELECT * WHERE { ?t a :Ticket ; |", v1) is None
    assert _diagnose("SELECT * WHERE { ?t fn:nope (:body) }", v1) == []


# ---------------------------------------------------------------------------
# What is inserted
# ---------------------------------------------------------------------------


def test_accepting_a_search_declares_its_prefixes_and_places_the_caret() -> None:
    assert _accept("SELECT ?t WHERE { ?t a :Ticket ; fn:m| }", "fn:matchesText (:body …)") == (
        f"PREFIX fn: <{FN}>\nPREFIX : <{fs.EX}>\n"
        'SELECT ?t WHERE { ?t a :Ticket ; fn:matchesText (:body "|") }'
    )


def test_a_template_is_written_with_the_querys_own_prefixes() -> None:
    declared = (
        f"PREFIX s: <{FN}>\nPREFIX c: <{fs.EX}>\nPREFIX geo: <http://www.w3.org/2003/01/geo/wgs84_pos#>\n"
    )
    query = declared + "SELECT * WHERE { ?t a c:Ticket ; s:m| }"
    assert _accept(query, "fn:matchesText (:body …)").endswith('s:matchesText (c:body "|") }')
    # `geo:` means something else here, so the datatype is written in full.
    filled = _accept(declared + "SELECT * WHERE { FILTER(geof:sfC|) }", "geof:sfContains(?…)")
    assert filled.endswith(
        'geof:sfContains(?|, "POINT()"^^<http://www.opengis.net/ont/geosparql#wktLiteral>)) }'
    )


FILLED = {"matchesText": "late", "nearText": "late", "distance": "1 2", "sfContains": "1 2"}


@pytest.mark.parametrize("ext", VOCAB["extensions"], ids=lambda e: e["name"])
def test_everything_the_editor_inserts_translates(ext: dict[str, Any]) -> None:
    """Every property too: what is offered is what the translator accepts."""
    fill = FILLED.get(ext["name"], "0 0, 1 0, 1 1, 0 0")
    for name in ext["properties"]:
        cls, prop = name.split(".")
        if ext["kind"] == "predicate":
            doc, label = f"SELECT ?x WHERE {{ ?x a :{cls} ; fn:| }}", f"fn:{ext['name']} (:{prop} …)"
        else:
            doc = f"SELECT ?x WHERE {{ ?x a :{cls} ; :{prop} ?g . BIND(geof:| AS ?v) }}"
            label = f"geof:{ext['name']}(?g)"
        query = _accept(doc, label).replace("|", fill)
        if not query.startswith("PREFIX :"):
            query = query if f"PREFIX : <{fs.EX}>" in query else f"PREFIX : <{fs.EX}>\n" + query
        assert _translate(query).aql, query
        assert _diagnose(query) == [], query


# ---------------------------------------------------------------------------
# Prefixes and hover
# ---------------------------------------------------------------------------


def test_missing_prefixes_are_found_in_a_datatype_and_resolved_from_the_vocabulary() -> None:
    query = 'SELECT * WHERE { ?t fn:matchesText (:body "x") FILTER(?d = "1"^^geo:wktLiteral) }'
    found = call("resolvableMissingDeclarations", query, VOCAB)
    assert {r["prefix"]: r["iri"] for r in found["resolvable"]} == {
        "fn": FN,
        "geo": "http://www.opengis.net/ont/geosparql#",
    }
    assert call("resolvableMissingDeclarations", query)["unknown"] == ["fn"]  # version 1 cannot know it


def test_hovering_an_extension_explains_it() -> None:
    query = "SELECT * WHERE { ?t fn:nearText (:body) }"
    info = call("hoverInfo", query, query.index("near"), VOCAB)
    assert info["iri"] == NEAR
    assert info["signature"] == '(?entity ?score) fn:nearText (:property "text" k)'
    assert "approximate" in info["doc"]
    assert "doc" not in call("hoverInfo", "xsd:date", 2, VOCAB)


# ---------------------------------------------------------------------------
# Mistakes
# ---------------------------------------------------------------------------

REFUSED = {
    "an unknown search": ("?x a :Ticket ; fn:nearestText (:body 'late' 3) .", "fn:nearestText", "does not exist"),
    "an unknown function": ("?x a :Site ; :location ?g FILTER(geof:touches(?g, ?g))", "geof:touches", "does not"),
    "no k": ("?x a :Ticket ; fn:nearText (:body 'late') .", "fn:nearText", "needs k"),
    "no k after a comment": ("?x a :Ticket ; fn:nearText (:body # k?\n 'late') .", "fn:nearText", "needs k"),
    "no words": ("?x a :Ticket ; fn:matchesText (:body) .", "fn:matchesText", "needs words"),
    "nothing": ("?x a :Ticket ; fn:nearText () .", "fn:nearText", "needs property and text and k"),
    "too many": ("?x a :Ticket ; fn:matchesText (:body 'late' 3 4) .", "fn:matchesText", "at most 3"),
    "no class": ("?x fn:matchesText (:body 'late') .", "fn:matchesText", "needs the class of ?x"),
    "no class for a scored search": ("(?x ?s) fn:matchesText (:body 'late') .", "fn:matchesText", "class of ?x"),
}  # fmt: skip


@pytest.mark.parametrize(("pattern", "marked", "says"), REFUSED.values(), ids=REFUSED)
def test_what_the_editor_calls_an_error_is_refused(pattern: str, marked: str, says: str) -> None:
    query = fs.PREFIXES + "SELECT ?x WHERE { " + pattern + " }"
    [(severity, text, message)] = _diagnose(query)
    assert (severity, text) == ("error", marked)
    assert says in message
    with pytest.raises(UnsupportedSparqlError):
        _translate(query)


def test_a_property_that_cannot_be_searched_is_a_warning_that_names_those_that_can() -> None:
    query = fs.PREFIXES + "SELECT ?x WHERE { ?x a :Ticket ; fn:matchesText (:status 'open') }"
    assert _diagnose(query) == [
        (
            "warning",
            ":status",
            "fn:matchesText cannot search status of Ticket here. It can search Ticket.body.",
        )
    ]
    with pytest.raises(UnsupportedSparqlError):
        _translate(query)
    [(_, _, message)] = _diagnose(query, _vocab({MATCHES: []}))
    assert message.endswith("It can search nothing in this database.")


@pytest.mark.parametrize("question", fs.questions(), ids=lambda q: q["id"])
def test_the_field_service_questions_have_no_mistakes(question: dict[str, Any]) -> None:
    """Except G7, which asks for a function there is not."""
    found = _diagnose(fs.PREFIXES + question["sparql"])
    assert [d[1] for d in found] == (["geof:sfTouches"] if question["id"] == "G7" else [])


@pytest.mark.parametrize(
    "pattern",
    [
        "?x a :Ticket ; fn:nearText (:body 'late'",  # still being typed
        "?x a :Ticket ; fn:nearText",
        "?x a :Ticket . # fn:nope",
        "?x :body 'fn:nope' .",
        "?x fn:matchesText (:body 'late') . ?x a :Ticket .",
        "?x :status 'open' ; a :Ticket ; fn:matchesText (:body 'late') .",
        f"?x a :Ticket ; fn:matchesText (<{fs.EX}body> 'don\\'t (stop)'@en 5) .",
        "?x a :Ticket ; fn:matchesText (:body # which\n 'late') .",
    ],
)
def test_nothing_is_said_of_a_correct_or_unfinished_search(pattern: str) -> None:
    assert _diagnose(fs.PREFIXES + "SELECT ?x WHERE { " + pattern) == []
