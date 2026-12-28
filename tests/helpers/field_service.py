"""The field service data: the search extensions' shared test data (PRD §6.9).

``tests/fixtures/field_service/data.json`` holds each record once. From it this
module derives everything a test needs, so that no copy can disagree:

* :func:`documents` and :func:`edges`, for either ArangoDB layout
  (:data:`COLLECTIONS`, one collection per class, or :data:`LABELLED`, one
  collection for every class);
* :func:`ontology`, the mapping of that layout;
* :func:`turtle`, the same data as RDF, for pyoxigraph;
* :func:`questions`, with the answers stated by hand.

:func:`load` and :func:`drop` put a layout in a database. :func:`scale_set`
makes a large data set of the same shape, for index use and recall.
"""

from __future__ import annotations

import json
import math
import random
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from rdflib import Literal

from arango_sparql.translate.near_text import VectorIndex
from arango_sparql.translate.predicates import TextIndex

FIXTURE_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "field_service"

EX = "http://example.org/field-service/"
PREFIXES = f"""\
PREFIX :     <{EX}>
PREFIX geo:  <http://www.opengis.net/ont/geosparql#>
PREFIX geof: <http://www.opengis.net/def/function/geosparql/>
PREFIX uom:  <http://www.opengis.net/def/uom/OGC/1.0/>
PREFIX fn:   <urn:arango-sparql:fn#>
"""

ANALYZER = "text_en"
DIMENSIONS = 8

#: Relationship → the ticket field that names its target, and the target's class.
RELATIONS = {"atSite": ("site", "Site"), "raisedBy": ("customer", "Customer")}
#: What a class's records hold beside their key, as SPARQL sees it.
PROPERTIES = {
    "Site": ("name", "location"),
    "Customer": ("name",),
    "Ticket": ("body", "status"),
    "Note": ("body",),
}


@dataclass(frozen=True)
class FieldService:
    """The records by class, as ``data.json`` writes them."""

    records: Mapping[str, list[dict[str, Any]]]
    query_embeddings: Mapping[str, list[float]] = field(default_factory=dict)

    def record(self, key: str) -> dict[str, Any]:
        return next(r for rows in self.records.values() for r in rows if r["key"] == key)


@dataclass(frozen=True)
class Layout:
    """Where each class and relationship is stored."""

    name: str
    labelled: bool
    """Several classes share a collection, told apart by ``kind``."""
    classes: Mapping[str, str]
    relations: Mapping[str, str]

    @property
    def view(self) -> str:
        return f"FieldService_{self.name}_text"

    def __str__(self) -> str:
        return self.name


COLLECTIONS = Layout(
    "collections",
    False,
    {cls: f"FieldService{cls}s" for cls in PROPERTIES},
    {"atSite": "FieldServiceAtSite", "raisedBy": "FieldServiceRaisedBy"},
)
LABELLED = Layout(
    "labelled",
    True,
    dict.fromkeys(PROPERTIES, "FieldServiceEntities"),
    dict.fromkeys(RELATIONS, "FieldServiceRelations"),
)
LAYOUTS = (COLLECTIONS, LABELLED)


def field_service() -> FieldService:
    data = json.loads((FIXTURE_DIR / "data.json").read_text(encoding="utf-8"))
    return FieldService(
        records={
            "Site": data["sites"],
            "Customer": data["customers"],
            "Ticket": data["tickets"],
            "Note": data["notes"],
        },
        query_embeddings=data["query_embeddings"],
    )


def questions(*, needs: Iterable[str] | None = None) -> list[dict[str, Any]]:
    """The questions, or those whose query uses exactly the features *needs*."""
    every = yaml.safe_load((FIXTURE_DIR / "questions.yml").read_text(encoding="utf-8"))
    return every if needs is None else [q for q in every if set(q["needs"]) == set(needs)]


# ---------------------------------------------------------------------------
# As ArangoDB documents
# ---------------------------------------------------------------------------


def documents(data: FieldService, layout: Layout) -> dict[str, list[dict[str, Any]]]:
    """The documents of each collection."""
    out: dict[str, list[dict[str, Any]]] = {name: [] for name in layout.classes.values()}
    foreign_keys = {source for source, _ in RELATIONS.values()}
    for cls, records in data.records.items():
        for record in records:
            doc = {"_key": record["key"], "_uri": EX + record["key"]}
            if layout.labelled:
                doc["kind"] = cls
            doc.update({k: v for k, v in record.items() if k != "key" and k not in foreign_keys})
            out[layout.classes[cls]].append(doc)
    return out


def edges(data: FieldService, layout: Layout) -> dict[str, list[dict[str, Any]]]:
    """The edges of each edge collection."""
    out: dict[str, list[dict[str, Any]]] = {name: [] for name in layout.relations.values()}
    for relation, (source, target) in RELATIONS.items():
        for ticket in data.records["Ticket"]:
            edge = {
                "_from": f"{layout.classes['Ticket']}/{ticket['key']}",
                "_to": f"{layout.classes[target]}/{ticket[source]}",
            }
            if layout.labelled:
                edge["kind"] = relation
            out[layout.relations[relation]].append(edge)
    return out


def ontology(layout: Layout) -> str:
    """The layout's mapping, in Turtle."""

    def label(value: str) -> str:
        return f' ; phys:typeField "kind" ; phys:typeValue "{value}"' if layout.labelled else ""

    style, edge_style = (
        ("LABEL", "GENERIC_WITH_TYPE") if layout.labelled else ("COLLECTION", "DEDICATED_COLLECTION")
    )
    lines = [
        f"@prefix : <{EX}> .",
        "@prefix owl: <http://www.w3.org/2002/07/owl#> .",
        "@prefix phys: <https://arango.solutions/phys#> .",
    ]
    lines += [
        f':{cls} a owl:Class ; phys:mappingStyle "{style}" ; phys:collectionName "{name}"{label(cls)} .'
        for cls, name in layout.classes.items()
    ]
    lines += [
        f':{relation} a owl:ObjectProperty ; phys:mappingStyle "{edge_style}" ; '
        f'phys:edgeCollectionName "{name}"{label(relation)} .'
        for relation, name in layout.relations.items()
    ]
    lines += [
        f":{name} a owl:DatatypeProperty ." for name in sorted({p for ps in PROPERTIES.values() for p in ps})
    ]
    return "\n".join(lines) + "\n"


def text_indexes(layout: Layout) -> dict[str, TextIndex]:
    """What ``text_match_handler`` needs to search ``:body``."""
    return {
        layout.classes[cls]: TextIndex(layout.view, ANALYZER, ("body",))
        for cls, properties in PROPERTIES.items()
        if "body" in properties
    }


def vector_indexes(layout: Layout, *, metric: str = "cosine", **options: Any) -> dict[str, VectorIndex]:
    """What ``near_text_handler`` needs to search ``:body``."""
    index = VectorIndex("body", "bodyEmbedding", metric, DIMENSIONS, **options)
    return dict.fromkeys(text_indexes(layout), index)


def load(
    db: Any, data: FieldService, layout: Layout, *, vector_lists: int | None = None, metric: str = "cosine"
) -> None:
    """Create the layout's collections, geo index and text view in *db*.

    *vector_lists* also builds the vector index, with that many lists: one
    list makes its answers exact. It needs a server with vector indexes on.
    """
    drop(db, layout)
    for name, docs in documents(data, layout).items():
        collection = db.create_collection(name)
        collection.import_bulk(docs, on_duplicate="error", halt_on_error=True)
        collection.add_index({"type": "persistent", "fields": ["_uri"], "unique": True})
    for name, rows in edges(data, layout).items():
        db.create_collection(name, edge=True).import_bulk(rows, halt_on_error=True)
    db.collection(layout.classes["Site"]).add_index({"type": "geo", "fields": ["location"], "geoJson": True})
    if vector_lists is not None:
        for name in sorted({layout.classes["Ticket"], layout.classes["Note"]}):
            # Sparse, because a record without an embedding is refused otherwise.
            db.collection(name).add_index(
                {
                    "type": "vector",
                    "fields": ["bodyEmbedding"],
                    "sparse": True,
                    "params": {"metric": metric, "dimension": DIMENSIONS, "nLists": vector_lists},
                }
            )
    link = {"fields": {"body": {"analyzers": [ANALYZER]}}}
    db.create_arangosearch_view(
        layout.view, properties={"links": {name: link for name in text_indexes(layout)}}
    )
    _wait_until_searchable(db, data, layout)


def drop(db: Any, layout: Layout) -> None:
    """Remove what :func:`load` creates, whatever part of it is there."""
    if any(view["name"] == layout.view for view in db.views()):
        db.delete_view(layout.view)
    for name in {*layout.classes.values(), *layout.relations.values()}:
        db.delete_collection(name, ignore_missing=True)


def _wait_until_searchable(db: Any, data: FieldService, layout: Layout) -> None:
    """A view is filled in the background: wait until it holds every record of
    the classes it indexes. A null body is in the view; a missing one is not."""
    expected = sum("body" in r for r in data.records["Ticket"] + data.records["Note"])
    query = "FOR d IN @@view SEARCH true OPTIONS { waitForSync: true } COLLECT WITH COUNT INTO n RETURN n"
    found: list[int] = []
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        found = list(db.aql.execute(query, bind_vars={"@view": layout.view}))
        if found == [expected]:
            return
        time.sleep(0.2)
    raise TimeoutError(f"view {layout.view} holds {found} texts after 60 s, expected {expected}")


# ---------------------------------------------------------------------------
# As RDF
# ---------------------------------------------------------------------------


def wkt(geometry: Mapping[str, Any]) -> str:
    """A GeoJSON geometry in Well-Known Text."""

    def positions(points: Iterable[Any]) -> str:
        return "(" + ", ".join(f"{x!r} {y!r}" for x, y in points) + ")"

    kind, coordinates = geometry["type"], geometry["coordinates"]
    if kind == "Point":
        return "POINT" + positions([coordinates])
    if kind == "LineString":
        return "LINESTRING" + positions(coordinates)
    if kind == "Polygon":
        return "POLYGON(" + ", ".join(positions(ring) for ring in coordinates) + ")"
    raise ValueError(f"no field service record holds a {kind}")


def turtle(data: FieldService) -> str:
    """The data as RDF. An embedding is an index's business, so it is left out;
    a value that is null or missing is no triple."""
    lines = [f"@prefix : <{EX}> .", "@prefix geo: <http://www.opengis.net/ont/geosparql#> ."]
    for cls, records in data.records.items():
        for record in records:
            parts = [f"a :{cls}"]
            for name in PROPERTIES[cls]:
                value = record.get(name)
                if value is None:
                    continue
                term = f'"{wkt(value)}"^^geo:wktLiteral' if name == "location" else Literal(value).n3()
                parts.append(f":{name} {term}")
            if cls == "Ticket":
                parts += [f":{relation} :{record[source]}" for relation, (source, _) in RELATIONS.items()]
            lines.append(f":{record['key']} " + " ; ".join(parts) + " .")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Vectors
# ---------------------------------------------------------------------------


def cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True)) / (math.hypot(*a) * math.hypot(*b))


def nearest(data: FieldService, cls: str, query: list[float], k: int) -> list[str]:
    """The exact *k* nearest records of *cls* by cosine similarity, nearest first."""
    scored = [
        (-cosine(query, r["bodyEmbedding"]), r["key"]) for r in data.records[cls] if r.get("bodyEmbedding")
    ]
    return [key for _, key in sorted(scored)[:k]]


# ---------------------------------------------------------------------------
# At scale
# ---------------------------------------------------------------------------


def scale_set(*, tickets: int = 15_000, sites: int = 5_000, seed: int = 20261225) -> FieldService:
    """A large data set of the same shape, the same for the same arguments.

    Sites are spread evenly over a 4° box around the depot. A ticket's body
    names its main topic, and its embedding is that topic plus noise, so
    neighbours are clustered as real embeddings are.
    """
    rng = random.Random(seed)
    words = ["delivery", "price", "service", "damage", "refund", "patience", "password", "installation"]
    filler = "the unit at our site needs attention before next week please call back about it".split()
    records: dict[str, list[dict[str, Any]]] = {
        "Site": [
            {
                "key": f"s{i}",
                "name": f"Site {i}",
                "location": {
                    "type": "Point",
                    "coordinates": [round(rng.uniform(11.4, 15.4), 6), round(rng.uniform(50.5, 54.5), 6)],
                },
            }
            for i in range(sites)
        ],
        "Customer": [{"key": f"c{i}", "name": f"Customer {i}"} for i in range(100)],
        "Ticket": [],
        "Note": [],
    }
    for i in range(tickets):
        topic = rng.randrange(DIMENSIONS)
        vector = [rng.gauss(1.0 if axis == topic else 0.0, 0.25) for axis in range(DIMENSIONS)]
        body = [words[topic], *rng.sample(filler, 6)]
        rng.shuffle(body)
        records["Ticket"].append(
            {
                "key": f"t{i}",
                "site": f"s{rng.randrange(sites)}",
                "customer": f"c{rng.randrange(100)}",
                "status": rng.choice(["open", "closed"]),
                "body": " ".join(body),
                "bodyEmbedding": [round(x, 6) for x in vector],
            }
        )
    return FieldService(records)
