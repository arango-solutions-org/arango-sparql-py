import { describe, expect, it } from "vitest";
import { mintConceptualEdgeId, mintConceptualId, resolveVisualState, validateSpec } from "@cgv/core";
import { owlSchemaFromTurtle } from "../api/owlFromTurtle";
import { conceptualOntology, conceptualView, classSummaryView, drilledView, UNTYPED_CLASS, derivedSpec } from "./conceptualGraph";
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

  it("with an ontology that declares no key, keeps the store id", () => {
    expect(conceptualView(shape, ontology).nodes.map((n) => n.id).sort()).toEqual([
      "books/10",
      "books/17",
      "loans/1000",
      "loans/1003",
      "members/100",
    ]);
  });

  it("without an ontology, draws every classed entity as unknown rather than guessing", () => {
    const none = conceptualOntology({ classes: [], properties: [] });
    const state = resolveVisualState(derivedSpec(none), view, none);
    expect(state.legend.classes).toEqual([]);
    expect(state.legend.unknownClass.count).toBe(view.nodes.length);
  });
});

describe("class summary", () => {
  const summary = classSummaryView(shape, ontology);

  it("draws one node per most specific class, with how many entities it has", () => {
    expect(summary.nodes.map((n) => n.label).sort()).toEqual(["Book · 1", "Loan · 2", "Member · 1", "RareBook · 1"]);
    expect(summary.meta?.abstractionLevel).toBe("classSummary");
    // The rare book is also a book. It counts once, as the more specific class.
    expect(summary.nodes.find((n) => n.id.endsWith("RareBook"))?.attributes).toEqual({ count: 1 });
  });

  it("draws one edge per relationship between those classes, with how many times it occurs", () => {
    expect(summary.edges.map((e) => e.label).sort()).toEqual(["borrowedBy · 2", "ofBook · 1", "ofBook · 1"]);
    const ofBook = summary.edges.filter((e) => e.label === "ofBook · 1");
    expect(ofBook.map((e) => e.target).sort()).toEqual([L + "Book", L + "RareBook"]);
  });

  it("counts an entity the ontology does not class as untyped", () => {
    const stray = shapeGraph(
      [{ thing: "things/1" }, { thing: "things/2", cls: L + "Member" }],
      [
        { subject: v("thing"), predicate: iri(TYPE), object: v("cls"), kind: "type" },
        { subject: v("thing"), predicate: iri(L + "knows"), object: v("thing"), kind: "relationship" },
      ],
    );
    // things/1 has no class. The knows pattern does not connect two entities here.
    const counted = classSummaryView(stray, ontology);
    expect(counted.nodes.map((n) => n.label).sort()).toEqual(["Member · 1", "Untyped · 1"]);
  });

  it("replaces an opened class with its entities and keeps every other class as one node", () => {
    const opened = drilledView(shape, ontology, new Set([L + "Loan"]));
    expect(opened.nodes.map((n) => n.label).sort()).toEqual(["Book · 1", "Loan 1000", "Loan 1003", "Member · 1", "RareBook · 1"]);
    expect(opened.meta?.abstractionLevel).toBe("instance");
    expect(opened.edges).toEqual(
      expect.arrayContaining([
        expect.objectContaining({ source: "loans/1000", target: L + "Book", label: "ofBook" }),
        expect.objectContaining({ source: "loans/1000", target: L + "Member", label: "borrowedBy" }),
        expect.objectContaining({ source: "loans/1003", target: L + "RareBook", label: "ofBook" }),
        expect.objectContaining({ source: "loans/1003", target: L + "Member", label: "borrowedBy" }),
      ]),
    );
  });

  it("stops an opened class at the summary threshold and says how many remain", () => {
    const many = shapeGraph(
      Array.from({ length: 41 }, (_, i) => ({ member: `members/${i}`, memberName: `M${i}` })),
      [
        { subject: v("member"), predicate: iri(TYPE), object: iri(L + "Member"), kind: "type" },
        { subject: v("member"), predicate: iri(L + "name"), object: v("memberName"), kind: "property" },
      ],
    );
    const opened = drilledView(many, ontology, new Set([L + "Member"]));
    const ranked = [...many.nodes].sort((a, b) => a.localeCompare(b));
    expect(opened.nodes.map((n) => n.id)).toEqual(ranked.slice(0, 40));
    expect(opened.meta?.truncated).toEqual({ shown: 40, total: 41, reason: "Showing 40 of 41 Member" });
  });

  it("opens an entity with no class", () => {
    const stray = shapeGraph(
      [{ thing: "things/1" }],
      [{ subject: v("thing"), predicate: iri(L + "note"), object: v("thing"), kind: "relationship" }],
    );
    const opened = drilledView(stray, ontology, new Set([UNTYPED_CLASS]));
    expect(opened.nodes.map((n) => n.id)).toEqual(["things/1"]);
  });
});

describe("conceptual identity", () => {
  const keyed = conceptualOntology(owlSchemaFromTurtle(`
    @prefix : <${L}> .
    @prefix owl: <http://www.w3.org/2002/07/owl#> .
    @prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
    :Item a owl:Class ; owl:hasKey ( :title ) .
    :Book a owl:Class ; rdfs:subClassOf :Item .
    :RareBook a owl:Class ; rdfs:subClassOf :Book .
    :Member a owl:Class ; owl:hasKey ( :name ) .
    :Loan a owl:Class .
    :borrowedBy a owl:ObjectProperty ; rdfs:domain :Loan ; rdfs:range :Member .
    :ofBook a owl:ObjectProperty ; rdfs:domain :Loan ; rdfs:range :Book .
    :name a owl:DatatypeProperty ; rdfs:domain :Member .
    :title a owl:DatatypeProperty ; rdfs:domain :Book .
  `));
  const identified = conceptualView(shape, keyed);
  const ada = mintConceptualId(L + "Member", [L + "name"], { [L + "name"]: "Ada Lovelace" });
  const leftHand = mintConceptualId(L + "Item", [L + "title"], { [L + "title"]: "The Left Hand of Darkness" });

  it("mints a canonical id from the root class and the declared key, and leaves a keyless entity on its store id", () => {
    expect(ada.identityKind).toBe("canonical");
    const member = identified.nodes.find((n) => n.label === "Ada Lovelace")!;
    expect(member).toMatchObject({ id: ada.id, identityKind: "canonical", classes: [L + "Member"] });
    const book = identified.nodes.find((n) => n.label === "The Left Hand of Darkness")!;
    expect(book).toMatchObject({ id: leftHand.id, identityKind: "canonical" });
    // The rare book carries two titles, so the key does not identify one entity.
    expect(identified.nodes.find((n) => n.id === "books/17")).toMatchObject({ classes: [L + "Book", L + "RareBook"] });
    expect(identified.nodes.map((n) => n.id)).toContain("loans/1000");
    expect(identified.nodes.map((n) => n.id)).toContain("loans/1003");
  });

  it("mints an opened entity the same way, and leaves the other classes closed", () => {
    const opened = drilledView(shape, keyed, new Set([L + "Member"]));
    expect(opened.nodes.find((n) => n.label === "Ada Lovelace")).toMatchObject({ id: ada.id, identityKind: "canonical" });
    expect(opened.nodes.map((n) => n.label).sort()).toEqual(["Ada Lovelace", "Book · 1", "Loan · 2", "RareBook · 1"]);
    expect(opened.edges.find((e) => e.property === L + "borrowedBy")).toMatchObject({ source: L + "Loan", target: ada.id });
  });

  it("points edges at the minted entities", () => {
    expect(identified.edges).toContainEqual({
      id: mintConceptualEdgeId(L + "borrowedBy", "loans/1000", ada.id),
      source: "loans/1000",
      target: ada.id,
      property: L + "borrowedBy",
      label: "borrowedBy",
    });
    expect(identified.edges).toContainEqual({
      id: mintConceptualEdgeId(L + "ofBook", "loans/1000", leftHand.id),
      source: "loans/1000",
      target: leftHand.id,
      property: L + "ofBook",
      label: "ofBook",
    });
  });

  it("merges two store documents that share a declared key", () => {
    const doubled = shapeGraph(
      [
        ...ROWS,
        { loan: "loans/7", member: "members/200", book: "books/10", memberName: "Ada Lovelace", bookTitle: "The Left Hand of Darkness", bookClass: L + "Book" },
      ],
      PATTERNS,
    );
    const merged = conceptualView(doubled, keyed);
    expect(merged.nodes.filter((n) => n.classes?.includes(L + "Member"))).toHaveLength(1);
    expect(merged.nodes.filter((n) => n.id === leftHand.id)).toHaveLength(1);
    const toAda = merged.edges.filter((e) => e.property === L + "borrowedBy" && e.target === ada.id);
    expect(toAda.map((e) => e.source).sort()).toEqual(["loans/1000", "loans/1003", "loans/7"]);
  });

  it("mints under the root class when the key is declared on a subclass", () => {
    const onBook = conceptualOntology(owlSchemaFromTurtle(`
      @prefix : <${L}> .
      @prefix owl: <http://www.w3.org/2002/07/owl#> .
      @prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
      :Item a owl:Class .
      :Book a owl:Class ; rdfs:subClassOf :Item ; owl:hasKey ( :title ) .
      :RareBook a owl:Class ; rdfs:subClassOf :Book .
      :title a owl:DatatypeProperty .
    `));
    const rare = shapeGraph(
      [{ book: "books/17", bookTitle: "Either/Or", bookClass: L + "RareBook" }],
      [
        { subject: v("book"), predicate: iri(TYPE), object: v("bookClass"), kind: "type" },
        { subject: v("book"), predicate: iri(L + "title"), object: v("bookTitle"), kind: "property" },
      ],
    );
    const node = conceptualView(rare, onBook).nodes[0];
    const expected = mintConceptualId(L + "Item", [L + "title"], { [L + "title"]: "Either/Or" });
    expect(node).toMatchObject({ id: expected.id, identityKind: "canonical", classes: [L + "RareBook"] });
  });

  it("uses the root class's key when a subclass declares a different one", () => {
    const both = conceptualOntology(owlSchemaFromTurtle(`
      @prefix : <${L}> .
      @prefix owl: <http://www.w3.org/2002/07/owl#> .
      @prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
      :Item a owl:Class ; owl:hasKey ( :title ) .
      :Book a owl:Class ; rdfs:subClassOf :Item ; owl:hasKey ( :note ) .
      :title a owl:DatatypeProperty .
      :note a owl:DatatypeProperty .
    `));
    const book = shapeGraph(
      [{ book: "books/10", bookTitle: "The Left Hand of Darkness", note: "shelf A", bookClass: L + "Book" }],
      [
        { subject: v("book"), predicate: iri(TYPE), object: v("bookClass"), kind: "type" },
        { subject: v("book"), predicate: iri(L + "title"), object: v("bookTitle"), kind: "property" },
        { subject: v("book"), predicate: iri(L + "note"), object: v("note"), kind: "property" },
      ],
    );
    const node = conceptualView(book, both).nodes[0];
    expect(node.id).toBe(leftHand.id);
  });

  it("keeps the store id when the declared key is absent from the rows", () => {
    const unnamed = shapeGraph(
      [{ member: "members/100", cls: L + "Member" }],
      [{ subject: v("member"), predicate: iri(TYPE), object: v("cls"), kind: "type" }],
    );
    expect(conceptualView(unnamed, keyed).nodes[0].id).toBe("members/100");
  });
});
