"""Under a control plane ``/schema/properties`` returns no stored values (PRD §8.7, #299).

It reads documents of any collection, with no tenant filter, and every user
there reads with the deployment's own credential.
"""

from __future__ import annotations

from typing import Any

import pytest

from arango_sparql.service.routes.schema import _sample_properties
from tests.test_control_plane_mode import (  # noqa: F401 — pytest fixtures
    _bearer,
    _FakeDb,
    client,
    governed,
)

# Imported fixtures are requested by name.
# ruff: noqa: F811

ROWS = [{"_key": "1", "org": "globex", "name": "Grace Hopper", "address": {"city": "Arlington"}}]


@pytest.fixture
def rows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_FakeDb, "execute", lambda self, *_a, **_k: iter(ROWS))


def test_the_property_catalog_has_no_stored_values(governed: Any, client: Any, rows: None) -> None:
    r = client.get("/schema/properties?collection=members", headers=_bearer("tok-alice"))
    assert r.status_code == 200, r.text
    assert r.json()["properties"] == {
        "org": {"field": "org", "type": "string", "required": True},
        "name": {"field": "name", "type": "string", "required": True},
        "address": {"field": "address", "type": "object", "required": True},
    }
    for value in ("globex", "Grace Hopper", "Arlington"):
        assert value not in r.text


def test_without_a_control_plane_the_sample_stays(rows: None) -> None:
    assert _sample_properties(_FakeDb("lib"), "members", 5)["name"]["sample"] == "Grace Hopper"
