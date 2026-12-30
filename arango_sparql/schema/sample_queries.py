"""Sample SPARQL queries for the connected database (PRD §10.7).

A query names classes and relationships, so a fixed list of samples fits no
real database: the service refuses a class its ontology does not declare. These
are written from the mapping bundle instead, in the names
:mod:`.vocabulary` gives the editors and the NL prompt.

Which class and relationships they use follows the analyzer's counts, when the
bundle has them: a relationship with no edges, or a class with no documents,
would answer with nothing. Two relationships in a row can still meet nowhere,
which no count shows, so that sample is tried first (*answers*). Only names
leave this module, never a count.

The first sample is the workbench's opening query, so it is the simplest.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from itertools import islice
from typing import Any

from .vocabulary import ConceptRelationship, concept_classes, concept_relationships

#: How many rows a sample asks for.
SAMPLE_LIMIT = 25

#: How many properties the first sample shows.
_SHOWN_PROPERTIES = 3

BASICS = "Basics"
RELATIONSHIPS = "Relationships"
TOTALS = "Totals"

#: How many pairs of relationships are tried for the sample that follows two.
_PAIRS_TRIED = 3

#: Property names that say what a thing is called, best first.
_TITLES = ("name", "title", "label")
#: Property types a table cell can show.
_NOT_SCALAR = frozenset({"object", "array", "list", "geojson"})
#: The variables the templates use themselves.
_TAKEN = frozenset({"item", "target", "next", "count"})


@dataclass(frozen=True)
class SampleQuery:
    """One sample: what it asks, the group it is listed under, and the query."""

    id: str
    description: str
    category: str
    sparql: str


def sample_queries(
    bundle: Any,
    *,
    namespace: str,
    translates: Callable[[str], bool] | None = None,
    answers: Callable[[str], bool] | None = None,
) -> list[SampleQuery]:
    """Sample queries for *bundle*, simplest first; empty when it has no class.

    *namespace* is the ontology's default (``:``) namespace. *translates* says
    whether a query is accepted where the samples will run; one that is not is
    left out, so that no layout this module does not know of yields a sample
    that fails. *answers* says whether a query has at least one row; without
    it, the sample that needs to know is left out.
    """
    prologue = f"PREFIX : <{namespace}>\n\n"

    def written(sample: SampleQuery) -> SampleQuery:
        return replace(sample, sparql=f"{prologue}{sample.sparql}\n")

    sizes, edges = _counts(bundle)
    classes = [name for name in concept_classes(bundle) if sizes.get(name) != 0]
    if not classes:
        return []
    joined = [
        r
        for r in concept_relationships(bundle)
        if r.domain in classes and r.range in classes and edges.get(r.name) != 0
    ]
    joined.sort(key=lambda r: -(edges.get(r.name) or 0))
    links = [r for r in joined if r.domain != r.range]
    loops = [r for r in joined if r.domain == r.range]
    # Without counts, a class that is linked to something says more.
    first = links[0].domain if links and not sizes else None
    main = first or max(classes, key=lambda name: sizes.get(name) or 0)

    found = [*_class_samples(bundle, main)]
    found += [s for link in links[:1] for s in _link_samples(link)]
    found += [_path_sample(loop) for loop in loops[:1]]
    samples = [s for s in map(written, found) if translates is None or translates(s.sparql)]
    if answers is not None:
        pairs = ((a, b) for a in links for b in links if a.range == b.domain)
        tried = (written(_pair_sample(a, b)) for a, b in islice(pairs, _PAIRS_TRIED))
        samples += [s for s in islice((s for s in tried if answers(s.sparql)), 1)]
    return samples


def _class_samples(bundle: Any, cls: str) -> list[SampleQuery]:
    """Samples on the documents of one class."""
    titles, others, groups = _properties(bundle, cls)
    shown = [*titles, *others][:_SHOWN_PROPERTIES]
    head = " ".join(["?item", *(_variable(p) for p in shown)])
    pattern = "".join(f" ;\n        :{p} {_variable(p)}" for p in shown)
    out = [
        SampleQuery(
            "list",
            f"First {SAMPLE_LIMIT} {cls}",
            BASICS,
            f"SELECT {head} WHERE {{\n  ?item a :{cls}{pattern} .\n}}\nLIMIT {SAMPLE_LIMIT}",
        ),
        SampleQuery(
            "count",
            f"Number of {cls}",
            BASICS,
            f"SELECT (COUNT(?item) AS ?count) WHERE {{\n  ?item a :{cls} .\n}}",
        ),
    ]
    for title in titles[:1]:
        var = _variable(title)
        out.append(
            SampleQuery(
                "filter",
                f'{cls} with "a" in its {title}',
                BASICS,
                f"SELECT ?item {var} WHERE {{\n  ?item a :{cls} ;\n        :{title} {var} .\n"
                f'  FILTER(CONTAINS(LCASE({var}), "a"))\n}}\nLIMIT {SAMPLE_LIMIT}',
            )
        )
    for group in groups[:1]:
        var = _variable(group)
        out.append(
            SampleQuery(
                "group",
                f"Number of {cls} by {group}",
                TOTALS,
                f"SELECT {var} (COUNT(?item) AS ?count) WHERE {{\n  ?item a :{cls} ;\n        :{group} {var} .\n}}\n"
                f"GROUP BY {var}\nORDER BY DESC(?count)\nLIMIT {SAMPLE_LIMIT}",
            )
        )
    return out


def _link_samples(link: ConceptRelationship) -> list[SampleQuery]:
    """Samples on one relationship between two classes."""
    subject = f"  ?item a :{link.domain}"
    match = f"{subject} ;\n        :{link.name} ?target .\n  ?target a :{link.range} ."
    return [
        SampleQuery(
            "link",
            f"Each {link.domain} and its {link.range} ({link.name})",
            RELATIONSHIPS,
            f"SELECT ?item ?target WHERE {{\n{match}\n}}\nLIMIT {SAMPLE_LIMIT}",
        ),
        SampleQuery(
            "optional",
            f"Each {link.domain}, with or without a {link.range} ({link.name})",
            RELATIONSHIPS,
            f"SELECT ?item ?target WHERE {{\n{subject} .\n  OPTIONAL {{\n    ?item :{link.name} ?target .\n"
            f"    ?target a :{link.range} .\n  }}\n}}\nLIMIT {SAMPLE_LIMIT}",
        ),
        SampleQuery(
            "link-count",
            f"{link.domain} with the most {link.range} ({link.name})",
            TOTALS,
            f"SELECT ?item (COUNT(?target) AS ?count) WHERE {{\n{match}\n}}\n"
            f"GROUP BY ?item\nORDER BY DESC(?count)\nLIMIT {SAMPLE_LIMIT}",
        ),
    ]


def _path_sample(loop: ConceptRelationship) -> SampleQuery:
    """A property path over a relationship from a class to itself."""
    return SampleQuery(
        "path",
        f"{loop.domain} connected by one or more {loop.name}",
        RELATIONSHIPS,
        f"SELECT ?item ?target WHERE {{\n  ?item a :{loop.domain} ;\n        :{loop.name}+ ?target .\n"
        f"  ?target a :{loop.range} .\n}}\nLIMIT {SAMPLE_LIMIT}",
    )


def _pair_sample(a: ConceptRelationship, b: ConceptRelationship) -> SampleQuery:
    """Two relationships in a row, through the class where they meet."""
    return SampleQuery(
        "two-links",
        f"{a.domain} to {b.range}, through {a.range} ({a.name}, {b.name})",
        RELATIONSHIPS,
        f"SELECT ?item ?next ?target WHERE {{\n  ?item a :{a.domain} ;\n        :{a.name} ?next .\n"
        f"  ?next a :{a.range} ;\n        :{b.name} ?target .\n  ?target a :{b.range} .\n}}\n"
        f"LIMIT {SAMPLE_LIMIT}",
    )


def _counts(bundle: Any) -> tuple[dict[str, int], dict[str, int]]:
    """Documents per class and edges per relationship, for those counted."""
    statistics = (getattr(bundle, "metadata", None) or {}).get("statistics")
    if not isinstance(statistics, Mapping):
        return {}, {}

    def read(block: str, field: str) -> dict[str, int]:
        found = statistics.get(block)
        entries = found.items() if isinstance(found, Mapping) else ()
        return {
            str(name): entry[field]
            for name, entry in entries
            if isinstance(entry, Mapping) and isinstance(entry.get(field), int)
        }

    return read("entities", "estimated_count"), read("relationships", "edge_count")


def _properties(bundle: Any, cls: str) -> tuple[list[str], list[str], list[str]]:
    """*cls*'s single-valued properties: its titles, the others, and those worth
    grouping by.

    One that some sampled document lacks is left out: a triple pattern on it
    would drop that document from the answer.
    """
    names = concept_classes(bundle).get(cls, [])
    details: dict[str, Mapping[str, Any]] = {}
    for entity in (getattr(bundle, "conceptual_schema", None) or {}).get("entities") or []:
        if isinstance(entity, Mapping) and entity.get("name") == cls:
            for prop in entity.get("properties") or []:
                if isinstance(prop, Mapping):
                    details[str(prop.get("name"))] = prop
    usable = [n for n in names if _single_valued(details.get(n, {})) and _always_present(details.get(n, {}))]
    titles = sorted((n for n in usable if _title_rank(n) < len(_TITLES)), key=_title_rank)
    others = [n for n in usable if n not in titles]
    others.sort(key=lambda n: details.get(n, {}).get("type") != "string")  # text first: it reads best
    groups = [
        n
        for n in others
        # An indexed attribute is usually a key, so every group would hold one.
        if details.get(n, {}).get("type") in ("string", "boolean") and not details[n].get("indexed")
    ]
    return titles, others, groups


def _single_valued(prop: Mapping[str, Any]) -> bool:
    return not prop.get("multiValued") and str(prop.get("type", "")).lower() not in _NOT_SCALAR


def _always_present(prop: Mapping[str, Any]) -> bool:
    presence = prop.get("presence")
    return not isinstance(presence, Mapping) or presence.get("count") == presence.get("sampled")


def _title_rank(name: str) -> int:
    """Where *name* comes in :data:`_TITLES`, as the whole name or its last
    word (``resourceName``, ``full_name``); past the end when it does not."""
    last = re.split(r"[_\-]|(?<=[a-z0-9])(?=[A-Z])", name)[-1].lower()
    return _TITLES.index(last) if last in _TITLES else len(_TITLES)


def _variable(prop: str) -> str:
    """The variable a property's value is read into: its own name where it can be."""
    name = prop.replace("-", "_")
    return f"?{name}_value" if name in _TAKEN else f"?{name}"
