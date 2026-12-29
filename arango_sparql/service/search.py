"""The search predicates the service answers (PRD §6.9.4, WP-EXT-SERVICE).

Every route that translates builds its resolver with
:func:`search_predicates`, so that a query is answered alike on ``/translate``,
``/execute``, ``/sparql`` and the ``/nl-*`` routes. They come from the catalog
of the session's schema (:mod:`arango_sparql.schema.search_catalog`): the views
and analyzers the analysis found, never ones the request names.

Both are registered even where nothing is searchable. The query is then told
which index it needs (``E_SEARCH_INDEX_MISSING``), instead of that no such
predicate exists. ``fn:nearText`` also needs the embedding provider, which is off
unless the operator enables it (:mod:`.embeddings`).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence

from ..errors import EmbeddingUnavailableError, SearchIndexMissingError
from ..schema.search_catalog import SearchCatalog, search_catalog, text_indexes, vector_indexes
from ..translate.extension_iris import SEARCH_NAMESPACE
from ..translate.mapping import MappingBundle
from ..translate.near_text import VectorIndex, near_text_handler
from ..translate.predicates import PredicateCall, PredicateHandler, text_match_handler
from ..translate.resolver import local_name
from .embeddings import EmbeddingProvider, embedding_provider

MATCHES_TEXT = SEARCH_NAMESPACE + "matchesText"
NEAR_TEXT = SEARCH_NAMESPACE + "nearText"

#: Searchable properties a refusal lists at most.
_LISTED = 8


def search_predicates(bundle: MappingBundle | None) -> dict[str, PredicateHandler]:
    """The handlers for a request answered with *bundle*: the session's schema,
    or ``None`` where it has none (no session, or an analysis still running)."""
    catalog = search_catalog(bundle)
    missing = _no_analysis if bundle is None else _no_text_index(catalog)
    return {
        MATCHES_TEXT: text_match_handler(text_indexes(catalog), missing=missing),
        NEAR_TEXT: _near_text(catalog, analysed=bundle is not None),
    }


def _near_text(catalog: SearchCatalog, *, analysed: bool) -> PredicateHandler:
    try:
        provider = embedding_provider()
    except EmbeddingUnavailableError as exc:
        return _refuse_all(exc)
    indexes = vector_indexes(catalog)
    missing = _no_vector_index(_answerable(catalog, provider)) if analysed else _no_analysis
    return near_text_handler(indexes, provider.embed, missing=missing)


def _refuse_all(why: EmbeddingUnavailableError) -> PredicateHandler:
    """A handler for a search nothing here can answer. Its arguments are still
    checked first, as with an index."""

    def missing(call: PredicateCall) -> EmbeddingUnavailableError:
        return EmbeddingUnavailableError(f"<{call.predicate}>: {why}")

    def embed(text: str, index: VectorIndex) -> list[float]:  # pragma: no cover - no index leads here
        raise why

    return near_text_handler({}, embed, missing=missing)


def _answerable(catalog: SearchCatalog, provider: EmbeddingProvider) -> list[str]:
    """The texts whose embeddings the provider has a model for."""
    fields = {
        (collection, index.field)
        for collection, indexes in vector_indexes(catalog).items()
        for index in indexes
        if index.space in provider.spaces
    }
    return [p.name for p in catalog.of("vector") if (p.collection, p.text_field) in fields]


def searchable_properties(bundle: MappingBundle | None) -> dict[str, tuple[str, ...]]:
    """Each search predicate of :func:`search_predicates`, with the
    ``Class.property`` names it can answer on *bundle*, perhaps none."""
    catalog = search_catalog(bundle)
    try:
        near = _answerable(catalog, embedding_provider())
    except EmbeddingUnavailableError:
        near = []  # nothing can be asked of it here
    return {MATCHES_TEXT: catalog.names("text"), NEAR_TEXT: tuple(dict.fromkeys(near))}


def property_features(bundle: MappingBundle | None) -> tuple[str, ...]:
    """The search predicates that can answer something on *bundle*, for the
    Service Description (``sd:propertyFeature``)."""
    return tuple(iri for iri, names in searchable_properties(bundle).items() if names)


# The messages name classes and properties, never a collection, field or view:
# on the /nl-* routes a refusal goes back to the language model (PRD §17.4).
# They are short names, as the catalog's are, because an error response redacts
# every http(s) IRI (security._sanitize_error).


def _name(call: PredicateCall) -> str:
    return f"{local_name(str(call.class_iri))}.{local_name(str(call.arguments[0]))}"


def _no_analysis(call: PredicateCall) -> SearchIndexMissingError:
    return SearchIndexMissingError(
        f"<{call.predicate}>: a search uses the indexes found by analysing a database, and this "
        "request has no analysis. Connect to the database; if you just did, its analysis may still be "
        "running, so retry shortly"
    )


def _known(names: Sequence[str]) -> str:
    more = f" and {len(names) - _LISTED} more" if len(names) > _LISTED else ""
    return f"searchable here: {', '.join(names[:_LISTED])}{more}" if names else "nothing here has one"


def _no_text_index(catalog: SearchCatalog) -> Callable[[PredicateCall], SearchIndexMissingError]:
    def missing(call: PredicateCall) -> SearchIndexMissingError:
        return SearchIndexMissingError(
            f"<{call.predicate}>: no text index is known for {_name(call)} "
            f"({_known(catalog.names('text'))}). It needs an ArangoSearch view on that property, holding one "
            "text per entity, with an analyzer that splits text into words and stores frequencies, such as "
            "text_en. After adding one, refresh the schema analysis (/schema/introspect?force=true)"
        )

    return missing


def _no_vector_index(names: Sequence[str]) -> Callable[[PredicateCall], SearchIndexMissingError]:
    def missing(call: PredicateCall) -> SearchIndexMissingError:
        return SearchIndexMissingError(
            f"<{call.predicate}>: no vector index is known for {_name(call)} ({_known(names)}). It needs a "
            "vector index on the property that holds the text's embeddings, on a server started with vector "
            "indexes, and the operator's setting that links the two (EMBEDDING_SPACES). After adding an index, "
            "refresh the schema analysis (/schema/introspect?force=true)"
        )

    return missing


__all__ = ["MATCHES_TEXT", "NEAR_TEXT", "property_features", "search_predicates", "searchable_properties"]
