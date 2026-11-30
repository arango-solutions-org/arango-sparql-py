"""Facts, mappings and queries for the term-join tests (#233).

Shared by the in-memory cross tests (``tests/cross/test_term_joins_cross.py``)
and the live ArangoDB ones (``tests/integration/test_term_joins_live.py``),
which store the same facts under their own collection names.

SPARQL joins compare RDF terms: ``30`` and ``30.0`` are different terms,
``"A"@en`` is not ``"A"``, and the string ``"http://ex.org/a"`` is not the IRI
``<http://ex.org/a>``. Part 2 of #233 carries RDF term tags through the join
(``translate/terms.py``), so most such pairs are answered accurately; the
remaining undecidable ones are refused by ``translate/term_joins.py``. Each
refused case records the subjects of pyoxigraph's answer.
"""

from __future__ import annotations

from typing import Any

import pytest
import rdflib

EX = "http://ex.org/"
XSD = "http://www.w3.org/2001/XMLSchema#"

#: ``score`` is declared xsd:decimal, ``rating`` is xsd:double, ``born`` is xsd:date,
#: ``created`` is xsd:dateTime.
PEOPLE: dict[str, dict[str, Any]] = {
    "a": {
        "name": "A",
        "age": 30,
        "score": "2.5",
        "rating": "2.5",
        "born": "2000-01-01",
        "created": "2000-01-01T00:00:00Z",
        "knows": ["b", "c"],
    },
    "b": {"name": "B", "age": 40, "knows": ["c"]},
    "c": {"name": "C", "age": 20},
    "d": {"name": "D", "age": 10, "score": "2.0", "rating": "2.0"},
}
EDGES = ("knows",)


def _data_ttl() -> str:
    lines = [f"@prefix : <{EX}> .", f"@prefix xsd: <{XSD}> ."]
    for key, props in PEOPLE.items():
        parts = [f":{key} a :Person"]
        for p, v in props.items():
            if p in EDGES:
                parts += [f":{p} :{t}" for t in v]
            elif p == "score":
                parts.append(f':score "{v}"^^xsd:decimal')
            elif p == "rating":
                parts.append(f':rating "{v}"^^xsd:double')
            elif p == "born":
                parts.append(f':born "{v}"^^xsd:date')
            elif p == "created":
                parts.append(f':created "{v}"^^xsd:dateTime')
            else:
                parts.append(f":{p} {v}" if isinstance(v, int) else f':{p} "{v}"')
        lines.append(" ; ".join(parts) + " .")
    return "\n".join(lines)


DATA = _data_ttl()

_HEAD = f"""
@prefix : <{EX}> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix xsd: <{XSD}> .
@prefix phys: <https://arango.solutions/phys#> .
"""
_DATATYPE = """
:name a owl:DatatypeProperty ; rdfs:domain :Person ; phys:attributeName "name" .
:age a owl:DatatypeProperty ; rdfs:domain :Person ; rdfs:range xsd:integer ; phys:attributeName "age" .
:score a owl:DatatypeProperty ; rdfs:domain :Person ; rdfs:range xsd:decimal ; phys:attributeName "score" .
:rating a owl:DatatypeProperty ; rdfs:domain :Person ; rdfs:range xsd:double ; phys:attributeName "rating" .
:born a owl:DatatypeProperty ; rdfs:domain :Person ; rdfs:range xsd:date ; phys:attributeName "born" .
:created a owl:DatatypeProperty ; rdfs:domain :Person ; rdfs:range xsd:dateTime ; phys:attributeName "created" .
"""


def rpt_ontology(triples: str) -> str:
    return (
        _HEAD
        + f':Person a owl:Class ; phys:mappingStyle "RPT" ; phys:triplesCollection "{triples}" .\n'
        + ":knows a owl:ObjectProperty ; rdfs:domain :Person ; rdfs:range :Person .\n"
        + _DATATYPE
    )


def pg_ontology(people: str, knows: str) -> str:
    return (
        _HEAD
        + f':Person a owl:Class ; phys:collectionName "{people}" .\n'
        + f':knows a owl:ObjectProperty ; phys:edgeCollectionName "{knows}" ; '
        + "rdfs:domain :Person ; rdfs:range :Person .\n"
        + _DATATYPE
    )


def lpg_ontology(vertices: str, edges: str) -> str:
    return (
        _HEAD
        + f':Person a owl:Class ; phys:collectionName "{vertices}" ; phys:mappingStyle "LABEL" ;\n'
        + '    phys:typeField "type" ; phys:typeValue "Person" .\n'
        + f':knows a owl:ObjectProperty ; phys:edgeCollectionName "{edges}" ; '
        + 'phys:mappingStyle "GENERIC_WITH_TYPE" ;\n'
        + '    phys:typeField "type" ; phys:typeValue "knows" ; rdfs:domain :Person ; rdfs:range :Person .\n'
        + _DATATYPE
    )


def _stored(prop: str, value: Any) -> Any:
    # A decimal or double is stored as the JSON number it holds; a date as its ISO text.
    return float(value) if prop in ("score", "rating") else value


def triple_rows() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for s, p, o in rdflib.Graph().parse(data=DATA, format="turtle"):
        row: dict[str, Any] = {"subject_uri": str(s), "predicate": str(p)}
        if isinstance(o, rdflib.URIRef):
            row["object_uri"] = str(o)
        elif str(p) in (EX + "born", EX + "created"):
            row["object_value"] = str(o)
        else:
            value = o.toPython()
            row["object_value"] = float(value) if str(p) in (EX + "score", EX + "rating") else value
        rows.append(row)
    return rows


def vertex(collection: str, key: str, **extra: Any) -> dict[str, Any]:
    props = {p: _stored(p, v) for p, v in PEOPLE[key].items() if p not in EDGES}
    return {"_id": f"{collection}/{key}", "_key": key, "_uri": EX + key, **props, **extra}


def knows_edges(collection: str, **extra: Any) -> list[dict[str, Any]]:
    return [
        {"_from": f"{collection}/{k}", "_to": f"{collection}/{t}", **extra}
        for k, d in PEOPLE.items()
        for t in d.get("knows", [])
    ]


#: (query, the subjects of pyoxigraph's answer, one per row, ``None`` where
#: ``?s`` is unbound). Joins that carried term tags still cannot decide:
#: same-datatype temporal literals with alternate lexical spellings (``Z`` vs
#: ``+00:00``) and unknown computed terms (untyped ``AVG``).
REFUSED = [
    pytest.param(
        f'SELECT ?s WHERE {{ ?s :created ?t VALUES ?t {{ "2000-01-01T00:00:00+00:00"^^<{XSD}dateTime> }} }}',
        ["a"],
        id="datetime_alternate_tz_values",
    ),
    pytest.param(
        f'SELECT ?s WHERE {{ ?s :born ?b VALUES ?b {{ "2000-01-01Z"^^<{XSD}date> }} }}',
        [],
        id="zoned_date_values",
    ),
    pytest.param(
        "SELECT ?s WHERE { { SELECT (AVG(?n) AS ?m) WHERE { ?p :name ?n } } ?s :score ?m }",
        ["a", "d"],
        id="untyped_avg_joined",
    ),
]

#: Joins decided accurately by carried RDF term metadata (and by AQL value where
#: equal values are equal terms): answered, matching pyoxigraph on every store.
ANSWERED = [
    # Formerly refused in part 1 (#245) — now answered accurately via carried term metadata!
    pytest.param("SELECT ?s ?a WHERE { ?s :age ?a VALUES ?a { 30.0 } }", id="decimal_values"),
    pytest.param("SELECT ?s ?a WHERE { ?s :age ?a VALUES ?a { 3.0e1 } }", id="double_values"),
    pytest.param('SELECT ?s ?n WHERE { ?s :name ?n VALUES ?n { "A"@en } }', id="language_tagged_values"),
    pytest.param(
        'SELECT ?s WHERE { ?s :name ?n VALUES ?s { "http://ex.org/a" } }', id="string_for_a_subject"
    ),
    pytest.param("SELECT ?s WHERE { ?s :name ?n VALUES ?n { <http://ex.org/A> } }", id="iri_for_a_name"),
    pytest.param(
        "SELECT ?s ?y WHERE { { SELECT ?s (?x * 1.0 AS ?y) WHERE { ?s :age ?x } } ?t :age ?y }",
        id="decimal_subselect_column",
    ),
    pytest.param(
        "SELECT ?s WHERE { { SELECT (AVG(?x) AS ?m) WHERE { ?p :age ?x } } ?s :age ?m }",
        id="avg_joined",
    ),
    pytest.param(
        "SELECT ?s WHERE { ?s :age ?a FILTER NOT EXISTS { VALUES ?a { 30.0 } } }",
        id="not_exists_values",
    ),
    pytest.param(
        "SELECT ?s ?a WHERE { ?s :age ?a MINUS { VALUES ?a { 30.0 UNDEF } } }",
        id="minus_values_undef",
    ),
    pytest.param(
        "SELECT ?s ?a WHERE { VALUES ?a { 30.0 } OPTIONAL { ?s :age ?a } }",
        id="optional_on_values",
    ),
    # A decimal score of 2.0 is not the integer 2.
    pytest.param("SELECT ?s WHERE { ?s :score ?v VALUES ?v { 2 } }", id="integer_for_a_decimal"),
    pytest.param(
        'SELECT ?s ?k WHERE { ?s :name ?n BIND(STRLANG(?n, "en") AS ?k) ?t :name ?k }',
        id="strlang_bind_joined",
    ),
    pytest.param(
        "SELECT ?s WHERE { ?p :rating ?d BIND(?d + 0 AS ?y) ?s :score ?y }",
        id="double_bind_to_decimal",
    ),
    pytest.param(
        "SELECT ?s WHERE { { SELECT (MAX(?d) AS ?y) WHERE { ?p :rating ?d } } ?s :score ?y }",
        id="double_max_to_decimal",
    ),
    pytest.param(
        "SELECT ?s WHERE { ?p :rating ?d BIND(?d / 1 AS ?y) ?s :score ?y }",
        id="double_div_to_decimal",
    ),
    pytest.param(
        "SELECT ?s WHERE { { SELECT (AVG(?d) AS ?y) WHERE { ?p :rating ?d } } ?s :score ?y }",
        id="double_avg_to_decimal",
    ),
    pytest.param(
        "SELECT ?s WHERE { ?s :age ?a FILTER EXISTS { BIND(?a AS ?x) VALUES ?x { 30.0 } } }",
        id="exists_bind_outer_decimal",
    ),
    # New part-2 cases: heterogeneous VALUES, stored-vs-stored, UNION, GROUP BY, lang case.
    pytest.param("SELECT ?s ?a WHERE { ?s :age ?a VALUES ?a { 30 30.0 3.0e1 } }", id="mixed_numeric_values"),
    pytest.param(
        'SELECT ?s ?n WHERE { ?s :name ?n VALUES ?n { "A" "A"@en <http://ex.org/A> } }',
        id="mixed_string_lang_iri_values",
    ),
    pytest.param("SELECT ?s WHERE { ?s :score ?v . ?s :rating ?v }", id="stored_decimal_vs_stored_double"),
    pytest.param(
        "SELECT ?t WHERE { { { VALUES ?a { 30.0 } } UNION { ?s :age ?a } } ?t :age ?a }",
        id="union_mixed_numeric_joined",
    ),
    pytest.param(
        "SELECT (COUNT(?a) AS ?c) WHERE { VALUES ?a { 30 30.0 } } GROUP BY ?a",
        id="group_by_heterogeneous_values",
    ),
    pytest.param(
        'SELECT ?x WHERE { VALUES (?x ?l) { (:a "A"@en) (:b "A"@fr) } VALUES ?l { "A"@EN } }',
        id="lang_case_insensitive_join",
    ),
    # Existing answered cases:
    pytest.param("SELECT ?s ?a WHERE { ?s :age ?a VALUES ?a { 30 40 } }", id="integer_values"),
    pytest.param(
        f'SELECT ?s ?a WHERE {{ ?s :age ?a VALUES ?a {{ "30"^^<{XSD}integer> }} }}',
        id="typed_integer_values",
    ),
    # pyoxigraph joins the integer types derived from xsd:integer as integers.
    pytest.param(
        f'SELECT ?s ?a WHERE {{ ?s :age ?a VALUES ?a {{ "30"^^<{XSD}int> }} }}', id="xsd_int_values"
    ),
    pytest.param('SELECT ?s ?n WHERE { ?s :name ?n VALUES ?n { "A" "B" } }', id="string_values"),
    pytest.param(
        f'SELECT ?s ?n WHERE {{ ?s :name ?n VALUES ?n {{ "A"^^<{XSD}string> }} }}', id="typed_string_values"
    ),
    pytest.param("SELECT ?s ?n WHERE { ?s :name ?n VALUES ?s { :a :c } }", id="iri_subject_values"),
    pytest.param("SELECT ?s ?x WHERE { ?s :knows ?x VALUES ?x { :c } }", id="iri_object_values"),
    # ?v is not projected: how a decimal is rendered is tested in protocol/metadata tests.
    pytest.param("SELECT ?s WHERE { ?s :score ?v VALUES ?v { 2.5 2.00 } }", id="decimal_for_a_decimal"),
    pytest.param(
        f'SELECT ?s WHERE {{ ?s :born ?b VALUES ?b {{ "2000-01-01"^^<{XSD}date> }} }}',
        id="unzoned_date_for_a_date",
    ),
    pytest.param(
        "SELECT ?s ?o WHERE { ?s ^:knows ?o VALUES ?o { <urn:x:missing> :a } }",
        id="inverse_path_urn_values",
    ),
    pytest.param(
        "SELECT ?s WHERE { ?s :rating ?d BIND(?d + 0 AS ?y) ?t :rating ?y }",
        id="double_bind_to_double",
    ),
    pytest.param(
        "SELECT ?s WHERE { ?s :age ?a FILTER EXISTS { BIND(?a AS ?x) VALUES ?x { 30 } } }",
        id="exists_bind_outer_integer",
    ),
    pytest.param(
        "SELECT ?s ?y WHERE { { SELECT ?s (?x + 10 AS ?y) WHERE { ?s :age ?x } } ?t :age ?y }",
        id="integer_subselect_column",
    ),
    pytest.param(
        "SELECT ?s ?a WHERE { ?s :age ?a FILTER NOT EXISTS { VALUES ?a { 30 } } }",
        id="not_exists_integer_values",
    ),
    pytest.param(
        "SELECT ?s ?a WHERE { ?s :age ?a MINUS { VALUES ?a { 30 UNDEF } } }",
        id="minus_integer_values_undef",
    ),
    pytest.param(
        "SELECT ?s ?k WHERE { ?s :name ?n BIND(LCASE(?n) AS ?k) ?t :name ?k }",
        id="string_bind_joined",
    ),
    # A UNION is no join: its arms' terms never meet.
    pytest.param(
        "SELECT ?s ?a WHERE { { VALUES ?a { 30.0 } } UNION { ?s :age ?a } }",
        id="union_arms",
    ),
]

#: Answered cases the in-memory AQL interpreter cannot run (a sub-select over
#: a subquery, MINUS's hoisted probe): checked live only.
LIVE_ONLY = frozenset(
    {
        "integer_subselect_column",
        "decimal_subselect_column",
        "avg_joined",
        "double_max_to_decimal",
        "double_avg_to_decimal",
        "minus_integer_values_undef",
        "minus_values_undef",
        "group_by_heterogeneous_values",
    }
)


def query(where: str) -> str:
    return f"PREFIX : <{EX}> " + where
