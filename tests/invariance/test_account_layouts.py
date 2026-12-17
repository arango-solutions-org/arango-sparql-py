"""The same accounts, stored two ways, answer the same conceptual question.

``#4`` is one ``accounts`` collection with a ``type`` field (labelled property
graph). ``#5`` is a collection per kind (property graph). The business keys
are ``accountId`` and ``customerId``. The store ids differ; the projected
keys do not.

Set ``RUN_INTEGRATION=1``. The databases are ``cgv_tax_lpg`` and ``cgv_tax_pg``
on the local ArangoDB the rest of the suite uses.
"""

from __future__ import annotations

import pytest

from arango_sparql.api import translate
from arango_sparql.translate.graph_shape import widen_projection
from arango_sparql.translate.resolver import SchemaResolver
from tests.integration.conftest import (
    DEFAULT_ARANGO_PASSWORD,
    DEFAULT_ARANGO_URL,
    DEFAULT_ARANGO_USER,
    arangodb_reachable,
    integration_enabled,
)

pytestmark = pytest.mark.integration

NS = "https://example.org/bank#"
LPG_DB = "cgv_tax_lpg"
PG_DB = "cgv_tax_pg"

# Each kind is its own branch, so the graph can tell a checking account from a
# savings account. The shared variables are the business keys.
SPARQL = f"""
PREFIX : <{NS}>
SELECT ?accountId ?name ?fullName WHERE {{
  {{
    ?checking a :CheckingAccount ; :accountId ?accountId ; :name ?name ; :hasCustomer ?customer .
  }} UNION {{
    ?savings a :SavingsAccount ; :accountId ?accountId ; :name ?name ; :hasCustomer ?customer .
  }}
  ?customer a :Customer ; :customerId ?customerId ; :fullName ?fullName .
}}
"""

# The picture the canvas draws. Physical mapping is the only difference.
_CONCEPTUAL = f"""
@prefix : <{NS}> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix phys: <https://arango.solutions/phys#> .

:Account a owl:Class ; phys:mappingStyle "UNION" ; owl:hasKey ( :accountId ) .
:CheckingAccount a owl:Class ; rdfs:subClassOf :Account .
:SavingsAccount a owl:Class ; rdfs:subClassOf :Account .
:Customer a owl:Class ; owl:hasKey ( :customerId ) .
:accountId a owl:DatatypeProperty ; rdfs:domain :Account .
:name a owl:DatatypeProperty ; rdfs:domain :Account .
:customerId a owl:DatatypeProperty ; rdfs:domain :Customer .
:fullName a owl:DatatypeProperty ; rdfs:domain :Customer .
:hasCustomer a owl:ObjectProperty ; rdfs:domain :Account ; rdfs:range :Customer ;
    phys:edgeCollectionName "hasCustomer" .
"""

_LPG = """
:CheckingAccount phys:collectionName "accounts" ; phys:mappingStyle "LABEL" ;
    phys:typeField "type" ; phys:typeValue "checking" .
:SavingsAccount phys:collectionName "accounts" ; phys:mappingStyle "LABEL" ;
    phys:typeField "type" ; phys:typeValue "savings" .
:Customer phys:collectionName "customers" ; phys:mappingStyle "COLLECTION" .
"""

_PG = """
:CheckingAccount phys:collectionName "CheckingAccount" ; phys:mappingStyle "COLLECTION" .
:SavingsAccount phys:collectionName "SavingsAccount" ; phys:mappingStyle "COLLECTION" .
:Customer phys:collectionName "Customer" ; phys:mappingStyle "COLLECTION" .
"""


def _turtle(layout: str) -> str:
    return _CONCEPTUAL + (_LPG if layout == "lpg" else _PG)


def _db(client, name: str):
    system = client.db("_system", username=DEFAULT_ARANGO_USER, password=DEFAULT_ARANGO_PASSWORD)
    if not system.has_database(name):
        system.create_database(name)
    return client.db(name, username=DEFAULT_ARANGO_USER, password=DEFAULT_ARANGO_PASSWORD)


def _reset(db, name: str, *, edge: bool = False) -> None:
    if db.has_collection(name):
        db.delete_collection(name)
    db.create_collection(name, edge=edge)


def _load(db, layout: str) -> None:
    """Two accounts held by one customer. The keys are the business keys."""
    accounts = "accounts" if layout == "lpg" else None
    customers = "customers" if layout == "lpg" else "Customer"
    for name in ("accounts", "CheckingAccount", "SavingsAccount", "customers", "Customer", "hasCustomer"):
        if db.has_collection(name):
            db.delete_collection(name)
    _reset(db, customers)
    _reset(db, "hasCustomer", edge=True)
    db.collection(customers).insert({"_key": "C-1", "customerId": "C-1", "fullName": "Ada Lovelace"})
    held = [
        ("A-100", "checking", "CheckingAccount", "Household"),
        ("A-200", "savings", "SavingsAccount", "Rainy day"),
    ]
    for key, kind, collection, name in held:
        target = accounts or collection
        if not db.has_collection(target):
            _reset(db, target)
        body = {"_key": key, "accountId": key, "name": name}
        if layout == "lpg":
            body["type"] = kind
        db.collection(target).insert(body)
        db.collection("hasCustomer").insert({"_from": f"{target}/{key}", "_to": f"{customers}/C-1"})


def _rows(db, layout: str, sparql: str) -> list[dict]:
    resolver = SchemaResolver.from_turtle(_turtle(layout))
    translated = translate(sparql, resolver=resolver)
    try:
        return list(db.aql.execute(translated.aql, bind_vars=translated.bind_vars))
    except Exception as exc:  # noqa: BLE001 — the AQL is the diagnosis
        raise AssertionError(f"{layout} AQL failed: {exc}\n{translated.aql}") from exc


def _projected(rows: list[dict]) -> list[tuple]:
    return sorted((r["accountId"], r["name"], r["fullName"]) for r in rows)


@pytest.fixture(scope="module")
def layouts():
    if not integration_enabled():
        pytest.skip("set RUN_INTEGRATION=1 to materialise the two account layouts")
    if not arangodb_reachable():
        pytest.skip(f"ArangoDB at {DEFAULT_ARANGO_URL} is not reachable")
    from arango import ArangoClient

    client = ArangoClient(hosts=DEFAULT_ARANGO_URL)
    loaded = {}
    for name, layout in ((LPG_DB, "lpg"), (PG_DB, "pg")):
        db = _db(client, name)
        _load(db, layout)
        loaded[layout] = db
    yield loaded
    client.close()


def test_the_projected_business_keys_match(layouts) -> None:
    lpg = _projected(_rows(layouts["lpg"], "lpg", SPARQL))
    pg = _projected(_rows(layouts["pg"], "pg", SPARQL))
    assert (
        lpg
        == pg
        == [
            ("A-100", "Household", "Ada Lovelace"),
            ("A-200", "Rainy day", "Ada Lovelace"),
        ]
    )


def test_the_store_ids_differ_and_the_widened_keys_do_not(layouts) -> None:
    widened = widen_projection(SPARQL)
    assert widened is not None
    lpg = _rows(layouts["lpg"], "lpg", widened)
    pg = _rows(layouts["pg"], "pg", widened)

    def signature(rows: list[dict]) -> list[tuple]:
        return sorted((r["accountId"], r["name"], r["customerId"], r["fullName"]) for r in rows)

    assert signature(lpg) == signature(pg)

    assert {r.get("checking") for r in lpg} == {"accounts/A-100", None}
    assert {r.get("savings") for r in lpg} == {"accounts/A-200", None}
    assert {r.get("checking") for r in pg} == {"CheckingAccount/A-100", None}
    assert {r.get("savings") for r in pg} == {"SavingsAccount/A-200", None}
    assert {r["customer"] for r in lpg} == {"customers/C-1"}
    assert {r["customer"] for r in pg} == {"Customer/C-1"}
