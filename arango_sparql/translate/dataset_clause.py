"""``FROM`` and ``FROM NAMED`` are not applied, and a translation says so.

A dataset clause (SPARQL 1.1 §13.2) chooses the graphs a query reads. Nothing
here applies it: the query reads the whole dataset, so it can return rows the
clause would have left out. rdflib keeps the clause on the query's algebra as
``datasetClause``, and only the outermost query can have one.
"""

from __future__ import annotations

from typing import Any

from .builder import AqlQueryBuilder

W_DATASET_CLAUSE_IGNORED = "W_DATASET_CLAUSE_IGNORED"


def warn_ignored_dataset(algebra: Any, builder: AqlQueryBuilder) -> None:
    """Warn on *builder* when the query *algebra* names the graphs to read."""
    clauses = algebra.get("datasetClause") or []
    if not clauses:
        return
    default = [str(clause.default) for clause in clauses if clause.default]
    named = [str(clause.named) for clause in clauses if clause.named]
    if default and named:
        ignored = "FROM and FROM NAMED are not supported and were ignored"
    else:
        ignored = f"{'FROM' if default else 'FROM NAMED'} is not supported and was ignored"
    builder.warn(
        code=W_DATASET_CLAUSE_IGNORED,
        message=(
            f"{ignored}: the query reads the whole dataset, not only the "
            "graphs named. Use a GRAPH pattern to read one named graph."
        ),
        default_graphs=default,
        named_graphs=named,
    )
