/**
 * Reducer state-machine tests for the SPARQL UI store.
 *
 * Mirrors `references/arango-cypher-py/ui/src/api/store.test.ts` —
 * pure-reducer tests, no React, no DOM. Vitest runs them under
 * `npm run test`.
 */
import { describe, expect, it } from "vitest";

import {
  initialSchemaState,
  type Action,
  type AppState,
  initialState,
  type SchemaWarning,
} from "./store";
import { __reducerForTest as reducer } from "./store";

function apply(state: AppState, ...actions: Action[]): AppState {
  return actions.reduce(reducer, state);
}

describe("reducer: SPARQL editor state", () => {
  it("SET_SPARQL replaces the editor contents", () => {
    const next = apply(initialState, {
      type: "SET_SPARQL",
      sparql: "SELECT * WHERE { ?s ?p ?o } LIMIT 10",
    });
    expect(next.sparql).toBe("SELECT * WHERE { ?s ?p ?o } LIMIT 10");
  });

  it("SET_ONTOLOGY_TTL replaces the Turtle text", () => {
    const ttl = "@prefix ex: <http://example.org/> .\nex:Person a owl:Class .";
    const next = apply(initialState, { type: "SET_ONTOLOGY_TTL", ontologyTtl: ttl });
    expect(next.ontologyTtl).toBe(ttl);
  });
});

// The ontology goes with every query, and the service refuses a class it does
// not declare. One the schema gave is saved with the rest of the workbench, so
// after a reload it must give way to the schema just loaded: the database may
// have been analyzed again since, under other class names.
describe("reducer: whose ontology the editor holds", () => {
  const OLD = "@prefix : <http://example.org/> .\n:Eni a owl:Class .";
  const NEW = "@prefix : <http://example.org/> .\n:AwsEni a owl:Class .";
  const MINE = "@prefix : <http://example.org/> .\n:Mine a owl:Class .";

  function connectedTo(database: string, saved: Partial<AppState> = {}): AppState {
    return apply(
      { ...initialState, ...saved },
      { type: "CONNECT_START", url: "http://localhost:8529", database, username: "root" },
      {
        type: "CONNECT_SUCCESS",
        token: "t",
        databases: [database],
        url: "http://localhost:8529",
        database,
        username: "root",
        password: "",
      },
    );
  }

  it("a schema's ontology saved by an earlier visit is replaced when the schema loads", () => {
    const reloaded = connectedTo("IAM", { ontologyTtl: OLD, ontologyEditedFor: null });
    const next = apply(reloaded, { type: "SET_SCHEMA_ONTOLOGY", ontologyTtl: NEW, replace: false });
    expect(next.ontologyTtl).toBe(NEW);
    expect(next.ontologyEditedFor).toBeNull();
  });

  it("an ontology the user wrote for this database is kept when its schema loads again", () => {
    const edited = apply(connectedTo("IAM"), { type: "SET_ONTOLOGY_TTL", ontologyTtl: MINE });
    expect(edited.ontologyEditedFor).toBe("IAM");
    const next = apply(edited, { type: "SET_SCHEMA_ONTOLOGY", ontologyTtl: NEW, replace: false });
    expect(next).toBe(edited);
  });

  it("an ontology the user wrote for another database is replaced", () => {
    const reloaded = connectedTo("IAM", { ontologyTtl: MINE, ontologyEditedFor: "IAM_AWS" });
    const next = apply(reloaded, { type: "SET_SCHEMA_ONTOLOGY", ontologyTtl: NEW, replace: false });
    expect(next.ontologyTtl).toBe(NEW);
    expect(next.ontologyEditedFor).toBeNull();
  });

  it("Refresh schema replaces the user's ontology too", () => {
    const edited = apply(connectedTo("IAM"), { type: "SET_ONTOLOGY_TTL", ontologyTtl: MINE });
    const next = apply(edited, { type: "SET_SCHEMA_ONTOLOGY", ontologyTtl: NEW, replace: true });
    expect(next.ontologyTtl).toBe(NEW);
    expect(next.ontologyEditedFor).toBeNull();
  });

  it("the ontology panel's opening example is nobody's, so the schema replaces it", () => {
    const opened = apply(connectedTo("IAM"), {
      type: "SET_ONTOLOGY_TTL",
      ontologyTtl: OLD,
      placeholder: true,
    });
    expect(opened.ontologyTtl).toBe(OLD);
    expect(opened.ontologyEditedFor).toBeNull();
    const next = apply(opened, { type: "SET_SCHEMA_ONTOLOGY", ontologyTtl: NEW, replace: false });
    expect(next.ontologyTtl).toBe(NEW);
  });

  it("clearing the editor (a database switch) leaves nothing of the user's", () => {
    const edited = apply(connectedTo("IAM"), { type: "SET_ONTOLOGY_TTL", ontologyTtl: MINE });
    const cleared = apply(edited, { type: "SET_ONTOLOGY_TTL", ontologyTtl: "" });
    expect(cleared.ontologyEditedFor).toBeNull();
    const next = apply(cleared, { type: "SET_SCHEMA_ONTOLOGY", ontologyTtl: NEW, replace: false });
    expect(next.ontologyTtl).toBe(NEW);
  });
});

describe("reducer: connection lifecycle", () => {
  it("CONNECT_START flips status to connecting and pins url/db/user", () => {
    const next = apply(initialState, {
      type: "CONNECT_START",
      url: "http://localhost:8529",
      database: "my_db",
      username: "alice",
    });
    expect(next.connection.status).toBe("connecting");
    expect(next.connection.database).toBe("my_db");
    expect(next.connection.username).toBe("alice");
    expect(next.connection.error).toBeNull();
  });

  it("CONNECT_SUCCESS records the session token and database list", () => {
    const next = apply(
      initialState,
      {
        type: "CONNECT_START",
        url: "http://localhost:8529",
        database: "_system",
        username: "root",
      },
      {
        type: "CONNECT_SUCCESS",
        token: "tok-abc",
        databases: ["_system", "my_db"],
        url: "http://localhost:8529",
        database: "_system",
        username: "root",
        password: "p",
      },
    );
    expect(next.connection.status).toBe("connected");
    expect(next.connection.token).toBe("tok-abc");
    expect(next.connection.databases).toEqual(["_system", "my_db"]);
  });

  it("DISCONNECT clears token, databases, and any cached results", () => {
    const connected = apply(
      initialState,
      {
        type: "CONNECT_SUCCESS",
        token: "tok",
        databases: ["_system"],
        url: "http://localhost:8529",
        database: "_system",
        username: "root",
        password: "p",
      },
      { type: "EXECUTE_SUCCESS", results: [{ x: 1 }] },
    );
    expect(connected.results).not.toBeNull();
    const next = apply(connected, { type: "DISCONNECT" });
    expect(next.connection.status).toBe("disconnected");
    expect(next.connection.token).toBeNull();
    expect(next.connection.databases).toEqual([]);
    expect(next.results).toBeNull();
  });
});

describe("reducer: translate / execute lifecycle", () => {
  it("TRANSLATE_SUCCESS preserves a previously measured translateMs", () => {
    const after = apply(
      initialState,
      { type: "TRANSLATE_START" },
      {
        type: "TRANSLATE_SUCCESS",
        aql: "FOR x IN c RETURN x",
        bindVars: {},
        translateMs: 12,
      },
      // A second TRANSLATE_SUCCESS without an explicit translateMs
      // should NOT clobber the previous value.
      {
        type: "TRANSLATE_SUCCESS",
        aql: "FOR x IN c RETURN x",
        bindVars: { y: 1 },
      },
    );
    expect(after.translateMs).toBe(12);
    expect(after.bindVars).toEqual({ y: 1 });
  });

  it("EXECUTE_SUCCESS sets results, exec time, and switches to table tab", () => {
    const next = apply(
      initialState,
      { type: "EXECUTE_START" },
      {
        type: "EXECUTE_SUCCESS",
        results: [{ s: "ex:a", p: "ex:knows", o: "ex:b" }],
        execMs: 7,
      },
    );
    expect(next.results).toHaveLength(1);
    expect(next.execMs).toBe(7);
    expect(next.activeResultTab).toBe("table");
  });

  it("TRANSLATE_ERROR records the error and clears the translating flag", () => {
    const next = apply(
      initialState,
      { type: "TRANSLATE_START" },
      { type: "TRANSLATE_ERROR", error: "Unsupported SPARQL: SERVICE" },
    );
    expect(next.translating).toBe(false);
    expect(next.error).toBe("Unsupported SPARQL: SERVICE");
  });
});

describe("reducer: explain / profile lifecycle", () => {
  it("EXPLAIN_SUCCESS stores the plan, updates AQL, and switches to the explain tab", () => {
    const next = apply(
      initialState,
      { type: "EXPLAIN_START" },
      {
        type: "EXPLAIN_SUCCESS",
        plan: { nodes: [{ type: "SingletonNode" }], estimatedCost: 42 },
        aql: "FOR x IN c RETURN x",
        bindVars: { "@c": "col" },
        warnings: [{ message: "unmapped predicate" }],
        translateMs: 9,
      },
    );
    expect(next.explaining).toBe(false);
    expect(next.explainPlan).toEqual({
      nodes: [{ type: "SingletonNode" }],
      estimatedCost: 42,
    });
    expect(next.aql).toBe("FOR x IN c RETURN x");
    expect(next.bindVars).toEqual({ "@c": "col" });
    expect(next.translateMs).toBe(9);
    expect(next.warnings).toEqual([{ message: "unmapped predicate" }]);
    expect(next.activeResultTab).toBe("explain");
    // Explain does not materialise rows.
    expect(next.results).toBeNull();
  });

  it("EXPLAIN_START clears any stale plan and error", () => {
    const seed: AppState = {
      ...initialState,
      explainPlan: { stale: true },
      error: "boom",
    };
    const next = apply(seed, { type: "EXPLAIN_START" });
    expect(next.explaining).toBe(true);
    expect(next.explainPlan).toBeNull();
    expect(next.error).toBeNull();
  });

  it("EXPLAIN_ERROR clears the explaining flag and records the error", () => {
    const next = apply(
      initialState,
      { type: "EXPLAIN_START" },
      { type: "EXPLAIN_ERROR", error: "AQL EXPLAIN failed" },
    );
    expect(next.explaining).toBe(false);
    expect(next.error).toBe("AQL EXPLAIN failed");
  });

  it("PROFILE_SUCCESS stores the profile, the rows, and switches to the profile tab", () => {
    const next = apply(
      initialState,
      { type: "PROFILE_START" },
      {
        type: "PROFILE_SUCCESS",
        profile: { executing: 0.0031, optimizing: 0.0002 },
        results: [{ s: "ex:a" }, { s: "ex:b" }],
        aql: "FOR x IN c RETURN x",
        bindVars: {},
        translateMs: 3,
        execMs: 5,
      },
    );
    expect(next.profiling).toBe(false);
    expect(next.profileData).toEqual({ executing: 0.0031, optimizing: 0.0002 });
    // Profile also populates the Table/JSON/Graph rows.
    expect(next.results).toHaveLength(2);
    expect(next.execMs).toBe(5);
    expect(next.translateMs).toBe(3);
    expect(next.activeResultTab).toBe("profile");
  });

  it("PROFILE_ERROR clears the profiling flag and records the error", () => {
    const next = apply(
      initialState,
      { type: "PROFILE_START" },
      { type: "PROFILE_ERROR", error: "AQL profiled execution failed" },
    );
    expect(next.profiling).toBe(false);
    expect(next.error).toBe("AQL profiled execution failed");
  });

  it("DISCONNECT drops any explain/profile payloads", () => {
    const seed: AppState = {
      ...initialState,
      connection: { ...initialState.connection, status: "connected", token: "t" },
      explainPlan: { nodes: [] },
      profileData: { executing: 0.01 },
    };
    const next = apply(seed, { type: "DISCONNECT" });
    expect(next.explainPlan).toBeNull();
    expect(next.profileData).toBeNull();
  });
});

describe("reducer: history dedup", () => {
  it("ADD_HISTORY moves an existing entry to the top instead of duplicating", () => {
    const first = apply(initialState, {
      type: "ADD_HISTORY",
      entry: { sparql: "SELECT * WHERE {}", timestamp: 1, aqlPreview: "FOR x" },
    });
    const second = apply(first, {
      type: "ADD_HISTORY",
      entry: { sparql: "SELECT * WHERE {}", timestamp: 2, aqlPreview: "FOR y" },
    });
    expect(second.history).toHaveLength(1);
    expect(second.history[0].timestamp).toBe(2);
  });
});

describe("reducer: natural-language (Ask) slice", () => {
  it("NL_START sets generating, records the question, and dedupes history", () => {
    const first = apply(initialState, {
      type: "NL_START",
      question: "  people who know Alice  ",
    });
    expect(first.generating).toBe(true);
    expect(first.nlError).toBeNull();
    // Question is trimmed for both lastNlQuestion mirror and history.
    expect(first.lastNlQuestion).toBe("  people who know Alice  ");
    expect(first.nlHistory).toEqual(["people who know Alice"]);

    const second = apply(first, {
      type: "NL_START",
      question: "people who know Alice",
    });
    // Re-asking the same question keeps a single, top-most entry.
    expect(second.nlHistory).toEqual(["people who know Alice"]);
  });

  it("NL_SUCCESS fills the editor, marks provenance, and records telemetry", () => {
    const next = apply(
      initialState,
      { type: "NL_START", question: "all people" },
      {
        type: "NL_SUCCESS",
        sparql: "SELECT ?p WHERE { ?p a ex:Person }",
        aql: "FOR p IN persons RETURN p",
        bindVars: { "@col": "persons" },
        warnings: [{ message: "defaulted collection" }],
        latencyMs: 1234,
        llmCalls: 1,
        costUsd: 0.0021,
        repaired: true,
      },
    );
    expect(next.generating).toBe(false);
    expect(next.sparql).toContain("ex:Person");
    expect(next.aql).toContain("FOR p");
    expect(next.bindVars).toEqual({ "@col": "persons" });
    expect(next.sparqlSource).toBe("nl_pipeline");
    expect(next.translateMs).toBe(1234);
    expect(next.warnings).toEqual([{ message: "defaulted collection" }]);
    expect(next.nlInfo).toEqual({
      latencyMs: 1234,
      llmCalls: 1,
      costUsd: 0.0021,
      repaired: true,
    });
  });

  it("editing the SPARQL after an NL fill resets provenance to user", () => {
    const filled = apply(
      initialState,
      { type: "NL_START", question: "q" },
      {
        type: "NL_SUCCESS",
        sparql: "SELECT ?s WHERE { ?s ?p ?o }",
        aql: "FOR x IN c RETURN x",
        bindVars: {},
        latencyMs: 1,
        llmCalls: 1,
        costUsd: 0,
        repaired: false,
      },
    );
    expect(filled.sparqlSource).toBe("nl_pipeline");
    const edited = apply(filled, { type: "SET_SPARQL", sparql: "SELECT * {}" });
    expect(edited.sparqlSource).toBe("user");
  });

  it("NL_ERROR clears generating and sets a dedicated nlError banner", () => {
    const next = apply(
      initialState,
      { type: "NL_START", question: "q" },
      { type: "NL_ERROR", error: "503 No NL2SPARQL provider configured" },
    );
    expect(next.generating).toBe(false);
    expect(next.nlError).toContain("503");
    // The deterministic translate/execute error channel is untouched.
    expect(next.error).toBeNull();
    const cleared = apply(next, { type: "CLEAR_NL_ERROR" });
    expect(cleared.nlError).toBeNull();
  });
});

describe("reducer: schema slice", () => {
  it("SCHEMA_REFRESH_START sets refreshing and clears the error", () => {
    const seed: AppState = {
      ...initialState,
      schema: { ...initialSchemaState, error: "stale" },
    };
    const next = apply(seed, { type: "SCHEMA_REFRESH_START" });
    expect(next.schema.refreshing).toBe(true);
    expect(next.schema.error).toBeNull();
  });

  it("SCHEMA_LOADED records mapping, warnings, and clears refreshing", () => {
    const warnings: SchemaWarning[] = [
      {
        code: "ANALYZER_NOT_INSTALLED",
        message: "Heuristic detector used.",
        install_hint: "pip install arangodb-schema-analyzer>=0.6.1,<0.7",
      },
    ];
    const next = apply(
      initialState,
      { type: "SCHEMA_REFRESH_START" },
      {
        type: "SCHEMA_LOADED",
        mapping: {
          owlTurtle: "@prefix x: <http://x/> .",
          physicalMapping: { entities: {} },
        },
        summary: { entityCount: 0 },
        editorVocab: {
          base: "http://x/",
          classes: { A: { props: ["p"], source: "arangodb:db", kind: "arangodb" } },
        },
        warnings,
        cacheHit: false,
      },
    );
    expect(next.schema.editorVocab?.classes.A.props).toEqual(["p"]);
    expect(next.schema.refreshing).toBe(false);
    expect(next.schema.cacheHit).toBe(false);
    expect(next.schema.cacheStatus).toBe("unchanged");
    expect(next.schema.warnings).toEqual(warnings);
    expect(next.schema.lastFetchedAt).toBeGreaterThan(0);
    expect(
      (next.schema.mapping as { owlTurtle: string }).owlTurtle,
    ).toContain("@prefix");
  });

  it("SCHEMA_REFRESH_ERROR records the error and clears refreshing", () => {
    const next = apply(
      initialState,
      { type: "SCHEMA_REFRESH_START" },
      {
        type: "SCHEMA_REFRESH_ERROR",
        error: "503 analyzer required and heuristic disabled",
      },
    );
    expect(next.schema.refreshing).toBe(false);
    expect(next.schema.error).toContain("503");
  });

  it("SCHEMA_STATUS_UPDATED records the drift status without touching mapping", () => {
    const seed: AppState = {
      ...initialState,
      schema: { ...initialSchemaState, mapping: { x: 1 } as Record<string, unknown> },
    };
    const next = apply(seed, {
      type: "SCHEMA_STATUS_UPDATED",
      status: "shape_changed",
    });
    expect(next.schema.cacheStatus).toBe("shape_changed");
    expect(next.schema.mapping).toEqual({ x: 1 });
  });

  it("SCHEMA_CACHE_INVALIDATED resets cacheStatus to no_cache", () => {
    const seed: AppState = {
      ...initialState,
      schema: {
        ...initialSchemaState,
        cacheStatus: "unchanged",
        cacheHit: true,
      },
    };
    const next = apply(seed, { type: "SCHEMA_CACHE_INVALIDATED" });
    expect(next.schema.cacheStatus).toBe("no_cache");
    expect(next.schema.cacheHit).toBe(false);
  });

  it("SCHEMA_IMPORT_SUCCESS records the triple count for the UI badge", () => {
    const next = apply(initialState, {
      type: "SCHEMA_IMPORT_SUCCESS",
      tripleCount: 12345,
    });
    expect(next.schema.lastImportTripleCount).toBe(12345);
  });

  it("DISCONNECT clears the schema slice so the next connect starts clean", () => {
    const seed: AppState = {
      ...initialState,
      connection: { ...initialState.connection, status: "connected", token: "t" },
      schema: {
        ...initialSchemaState,
        mapping: { previous: "db" } as Record<string, unknown>,
        cacheHit: true,
        cacheStatus: "unchanged",
        warnings: [{ code: "X", message: "y" }],
        lastFetchedAt: 1,
        lastImportTripleCount: 99,
      },
    };
    const next = apply(seed, { type: "DISCONNECT" });
    expect(next.schema).toEqual(initialSchemaState);
  });
});

// Ported from arango-cypher-py (51be876): a DB switch must not leave the old
// token in place, or token+database-keyed effects 401 against the new DB.
describe("reducer: CONNECT_START token lifecycle (db-switch 401 fix)", () => {
  function connected(): AppState {
    return apply(initialState, {
      type: "CONNECT_SUCCESS",
      token: "old-token",
      databases: ["a", "b"],
      url: "https://cluster",
      database: "a",
      username: "root",
      password: "pw",
    });
  }

  it("CONNECT_START drops the previous token so db-keyed effects bail", () => {
    const s = apply(connected(), {
      type: "CONNECT_START",
      url: "https://cluster",
      database: "b",
      username: "root",
    });
    expect(s.connection.status).toBe("connecting");
    expect(s.connection.token).toBeNull();
    expect(s.connection.database).toBe("b");
  });

  it("CONNECT_SUCCESS installs the fresh token after a switch", () => {
    const s = apply(
      connected(),
      { type: "CONNECT_START", url: "https://cluster", database: "b", username: "root" },
      {
        type: "CONNECT_SUCCESS",
        token: "new-token",
        databases: ["a", "b"],
        url: "https://cluster",
        database: "b",
        username: "root",
        password: "pw",
      },
    );
    expect(s.connection.status).toBe("connected");
    expect(s.connection.token).toBe("new-token");
    expect(s.connection.database).toBe("b");
  });

  it("CONNECT_ERROR after a switch leaves no stale token behind", () => {
    const s = apply(
      connected(),
      { type: "CONNECT_START", url: "https://cluster", database: "b", username: "root" },
      { type: "CONNECT_ERROR", error: "boom" },
    );
    expect(s.connection.status).toBe("disconnected");
    expect(s.connection.token).toBeNull();
  });
});
