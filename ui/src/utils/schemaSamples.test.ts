import { describe, expect, it } from "vitest";

import { __reducerForTest as reducer, initialState, type AppState } from "../api/store";
import { isStarter, NO_STARTER } from "./schemaSamples";

const IAM = "PREFIX : <http://ex.org/>\n\nSELECT ?item WHERE { ?item a :Role . }\n";
const CRM = IAM.replace("Role", "Customer");
const offer = (state: AppState, sparql: string | null) => reducer(state, { type: "SET_STARTER", sparql });

describe("the query the editor opens with", () => {
  it("is a comment until a database is connected", () => {
    expect(initialState.sparql).toBe(NO_STARTER);
    expect(NO_STARTER.split("\n").filter((line) => line && !line.startsWith("#"))).toEqual([]);
  });

  it("is the database's first sample, and the next database's after a switch", () => {
    const first = offer(initialState, IAM);
    expect(first.sparql).toBe(IAM);
    expect(offer(first, CRM).sparql).toBe(CRM);
  });

  it("is empty for a database with no sample", () => {
    expect(offer(offer(initialState, IAM), null).sparql).toBe("");
  });

  it("never replaces what the user wrote, even one character of it", () => {
    const edited = reducer(offer(initialState, IAM), { type: "SET_SPARQL", sparql: IAM + " " });
    expect(offer(edited, CRM)).toBe(edited);
  });

  it("keeps a generated query", () => {
    const asked = reducer(offer(initialState, IAM), {
      type: "NL_SUCCESS", sparql: CRM, aql: "", bindVars: {}, latencyMs: 1, llmCalls: 1, costUsd: 0, repaired: false,
    });
    expect(offer(asked, IAM).sparql).toBe(CRM);
  });

  it("replaces the fixed ex:Person query a browser may have saved, and an empty editor", () => {
    const saved = `PREFIX rdf:  <http://www.w3.org/1999/02/22-rdf-syntax-ns#>
PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
PREFIX ex:   <http://example.org/>

SELECT ?person ?name
WHERE {
  ?person a ex:Person ;
          ex:name ?name .
}
LIMIT 100
`;
    expect(isStarter(saved, "")).toBe(true);
    expect(isStarter(" \n", "")).toBe(true);
    expect(isStarter(saved.replace("100", "10"), "")).toBe(false);
  });
});
