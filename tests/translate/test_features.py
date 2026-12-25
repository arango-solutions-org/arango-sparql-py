"""``query_features`` names a query's feature families from a closed list (PRD §9.5)."""

from __future__ import annotations

import pytest

from arango_sparql.translate.features import query_features
from arango_sparql.translate.parser import parse_sparql

P = "?x <u:p> ?o"


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        (f"SELECT * {{ {P} }}", "BGP"),
        (f"SELECT * {{ {P} OPTIONAL {{ ?x <u:q> ?z }} }}", "BGP,OPT"),
        # An OPTIONAL's own FILTER is the join's condition.
        (f"SELECT * {{ {P} OPTIONAL {{ ?x <u:q> ?z FILTER(?z > 1) }} }}", "BGP,FILTER,OPT"),
        (f"SELECT * {{ {P} FILTER(?o > 1) }} ORDER BY ?o", "BGP,FILTER,ORDER"),
        (f"SELECT * {{ {{ {P} }} UNION {{ ?x <u:q> ?o }} }}", "BGP,UNION"),
        (f"SELECT * {{ {P} BIND(?o + 1 AS ?y) }}", "BGP,BIND"),
        (f"SELECT (?o + 1 AS ?y) {{ {P} }}", "BGP,BIND"),
        # Naming an aggregate's result is not a BIND; computing with it is.
        (f"SELECT ?x (COUNT(*) AS ?c) {{ {P} }} GROUP BY ?x", "AGG,BGP"),
        (f"SELECT ?x (COUNT(*) + 1 AS ?c) {{ {P} }} GROUP BY ?x", "AGG,BGP,BIND"),
        (f"SELECT ?x {{ {P} }} GROUP BY ?x HAVING(COUNT(*) > 1)", "AGG,BGP,FILTER"),
        # rdflib leaves the pattern inside EXISTS as parsed.
        (
            f"SELECT * {{ {P} FILTER EXISTS {{ {{ ?x <u:q> ?z }} UNION {{ ?x <u:r> ?z }} }} }}",
            "BGP,FILTER,UNION",
        ),
        (f"SELECT * {{ {P} FILTER EXISTS {{ ?x <u:q> ?z OPTIONAL {{ ?z <u:r> ?w }} }} }}", "BGP,FILTER,OPT"),
        (f"SELECT * {{ {{ SELECT ?x {{ {P} }} ORDER BY ?o LIMIT 1 }} }}", "BGP,ORDER"),
        (f"ASK {{ {P} }}", "BGP"),
        ("SELECT * { VALUES ?x { 1 } }", ""),
    ],
)
def test_query_features(query: str, expected: str) -> None:
    assert ",".join(query_features(parse_sparql(query).algebra)) == expected
