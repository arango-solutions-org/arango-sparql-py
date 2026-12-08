"""Facts, mappings and queries for the term-join tests (#233).

Shared by the in-memory cross tests (``tests/cross/test_term_joins_cross.py``)
and the live ArangoDB ones (``tests/integration/test_term_joins_live.py``),
which store the same facts under their own collection names.

SPARQL joins compare RDF terms: ``30`` and ``30.0`` are different terms,
``"A"@en`` is not ``"A"``, and the string ``"http://ex.org/a"`` is not the IRI
``<http://ex.org/a>``. The translator compares AQL values, which lose those
differences (``translate/term_joins.py``). A VALUES constant no stored value of
its variable can equal as a term is carried *boxed* (``translate/term_boxes.py``),
so it joins only what pyoxigraph joins it with; a join whose terms cannot be
told apart so is refused. Each boxed and refused case records the subjects of
pyoxigraph's answer. For most of them comparing AQL values gives a different
answer on this data; a few refused ones (``avg_joined``,
``double_avg_to_decimal``, ``type_value``) are refused because the term cannot
be decided, though on these facts AQL happens to agree.
"""

from __future__ import annotations

from typing import Any

import pytest
import rdflib

EX = "http://ex.org/"
XSD = "http://www.w3.org/2001/XMLSchema#"

#: ``score`` is declared xsd:decimal, ``rating`` is xsd:double, ``born`` is xsd:date.
PEOPLE: dict[str, dict[str, Any]] = {
    "a": {"name": "A", "age": 30, "score": "2.5", "rating": "2.5", "born": "2000-01-01", "knows": ["b", "c"]},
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
        elif str(p) == EX + "born":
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
#: ``?s`` is unbound). Each was answered by AQL value before #233's refusal:
#: a's age 30 matched 30.0, a's name "A" matched "A"@en, and so on.
#: (query, the subjects of pyoxigraph's answer, one per row, ``None`` where
#: ``?s`` is unbound). Each was answered by AQL value before #233's refusal
#: (a's age 30 matched 30.0, a's name "A" matched "A"@en, and so on), then
#: refused until its constant was carried boxed (#233 part 2): no stored value
#: of the variable can be that term, so the box joins none of them.
BOXED = [
    pytest.param("SELECT ?s ?a WHERE { ?s :age ?a VALUES ?a { 30.0 } }", [], id="decimal_values"),
    pytest.param("SELECT ?s ?a WHERE { ?s :age ?a VALUES ?a { 3.0e1 } }", [], id="double_values"),
    pytest.param('SELECT ?s ?n WHERE { ?s :name ?n VALUES ?n { "A"@en } }', [], id="language_tagged_values"),
    pytest.param(
        'SELECT ?s WHERE { ?s :name ?n VALUES ?s { "http://ex.org/a" } }', [], id="string_for_a_subject"
    ),
    pytest.param(
        "SELECT ?s WHERE { ?s :age ?a FILTER NOT EXISTS { VALUES ?a { 30.0 } } }",
        ["a", "b", "c", "d"],
        id="not_exists_values",
    ),
    pytest.param(
        "SELECT ?s ?a WHERE { ?s :age ?a MINUS { VALUES ?a { 30.0 UNDEF } } }",
        ["a", "b", "c", "d"],
        id="minus_values_undef",
    ),
    pytest.param(
        "SELECT ?s ?a WHERE { VALUES ?a { 30.0 } OPTIONAL { ?s :age ?a } }",
        [None],
        id="optional_on_values",
    ),
    # A decimal score of 2.0 is not the integer 2.
    pytest.param("SELECT ?s WHERE { ?s :score ?v VALUES ?v { 2 } }", [], id="integer_for_a_decimal"),
    pytest.param(
        "SELECT ?s WHERE { ?s :age ?a FILTER EXISTS { BIND(?a AS ?x) VALUES ?x { 30.0 } } }",
        [],
        id="exists_bind_outer_decimal",
    ),
    # Second review of #245. Each was answered at b2a74c5, wrongly.
    # An inverse path's subject is the property's value: a's age 30 is not 30.0.
    pytest.param("SELECT ?s ?v WHERE { ?v ^:age ?s VALUES ?v { 30.0 } }", [], id="inverse_path_subject"),
    pytest.param(
        "SELECT ?s ?v WHERE { ?v ^:age ?s MINUS { VALUES ?v { 30.0 } } }",
        ["a", "b", "c", "d"],
        id="inverse_path_subject_minus",
    ),
]

#: (query, the subjects of pyoxigraph's answer, as for :data:`BOXED`). Still
#: refused: a computed value of undecided term, or a constant a stored value
#: of its variable may or may not equal as a term.
REFUSED = [
    pytest.param(
        "SELECT ?s ?y WHERE { { SELECT ?s (?x * 1.0 AS ?y) WHERE { ?s :age ?x } } ?t :age ?y }",
        [],
        id="decimal_subselect_column",
    ),
    pytest.param(
        "SELECT ?s WHERE { { SELECT (AVG(?x) AS ?m) WHERE { ?p :age ?x } } ?s :age ?m }",
        [],
        id="avg_joined",
    ),
    pytest.param(
        'SELECT ?s ?k WHERE { ?s :name ?n BIND(STRLANG(?n, "en") AS ?k) ?t :name ?k }',
        [],
        id="strlang_bind_joined",
    ),
    # Review of #245: computed double vs stored decimal.
    pytest.param(
        "SELECT ?s WHERE { ?p :rating ?d BIND(?d + 0 AS ?y) ?s :score ?y }",
        [],
        id="double_bind_to_decimal",
    ),
    pytest.param(
        "SELECT ?s WHERE { { SELECT (MAX(?d) AS ?y) WHERE { ?p :rating ?d } } ?s :score ?y }",
        [],
        id="double_max_to_decimal",
    ),
    pytest.param(
        "SELECT ?s WHERE { ?p :rating ?d BIND(?d / 1 AS ?y) ?s :score ?y }",
        [],
        id="double_div_to_decimal",
    ),
    pytest.param(
        "SELECT ?s WHERE { { SELECT (AVG(?d) AS ?y) WHERE { ?p :rating ?d } } ?s :score ?y }",
        [],
        id="double_avg_to_decimal",
    ),
    # Third check of #245: answered by AQL value where the result can differ.
    # Arithmetic on a declared double: x/0 and overflow are INF in SPARQL but
    # null in AQL, which then joins every row; so any is of unknown term.
    pytest.param(
        "SELECT ?s WHERE { ?s :rating ?d BIND(?d / 0 AS ?y) ?t :rating ?y }",
        [],
        id="double_by_zero",
    ),
    # LCASE of a number is an error in SPARQL, so ?k is unbound and joins every
    # name; AQL computes "30", which joins none.
    pytest.param(
        "SELECT ?s WHERE { ?s :age ?v BIND(LCASE(?v) AS ?k) ?t :name ?k }",
        [k for k in "abcd" for _ in range(4)],
        id="string_function_on_a_number",
    ),
    # Integer division is an xsd:decimal: 40/2 is 20.0, not c's age 20.
    pytest.param("SELECT ?s WHERE { BIND(40/2 AS ?y) ?s :age ?y }", [], id="integer_division"),
    # A variable predicate's object can be d's decimal score 2.0, not the integer 2.
    pytest.param(
        'SELECT ?s ?p WHERE { ?s :name "D" ; ?p ?o VALUES ?o { 2 } }', [], id="variable_predicate_object"
    ),
    # On documents ``?s a ?c`` binds the raw type value, not :Person.
    pytest.param('SELECT ?s ?c WHERE { ?s :knows ?x . ?s a ?c VALUES ?c { "Person" } }', [], id="type_value"),
]

#: Joins whose equal AQL values are equal terms: answered, as pyoxigraph does.
ANSWERED = [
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
    # ?v is not projected: how a decimal is rendered is #233's other half.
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
        "SELECT ?s WHERE { ?s :age ?a FILTER EXISTS { BIND(?a AS ?x) VALUES ?x { 30 } } }",
        id="exists_bind_outer_integer",
    ),
    pytest.param(
        "SELECT ?s ?a WHERE { ?s :age ?a FILTER NOT EXISTS { VALUES ?a { 30 } } }",
        id="not_exists_integer_values",
    ),
    pytest.param(
        "SELECT ?s ?a WHERE { ?s :age ?a MINUS { VALUES ?a { 30 UNDEF } } }",
        id="minus_integer_values_undef",
    ),
    # :name declares no range: its value is what the serialiser renders, so an
    # IRI of the IRI shape is compared by its text (Arthur's decision, 2026-12-01).
    pytest.param("SELECT ?s WHERE { ?s :name ?n VALUES ?n { <http://ex.org/A> } }", id="iri_for_a_name"),
    # A UNION is no join: its arms' terms never meet.
    pytest.param(
        "SELECT ?s ?a WHERE { { VALUES ?a { 30.0 } } UNION { ?s :age ?a } }",
        id="union_arms",
    ),
]

_BOXED_COLUMN = "{ { ?s :age ?a } UNION { VALUES ?a { 30.0 } OPTIONAL { ?t :age ?a } } }"

#: Reads of a column that holds a boxed constant (``30.0``, joined with the
#: integer ages, so boxed) next to stored values: each must match pyoxigraph.
#: De-duplication and grouping compare the boxes, so ``30.0`` stays apart from
#: a's age ``30``; every other read sees the AQL value.
BOXED_READS = [
    pytest.param(f"SELECT DISTINCT ?a WHERE {_BOXED_COLUMN}", id="distinct_keeps_the_box_apart"),
    pytest.param(f"SELECT DISTINCT ?a WHERE {_BOXED_COLUMN} ORDER BY ?a LIMIT 3", id="distinct_then_limit"),
    pytest.param(
        f"SELECT ?a (COUNT(*) AS ?c) WHERE {_BOXED_COLUMN} GROUP BY ?a", id="group_by_keeps_the_box_apart"
    ),
    pytest.param(
        f"SELECT ?a WHERE {_BOXED_COLUMN} GROUP BY ?a HAVING(?a >= 30)", id="having_reads_the_value"
    ),
    pytest.param(
        f"SELECT (COUNT(DISTINCT ?a) AS ?c) WHERE {_BOXED_COLUMN}", id="count_distinct_counts_terms"
    ),
    pytest.param(
        f"SELECT (SUM(?a) AS ?t) (MIN(?a) AS ?lo) (MAX(?a) AS ?hi) WHERE {_BOXED_COLUMN}",
        id="aggregates_read_the_value",
    ),
    pytest.param(f"SELECT ?a WHERE {_BOXED_COLUMN} ORDER BY DESC(?a)", id="order_by_reads_the_value"),
    pytest.param(
        "SELECT ?a WHERE { VALUES ?a { 30.0 } OPTIONAL { ?t :age ?a } FILTER(?a > 29) }",
        id="filter_reads_the_value",
    ),
    pytest.param(
        "SELECT ?b WHERE { VALUES ?a { 30.0 } OPTIONAL { ?t :age ?a } BIND(?a + 1 AS ?b) }",
        id="bind_reads_the_value",
    ),
    pytest.param(
        "SELECT ?a WHERE { VALUES ?a { 30.0 30 } FILTER EXISTS { ?s :age ?a } }", id="exists_on_boxed_rows"
    ),
    pytest.param(
        "SELECT ?a WHERE { VALUES ?a { 30.0 30 } FILTER NOT EXISTS { ?s :age ?a } }",
        id="not_exists_on_boxed_rows",
    ),
    pytest.param("SELECT ?a WHERE { VALUES ?a { 30.0 30 } MINUS { ?s :age ?a } }", id="minus_on_boxed_rows"),
    # A constant joined with another of a different term: ``30.0`` with 30.00 is
    # one decimal, so both rows carry the same box and join.
    pytest.param(
        "SELECT ?s ?a WHERE { VALUES ?a { 30.0 } { VALUES ?a { 30.00 } } ?s :name ?n }",
        id="boxes_of_one_term_join",
    ),
    pytest.param("SELECT ?a WHERE { VALUES ?a { 30 } VALUES ?a { 30.0 } }", id="constants_of_two_terms"),
    # Kept as written through a sub-select, and joined by the outer pattern.
    pytest.param(
        "SELECT ?s ?a WHERE { { SELECT ?a WHERE { VALUES ?a { 30.0 40 } } } ?s :age ?a }",
        id="subselect_column_keeps_the_box",
    ),
]

#: Answered and boxed cases the in-memory AQL interpreter cannot run (a sub-select over
#: a subquery, MINUS's hoisted probe): checked live only.
LIVE_ONLY = frozenset({"minus_integer_values_undef", "minus_values_undef", "subselect_column_keeps_the_box"})


def query(where: str) -> str:
    return f"PREFIX : <{EX}> " + where
