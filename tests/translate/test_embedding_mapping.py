"""A property mapping's ``embedding`` (PRD §6.9.5): which text a vector was made
from, and by which model. What the catalog reads from it is tested in
``tests/schema/test_search_catalog.py``."""

from __future__ import annotations

from typing import Any

import pytest

from arango_sparql.translate.csi import mapping_bundle_from_csi
from arango_sparql.translate.mapping import MappingError, mapping_from_wire_dict, mapping_to_wire_dict


def _csi(version: str, embedding: Any) -> dict[str, Any]:
    properties = {"body": {}, "vector": {"field": "vec", "embedding": embedding}}
    ticket = {"style": "COLLECTION", "collectionName": "tickets", "properties": properties}
    return {
        "csiVersion": version,
        "conceptualModel": {"entities": [{"name": "Ticket"}], "relationships": []},
        "arangoPhysicalMapping": {"entities": {"Ticket": ticket}, "relationships": {}},
        "provenance": {},
    }


@pytest.mark.parametrize(
    "embedding",
    [
        {},
        {"of": "body", "space": "minilm", "metric": "l2", "dimensions": 384, "index": "vec_index"},
        {"dimensions": 384, "metric": "innerProduct", "x-source": "index"},
    ],
)
def test_a_csi_document_may_declare_an_embedding(embedding: dict[str, Any]) -> None:
    bundle = mapping_bundle_from_csi(_csi("1.3", embedding))
    assert bundle.entities()["Ticket"]["properties"]["vector"]["embedding"] == embedding
    # The declaration survives the wire format a client sends back.
    assert mapping_from_wire_dict(mapping_to_wire_dict(bundle)).physical_mapping == bundle.physical_mapping


@pytest.mark.parametrize("version", ["1", "1.1", "1.2"])
def test_an_embedding_needs_csi_1_3(version: str) -> None:
    with pytest.raises(MappingError, match="'vector'.*'embedding', which needs csiVersion '1.3'"):
        mapping_bundle_from_csi(_csi(version, {"of": "body"}))


@pytest.mark.parametrize(
    ("embedding", "says"),
    [
        (None, "must be an object"),
        ("body", "must be an object"),
        ({"model": "minilm"}, "unknown key(s) ['model']"),
        ({"of": "gone"}, "not another property"),
        ({"of": "vector"}, "not another property"),
        ({"of": ["body"]}, "of ['body']"),
        ({"space": ""}, "space ''"),
        ({"index": None}, "index None"),
        ({"metric": "euclidean"}, "metric 'euclidean'"),
        ({"metric": 1}, "metric 1"),
        ({"dimensions": 0}, "dimensions 0"),
        ({"dimensions": True}, "dimensions True"),
        ({"dimensions": "384"}, "dimensions '384'"),
    ],
)
def test_a_malformed_declaration_is_refused_at_import(embedding: Any, says: str) -> None:
    with pytest.raises(MappingError) as refusal:
        mapping_bundle_from_csi(_csi("1.3", embedding))
    assert says in str(refusal.value) and "'vector'" in str(refusal.value)
