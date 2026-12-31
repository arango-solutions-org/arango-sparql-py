"""SPARQL adapter for :func:`arango_sparql.nl2sparql.nl_to_sparql`.

:class:`SparqlLanguageAdapter` is the pipeline's
:class:`~arango_sparql.nl2sparql.engine_adapter.SparqlAdapter` with what the
library entry point does differently:

* **Grammar prompt** (seam 1) — falls back to the engine's schema context when
  the adapter was built without an ontology.
* **Corpus** (seam 2) — ``corpora/*.yml`` in the shared ``(question, query)``
  format, not the pipeline's curated bank.
* **Validator** (seam 3) — names an empty reply (``E_EMPTY``), and puts the
  repair message, stable code included, in the result: ``nl_to_sparql`` returns
  it as its ``explanation``. What counts as valid is the pipeline's rule.

Validation, guardrails and the grounding seams (6-8) are inherited, so the two
entry points accept the same queries and prompt with the same words.

This module is why the adapter lives in THIS repo and not in
arango-query-core: seam 3 needs the whole transpiler stack.
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from arango_query_core.nl import FewShotIndex, LabelIndex, ValidationResult

if TYPE_CHECKING:
    # Index types used only in (lazy, __future__) annotations; the adapter never
    # constructs one, it only calls methods on the one the caller injects.
    from arango_query_core.nl import ClassPathIndex, PredicateIndex

from ..translate.resolver import SchemaResolver
from .engine_adapter import SparqlAdapter
from .prompt import PromptBuilder

_CORPORA_DIR = Path(__file__).resolve().parent / "corpora"


class SparqlLanguageAdapter(SparqlAdapter):
    """``QueryLanguageAdapter`` implementation for SPARQL 1.1.

    ``resolver`` is the session's schema resolver — validation
    translates against it, so "valid" means *executable against this
    deployment's mapping*, not merely parseable. ``ontology_ttl`` is
    the Turtle block rendered into the system prompt (usually the same
    ontology the resolver wraps).

    ``few_shot_mode`` is the few-shot retrieval backend (arango-query-core
    ``FewShotIndex.mode``): "auto" picks DenseRetriever when
    sentence-transformers is installed, else BM25 (safe default, no breakage);
    "dense" forces DenseRetriever and hard-raises if the [dense] extra is
    missing (measurement integrity for the eval sweep); "bm25" forces lexical.
    Defaults to ``ARANGO_SPARQL_FEWSHOT_MODE``, then "auto".
    """

    def __init__(
        self,
        *,
        resolver: SchemaResolver,
        ontology_ttl: str = "",
        tenant_id: str | None = None,
        corpus_paths: Sequence[Path] | None = None,
        few_shot_mode: str | None = None,
        grounding_index: LabelIndex | None = None,
        predicate_index: PredicateIndex | None = None,
        path_index: ClassPathIndex | None = None,
    ) -> None:
        super().__init__(
            resolver=resolver,
            ontology_ttl=ontology_ttl,
            tenant_id=tenant_id,
            few_shot_mode=few_shot_mode or os.environ.get("ARANGO_SPARQL_FEWSHOT_MODE", "auto"),
            grounding_index=grounding_index,
            predicate_index=predicate_index,
            path_index=path_index,
        )
        self.corpus_paths = sorted(_CORPORA_DIR.glob("*.yml")) if corpus_paths is None else list(corpus_paths)

    def grammar_prompt_section(self, schema_context: str) -> str:  # seam 1
        # The engine passes schema_context through verbatim; prefer the
        # explicit constructor ontology when given, so route callers can
        # build the adapter once per session.
        return PromptBuilder(ontology_ttl=self.ontology_ttl or schema_context).render_system()

    def few_shot_index(self) -> FewShotIndex | None:  # seam 2
        if self._few_shot_index is None:
            self._few_shot_index = FewShotIndex.from_corpus_files(self.corpus_paths, mode=self._few_shot_mode)
        return self._few_shot_index

    def validate(self, query: str) -> ValidationResult:  # seam 3
        if not query.strip():
            return ValidationResult(ok=False, error="empty response — no SPARQL query found", code="E_EMPTY")
        result = super().validate(query)
        if result.ok:
            return result
        return ValidationResult(ok=False, error=super().repair_hint(query, result), code=result.code)

    def repair_hint(self, query: str, failure: ValidationResult) -> str:  # seam 4
        # validate() already rendered the code-tagged, length-bounded
        # repair message, without storage names — reuse it verbatim.
        return failure.error
