"""The catalog of searchable properties, read from a real ArangoDB (PRD §6.9.5).

What the catalog says is checked by searching. For every way a view can index a
field, the analyzer it records finds the one right document with a score, and
where it records none, no analyzer of the view does: it finds nothing, or
another document too, or scores it 0. Then the whole way: the field service
database is analysed, and the text questions are answered from the catalog.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from typing import Any

import pytest
from arango_query_core import record_search_indexes

from arango_sparql.api import translate
from arango_sparql.schema import (
    acquire_mapping_bundle,
    analyzer_available,
    db_counts_fingerprint,
    db_shape_fingerprint,
    search_catalog,
    text_indexes,
)
from arango_sparql.translate.predicates import text_match_handler
from arango_sparql.translate.resolver import SchemaResolver
from tests.helpers import field_service as fs
from tests.integration.conftest import (
    DEFAULT_ARANGO_PASSWORD,
    DEFAULT_ARANGO_URL,
    DEFAULT_ARANGO_USER,
    arangodb_reachable,
    integration_enabled,
    refuse_remote_target,
    try_boot_arangodb_via_compose,
    vector_database,
)

pytestmark = pytest.mark.integration

DATA = fs.field_service()
MATCHES_TEXT = "urn:arango-sparql:fn#matchesText"
_DB = "sparql_search_catalog"
_READER = "sparql_search_catalog_reader"


@pytest.fixture(scope="module")
def client() -> Any:
    if not integration_enabled():
        pytest.skip("set RUN_INTEGRATION=1 to enable integration tests")
    if not arangodb_reachable() and not try_boot_arangodb_via_compose():
        pytest.skip(f"ArangoDB at {DEFAULT_ARANGO_URL} is unreachable and could not be booted")
    from arango import ArangoClient

    refuse_remote_target(DEFAULT_ARANGO_URL)
    return ArangoClient(hosts=DEFAULT_ARANGO_URL)


def _open(client: Any, name: str) -> Any:
    return client.db(name, username=DEFAULT_ARANGO_USER, password=DEFAULT_ARANGO_PASSWORD)


@pytest.fixture(scope="module")
def db(client: Any) -> Iterator[Any]:
    """A database of its own: an analysis reads every collection and view."""
    system = _open(client, "_system")
    system.delete_database(_DB, ignore_missing=True)
    system.create_database(_DB)
    try:
        yield _open(client, _DB)
    finally:
        system.delete_database(_DB)


# ---------------------------------------------------------------------------
# The rules, against searches
# ---------------------------------------------------------------------------

_FNP = ["frequency", "norm", "position"]
_TEXT = {"locale": "en", "case": "lower", "stemming": True}
_ANALYZERS: dict[str, tuple[str, dict[str, Any], list[str]]] = {
    "unscored": ("text", _TEXT, []),
    "freq": ("text", _TEXT, ["frequency"]),
    "edge": ("text", {**_TEXT, "edgeNgram": {"min": 2, "max": 4, "preserveOriginal": False}}, _FNP),
    "seg": ("segmentation", {"break": "alpha", "case": "lower"}, _FNP),
    "spaces": ("delimiter", {"delimiter": " "}, _FNP),
    "commas": ("delimiter", {"delimiter": ","}, _FNP),
    "grams": ("ngram", {"min": 2, "max": 3, "preserveOriginal": False, "streamType": "utf8"}, _FNP),
    "pipe": (
        "pipeline",
        {
            "pipeline": [
                {"type": "norm", "properties": {"locale": "en", "case": "lower"}},
                {"type": "text", "properties": _TEXT},
            ]
        },
        _FNP,
    ),
}
_TERMS = "late delivery"
_RIGHT = "the delivery was late today"
#: Has every pair and triple of letters of the terms, but not the word "delivery".
_WRONG = "late deliverance every night"
_BOTH = {"body": 1, "n": {"note": 1, "deep": {"x": 1}}, "title": 1}

_LINKS: list[tuple[dict[str, Any], str, str | None]] = [
    ({"fields": {"body": {"analyzers": ["text_en"]}}}, "body", "text_en"),
    ({"analyzers": ["text_en"], "fields": {"body": {}}}, "body", "text_en"),
    ({"analyzers": ["text_en"], "fields": {"body": {}}}, "title", None),
    ({"analyzers": ["text_en"], "fields": {"n": {"fields": {"note": {}}}}}, "n.note", "text_en"),
    (
        {"analyzers": ["text_en"], "fields": {"n": {"analyzers": ["seg"], "fields": {"note": {}}}}},
        "n.note",
        "seg",
    ),
    ({"analyzers": ["text_en"], "includeAllFields": True}, "n.deep.x", "text_en"),
    ({"analyzers": ["text_en"], "includeAllFields": True, "fields": {"n": {}}}, "n.note", "text_en"),
    (
        {"analyzers": ["text_en"], "includeAllFields": True, "fields": {"n": {"analyzers": ["seg"]}}},
        "n.deep.x",
        "seg",
    ),
    (
        {"analyzers": ["text_en"], "includeAllFields": True, "fields": {"n": {"includeAllFields": False}}},
        "n.note",
        None,
    ),
    ({"analyzers": ["text_en"], "fields": {"n": {}}}, "n.note", None),
    ({"includeAllFields": True}, "body", None),
    ({"analyzers": ["identity", "seg", "text_en"], "fields": {"body": {}}}, "body", "seg"),
    *(
        ({"fields": {"body": {"analyzers": [name]}}}, "body", name if usable else None)
        for name, usable in [
            ("freq", True),
            ("seg", True),
            ("spaces", True),
            ("pipe", True),
            ("identity", False),
            ("unscored", False),
            ("edge", False),
            ("grams", False),
            ("commas", False),
        ]
    ),
]

_INDEXES: list[tuple[dict[str, Any], str, str | None]] = [
    ({"fields": [{"name": "body", "analyzer": "text_en"}]}, "body", "text_en"),
    ({"fields": [{"name": "body", "analyzer": "text_en", "features": []}]}, "body", None),
    ({"fields": ["body"]}, "body", None),
    ({"fields": ["body"], "analyzer": "text_en"}, "body", "text_en"),
    ({"fields": ["body"], "analyzer": "text_en"}, "title", None),
    ({"includeAllFields": True, "analyzer": "text_en"}, "n.note", "text_en"),
    ({"fields": [{"name": "n", "includeAllFields": True, "analyzer": "seg"}]}, "n.deep.x", "seg"),
]


def _with_text(shape: Any, text: str) -> Any:
    return {k: _with_text(v, text) for k, v in shape.items()} if isinstance(shape, dict) else text


@pytest.fixture(scope="module")
def texts(db: Any) -> Any:
    for name, (kind, properties, features) in _ANALYZERS.items():
        db.create_analyzer(name, kind, properties, features)
    collection = db.create_collection("texts")
    collection.insert_many(
        [{"_key": "right", **_with_text(_BOTH, _RIGHT)}, {"_key": "wrong", **_with_text(_BOTH, _WRONG)}]
    )
    return collection


def _finds_the_right_one(db: Any, view: str, field: str, analyzer: str) -> bool:
    """Whether the search the translator writes gives the right answer."""
    query = (
        f"FOR d IN @@view SEARCH LENGTH(TOKENS(@t, @a)) > 0 AND ANALYZER(TOKENS(@t, @a) ALL == d.{field}, @a) "
        "OPTIONS { waitForSync: true } RETURN [d._key, BM25(d)]"
    )
    rows = list(db.aql.execute(query, bind_vars={"@view": view, "t": _TERMS, "a": analyzer}))
    return [key for key, _ in rows] == ["right"] and rows[0][1] > 0


def _recorded(db: Any, field: str) -> str | None:
    entity: dict[str, Any] = {
        "style": "COLLECTION",
        "collectionName": "texts",
        "properties": {"p": {"path": field.split(".")}},
    }
    record_search_indexes(db, {"entities": {"Text": entity}})
    entries = entity.get("textIndexes", [])
    assert all(e["view"] == "probe" and e["fields"] == [field] for e in entries)
    return entries[0]["analyzer"] if entries else None


def _check(db: Any, field: str, expected: str | None, used: list[str]) -> None:
    assert _recorded(db, field) == expected
    if expected is not None:
        assert _finds_the_right_one(db, "probe", field, expected)
    else:
        assert not any(_finds_the_right_one(db, "probe", field, analyzer) for analyzer in used)


@pytest.mark.parametrize(("link", "field", "expected"), _LINKS, ids=str)
def test_a_view_is_read_as_arangodb_applies_it(
    db: Any, texts: Any, link: dict[str, Any], field: str, expected: str | None
) -> None:
    db.create_arangosearch_view("probe", {"links": {"texts": link}})
    try:
        _check(db, field, expected, ["text_en", "identity", *_ANALYZERS])
    finally:
        db.delete_view("probe")


@pytest.mark.parametrize(("index", "field", "expected"), _INDEXES, ids=str)
def test_a_search_alias_view_is_read_as_arangodb_applies_it(
    db: Any, texts: Any, index: dict[str, Any], field: str, expected: str | None
) -> None:
    created = texts.add_index({"type": "inverted", "name": "inv", **index})
    try:
        db.create_view("probe", "search-alias", {"indexes": [{"collection": "texts", "index": "inv"}]})
        _check(db, field, expected, ["text_en", "identity"])
    finally:
        db.delete_view("probe", ignore_missing=True)
        texts.delete_index(created["id"])


def test_an_analyzer_kept_in_the_system_database_is_recognised(client: Any, db: Any, texts: Any) -> None:
    system = _open(client, "_system")
    name = "sparql_catalog_shared"
    system.delete_analyzer(name, force=True, ignore_missing=True)
    system.create_analyzer(name, "text", _TEXT, _FNP)
    try:
        for reference in (f"::{name}", f"_system::{name}"):
            db.create_arangosearch_view(
                "probe", {"links": {"texts": {"fields": {"body": {"analyzers": [reference]}}}}}
            )
            try:
                recorded = _recorded(db, "body")
                assert recorded is not None and recorded.endswith(f"::{name}")
                assert _finds_the_right_one(db, "probe", "body", recorded)
            finally:
                db.delete_view("probe")
    finally:
        system.delete_analyzer(name, force=True)


def test_a_user_who_may_not_read_a_collection_gets_no_search_on_it(
    client: Any, db: Any, texts: Any, caplog: pytest.LogCaptureFixture
) -> None:
    system = _open(client, "_system")
    password = os.urandom(12).hex()
    db.create_arangosearch_view(
        "probe", {"links": {"texts": {"analyzers": ["text_en"], "includeAllFields": True}}}
    )
    system.delete_user(_READER, ignore_missing=True)
    system.create_user(_READER, password)
    try:
        system.update_permission(_READER, "ro", _DB)
        system.update_permission(_READER, "none", _DB, "texts")
        assert _recorded(client.db(_DB, username=_READER, password=password), "body") is None
        assert _recorded(db, "body") == "text_en"
    finally:
        system.delete_user(_READER)
        db.delete_view("probe")


def test_the_live_fingerprints_follow_the_views(db: Any, texts: Any) -> None:
    if not analyzer_available():
        pytest.skip("live fingerprints come from arangodb-schema-analyzer")

    def both() -> tuple[str | None, str | None]:
        return db_shape_fingerprint(db), db_counts_fingerprint(db)

    def link(analyzer: str) -> dict[str, Any]:
        return {"links": {"texts": {"fields": {"body": {"analyzers": [analyzer]}}}}}

    before = both()
    assert None not in before
    db.create_arangosearch_view("probe", link("text_en"))
    try:
        created = both()
        db.update_view("probe", {**link("text_en"), "commitIntervalMsec": 777})
        assert both() == created  # how it is maintained changes no answer
        texts.insert({"_key": "extra", "body": "row churn"})
        churned = both()
        texts.delete("extra")
        assert churned[0] == created[0] and churned[1] != created[1]
        db.replace_view("probe", link("seg"))
        replaced = both()
    finally:
        db.delete_view("probe")
    for old, new, newer in zip(before, created, replaced, strict=True):
        assert len({old, new, newer}) == 3
    assert both() == before


# ---------------------------------------------------------------------------
# The whole way
# ---------------------------------------------------------------------------


def _expected(layout: fs.Layout, kind: str, prop: str, *classes: str) -> tuple[str, str, tuple[str, ...]]:
    names = classes if layout.labelled else tuple(f"FieldService{cls}" for cls in classes)
    return kind, prop, tuple(sorted(f"{name}.{prop}" for name in names))


def _check_the_field_service(db: Any, layout: fs.Layout, *, vectors: bool) -> None:
    catalog = search_catalog(acquire_mapping_bundle(db, strategy="analyzer"))
    # A labelled layout has every class on the collection that has the indexes,
    # and still only those with the property are searchable.
    for kind, _, names in (
        _expected(layout, "text", "body", "Note", "Ticket"),
        _expected(layout, "geo", "location", "Site"),
        _expected(layout, "vector", "bodyEmbedding", *(("Note", "Ticket") if vectors else ())),
    ):
        assert catalog.names(kind) == names, kind  # type: ignore[arg-type]
    assert all(p.indexed and p.index for p in catalog.properties)
    assert {(p.metric, p.dimensions) for p in catalog.of("vector")} == (
        {("cosine", fs.DIMENSIONS)} if vectors else set()
    )

    indexes = text_indexes(catalog)
    assert indexes == {name: (index,) for name, index in fs.text_indexes(layout).items()}
    handler = text_match_handler(indexes)
    resolver = SchemaResolver.from_turtle(fs.ontology(layout), predicates={MATCHES_TEXT: handler})
    asked = [q for q in fs.questions(needs=["text"]) if "answer" in q]
    assert asked
    for question in asked:
        result = translate(fs.PREFIXES + question["sparql"], resolver=resolver)
        rows = db.aql.execute(result.aql, bind_vars=result.bind_vars)
        found = [row["x"].removeprefix(fs.EX) for row in rows]
        assert sorted(found) == sorted(question["answer"]), question["id"]


@pytest.mark.parametrize("layout", fs.LAYOUTS, ids=str)
def test_an_analysed_database_answers_the_text_questions(client: Any, layout: fs.Layout) -> None:
    if not analyzer_available():
        pytest.skip("arangodb-schema-analyzer not installed")
    name = f"{_DB}_{layout.name}"
    system = _open(client, "_system")
    system.delete_database(name, ignore_missing=True)
    system.create_database(name)
    try:
        db = _open(client, name)
        fs.load(db, DATA, layout)
        _check_the_field_service(db, layout, vectors=False)
    finally:
        system.delete_database(name)


@pytest.mark.parametrize("layout", fs.LAYOUTS, ids=str)
def test_an_analysed_database_lists_its_vector_indexes(layout: fs.Layout) -> None:
    if not analyzer_available():
        pytest.skip("arangodb-schema-analyzer not installed")
    with vector_database(f"{_DB}_vector_{layout.name}") as db:
        fs.load(db, DATA, layout, vector_lists=1)
        _check_the_field_service(db, layout, vectors=True)
