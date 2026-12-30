"""Samples written from a mapping (PRD §10.7).

The offer is that a sample runs, so each is translated here, and what the
counts rule out must not appear.
"""

from __future__ import annotations

from typing import Any

import pytest

from arango_sparql.api import translate
from arango_sparql.schema.sample_queries import sample_queries
from arango_sparql.translate.mapping import MappingBundle
from arango_sparql.translate.resolver import SchemaResolver

NS = "urn:arango-sparql:concept#"


def _prop(name: str, kind: str = "string", **extra: Any) -> dict[str, Any]:
    return {"name": name, "type": kind, "presence": {"count": 5, "sampled": 5}, **extra}


ENTITIES = {
    "Person": [_prop("age", "integer"), _prop("full_name"), _prop("city"), _prop("email", indexed=True)],
    "Company": [_prop("name")],
    "Town": [_prop("label")],
    "Ghost": [_prop("name")],
}
#: name: (domain, range, edges)
RELATIONSHIPS = {
    "KNOWS": ("Person", "Person", 9),
    "WORKS_AT": ("Person", "Company", 7),
    "BASED_IN": ("Company", "Town", 3),
    "HAUNTS": ("Ghost", "Town", 50),
    "UNUSED": ("Person", "Town", 0),
    "TOUCHES": ("Any", "Any", 99),
}
SIZES = {"Person": 20, "Company": 5, "Town": 4, "Ghost": 0}


def _bundle(
    entities: dict[str, list[dict[str, Any]]] = ENTITIES,
    relationships: dict[str, tuple[str, str, int]] = RELATIONSHIPS,
    sizes: dict[str, int] | None = SIZES,
) -> MappingBundle:
    metadata = {
        "statistics": {
            "entities": {name: {"estimated_count": n} for name, n in (sizes or {}).items()},
            "relationships": {name: {"edge_count": n} for name, (_, _, n) in relationships.items()},
        }
    }
    return MappingBundle(
        conceptual_schema={
            "entities": [{"name": name, "properties": props} for name, props in entities.items()],
            "relationships": [
                {"type": name, "fromEntity": a, "toEntity": b} for name, (a, b, _) in relationships.items()
            ],
        },
        physical_mapping={
            "entities": {
                name: {
                    "style": "COLLECTION",
                    "collectionName": f"c_{name}",
                    "properties": {p["name"]: {"field": p["name"]} for p in props},
                }
                for name, props in entities.items()
            },
            "relationships": {
                name: {"style": "DEDICATED_COLLECTION", "edgeCollectionName": f"e_{name}"}
                for name in relationships
            },
        },
        metadata=metadata if sizes is not None else {},
    )


def _samples(bundle: MappingBundle, **kwargs: Any) -> dict[str, str]:
    return {s.id: s.sparql for s in sample_queries(bundle, namespace=NS, **kwargs)}


def test_every_sample_translates() -> None:
    bundle = _bundle()
    resolver = SchemaResolver.from_mapping_bundle(bundle)
    samples = _samples(bundle, answers=lambda _: True)
    assert list(samples) == [
        "list", "count", "filter", "group", "link", "optional", "link-count", "path", "two-links",
    ]  # fmt: skip
    for sparql in samples.values():
        aql = translate(sparql, resolver=resolver).aql
        assert "Document" not in aql


def test_the_first_is_a_list_of_the_largest_class_by_name() -> None:
    [first, *_] = sample_queries(_bundle(), namespace=NS)
    assert first.sparql == (
        f"PREFIX : <{NS}>\n\nSELECT ?item ?full_name ?city ?email WHERE {{\n  ?item a :Person ;\n"
        "        :full_name ?full_name ;\n        :city ?city ;\n        :email ?email .\n}\nLIMIT 25\n"
    )


def test_nothing_the_counts_call_empty_is_used() -> None:
    text = "".join(_samples(_bundle(), answers=lambda _: True).values())
    for absent in (":Ghost", ":HAUNTS", ":UNUSED"):
        assert absent not in text


def test_a_relationship_with_an_unknown_end_is_not_used() -> None:
    assert ":TOUCHES" not in "".join(_samples(_bundle()).values())


def test_grouping_skips_keys_titles_and_numbers() -> None:
    assert ":city ?city" in _samples(_bundle())["group"]
    keys = {"Person": [_prop("name"), _prop("email", indexed=True), _prop("age", "integer")]}
    assert "group" not in _samples(_bundle(keys, {}, {"Person": 1}))


@pytest.mark.parametrize(
    "prop",
    [
        _prop("tags", "object"),
        _prop("nicknames", multiValued=True),
        {"name": "note", "type": "string", "presence": {"count": 2, "sampled": 5}},
    ],
)
def test_a_property_that_would_change_the_rows_is_not_shown(prop: dict[str, Any]) -> None:
    first = _samples(_bundle({"Person": [prop, _prop("name")]}, {}, {"Person": 1}))["list"]
    assert f":{prop['name']}" not in first and ":name ?name" in first


def test_a_property_named_like_a_variable_of_the_template_stays_apart() -> None:
    bundle = _bundle({"Order": [_prop("item"), _prop("order-no")]}, {}, {"Order": 1})
    assert "SELECT ?item ?item_value ?order_no WHERE" in _samples(bundle)["list"]
    translate(_samples(bundle)["list"], resolver=SchemaResolver.from_mapping_bundle(bundle))


def test_without_counts_the_class_is_one_that_links_to_another() -> None:
    relationships = {"BASED_IN": ("Company", "Town", 0)}
    bundle = _bundle(relationships=relationships, sizes=None)
    samples = _samples(bundle)
    assert "?item a :Company" in samples["list"] and ":BASED_IN" in samples["link"]


def test_a_refused_sample_is_left_out() -> None:
    assert "filter" not in _samples(_bundle(), translates=lambda q: "FILTER" not in q)


def test_two_relationships_are_offered_only_when_they_meet() -> None:
    assert "two-links" not in _samples(_bundle())
    assert "two-links" not in _samples(_bundle(), answers=lambda _: False)
    tried: list[str] = []
    many = {f"R{i}": ("Person", "Company", 9) for i in range(9)} | {"BASED_IN": ("Company", "Town", 3)}
    _samples(_bundle(relationships=many), answers=lambda q: bool(tried.append(q)))
    assert len(tried) == 3


def test_an_empty_mapping_has_none() -> None:
    assert _samples(_bundle({}, {}, {})) == {}
    assert _samples(_bundle(sizes=dict.fromkeys(ENTITIES, 0))) == {}
