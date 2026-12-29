"""Shared pieces of the syntax-directed SPARQL editors (issue #68).

Two editors run the same suggestion, tokenizing and formatting rules: this
repository's CodeMirror workbench and the contextual-data-fabric demo's
textarea editor. The rules live in one plain-JavaScript file shipped in this
package, ``sparql_editor_core.js``; each editor keeps only its own shell
(painting, menu, bracket pairing, keys).

* :func:`editor_core_js` — that file's source, for a page that inlines it as a
  classic ``<script>`` (it defines ``globalThis.SparqlEditorCore``).
* :class:`EditorVocabV1` — **editor vocabulary v1**, the one JSON payload the
  core is generic over. A producer outside this library (the fabric builds one
  from every source it federates) validates against this model.
* :class:`EditorVocabV2` — **editor vocabulary v2**: v1 and the search
  extensions the database can answer (:mod:`.extensions`). The core takes both.
* :func:`editor_vocab` — this library's producer, from a mapping bundle, built
  on the same per-class derivation as the NL→SPARQL prompt's schema summary
  (:mod:`arango_sparql.schema.vocabulary`), so the human's completions and the
  model's grounding never disagree about which properties a class owns.
  :func:`editor_vocab_v2` adds the extensions.

Changing the payload's shape means a new contract name (``…/v3``), here, in
the core's ``VOCAB_CONTRACTS``, and in the fabric's M9 spec §3.1.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from functools import cache
from importlib.resources import files
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from ..schema.search_catalog import search_catalog
from ..schema.vocabulary import concept_classes, concept_relationships
from .extensions import EditorArgumentV2, EditorExtensionV2, Iri, LocalName, extensions

__all__ = [
    "ARANGODB_KIND",
    "CORE_JS_RESOURCE",
    "EDITOR_VOCAB_CONTRACT",
    "EDITOR_VOCAB_CONTRACT_V2",
    "EditorArgumentV2",
    "EditorClassV1",
    "EditorExtensionV2",
    "EditorVocabV1",
    "EditorVocabV2",
    "editor_core_js",
    "editor_vocab",
    "editor_vocab_v2",
]

#: The contract names; the core lists the same strings in ``VOCAB_CONTRACTS``.
EDITOR_VOCAB_CONTRACT = "editor-vocabulary/v1"
EDITOR_VOCAB_CONTRACT_V2 = "editor-vocabulary/v2"

#: The source kind this library's producer stamps on every class.
ARANGODB_KIND = "arangodb"

#: The core's file name inside this package.
CORE_JS_RESOURCE = "sparql_editor_core.js"


class EditorClassV1(BaseModel):
    """One class: its properties and the source that owns it."""

    model_config = ConfigDict(extra="forbid")

    props: list[LocalName] = Field(description="Property local names, data and object properties alike.")
    source: str = Field(description="The owning source, e.g. 'postgresql:crm' or 'arangodb:IAM'.")
    kind: str = Field(description="The owning source's kind, e.g. 'postgresql' or 'arangodb'.")


class EditorVocabV1(BaseModel):
    """Editor vocabulary v1: ``{"base": …, "classes": {Name: {props, source, kind}}}``."""

    model_config = ConfigDict(extra="forbid")

    base: Iri = Field(description="The concept namespace IRI that local names extend.")
    classes: dict[LocalName, EditorClassV1]


class EditorVocabV2(EditorVocabV1):
    """Editor vocabulary v2: v1 and ``extensions``."""

    extensions: list[EditorExtensionV2] = Field(
        description="The search predicates and functions this source answers, each once."
    )


def editor_vocab(bundle: Any, *, namespace: str, source: str) -> EditorVocabV1:
    """The editor vocabulary for *bundle*, in the ontology's *namespace*.

    Each class lists every data property (uncapped, unlike the prompt), then
    every object property whose domain is that class, or every class when the
    prompt shows it as "any class". A domain class the bundle lists no entity
    for still gets its object properties, so everything the prompt names is
    offered somewhere. *source* names the database the bundle describes, e.g.
    ``"arangodb:IAM"``.
    """
    if not namespace:
        raise ValueError("editor_vocab needs the ontology's default namespace; got an empty one")
    classes = concept_classes(bundle)
    relationships = concept_relationships(bundle)
    for rel in relationships:  # every class first, so "any class" reaches them all
        if rel.domain and rel.domain not in classes:
            classes[rel.domain] = []
    for rel in relationships:
        for cls in [rel.domain] if rel.domain else list(classes):
            props = classes[cls]
            if rel.name not in props:
                props.append(rel.name)
    return EditorVocabV1(
        base=namespace,
        classes={
            name: EditorClassV1(props=props, source=source, kind=ARANGODB_KIND)
            for name, props in sorted(classes.items())
        },
    )


def editor_vocab_v2(
    bundle: Any, *, namespace: str, source: str, searchable: Mapping[str, Iterable[str]]
) -> EditorVocabV2:
    """:func:`editor_vocab`, with the search extensions.

    *searchable* gives each search predicate that is registered where the query
    will run, and the ``Class.property`` names it can search; the bundle cannot
    say that. One with no names is known to the editor and not offered. Names
    the vocabulary does not list are left out.
    """
    vocab = editor_vocab(bundle, namespace=namespace, source=source)

    def listed(names: Iterable[str]) -> list[str]:
        pairs = ((name, *name.partition(".")) for name in names)
        return [
            name for name, cls, _, prop in pairs if cls in vocab.classes and prop in vocab.classes[cls].props
        ]

    return EditorVocabV2(
        base=vocab.base,
        classes=vocab.classes,
        extensions=extensions(
            {iri: listed(names) for iri, names in searchable.items()},
            listed(search_catalog(bundle).names("geo")),
        ),
    )


@cache
def editor_core_js() -> str:
    """The shared editor core's JavaScript source (read once per process)."""
    return files(__package__).joinpath(CORE_JS_RESOURCE).read_text(encoding="utf-8")
