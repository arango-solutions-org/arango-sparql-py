"""Cross-validation: a builtin or cast over an unbound argument is unbound (#255).

SPARQL's builtins (all but BOUND, COALESCE, IF and EXISTS) and its XSD casts
are an error when an argument is, which leaves a BIND unbound (§17.2). AQL's
functions read ``null`` as a value: ``LOWER(null)`` is ``""``,
``LENGTH(null)`` and ``TO_NUMBER(null)`` 0, ``CONTAINS(null, "x")`` false.
Each builtin is BIND over a value an OPTIONAL leaves unbound for some people,
run through the in-memory interpreter on the stores the neighbouring cross
tests build and compared with pyoxigraph;
``tests/integration/test_builtin_unbound_args_live.py`` runs every one on
ArangoDB, including those the interpreter has no function for.
"""

from __future__ import annotations

from typing import Any

import pytest

from arango_sparql.api import translate
from arango_sparql.translate.resolver import SchemaResolver
from tests.cross.test_nested_optional_scope_cross import DATA, EX, MODELS
from tests.helpers.aql_interp import run_aql_subset
from tests.helpers.oxi import (
    assert_bindings_equal,
    drop_null_bindings,
    load_store_from_string,
    normalize_oxi_row,
    oxi_bindings,
)

pytest.importorskip("pyoxigraph", reason="pyoxigraph required for cross tests")

_QUERY = (
    "PREFIX xsd: <http://www.w3.org/2001/XMLSchema#> SELECT ?s ?x WHERE {{ ?s a :Person "
    "OPTIONAL {{ ?s :email ?k }} OPTIONAL {{ ?s :age ?a }} BIND({call} AS ?x) }}"
)


def _case(call: str) -> Any:
    return pytest.param(_QUERY.format(call=call), id=call)


#: Builtins the interpreter can run. ?k (an email) and ?a (an age) are
#: unbound for some people.
CASES = [
    _case(call)
    for call in (
        "LCASE(?k)",
        "UCASE(?k)",
        "STRLEN(?k)",
        'CONTAINS(?k, "x")',
        'STRSTARTS(?k, "b")',
        'STRENDS(?k, "g")',
        "STR(?k)",
        'REGEX(?k, "b")',
        "isIRI(?k)",
        "isLITERAL(?k)",
        "isNUMERIC(?a)",
        "xsd:string(?k)",
        # Not strict: still answered as before.
        'COALESCE(?k, "none")',
        "BOUND(?k)",
        "IF(?a > 25, 1, 2)",
    )
]

#: Builtins whose AQL the interpreter has no function for.
LIVE_ONLY = [
    _case(call)
    for call in (
        'CONCAT(?k, "!")',
        "ABS(?a)",
        "xsd:integer(?a)",
        "xsd:double(?a)",
        "SUBSTR(?k, 1, 2)",
        'STRBEFORE(?k, "@")',
        'STRAFTER(?k, "@")',
        'REPLACE(?k, "x", "y")',
        "ENCODE_FOR_URI(?k)",
        "MD5(?k)",
        "SHA1(?k)",
        "ROUND(?a)",
        "CEIL(?a)",
        "FLOOR(?a)",
        "LANG(?k)",
        "xsd:boolean(?a)",
        'LANGMATCHES(LANG(?k), "en")',
        # An argument costly to repeat is read once.
        'STRLEN(CONCAT(?k, "!"))',
    )
]


def rows(ontology_ttl: str, docs: dict[str, list[dict[str, Any]]], sparql: str, execute: Any = None) -> Any:
    """The translator's rows (interpreted, or run by *execute*) and pyoxigraph's."""
    query = f"PREFIX : <{EX}> " + sparql
    result = translate(query, resolver=SchemaResolver.from_turtle(ontology_ttl))
    raw = execute(result) if execute else run_aql_subset(result.aql, result.bind_vars, docs)
    actual = [
        {k: str(v).lower() if isinstance(v, bool) else v for k, v in drop_null_bindings(r).items()}
        for r in raw
    ]
    expected = [normalize_oxi_row(r) for r in oxi_bindings(load_store_from_string(DATA), query)]
    return expected, actual


@pytest.mark.cross
@pytest.mark.parametrize("ontology_ttl,docs_factory", MODELS)
@pytest.mark.parametrize("sparql", CASES)
def test_a_builtin_over_an_unbound_argument_is_unbound_as_in_oxigraph(
    ontology_ttl: str, docs_factory: Any, sparql: str
) -> None:
    expected, actual = rows(ontology_ttl, docs_factory(), sparql)
    assert_bindings_equal(expected, actual)
