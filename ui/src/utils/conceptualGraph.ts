// What the conceptual canvas (`@cgv/react`) draws, from what this UI already has: the graph a
// result draws (`graphShape.ts`) and the ontology (`owlFromTurtle.ts`).
//
// Nothing here decides how anything looks. It only says what is there: which entities, of
// which classes, with which values, connected by which properties, and how the classes are
// related. The look is resolved from that by the conceptual core.

import {
  findRootClass,
  mintConceptualEdgeId,
  mintConceptualId,
  resolveEffectiveClass,
  type DisplaySpec,
  type GraphEdge,
  type GraphNode,
  type GraphView,
  type OntologyModel,
} from "@cgv/core";
import type { OwlSchemaView } from "../api/owlFromTurtle";
import { localName, type ShapedGraph } from "./graphShape";

/** The ontology as the conceptual core reads it: classes, the subclass links between them, and
 * properties. A superclass the ontology does not declare (`owl:Thing`, an import) is left
 * out, so it does not become a class of its own. */
export function conceptualOntology(schema: OwlSchemaView, ontologyId = "session"): OntologyModel {
  const declared = new Set(schema.classes.map((c) => c.iri));
  return {
    // The ontology is whatever this session has loaded, not a named release.
    ref: { system: "external", ontology_id: ontologyId, version: "working" },
    classes: schema.classes.map((c) => ({
      iri: c.iri,
      label: c.localName,
      ...(c.keyFields && c.keyFields.length > 0 ? { keyFields: c.keyFields } : {}),
    })),
    subClassEdges: schema.classes.flatMap((c) =>
      c.superClasses
        .filter((parent) => parent !== c.iri && declared.has(parent))
        .map((parent) => ({ subClass: c.iri, superClass: parent, confidence: 1 })),
    ),
    properties: schema.properties.map((p) => ({
      iri: p.iri,
      label: p.localName,
      kind: p.kind === "object" ? "object" : "datatype",
      domain: p.domain,
      range: p.range,
    })),
  };
}

/** The result graph as the conceptual core reads it. An entity is a node with its classes and
 * its values; a triple between two entities is an edge. A property with several values on one
 * entity keeps all of them, as a list.
 *
 * Pass the ontology and a node whose class declares `owl:hasKey` takes a conceptual id, minted
 * from the root class and those key values, once the core is loaded. Two store documents with
 * the same key become one node. A node with no declared key, or a key the rows do not carry as
 * a single value, keeps its store id: an ephemeral id hashed from whatever else the query
 * projected would be a different node on the next query. */
export function conceptualView(shape: ShapedGraph, ontology?: OntologyModel): GraphView {
  const values = new Map<string, Record<string, unknown>>();
  const edges: GraphEdge[] = [];
  for (const t of shape.triples) {
    if (typeof t.o === "string" && shape.nodes.has(t.o)) {
      edges.push({ id: JSON.stringify([t.s, t.p, t.o]), source: t.s, target: t.o, property: t.p, label: localName(t.p) });
      continue;
    }
    const held = values.get(t.s) ?? {};
    held[t.p] = t.p in held ? [...(Array.isArray(held[t.p]) ? (held[t.p] as unknown[]) : [held[t.p]]), t.o] : t.o;
    values.set(t.s, held);
  }
  const nodes: GraphNode[] = [...shape.nodes].map((id) => {
    const classes = shape.classIris.get(id);
    const attributes = values.get(id);
    const className = shape.classes.get(id);
    return {
      id,
      // As the Cytoscape view labels it: its name or title, else its class and local name.
      label: shape.labels.get(id) ?? (className ? `${className} ${localName(id)}` : localName(id)),
      ...(classes && classes.length > 0 ? { classes } : {}),
      ...(attributes ? { attributes } : {}),
    };
  });
  if (!ontology) return { nodes, edges };
  const identified = withConceptualIdentity(nodes, edges, ontology);
  return { nodes: identified.nodes, edges: identified.edges };
}

/** Above this many entities the conceptual graph draws one node per class. A result this
 * large is no longer readable as individual entities. Opening one class stops at the same
 * number: the rest of that class stays behind the banner. */
export const CLASS_SUMMARY_AT = 40;

/** An entity the rows give no class. It is a node of the summary, and it can be opened. */
export const UNTYPED_CLASS = "urn:cgv:untyped";

/** One node per class, labelled with how many entities it has, and one edge per relationship
 * between those classes, labelled with how many times it occurs. An entity of several classes
 * counts as its most specific one. An entity with no class counts as untyped. */
export function classSummaryView(shape: ShapedGraph, ontology: OntologyModel): GraphView {
  return drilledView(shape, ontology, new Set());
}

/** The class summary with some classes opened into their entities. An opened class is replaced
 * by those entities, minted the same way as the entity graph. Every other class stays one node.
 * An edge that touches an opened entity is that one edge; an edge between two closed classes
 * stays a count. Past the cap, the rest of that class is named on the view and not drawn. */
export function drilledView(shape: ShapedGraph, ontology: OntologyModel, opened: ReadonlySet<string>): GraphView {
  const classOf = new Map<string, string>();
  const members = new Map<string, string[]>();
  for (const id of shape.nodes) {
    const asserted = shape.classIris.get(id) ?? [];
    const chosen =
      asserted.length === 0
        ? UNTYPED_CLASS
        : asserted.length === 1
          ? asserted[0]
          : (resolveEffectiveClass(ontology, asserted).primaryClass ?? asserted[0]);
    classOf.set(id, chosen);
    const list = members.get(chosen) ?? [];
    list.push(id);
    members.set(chosen, list);
  }

  const drawnStoreToId = new Map<string, string>();
  const entityNodes: GraphNode[] = [];
  const capped: { name: string; shown: number; total: number }[] = [];
  for (const classIri of [...opened].sort()) {
    const ids = members.get(classIri);
    if (!ids || ids.length === 0) continue;
    const identified = withConceptualIdentity(entityRecords(shape, ids), [], ontology);
    const ranked = [...identified.nodes].sort((a, b) => a.id.localeCompare(b.id));
    const shown = ranked.slice(0, CLASS_SUMMARY_AT);
    if (ranked.length > shown.length) {
      capped.push({ name: classIri === UNTYPED_CLASS ? "Untyped" : localName(classIri), shown: shown.length, total: ranked.length });
    }
    const keep = new Set(shown.map((node) => node.id));
    entityNodes.push(...shown);
    for (const [storeId, conceptualId] of identified.storeToId) {
      if (keep.has(conceptualId)) drawnStoreToId.set(storeId, conceptualId);
    }
  }

  const classNodes: GraphNode[] = [...members.entries()]
    .filter(([classIri]) => !opened.has(classIri))
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([classIri, ids]) => ({
      id: classIri,
      label: `${classIri === UNTYPED_CLASS ? "Untyped" : localName(classIri)} · ${ids.length}`,
      ...(classIri === UNTYPED_CLASS ? {} : { class: classIri, classes: [classIri] }),
      attributes: { count: ids.length },
    }));

  const tally = new Map<string, { source: string; target: string; property: string; count: number }>();
  const direct: GraphEdge[] = [];
  const seenDirect = new Set<string>();
  for (const triple of shape.triples) {
    if (typeof triple.o !== "string" || !shape.nodes.has(triple.o)) continue;
    const sourceClass = classOf.get(triple.s);
    const targetClass = classOf.get(triple.o);
    if (!sourceClass || !targetClass) continue;
    const sourceOpen = opened.has(sourceClass);
    const targetOpen = opened.has(targetClass);
    const source = sourceOpen ? drawnStoreToId.get(triple.s) : sourceClass;
    const target = targetOpen ? drawnStoreToId.get(triple.o) : targetClass;
    if (!source || !target) continue;
    if (!sourceOpen && !targetOpen) {
      const key = JSON.stringify([source, triple.p, target]);
      const held = tally.get(key);
      if (held) held.count += 1;
      else tally.set(key, { source, target, property: triple.p, count: 1 });
      continue;
    }
    if (source === target) continue;
    const id = mintConceptualEdgeId(triple.p, source, target);
    if (seenDirect.has(id)) continue;
    seenDirect.add(id);
    direct.push({ id, source, target, property: triple.p, label: localName(triple.p) });
  }

  const edges: GraphEdge[] = [
    ...[...tally.values()]
      .sort((a, b) => a.source.localeCompare(b.source) || a.property.localeCompare(b.property) || a.target.localeCompare(b.target))
      .map((edge) => ({
        id: JSON.stringify([edge.source, edge.property, edge.target]),
        source: edge.source,
        target: edge.target,
        property: edge.property,
        label: `${localName(edge.property)} · ${edge.count}`,
        attributes: { count: edge.count },
      })),
    ...direct.sort((a, b) => a.source.localeCompare(b.source) || (a.property ?? "").localeCompare(b.property ?? "") || a.target.localeCompare(b.target)),
  ];

  return {
    nodes: [...classNodes, ...entityNodes.sort((a, b) => a.id.localeCompare(b.id))],
    edges,
    meta: {
      abstractionLevel: opened.size > 0 ? "instance" : "classSummary",
      seedless: true,
      ...(capped.length > 0
        ? {
            truncated: {
              shown: capped.reduce((sum, item) => sum + item.shown, 0),
              total: capped.reduce((sum, item) => sum + item.total, 0),
              reason: capped.map((item) => `Showing ${item.shown} of ${item.total} ${item.name}`).join(" · "),
            },
          }
        : {}),
    },
  };
}

/** The entities of one class, with the same labels and values the entity graph gives them. */
function entityRecords(shape: ShapedGraph, ids: readonly string[]): GraphNode[] {
  const wanted = new Set(ids);
  const values = new Map<string, Record<string, unknown>>();
  for (const triple of shape.triples) {
    if (!wanted.has(triple.s)) continue;
    if (typeof triple.o === "string" && shape.nodes.has(triple.o)) continue;
    const held = values.get(triple.s) ?? {};
    held[triple.p] = triple.p in held ? [...(Array.isArray(held[triple.p]) ? (held[triple.p] as unknown[]) : [held[triple.p]]), triple.o] : triple.o;
    values.set(triple.s, held);
  }
  return ids.map((id) => {
    const classes = shape.classIris.get(id);
    const attributes = values.get(id);
    const className = shape.classes.get(id);
    return {
      id,
      label: shape.labels.get(id) ?? (className ? `${className} ${localName(id)}` : localName(id)),
      ...(classes && classes.length > 0 ? { classes } : {}),
      ...(attributes ? { attributes } : {}),
    };
  });
}

/** The key a class is identified by: the root class's `owl:hasKey` when it declares one, so a
 * subclass and its parent share an id. Otherwise the nearest ancestor that declares one. The
 * id is still minted under the root, so moving the entity to another subclass does not change it. */
function identityKeys(ontology: OntologyModel, classIri: string): { root: string; keys: string[] } | null {
  const root = findRootClass(ontology, classIri);
  const fields = new Map(ontology.classes.map((c) => [c.iri, c.keyFields ?? []]));
  const onRoot = fields.get(root) ?? [];
  if (onRoot.length > 0) return { root, keys: onRoot };

  const parents = new Map<string, string[]>();
  for (const edge of ontology.subClassEdges) {
    const list = parents.get(edge.subClass) ?? [];
    list.push(edge.superClass);
    parents.set(edge.subClass, list);
  }
  let level = [classIri];
  const seen = new Set<string>();
  while (level.length > 0) {
    const declared = level.filter((iri) => (fields.get(iri)?.length ?? 0) > 0).sort();
    if (declared.length > 0) return { root, keys: fields.get(declared[0]) ?? [] };
    const next: string[] = [];
    for (const iri of level) {
      if (seen.has(iri)) continue;
      seen.add(iri);
      next.push(...(parents.get(iri) ?? []));
    }
    level = next;
  }
  return null;
}

/** One value of a key. A property the rows state once is that value; a list of one is the same.
 * Several values do not identify one entity. */
function scalarKey(value: unknown): string | number | boolean | undefined {
  if (Array.isArray(value)) return value.length === 1 ? scalarKey(value[0]) : undefined;
  if (typeof value === "string") return value.length > 0 ? value : undefined;
  if (typeof value === "number" && Number.isFinite(value)) return value;
  if (typeof value === "boolean") return value;
  return undefined;
}

function canonicalIdentity(node: GraphNode, ontology: OntologyModel): { id: string; identityKind: "canonical" } | null {
  const classes = node.classes ?? [];
  const candidates = classes
    .map((classIri) => identityKeys(ontology, classIri))
    .filter((found): found is { root: string; keys: string[] } => found !== null)
    .sort((a, b) => a.root.localeCompare(b.root) || a.keys.join("\0").localeCompare(b.keys.join("\0")));
  const chosen = candidates[0];
  if (!chosen) return null;
  const attributes: Record<string, unknown> = {};
  for (const key of chosen.keys) {
    const value = scalarKey(node.attributes?.[key]);
    if (value === undefined) return null;
    attributes[key] = value;
  }
  const minted = mintConceptualId(chosen.root, chosen.keys, attributes);
  if (minted.identityKind !== "canonical") return null;
  return { id: minted.id, identityKind: "canonical" };
}

function combineValues(left: unknown, right: unknown): unknown {
  const items = [...(Array.isArray(left) ? left : [left]), ...(Array.isArray(right) ? right : [right])];
  const unique: unknown[] = [];
  for (const item of items) {
    if (!unique.some((kept) => JSON.stringify(kept) === JSON.stringify(item))) unique.push(item);
  }
  return unique.length === 1 ? unique[0] : unique;
}

function mergeNodes(kept: GraphNode, extra: GraphNode): GraphNode {
  const classes = [...(kept.classes ?? [])];
  for (const classIri of extra.classes ?? []) {
    if (!classes.includes(classIri)) classes.push(classIri);
  }
  const attributes = { ...(kept.attributes ?? {}) };
  for (const [key, value] of Object.entries(extra.attributes ?? {})) {
    attributes[key] = key in (kept.attributes ?? {}) ? combineValues(attributes[key], value) : value;
  }
  return {
    ...kept,
    ...(classes.length > 0 ? { classes } : {}),
    ...(Object.keys(attributes).length > 0 ? { attributes } : {}),
    label: kept.label || extra.label,
  };
}

function withConceptualIdentity(
  nodes: GraphNode[],
  edges: GraphEdge[],
  ontology: OntologyModel,
): { nodes: GraphNode[]; edges: GraphEdge[]; storeToId: Map<string, string> } {
  const storeToId = new Map(nodes.map((node) => [node.id, node.id]));
  const assigned = new Map<string, { id: string; identityKind: "canonical" }>();
  for (const node of nodes) {
    const minted = canonicalIdentity(node, ontology);
    if (minted) assigned.set(node.id, minted);
  }
  if (assigned.size === 0) return { nodes, edges, storeToId };

  const merged = new Map<string, GraphNode>();
  const order: string[] = [];
  for (const node of nodes) {
    const minted = assigned.get(node.id);
    const id = minted?.id ?? node.id;
    storeToId.set(node.id, id);
    const next: GraphNode = minted ? { ...node, id, identityKind: minted.identityKind } : node;
    const existing = merged.get(id);
    if (!existing) {
      merged.set(id, next);
      order.push(id);
      continue;
    }
    merged.set(id, mergeNodes(existing, next));
  }

  const idOf = (storeId: string) => assigned.get(storeId)?.id ?? storeId;
  const seen = new Set<string>();
  const nextEdges: GraphEdge[] = [];
  for (const edge of edges) {
    const source = idOf(edge.source);
    const target = idOf(edge.target);
    if (source === target) continue;
    const id = mintConceptualEdgeId(edge.property ?? "", source, target);
    if (seen.has(id)) continue;
    seen.add(id);
    nextEdges.push({ ...edge, id, source, target });
  }
  return { nodes: order.map((id) => merged.get(id)!), edges: nextEdges, storeToId };
}

/** A spec that declares no style of its own: every colour and shape is derived from the class
 * tree. The theme is left to the caller, which follows the app's. */
export function derivedSpec(ontology: OntologyModel): DisplaySpec {
  return {
    specVersion: "1.0",
    id: "derived-from-ontology",
    label: "Derived from the ontology",
    ontologyRef: ontology.ref,
    palette: { mode: "treeColors" },
    layout: { algorithm: "forceAtlas2", seed: 7 },
    styles: { classes: {}, relationships: {}, rules: [] },
  };
}
