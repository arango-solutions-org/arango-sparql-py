import { describe, expect, it } from "vitest";
import { resolveVisualState } from "@cgv/core";
import { owlSchemaFromTurtle } from "../api/owlFromTurtle";
import { conceptualOntology, conceptualView, derivedSpec } from "./conceptualGraph";
import { shapeGraph, type Pattern } from "./graphShape";

// Account-taxonomy layouts #4 and #5: the same two accounts and one customer.
// #4 keeps every account in `accounts` and says which kind with `type`.
// #5 keeps each kind in its own collection. The store ids differ. The class,
// the business key, and the relationship do not.
const B = "https://example.org/bank#";
const TYPE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type";
const v = (name: string) => ({ var: name });
const iri = (value: string) => ({ iri: value });

const TURTLE = `
@prefix : <${B}> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
:Account a owl:Class ; owl:hasKey ( :accountId ) .
:CheckingAccount a owl:Class ; rdfs:subClassOf :Account .
:SavingsAccount a owl:Class ; rdfs:subClassOf :Account .
:Customer a owl:Class ; owl:hasKey ( :customerId ) .
:accountId a owl:DatatypeProperty ; rdfs:domain :Account .
:name a owl:DatatypeProperty ; rdfs:domain :Account .
:customerId a owl:DatatypeProperty ; rdfs:domain :Customer .
:fullName a owl:DatatypeProperty ; rdfs:domain :Customer .
:hasCustomer a owl:ObjectProperty ; rdfs:domain :Account ; rdfs:range :Customer .
`;

// The checking patterns hold on a row that binds `checking`; the savings patterns, `savings`.
// That is how the graph reads the UNION in the query the live test runs.
const checking: Pattern[] = [
  { subject: v("checking"), predicate: iri(TYPE), object: iri(B + "CheckingAccount"), kind: "type", when: [["checking"]] },
  { subject: v("checking"), predicate: iri(B + "accountId"), object: v("accountId"), kind: "property", when: [["checking"]] },
  { subject: v("checking"), predicate: iri(B + "name"), object: v("name"), kind: "property", when: [["checking"]] },
  { subject: v("checking"), predicate: iri(B + "hasCustomer"), object: v("customer"), kind: "relationship", when: [["checking"]] },
];
const savings: Pattern[] = [
  { subject: v("savings"), predicate: iri(TYPE), object: iri(B + "SavingsAccount"), kind: "type", when: [["savings"]] },
  { subject: v("savings"), predicate: iri(B + "accountId"), object: v("accountId"), kind: "property", when: [["savings"]] },
  { subject: v("savings"), predicate: iri(B + "name"), object: v("name"), kind: "property", when: [["savings"]] },
  { subject: v("savings"), predicate: iri(B + "hasCustomer"), object: v("customer"), kind: "relationship", when: [["savings"]] },
];
const PATTERNS: Pattern[] = [
  ...checking,
  ...savings,
  { subject: v("customer"), predicate: iri(TYPE), object: iri(B + "Customer"), kind: "type" },
  { subject: v("customer"), predicate: iri(B + "customerId"), object: v("customerId"), kind: "property" },
  { subject: v("customer"), predicate: iri(B + "fullName"), object: v("fullName"), kind: "property" },
];

const held = (accountId: string, name: string, customer: string) => ({
  accountId,
  name,
  customer,
  customerId: "C-1",
  fullName: "Ada Lovelace",
});

// What the widened run returns. The store ids are checked against the live
// databases in tests/invariance/test_account_layouts.py.
const LPG_ROWS = [
  { ...held("A-100", "Household", "customers/C-1"), checking: "accounts/A-100", savings: null },
  { ...held("A-200", "Rainy day", "customers/C-1"), savings: "accounts/A-200", checking: null },
];
const PG_ROWS = [
  { ...held("A-100", "Household", "Customer/C-1"), checking: "CheckingAccount/A-100", savings: null },
  { ...held("A-200", "Rainy day", "Customer/C-1"), savings: "SavingsAccount/A-200", checking: null },
];

const ontology = conceptualOntology(owlSchemaFromTurtle(TURTLE));
const spec = derivedSpec(ontology);

describe("the two account layouts draw as one picture", () => {
  const lpg = conceptualView(shapeGraph(LPG_ROWS, PATTERNS), ontology);
  const pg = conceptualView(shapeGraph(PG_ROWS, PATTERNS), ontology);
  const lpgState = resolveVisualState(spec, lpg, ontology, { theme: "light" });
  const pgState = resolveVisualState(spec, pg, ontology, { theme: "light" });

  it("mints the same conceptual ids from the business keys", () => {
    expect(lpg.nodes.map((n) => n.id).sort()).toEqual(pg.nodes.map((n) => n.id).sort());
    const picture = JSON.stringify(lpgState);
    expect(picture).toBe(JSON.stringify(pgState));
    expect(picture).not.toContain("accounts/");
    expect(picture).not.toContain("CheckingAccount/");
    expect(picture).not.toContain("customers/");
    expect(picture).not.toContain("Customer/");
  });

  it("draws both kinds of account and the one customer who holds them", () => {
    expect(lpgState.legend.classes.map((c) => [c.class, c.count])).toEqual([
      [B + "CheckingAccount", 1],
      [B + "Customer", 1],
      [B + "SavingsAccount", 1],
    ]);
    expect(lpg.edges).toHaveLength(2);
    expect(lpg.edges.every((e) => e.property === B + "hasCustomer")).toBe(true);
  });
});
