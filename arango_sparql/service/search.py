"""The search predicates the service answers (PRD §6.9.4, WP-EXT-SERVICE).

Every route that translates builds its resolver with
:func:`search_predicates`, so that a query is answered alike on ``/translate``,
``/execute``, ``/sparql`` and the ``/nl-*`` routes. They come from the catalog
of the session's schema (:mod:`arango_sparql.schema.search_catalog`): the views
and analyzers the analysis found, never ones the request names.

``fn:matchesText`` is registered even where nothing is searchable. The query is
then told which index it needs (``E_SEARCH_INDEX_MISSING``), instead of that no
such predicate exists.
"""

from __future__ import annotations

from collections.abc import Callable

from ..errors import SearchIndexMissingError
from ..schema.search_catalog import SearchCatalog, search_catalog, text_indexes
from ..translate.extension_iris import SEARCH_NAMESPACE
from ..translate.mapping import MappingBundle
from ..translate.predicates import PredicateCall, PredicateHandler, text_match_handler
from ..translate.resolver import local_name

MATCHES_TEXT = SEARCH_NAMESPACE + "matchesText"

#: Searchable properties a refusal lists at most.
_LISTED = 8


def search_predicates(bundle: MappingBundle | None) -> dict[str, PredicateHandler]:
    """The handlers for a request answered with *bundle*: the session's schema,
    or ``None`` where it has none (no session, or an analysis still running)."""
    catalog = search_catalog(bundle)
    missing = _no_analysis if bundle is None else _no_text_index(catalog)
    return {MATCHES_TEXT: text_match_handler(text_indexes(catalog), missing=missing)}


def property_features(bundle: MappingBundle | None) -> tuple[str, ...]:
    """The search predicates that can answer something on *bundle*, for the
    Service Description (``sd:propertyFeature``)."""
    return (MATCHES_TEXT,) if search_catalog(bundle).of("text") else ()


# The messages name classes and properties, never a collection, field or view:
# on the /nl-* routes a refusal goes back to the language model (PRD §17.4).
# They are short names, as the catalog's are, because an error response redacts
# every http(s) IRI (security._sanitize_error).


def _name(call: PredicateCall) -> str:
    return f"{local_name(str(call.class_iri))}.{local_name(str(call.arguments[0]))}"


def _no_analysis(call: PredicateCall) -> SearchIndexMissingError:
    return SearchIndexMissingError(
        f"<{call.predicate}>: text search uses the indexes found by analysing a database, and this "
        "request has no analysis. Connect to the database; if you just did, its analysis may still be "
        "running, so retry shortly"
    )


def _no_text_index(catalog: SearchCatalog) -> Callable[[PredicateCall], SearchIndexMissingError]:
    def missing(call: PredicateCall) -> SearchIndexMissingError:
        names = catalog.names("text")
        more = f" and {len(names) - _LISTED} more" if len(names) > _LISTED else ""
        known = f"searchable here: {', '.join(names[:_LISTED])}{more}" if names else "nothing here has one"
        return SearchIndexMissingError(
            f"<{call.predicate}>: no text index is known for {_name(call)} "
            f"({known}). It needs an ArangoSearch view on that property, holding one text per entity, "
            "with an analyzer that splits text into words and stores frequencies, such as text_en. "
            "After adding one, refresh the schema analysis (/schema/introspect?force=true)"
        )

    return missing


__all__ = ["MATCHES_TEXT", "property_features", "search_predicates"]
