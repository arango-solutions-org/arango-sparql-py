"""A ready predicate handler for vector search by text (PRD §6.9.4).

``(?entity [?score]) <p> (:property "text" k)`` finds the *k* entities whose
stored embeddings are nearest the text's, through an ArangoDB vector index.

The text has to be embedded by the model that made the stored embeddings, and
only the caller knows it. So the caller supplies ``embed``, and this library
never calls a model provider itself.

ArangoDB (3.12, started with ``--vector-index``) serves a search from a vector
index in one form only: the function of the index's own metric, sorted nearest
first, with a ``LIMIT``. Anything else fails the query (ERR 1554).
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

from ..errors import SparqlError
from .mapping import VECTOR_METRICS
from .predicates import (
    LoopEmitter,
    LoopPlan,
    PredicateCall,
    PredicateHandler,
    read_search_arguments,
)

#: Metric → its AQL function, and whether a higher score is nearer.
METRICS: Mapping[str, tuple[str, bool]] = {
    "cosine": ("APPROX_NEAR_COSINE", True),
    "l2": ("APPROX_NEAR_L2", False),
    "innerProduct": ("APPROX_NEAR_INNER_PRODUCT", True),
}
assert tuple(METRICS) == VECTOR_METRICS

#: How many of the index's lists a search looks in. On 15,000 documents in 100
#: lists, ArangoDB's own default of 1 found 63 % of the 10 nearest, 5 found
#: 98 % and 10 found them all, at about the same speed.
DEFAULT_N_PROBE = 20


@dataclass(frozen=True)
class VectorIndex:
    """The embeddings of one text property, as a vector index holds them."""

    field: str
    """The text's attribute in the collection, dotted for a nested one."""
    embedding: str
    """The attribute that holds its embeddings, dotted for a nested one."""
    metric: str
    """The index's: ``cosine``, ``l2`` or ``innerProduct``."""
    dimensions: int
    space: str | None = None
    """The embedding space, a name for the model that made the embeddings."""
    n_probe: int | None = DEFAULT_N_PROBE
    """How many of the index's lists to look in: more finds more of the
    nearest, and takes longer. ``None`` leaves it to the index
    (``defaultNProbe``)."""

    def __post_init__(self) -> None:
        if not self.field or not self.embedding:
            raise ValueError("a vector index needs the text's field and the embedding's")
        if self.metric not in METRICS:
            raise ValueError(f"unknown metric {self.metric!r}: expected one of {list(METRICS)}")
        if self.dimensions < 1 or (self.n_probe is not None and self.n_probe < 1):
            raise ValueError("a vector index needs at least one dimension, and nProbe at least 1")


#: Embeds a text with the model of the given index's :attr:`~VectorIndex.space`.
#: What it raises reaches the caller of ``translate`` unchanged.
Embed = Callable[[str, VectorIndex], Sequence[float]]


def near_text_handler(
    indexes: Mapping[str, VectorIndex | Sequence[VectorIndex]],
    embed: Embed,
    *,
    missing: Callable[[PredicateCall], SparqlError] | None = None,
) -> PredicateHandler:
    """A handler for ``(?entity [?score]) <p> (:property "text" k)``.

    ``indexes`` is by collection, with several where it has several texts
    (:func:`~arango_sparql.schema.search_catalog.vector_indexes` makes them
    from a mapping). The *k* nearest are taken from the entity's own documents,
    before the rest of the pattern. ``?score`` is the index's metric: cosine
    similarity and inner product rise with nearness, L2 distance falls.

    The index is approximate, so a near neighbour can be missed, and there can
    be fewer than *k*. The translation says so (``W_SEARCH_APPROXIMATE``).

    ``embed`` is called once per use of the predicate, when nothing about it is
    left to refuse. ``missing`` makes the error for a property no index here
    has, as for :func:`~.predicates.text_match_handler`.
    """

    def handle(call: PredicateCall, emit: LoopEmitter) -> LoopPlan:
        if len(call.arguments) != 3:
            raise call.refuse('takes (:property "text" k), where k is how many of the nearest to find')
        asked = read_search_arguments(call, text="text", count="k")
        found = indexes.get(call.collection) or ()
        candidates = (found,) if isinstance(found, VectorIndex) else tuple(found)
        index = next((i for i in candidates if i.field == asked.field), None)
        if index is None:
            if missing is not None:
                raise missing(call)
            raise call.refuse(f"no vector index is known for {call.collection}.{asked.field}")
        vector = _checked(call, index, embed(asked.text, index))
        function, descending = METRICS[index.metric]
        options = (
            "" if index.n_probe is None else f", {{ nProbe: {emit.bind(index.n_probe, hint='n_probe')} }}"
        )
        stored = emit.field(tuple(index.embedding.split(".")))
        score = f"{function}({stored}, {emit.bind(vector, hint='vector')}{options})"
        return LoopPlan(
            source=emit.bind_source(call.collection),
            sort=score,
            descending=descending,
            limit=emit.bind(asked.count, hint="k"),
            bindings={str(call.subjects[1]): score} if len(call.subjects) == 2 else {},
            approximate=True,
        )

    return handle


def _checked(call: PredicateCall, index: VectorIndex, vector: Sequence[float]) -> list[float]:
    """*vector* as plain numbers, or a refusal: ArangoDB fails a query whose
    vector has the wrong length, and scores every document 0 against a zero
    one, which would answer with any *k* of them."""
    numbers = [float(x) for x in vector]
    if len(numbers) != index.dimensions:
        raise call.refuse(
            f"the text was embedded in {len(numbers)} dimensions, and the stored embeddings have "
            f"{index.dimensions}: they are of different models"
        )
    if not all(map(math.isfinite, numbers)):
        raise call.refuse("the text's embedding holds a value that is not a finite number")
    if index.metric != "l2" and not any(numbers):
        raise call.refuse(f"the text's embedding is all zeros, which has no {index.metric} similarity")
    return numbers


__all__ = ["DEFAULT_N_PROBE", "METRICS", "Embed", "VectorIndex", "near_text_handler"]
