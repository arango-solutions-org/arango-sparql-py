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
  return ontology ? withConceptualIdentity(nodes, edges, ontology) : { nodes, edges };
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
  return minted.identityKind === "canonical" ? minted : null;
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

function withConceptualIdentity(nodes: GraphNode[], edges: GraphEdge[], ontology: OntologyModel): GraphView {
  const assigned = new Map<string, { id: string; identityKind: "canonical" }>();
  for (const node of nodes) {
    const minted = canonicalIdentity(node, ontology);
    if (minted) assigned.set(node.id, minted);
  }
  if (assigned.size === 0) return { nodes, edges };

  const merged = new Map<string, GraphNode>();
  const order: string[] = [];
  for (const node of nodes) {
    const minted = assigned.get(node.id);
    const id = minted?.id ?? node.id;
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
  return { nodes: order.map((id) => merged.get(id)!), edges: nextEdges };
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
