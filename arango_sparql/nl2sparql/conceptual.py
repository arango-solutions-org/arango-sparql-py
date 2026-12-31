"""What the model may read of the schema: the concepts, never how they are stored.

PRD §17.4 promises that no collection name, mapping style or storage field name
reaches the LLM provider. Two texts could carry one:

* **the ontology.** The Turtle a caller or the analyzer supplies holds the
  mapping as ``phys:`` annotations. :func:`conceptual_ontology` drops them;
* **a refusal.** The repair loop shows the model why its query was refused, and
  some of the translator's messages quote a collection or a field.
  :func:`redact_storage_names` replaces those names.

Only the prompt changes. The resolver keeps the full mapping, and the caller
gets the translator's message unchanged.
"""

from __future__ import annotations

import logging
import re
from functools import lru_cache
from typing import TYPE_CHECKING

from rdflib import RDF, BNode, Graph, Literal, URIRef

from ..translate.bundle_graph import _PHYS_NAMESPACES

if TYPE_CHECKING:
    from rdflib.term import Node

    from ..translate.resolver import SchemaResolver

logger = logging.getLogger(__name__)

#: Resolves the relative IRIs of a Turtle with no ``@base``, and is taken out
#: again. Left to itself rdflib resolves them against the server's working
#: directory, which would put a local path in the prompt.
_RELATIVE_BASE = "http://relative.invalid/"

#: What stands in the prompt for an ontology that is not Turtle.
UNREADABLE_ONTOLOGY = "# (the supplied ontology is not readable as Turtle, so it is left out)"

#: What a message says in place of a storage name.
REDACTED = "(storage name withheld)"


@lru_cache(maxsize=32)
def conceptual_ontology(ontology_ttl: str) -> str:
    """*ontology_ttl* without its physical-mapping annotations.

    A Turtle that has none is returned as supplied. Otherwise it is written out
    again, so its ``#`` comments go too: the text is the same for the same
    input in every process, which a provider's prefix cache depends on
    (PRD §7.2). Text that does not parse is left out, not sent: it cannot be
    told apart from its annotations.

    Cached because the prompt is built for every question, and a schema's
    ontology is the same text each time.
    """
    text = ontology_ttl.strip()
    if not text:
        return ""
    graph = Graph(bind_namespaces="none")
    try:
        graph.parse(data=text, format="turtle", publicID=_RELATIVE_BASE)
    except Exception as exc:  # noqa: BLE001 - rdflib raises parser-specific errors
        # The parser's message quotes the text, so only its type is logged.
        logger.warning("NL prompt: ontology left out, it did not parse as Turtle (%s)", type(exc).__name__)
        return UNREADABLE_ONTOLOGY

    declared = {prefix: str(ns) for prefix, ns in graph.namespaces()}
    physical = {str(ns) for ns in _PHYS_NAMESPACES}
    # A spelling the resolver does not read is still storage to whoever wrote it.
    physical |= {ns for prefix, ns in declared.items() if prefix == "phys"}
    if not _drop_physical(graph, tuple(physical)):
        return text

    kept = {prefix: ns for prefix, ns in declared.items() if ns not in physical}
    clean = Graph(bind_namespaces="none")
    for prefix, ns in kept.items():
        clean.bind(prefix, ns)
    if str(RDF) not in kept.values() and "rdf" not in kept:
        clean.bind("rdf", RDF)
    for triple in graph:
        clean.add(triple)
    turtle = clean.serialize(format="turtle").strip()
    # The writer declares only the prefixes it used. The rest stay declared,
    # because the prompt tells the model to use the prefixes it is shown.
    missing = [
        f"@prefix {prefix}: <{ns}> ."
        for prefix, ns in sorted(kept.items())
        if f"@prefix {prefix}: <" not in turtle
    ]
    return "\n".join([*missing, turtle]).strip().replace(f"<{_RELATIVE_BASE}", "<")


def _drop_physical(graph: Graph, physical: tuple[str, ...]) -> bool:
    """Remove every triple that has a term of a *physical* namespace, and the
    blank nodes only such a triple led to. True when anything was removed."""

    def is_physical(term: Node) -> bool:
        # str(): rdflib's own ``startswith`` does not take a tuple.
        return isinstance(term, URIRef) and str(term).startswith(physical)

    doomed = [triple for triple in graph if any(map(is_physical, triple))]
    found = bool(doomed)
    while doomed:
        triple = doomed.pop()
        graph.remove(triple)
        node = triple[2]
        if isinstance(node, BNode) and (None, None, node) not in graph:
            doomed.extend(graph.triples((node, None, None)))
    return found


def redact_storage_names(message: str, resolver: SchemaResolver) -> str:
    """*message* with the storage names of *resolver*'s mapping replaced.

    The translator's messages quote a name (``collection 'Orders'``) or write
    it as ``Orders.kind``. Both forms are matched for every name the mapping
    holds, so a new message needs no change here. A quoted name that the
    message itself calls a collection, table, view, field or column is replaced
    too, for one the mapping does not hold (a search view a library caller
    registered). A class or property is named by its IRI, which stays.
    """
    collections = _collection_names(resolver)
    names = collections | _annotation_values(resolver)
    if names:
        message = re.sub(rf"""(['"])(?:{_any_of(names)})\1""", REDACTED, message)
    if collections:
        message = re.sub(rf"(?<![\w/#:.@-])(?:{_any_of(collections)})(?:\.\w+)+", REDACTED, message)
    return _CALLED_STORAGE.sub(rf"\1 {REDACTED}", message)


#: ``view 'a' or 'b'``: names a message says are storage.
_CALLED_STORAGE = re.compile(
    r"""\b((?:collection|table|view|field|column)s?) (?:'[^']+'|"[^"]+")(?:(?:, | or | and )(?:'[^']+'|"[^"]+"))*"""
)

#: The ``phys:`` annotations whose value names a collection.
_COLLECTION_ANNOTATIONS = ("collectionName", "edgeCollectionName", "triplesCollection")


def _any_of(names: set[str]) -> str:
    """A regex alternation of *names*, the longest first."""
    return "|".join(re.escape(name) for name in sorted(names, key=lambda n: (-len(n), n)))


def _collection_names(resolver: SchemaResolver) -> set[str]:
    names = {
        str(value)
        for ns in _PHYS_NAMESPACES
        for local in _COLLECTION_ANNOTATIONS
        for value in resolver.ontology.objects(None, ns[local])
    }
    names.update(resolver.detected_triples_tables)
    names.update(collection for family in resolver.shard_families for collection in family)
    names.add(resolver.default_collection)
    return {name for name in names if name}


def _annotation_values(resolver: SchemaResolver) -> set[str]:
    """Every value the mapping holds: field names, label values, mapping styles."""
    physical = tuple(str(ns) for ns in _PHYS_NAMESPACES)
    return {
        str(value)
        for _, predicate, value in resolver.ontology
        if isinstance(value, Literal) and str(value) and str(predicate).startswith(physical)
    }
