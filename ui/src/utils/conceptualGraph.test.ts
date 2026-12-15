import { describe, expect, it } from "vitest";
import { resolveVisualState, validateSpec } from "@cgv/core";
import { owlSchemaFromTurtle } from "../api/owlFromTurtle";
import { conceptualOntology, conceptualView, derivedSpec } from "./conceptualGraph";
import { shapeGraph, type Pattern } from "./graphShape";

// The demo library again (see graphShape.test.ts), with an ontology that has a class tree:
// a rare book is a book, and both are items.
const L = "https://example.org/library#";
const TYPE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type";
const v = (name: string) => ({ var: name });
const iri = (value: string) => ({ iri: value });

const TURTLE = `
@prefix : <${L}> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
:Item a owl:Class ; rdfs:subClassOf owl:Thing .
:Book a owl:Class ; rdfs:subClassOf :Item .
:RareBook a owl:Class ; rdfs:subClassOf :Book .
:Member a owl:Class .
:Loan a owl:Class .
:borrowedBy a owl:ObjectProperty ; rdfs:domain :Loan ; rdfs:range :Member .
:ofBook a owl:ObjectProperty ; rdfs:domain :Loan ; rdfs:range :Book .
:name a owl:DatatypeProperty ; rdfs:domain :Member .
:title a owl:DatatypeProperty ; rdfs:domain :Book .
:note a owl:AnnotationProperty .
`;

const PATTERNS: Pattern[] = [
  { subject: v("loan"), predicate: iri(TYPE), object: iri(L + "Loan"), kind: "type" },
  { subject: v("loan"), predicate: iri(L + "borrowedBy"), object: v("member"), kind: "relationship" },
  { subject: v("loan"), predicate: iri(L + "ofBook"), object: v("book"), kind: "relationship" },
  { subject: v("member"), predicate: iri(TYPE), object: iri(L + "Member"), kind: "type" },
  { subject: v("member"), predicate: iri(L + "name"), object: v("memberName"), kind: "property" },
  { subject: v("book"), predicate: iri(TYPE), object: v("bookClass"), kind: "type" },
  { subject: v("book"), predicate: iri(L + "title"), object: v("bookTitle"), kind: "property" },
];
const ROWS = [
  { loan: "loans/1000", member: "members/100", book: "books/10", memberName: "Ada Lovelace", bookTitle: "The Left Hand of Darkness", bookClass: L + "Book" },
  { loan: "loans/1003", member: "members/100", book: "books/17", memberName: "Ada Lovelace", bookTitle: "Either/Or", bookClass: L + "Book" },
  { loan: "loans/1003", member: "members/100", book: "books/17", memberName: "Ada Lovelace", bookTitle: "Either/Or", bookClass: L + "RareBook" },
  { loan: "loans/1003", member: "members/100", book: "books/17", memberName: "Ada Lovelace", bookTitle: "Enten – Eller", bookClass: L + "RareBook" },
];

const schema = owlSchemaFromTurtle(TURTLE);
const ontology = conceptualOntology(schema);
const shape = shapeGraph(ROWS, PATTERNS);
const view = conceptualView(shape);
const byId = (id: string) => view.nodes.find((n) => n.id === id)!;

describe("conceptualOntology", () => {
  it("carries the classes, the subclass links between declared classes, and the properties", () => {
    expect(ontology.classes.map((c) => [c.iri, c.label])).toEqual([
      [L + "Book", "Book"],
      [L + "Item", "Item"],
      [L + "Loan", "Loan"],
      [L + "Member", "Member"],
      [L + "RareBook", "RareBook"],
    ]);
    // owl:Thing is not a class of this ontology, so the link to it is left out.
    expect(ontology.subClassEdges).toEqual([
      { subClass: L + "Book", superClass: L + "Item", confidence: 1 },
      { subClass: L + "RareBook", superClass: L + "Book", confidence: 1 },
    ]);
    const kinds = Object.fromEntries(ontology.properties.map((p) => [p.label, p.kind]));
    expect(kinds).toEqual({ borrowedBy: "object", ofBook: "object", name: "datatype", title: "datatype", note: "datatype" });
    expect(ontology.properties.find((p) => p.label === "ofBook")).toMatchObject({ domain: [L + "Loan"], range: [L + "Book"] });
  });
});

describe("conceptualView", () => {
  it("makes every entity a node, with its label and every class it is given", () => {
    expect(view.nodes.map((n) => n.id).sort()).toEqual(["books/10", "books/17", "loans/1000", "loans/1003", "members/100"]);
    expect(byId("members/100")).toMatchObject({ label: "Ada Lovelace", classes: [L + "Member"] });
    expect(byId("loans/1000").label).toBe("Loan 1000"); // no name of its own: class and local name
    expect(byId("books/10").classes).toEqual([L + "Book"]);
    expect(byId("books/17").classes).toEqual([L + "Book", L + "RareBook"]);
  });

  it("keeps values on their entity, and every value when there are several", () => {
    expect(byId("members/100").attributes).toEqual({ [L + "name"]: "Ada Lovelace" });
    expect(byId("books/17").attributes).toEqual({ [L + "title"]: ["Either/Or", "Enten – Eller"] });
    expect(byId("loans/1000").attributes).toBeUndefined();
  });

  it("makes a triple between two entities an edge, once", () => {
    expect(view.edges).toHaveLength(4);
    expect(view.edges).toContainEqual({
      id: JSON.stringify(["loans/1003", L + "ofBook", "books/17"]),
      source: "loans/1003",
      target: "books/17",
      property: L + "ofBook",
      label: "ofBook",
    });
    expect(new Set(view.edges.map((e) => e.id)).size).toBe(4);
  });
});

describe("the derived spec, resolved by the conceptual core", () => {
  const spec = derivedSpec(ontology);

  it("is a valid spec for this ontology", () => {
    const verdict = validateSpec(spec, ontology);
    expect(verdict.errors).toEqual([]);
    // The session's ontology is not a named release, and the core says so.
    expect(verdict.warnings.map((w) => w.code)).toEqual(["UNPINNED_WORKING_VERSION"]);
  });

  it("gives every class its own look, a subclass its own, and the most specific class wins", () => {
    const state = resolveVisualState(spec, view, ontology, { theme: "light" });
    expect(state.nodes["books/10"].resolvedClass).toBe(L + "Book");
    expect(state.nodes["books/17"].resolvedClass).toBe(L + "RareBook");
    expect(state.nodes["members/100"].resolvedClass).toBe(L + "Member");
    const look = (id: string) => `${state.nodes[id].color} ${state.nodes[id].shape}`;
    expect(new Set(["books/10", "members/100", "loans/1000"].map(look)).size).toBe(3);
    expect(look("books/17")).not.toBe(look("books/10"));
    expect(look("loans/1000")).toBe(look("loans/1003"));
    expect(state.legend.classes.map((c) => [c.class, c.count])).toEqual([
      [L + "Book", 1],
      [L + "Loan", 2],
      [L + "Member", 1],
      [L + "RareBook", 1],
    ]);
    expect(state.legend.unknownClass.count).toBe(0);
  });

  it("draws an entity of a class the ontology lacks as unknown, and says which class", () => {
    const stray = shapeGraph(
      [{ thing: "things/1", cls: "https://example.org/other#Gadget" }, { thing: "things/2", cls: L + "Member" }],
      [{ subject: v("thing"), predicate: iri(TYPE), object: v("cls"), kind: "type" }],
    );
    const state = resolveVisualState(spec, conceptualView(stray), ontology);
    expect(state.nodes["things/1"].resolvedClass).toBeNull();
    expect(state.nodes["things/1"].status).toBe("not-evaluated");
    expect(state.legend.unknownClass).toMatchObject({ count: 1, classes: ["https://example.org/other#Gadget"] });
    expect(state.nodes["things/2"].resolvedClass).toBe(L + "Member");
  });

  it("without an ontology, draws every classed entity as unknown rather than guessing", () => {
    const none = conceptualOntology({ classes: [], properties: [] });
    const state = resolveVisualState(derivedSpec(none), view, none);
    expect(state.legend.classes).toEqual([]);
    expect(state.legend.unknownClass.count).toBe(view.nodes.length);
  });
});
