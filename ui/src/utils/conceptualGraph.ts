// What the conceptual canvas (`@cgv/react`) draws, from what this UI already has: the graph a
// result draws (`graphShape.ts`) and the ontology (`owlFromTurtle.ts`).
//
// Nothing here decides how anything looks. It only says what is there: which entities, of
// which classes, with which values, connected by which properties, and how the classes are
// related. The look is resolved from that by the conceptual core.

import type { DisplaySpec, GraphEdge, GraphNode, GraphView, OntologyModel } from "@cgv/core";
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
    classes: schema.classes.map((c) => ({ iri: c.iri, label: c.localName })),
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
 * entity keeps all of them, as a list. */
export function conceptualView(shape: ShapedGraph): GraphView {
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
  return { nodes, edges };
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
