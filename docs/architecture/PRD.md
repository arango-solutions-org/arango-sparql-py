# Product Requirements Document — `arango-sparql-py` v1

**Status**: Draft v1. **Single source of truth** — this document subsumes
the original v0 transpiler-design memo (now [Appendix C: Inception
narrative](#appendix-c-inception-narrative)) and the standalone decision
records (now [Appendix B: Decision records](#appendix-b-decision-records-adrs)).

**Owner**: Arthur Keen

**Audience**: maintainers, contributors, downstream integrators (the ArangoDB
Platform team that consumes this as a BYOC service), and AI agents working on
the repo.

**Conventions.** This document uses [RFC 2119](https://www.rfc-editor.org/rfc/rfc2119)
keywords (**MUST**, **MUST NOT**, **SHOULD**, **SHOULD NOT**, **MAY**) where a
requirement is normative. The "Normative?" column in the table of contents
below is the authoritative list of normative sections; everything else is
rationale that supports the spec but is not itself enforceable. The §3
acceptance criteria are the contract — section bodies elaborate the
contract, and the bodies marked normative in the TOC carry concrete
behavioural rules (the rest is architecture description).

---

## Table of contents

| §  | Section                                                | Normative? |
| -- | ------------------------------------------------------ | ---------- |
| 1  | [Mission](#1-mission)                                  |            |
| 2  | [Non-goals (v1)](#2-non-goals-v1)                      |            |
| 3  | [Success criteria (v1.0 acceptance)](#3-success-criteria-v10-acceptance) | ✅ |
| 4  | [Architecture overview](#4-architecture-overview)      |            |
| 5  | [HTTP surface](#5-http-surface)                        | ✅ (5.1, 5.2) |
| 6  | [Schema model & physical layouts](#6-schema-model--physical-layouts) | ✅ (6.2, 6.5, 6.9) |
| 7  | [NL → SPARQL pipeline](#7-nl--sparql-pipeline)         |            |
| 8  | [Multitenancy & security](#8-multitenancy--security)   | ✅ (8.6) |
| 9  | [Observability](#9-observability)                      | ✅ (9.4–9.7) |
| 10 | [UI / Workbench](#10-ui--workbench)                    | ✅ (10.10, 10.11) |
| 11 | [Third-party tool compatibility](#11-third-party-tool-compatibility-the-sparql-protocol-audience) |            |
| 12 | [Cross-project integration](#12-cross-project-integration) |        |
| 13 | [Conformance & testing](#13-conformance--testing)      | ✅ (13.1, 13.6) |
| 14 | [Release roadmap](#14-release-roadmap)                 |            |
| 15 | [Deployment & operations](#15-deployment--operations)  | ✅ |
| 16 | [Versioning & upgrades](#16-versioning--upgrades)      | ✅ |
| 17 | [Privacy & data handling](#17-privacy--data-handling)  | ✅ |
| 18 | [Glossary](#18-glossary)                               |            |
| A  | [Appendix A: Configuration reference](#appendix-a-configuration-reference) | ✅ |
| B  | [Appendix B: Decision records (ADRs)](#appendix-b-decision-records-adrs) |            |
| C  | [Appendix C: Inception narrative](#appendix-c-inception-narrative) |            |

> **Single source of truth.** This document subsumes the former
> `vision.md` (now Appendix C) and the standalone ADR files under
> `decisions/` (now Appendix B). Those files remain as one-line stubs
> that redirect here so existing links keep resolving; all new
> requirements, decisions, and narrative belong in this PRD.

---

## 1. Mission

Replace the legacy JavaScript Foxx [`arango-sparql`](https://github.com/ArthurKeen/arango-sparql)
service with a standalone Python microservice that:

1. **Translates SPARQL 1.1 to ArangoDB AQL** with W3C-grounded correctness.
2. **Exposes a SPARQL endpoint** that conforms to the W3C SPARQL 1.1 Protocol,
   so any standard SPARQL client (Apache Jena, RDFLib, Oxigraph CLI, the
   browser-based YASGUI editor, etc.) can talk to ArangoDB without knowing it
   is a triplestore impostor.
3. **Adapts to the user's physical ArangoDB schema** — including PG
   (one collection per class), LPG (multi-class collections with a
   discriminator field), RPT (RDF triple-store layout, e.g. the legacy
   Foxx `_triples` collection), and **hybrid combinations of all three
   in one database** — via either a hand-authored OWL ontology or a
   `MappingBundle` acquired from
   [`arangodb-schema-analyzer`](https://github.com/ArthurKeen/arango-schema-analyzer)
   (with this project's RPT-detection extension layered on top).
4. **Supports natural-language entry** via an `nl2sparql` pipeline analogous
   to the sister project's `nl2cypher`.
5. **Mirrors the architecture of [`arango-cypher-py`](https://github.com/ArthurKeen/arango-cypher-py)**
   so the two services are operationally and developmentally interchangeable.
6. **Supports third-party Semantic Web tools natively** — Protégé, Microsoft
   Ontology Playground (Microsoft Fabric IQ family), TopBraid Composer,
   YASGUI, and any standard SPARQL Protocol client must be able to talk
   to the service without bespoke shims. See §11 for the conformance
   matrix.
7. **Acts as the SPARQL substrate for sister projects in the ArangoDB
   semantic stack** — most importantly
   [`arango-ontoextract`](https://github.com/ArthurKeen/arango-ontoextract)
   (LLM-driven OWL extraction + curation) and
   [`arangodb-schema-analyzer`](https://github.com/ArthurKeen/arango-schema-analyzer)
   (the physical-schema introspector). See §12.

## 2. Non-goals (v1)

- **SPARQL 1.1 Update** — `INSERT DATA`, `DELETE DATA`, `LOAD`, `CLEAR`,
  `CREATE`, `DROP`, `COPY`, `MOVE`, `ADD` are out of scope. Writes go through
  AQL (or python-arango) directly.
- **Federated query (`SERVICE` keyword)** — out of scope for v1. The W3C
  Service Description response advertises its `sd:Feature`s without
  `sd:BasicFederatedQuery`. Cross-Arango-database federation may land in v2
  if there is demand. Text, geospatial and vector search are **in** scope
  and do not use `SERVICE` (§6.9).
- **Inferencing / reasoning** — `arango-sparql-py` does not perform RDFS or
  OWL entailment over the loaded ontology. The ontology is mapping metadata,
  not a reasoning surface. Customers needing OWL reasoning should pre-
  materialise inferred triples in their data layer.
- **Multi-tenancy across separate processes** — sessions are per-process
  in-memory; running multiple workers requires a sticky-session load
  balancer. Cross-process session sharing (Redis, etc.) is a v2 concern.
- **Replacing AQL as the database's query language** — this is a transpiler,
  not a competing query engine. AQL remains canonical; SPARQL is an
  alternate front-end with mapped semantics.

## 3. Success criteria (v1.0 acceptance)

Each criterion is **independently measurable** by the test or artefact
named in the *How measured* column. Criteria are numbered for stable
external reference (e.g. `criterion §3.7`); they do not imply
prioritisation order. Detail and rationale live in the section named
under *Where detailed* — these one-line summaries are the contract.

| #    | Criterion (one-line) | How measured | Where detailed |
| ---- | --- | --- | --- |
| §3.1 | **W3C DAWG translation coverage ≥ 25 %**, with no single XFAIL bucket consuming > 30 % of remaining failures | [`tests/w3c/COVERAGE_REPORT.md`](../../tests/w3c/COVERAGE_REPORT.md) (**100 % of in-scope query-evaluation — 239/239, 0 fail, 0 XFAIL; the ≥ 25 % bar cleared by 75 pp**; 0 in-scope `algebra` gaps / 0 `schema` / 14 `rdflib` negative-syntax XFAILs — the rdflib ones are parser disagreements, out of scope). **NOTE on the 30 % ratio sub-clause:** now trivially satisfied — there are **0 in-scope `algebra` XFAILs**, so no bucket concentrates the remaining failures. Two classes of W3C case are counted **out-of-scope** (not translation tests, so they leave the query-evaluation denominator — the same treatment the Protocol / Service-Description / CSV suites already get): **federation** (`SERVICE`, 7 — the entire W3C `service/` manifest) dispatches a sub-pattern to a *remote* SPARQL endpoint at run time and has no AQL analog (§13.5 already declares it out of scope for v1.0); and **result-format serialization** tests (TSV / JSON output, 7) check the shape of the serialized result document, which is a service-layer content-negotiation concern (§3.2), not translation — their queries are incidental, and the translation-only harness cannot evaluate a serialized result anyway. A committed CI gate, `tests/w3c/test_coverage_gate.py` (the `w3c-coverage` job), now **ASSERTS** the 100 % in-scope floor — a drop is a real regression, not a tolerated XFAIL; `tests/w3c/test_w3c_query_evaluation.py` additionally *tracks* per-case state via imperative `pytest.xfail`, and `analyze_coverage.py --write` regenerates the human-readable ledger. Per-construct regression protection also comes from the deterministic golden suites under `tests/translate/`. | §13.2, §13.5 |
| §3.2 | **Conformant W3C SPARQL Protocol endpoint** — `GET/POST /sparql` honours `Accept` for JSON/XML/CSV/TSV; `GET /sparql` (no query) returns Service Description as `text/turtle`; documented error contract in force | `tests/sparql_protocol/` (accept negotiation, errors, service description) and `tests/protocol/` | §5.2 |
| §3.3 | **Native physical-model coverage** — translator emits correct AQL against every shape in §6.1 (PG `COLLECTION`, LPG `LABEL`, RPT `_triples`, plain `DOCUMENT`) and PG+LPG hybrids | `tests/translate/{bgp_select,hybrid,rpt}.yml` (translation goldens) + `tests/cross/test_multimodel_cross.py` (PG / LPG / PG+LPG-hybrid / RPT pyoxigraph binding parity, incl. cross-class joins, from one source-of-truth dataset) + `tests/cross/test_edge_traversal_cross.py` (DEDICATED + GENERIC_WITH_TYPE edge-collection `OUTBOUND` traversal binding parity) + `tests/schema/test_fixtures.py` §13.3 contracts #3/#4 (per-entity emission across all 9 fixtures) | §6.1, §6.6 |
| §3.4 | **Hybrid translation in a single BGP** — one SPARQL BGP whose triples touch ≥ 2 physical models translates to a single AQL query (not rejected, not split) | `tests/translate/hybrid.yml` + `tests/cross/test_multimodel_cross.py` | §6.6 (mixed-model row) |
| §3.5 | **Schema detection (algorithmic + analyzer-backed)** — both detectors ship; analyzer wins on `auto`; classifies the sister project's mapping-fixture corpus + this project's RPT fixtures with zero false negatives | `tests/schema/test_detect.py`, `tests/schema/test_acquire.py`, `tests/schema/fixtures/*.export.json` | §6.3 |
| §3.6 | **Schema HTTP surface parity with `arango-cypher-py`** — all 10 schema/mapping routes exist with documented response shapes | `tests/test_service_schema_routes.py`; route names listed in §5.1 | §5.1, §6.4 |
| §3.7 | ~~**Hybrid-schema parity with legacy Foxx (`arango-sparql`)** — every translatable legacy fixture has a corresponding golden under `tests/translate/` emitting semantically equivalent AQL~~ **WAIVED per ADR-0003 (Appendix B.3) — Foxx is deprecated; W3C DAWG coverage (§13.5) is the sole correctness gate.** | ~~`tests/legacy/test_foxx_roundtrip.py` (Docker-gated; ≥ 90 % of legacy fixtures pass)~~ Retired, never built. | §13.4, Appendix B.3 |
| §3.8 | **Operational parity with `arango-cypher-py`** — *measurable* parity: identical session / connect / public-mode / CORS / rate-limit / SSRF / redaction / startup-guard surface; one CI test per surface verifies behaviour | **Not built:** a `tests/parity/` suite with one file per row of §8. Each surface has its own tests here (`tests/security/`, `tests/test_service_*.py`), none of which compares with the sister project | §8 |
| §3.9 | **UI feature parity with `arango-cypher-py`'s workbench** — every row of the §10.2 + §10.3 capability tables has a passing playwright test | **Not built:** a Playwright suite. The UI is covered by the vitest tests beside its sources (`npm test`, CI-blocking) | §10 |
| §3.10 | **Validated 3rd-party tool compatibility** — every "verified-compatible" row of §11.1 has a passing smoke test exercising at least one SELECT, one ASK, and the Service Description fetch | `tests/integration/test_sparqlwrapper_smoke.py` and `tests/integration/test_ontology_playground_roundtrip.py`. **Not built:** a test for the other tools | §11 |
| §3.11 | **`arango-ontoextract` integration** — AOE can (a) point its PRD Q7 endpoint at us, (b) `/mapping/export-owl` seeds an AOE library entry, (c) `/mapping/import-owl` accepts a curated OWL push | `tests/integration/test_aoe_roundtrip.py` (Docker-gated; both services live) | §12.2 |
| §3.12 | **Performance SLOs in §9.4 met** — the three CI-blocking rows pass their `tests/perf/` benchmark within ≤ 25 % of the stated p95; the others are report-only | `tests/perf/test_*.py` (CI-blocking on > 25 % regression) | §9.4 |
| §3.13 | **Threat-model mitigations enforced** — every row of the §8.6 STRIDE matrix names the tests that assert it, or is marked **Process:** / **Not built:**; every named test exists | `tests/security/test_*.py`, `tests/security/test_threat_model_table.py` (CI-blocking) | §8.6, §13.1 |
| §3.14 | **Privacy contract enforced** — no-bodies-in-logs property test passes; `ARANGO_SPARQL_LOG_JSON=1` emits the §9.5 envelope; opt-in toggles for tenant labels behave per §17.2 | `tests/security/test_no_body_in_logs.py`, `tests/test_log_envelope.py` | §17 |
| §3.15 | **Configuration appendix is normative** — adding a new env var without updating Appendix A fails CI | `tests/test_config_appendix.py` (scans every environment read in `arango_sparql/` and the BYOC `entrypoint` against the appendix, both ways; Appendix A intro) | Appendix A |
| §3.16 | **Public release readiness** — repo public, CI green on Python 3.11/3.12/3.13 + ArangoDB 3.11/3.12, MIT LICENSE + CONTRIBUTING + SECURITY + Operational runbook published, repeatable `docker compose up` dev loop, SBOM artefact attached to the v1.0 release tag. **Not yet:** Python 3.13 and ArangoDB 3.11 in CI (it runs 3.11 and 3.12, and ArangoDB 3.12), the runbook, the SBOM | GitHub releases page; CI history; `docker compose up` (starts ArangoDB) plus the service, then `curl /health/ready` | §15, §16 |

---

## 4. Architecture overview

The service has three logical layers — **HTTP surface**, **translator**,
**schema acquisition**. Each session holds one `python-arango` client, which
all three use to reach ArangoDB. The translator is mapping-driven (the
mapping comes from the schema layer); the HTTP surface is the only
caller of the translator that also validates auth / tenancy / rate
limits.

```mermaid
flowchart TB
    subgraph clients["Clients"]
        UI["Workbench UI<br/>(Vite + React, §10)"]
        TPT["3rd-party tools<br/>(Protégé, YASGUI,<br/>SPARQLWrapper, AOE)"]
        NLU["NL caller<br/>(via /nl-translate)"]
    end

    subgraph http["HTTP surface (§5)"]
        RPC["RPC routes<br/>/translate /execute /validate<br/>/explain /profile<br/>/schema/* /mapping/*"]
        PROTO["W3C SPARQL Protocol<br/>GET POST /sparql<br/>(§5.2)"]
        NL["NL2SPARQL routes<br/>/nl-translate /nl-execute<br/>/nl-explain"]
        SEC["Auth, sessions, rate-limit,<br/>SSRF guard, redaction (§8)"]
    end

    subgraph translator["Translator (arango_sparql.translate.*)"]
        PARSE["rdflib parser<br/>parseQuery → translateQuery"]
        VISIT["AlgebraVisitor<br/>(one visit_&lt;Node&gt; per op)"]
        BUILD["AqlQueryBuilder<br/>(parameterised, bind-only)"]
        RESOLVE["SchemaResolver<br/>(reads phys:* annotations)"]
        OUT[("TranslateResult<br/>{aql, bind_vars,<br/>warnings, schema_warnings,<br/>terms, features}")]
    end

    subgraph schema["Schema acquisition (arango_sparql.schema.*)"]
        DETECT["classify_schema<br/>(heuristic detector)"]
        ACQ["acquire_mapping_bundle<br/>(analyzer-backed)"]
        RPT["detect_rpt_pattern<br/>(RDF triple-store extension)"]
        CACHE["SchemaCache<br/>(L1 in-process + L2 ArangoDB)"]
        FP["fingerprint shape / counts"]
        ANA["arangodb-schema-analyzer<br/>(in-process library)"]
    end

    subgraph nlpipe["NL pipeline (arango_sparql.nl2sparql.*)"]
        LLM["LLM client<br/>(OpenAI / Anthropic / OpenRouter)"]
        REP["Repair loop<br/>(parser feedback → re-prompt)"]
        COST["Cost accounting<br/>(prompt/completion/cached tokens)"]
    end

    DB[("ArangoDB 3.11+<br/>via python-arango pool")]

    UI --> RPC
    UI --> PROTO
    TPT --> PROTO
    NLU --> NL

    RPC --> SEC
    PROTO --> SEC
    NL --> SEC

    SEC --> PARSE
    SEC -.->|conceptual schema only| LLM
    NL --> LLM
    LLM --> REP
    REP --> PARSE
    LLM --> COST

    PARSE --> VISIT --> BUILD --> OUT
    VISIT <-.->|resolve IRI / class / property| RESOLVE

    RESOLVE -->|reads MappingBundle + OWL| CACHE
    CACHE <-->|miss → acquire| ACQ
    ACQ --> ANA
    ACQ -.->|fallback when analyzer not installed| DETECT
    ACQ --> RPT
    ACQ --> FP

    OUT -->|/translate response| RPC
    OUT -->|AQL → execute| DB
    ANA -->|introspect| DB
    SEC -->|connect / session| DB
```

<details>
<summary>Text-only fallback (same flow, ASCII)</summary>

```text
                 ┌────────────────────────────────────────────────┐
   SPARQL ───►  │  rdflib parser → algebra translateQuery        │
                 │            │                                   │
                 │            ▼                                   │
                 │  AlgebraVisitor (one visit_<Node> per op)      │
                 │            │                                   │
                 │            ▼                                   │
                 │  AqlQueryBuilder (parameterised, bind-only)    │ ◄── SchemaResolver
                 │            │                                          (consumes ┐
                 │            ▼                                           Mapping ─┼──┐
   AQL   ◄────  │  TranslateResult{aql, bind_vars, warnings,             Bundle  ┘  │
                 │                  schema_warnings, terms, features}  + OWL Turtle)│
                 └────────────────────────────────────────────────┘                  │
                                  ▲                                                  │
                                  │                                                  ▼
                ┌─────────────────┴─────────────────┐         ┌──────────────────────────────────┐
                │                                   │         │  Schema acquisition pipeline      │
   FastAPI service                      NL2SPARQL pipeline    │  (arango_sparql.schema.*):        │
   (RPC + /sparql Protocol +            (LLM + repair loop)   │   • classify_schema (heuristic)   │
    /schema/* + /mapping/*)             (conceptual schema    │   • acquire_mapping_bundle (uses  │
                │                        only — no physics)   │       arangodb-schema-analyzer)   │
                │                                   │         │   • detect_rpt_pattern (RDF       │
                │                                   │         │       triple-store extension)     │
                │                                   │         │   • fingerprint shape / counts    │
                │                                   │         │   • ArangoSchemaCache (persistent)│
                │                                   │         └──────────────────────────────────┘
                │                                   │                    │
                └─────────► python-arango ◄─────────┴────────────────────┘
                                  │
                                  ▼
                            ArangoDB (3.11+)
```

</details>

**Reading the diagram.** Solid arrows are synchronous request-flow (the
HTTP request blocks on them); dashed arrows are out-of-band (cache miss,
LLM egress, analyzer introspection). The translator never calls out: it only
consumes what it is given. The schema layer reads the database with the
session's own handle, normally on a background thread (§6.3.5).
This is the contract that makes per-tenant isolation auditable: every
DB-bound side-effect is gated by `SEC`.

Source-of-truth modules:

| Concern | Module |
| --- | --- |
| Public translate API | `arango_sparql/api.py` |
| SPARQL parsing | `arango_sparql/translate/parser.py`; rdflib's parser under one process-wide lock in `arango_sparql/sparql_parse.py` (§5.2) |
| Parsed query → AQL, the steps every translation runs | `arango_sparql/translate/pipeline.py` |
| Algebra walker | `arango_sparql/translate/visitor.py` (dispatch, joins, triple patterns), `binding_state.py` (what a scope knows about its variables), `bgp_order.py` (join order) |
| Triple patterns | `arango_sparql/translate/{subjects,edges,rpt_triples,paths,variable_predicates,mixed_store,copies}.py`; scans in `scan_scope.py`, tenants in `tenant_scope.py`, compatible joins in `unbound_join.py`, a class's or range's collections in `class_ranges.py` |
| Query forms, OPTIONAL, aggregates, expressions | `arango_sparql/translate/{query_forms,optional_inline,optional_subquery,optional_crosssubject,aggregates,expressions,filter_builtins}.py` |
| AQL builder | `arango_sparql/translate/builder.py` (clauses), `aql_text.py` (names, attribute reads, identity and type tests), `bind_values.py` |
| Schema mapping (consumes Mapping Bundle / OWL) | `arango_sparql/translate/resolver.py`, `resolved.py` (what it answers), `bundle_graph.py` (a bundle as an ontology graph), `edge_reach.py` |
| Search extensions (§6.9) | `arango_sparql/translate/extension_iris.py` (reserved names), `arango_sparql/translate/geo_functions.py`, `arango_sparql/translate/predicates.py` (text), `arango_sparql/translate/near_text.py` (vector) |
| Schema detection (heuristic + analyzer + RPT extension) | `arango_sparql/schema/detect.py`, `arango_sparql/schema/acquire.py` (the RPT detector is `detect.py::detect_rpt_pattern`) |
| Schema cache | `arango_sparql/schema/cache.py` (in process), `arango_sparql/schema/persistent_cache.py` (stored in ArangoDB) |
| Typed errors | `arango_sparql/errors.py` |
| FastAPI app + middleware + analyzer-required guard | `arango_sparql/service/app.py` |
| Pydantic models | `arango_sparql/service/models.py` |
| Sessions, rate-limit, SSRF, redaction | `arango_sparql/service/security.py` |
| Routes | `arango_sparql/service/routes/{health,connect,sparql,nl,examples,schema,mapping,protocol,control_plane}.py` |
| NL pipeline | `arango_sparql/nl2sparql/pipeline.py` |

---

## 5. HTTP surface

### 5.1 RPC routes (current, stable)

These are the service's native JSON contract (the `/mapping/*` routes also read and
write RDF). They are not the W3C
SPARQL Protocol — they are richer (they return AQL, bind vars, warnings,
explain plans, profile traces) and are tailored to the UI and to integrators
that already speak our shape.

| Method | Path | Auth | Purpose |
| --- | --- | --- | --- |
| `GET`  | `/health` | none | Liveness — returns `{status, service, version, analyzer_version}` |
| `GET`  | `/health/ready` | none | Readiness — whether the default ArangoDB answers; see §9.6 |
| `POST` | `/connect` | open or session | Open an ArangoDB session (URL+credentials → session token); SSRF-guarded |
| `POST` | `/disconnect` | session | Close the session |
| `GET`  | `/connections` | none in dev / session in public mode | List the open sessions |
| `GET`  | `/connect/defaults` | none in dev / 404 in public mode | Return non-secret env-var defaults the connect dialog should pre-fill |
| `GET`  | `/connect/platform` | gateway-forwarded platform JWT | Whether the Workbench can skip the connect dialog — true behind the Arango Platform gateway (BYOC). Returns `{available, database, reason}`, no credential/endpoint — see §15.8 |
| `POST` | `/connect/platform` | gateway-forwarded platform JWT | Open a session as the signed-in platform user (JWT authenticates server-side; no password reaches the browser). Returns a session token, the opened database and the user the integration sidecar identified — see §15.8 |
| `GET`  | `/connect/platform/diagnostics` | gateway-forwarded platform JWT | What the platform provides and whether each piece works; never a token — see §15.8 |
| `GET`  | `/graphs` | session | List the connected database's ArangoDB named graphs (topology graphs) available for collection-scope down-select — see §6.8 |
| `POST` | `/session/graph` | session | Bind (or clear) the active ArangoDB named-graph scope for this session — see §6.8 |
| `POST` | `/translate` | rate-limited | SPARQL → AQL only (no DB access) |
| `POST` | `/validate` | rate-limited | SPARQL parse-only validation |
| `POST` | `/execute` | session + rate-limited | SPARQL → AQL → ArangoDB → bindings; with `graph: true`, a plain SELECT run with every variable, plus the query's triple patterns for the graph view (§10) |
| `POST` | `/execute-aql` | session + rate-limited | Pass-through AQL (the UI's "rerun without re-translating") |
| `POST` | `/explain` | session + rate-limited | SPARQL → AQL → `db.aql.explain` |
| `POST` | `/profile` | session + rate-limited | SPARQL → AQL → `db.aql.execute(profile=2)` |
| `POST` | `/nl-translate` | session-optional + NL rate-limited | NL question → SPARQL → AQL |
| `POST` | `/nl-explain` | session-optional + NL rate-limited | NL question → SPARQL → AQL → human-readable explanation |
| `POST` | `/nl-execute` | session + NL rate-limited + compute rate-limited | NL question → SPARQL → AQL → bindings |
| `POST` | `/nl-samples` | session-optional + NL rate-limited | Schema-derived (optionally LLM-authored) example NL questions for the workbench suggestions dropdown — see §7.5 |
| `GET` | `/examples` | session | Verified examples mined from the session database's saved AQL (question, SPARQL, the AQL that was verified, provenance), scoped to the bound named graph — no LLM — see §7.7 |
| `GET` | `/sample-queries` | session + rate-limited | SPARQL samples on the session database's own classes and relationships, each checked to translate; `status` is `pending` until the database is analyzed — no LLM — see §10.7 |
| `GET`  | `/schema/introspect` | session + rate-limited | Live schema acquisition (analyzer or heuristic) — see §6.4 |
| `GET`  | `/schema/properties` | session + rate-limited | Per-collection inferred property catalog |
| `GET`  | `/schema/owl` | session + rate-limited | The schema as OWL: classes, properties and Turtle |
| `GET`, `POST` | `/schema/summary` | rate-limited | Conceptual summary derived from a client-supplied mapping body (no DB access) |
| `GET`  | `/schema/statistics` | session + rate-limited | Cardinality statistics block from `arangodb-schema-analyzer` |
| `GET`  | `/schema/status` | session | Schema-drift report (shape vs counts fingerprints) |
| `POST` | `/schema/invalidate-cache` | session + rate-limited | Drop the per-database mapping cache entry |
| `POST` | `/schema/force-reacquire` | session + rate-limited | Re-run analyzer (bypass cache); 503 when no acquisition path is allowed — see §6.3.4 |
| `POST` | `/mapping/import-owl` | session + rate-limited | Parse a posted OWL ontology and return it as a mapping. Nothing is stored: the client sends the mapping with later requests |
| `POST` | `/mapping/export-owl` | session + rate-limited | Render the mapping in the request body as OWL |
| `GET`  | `/control-plane/mode` | none | Whether the service runs under a governance control plane, where a user opens it from, and the tool id its contexts are verified for — see §8.7 |
| `GET`  | `/control-plane/context` | control-plane context | Under a control plane: who the tab's context is for, its project, and the database it queries; 404 otherwise — see §8.7 |

A typed translation error is a 422 whose `detail` is
`{"error": "...", "code": "E_..."}`. Other statuses in use: 400 (ArangoDB rejected
the query, `E_AQL_<n>` or `E_SPARQL_PATH_DEPTH`; a failed connect), 401 (no valid
session), 404, 413 (body too large), 429 (rate limit; `detail` is plain text), 502,
503, and 504 `E_TIMEOUT` (§5.2). Error codes are stable strings from `arango_sparql.errors`:

| Code | Class | Meaning |
| --- | --- | --- |
| `E_SPARQL_PARSE` | `SparqlParseError` | rdflib rejected the query string |
| `E_SPARQL_UNSUPPORTED` | `UnsupportedSparqlError` | Translator reached an Algebra node it doesn't yet emit AQL for |
| `E_PREDICATE` | `UnsupportedSparqlError` | A search predicate (§6.6, caller-registered predicates) is unknown, or is used in a way it cannot answer |
| `E_GEO` | `UnsupportedSparqlError` | A GeoSPARQL function is unknown, or is called with arguments, a constant or a stored geometry it cannot answer; or a GeoJSON constant is compared with stored data (§6.9.6) |
| `E_SEARCH_INDEX_MISSING` | `SearchIndexMissingError` | A search asks for a property the service knows no index for, or the request has no schema analysis to find one in (§6.9.6) |
| `E_EMBEDDING_UNAVAILABLE` | `EmbeddingUnavailableError` | The text of an `fn:nearText` search could not be embedded (§6.9.6). A **503**, not a 422: the query is fine. On the `/nl-*` routes it ends a generation like any refusal, with their 422 |
| `E_SCHEMA_RESOLVE` | `SchemaResolutionError` | An IRI couldn't be mapped to a physical collection / property |
| `E_AQL_EMIT` | `AqlEmitError` | Builder produced no FOR clause, or a structurally invalid plan |
| `E_TEMPLATE_BINDING` | `TemplateBindingError` | A SPARQL template's caller-supplied binding is missing or invalid (§7.8) |
| `E_TRANSLATE_CROSS_TENANT_JOIN` | `CrossTenantJoinError` | A query would join data across tenants (§6.5.1) |
| `E_SPARQL_PATH_DEPTH` | — (400, at run time) | A property path reached the depth limit (§6.6) |
| `E_SPARQL` | `SparqlError` | Catch-all base; should never appear unaltered in production |

A query that was answered may carry advisories in `warnings`, each `{code, message}`:
among them `W_RESULT_TRUNCATED` (§5.2), `W_DATASET_CLAUSE_IGNORED` (§11.2),
`W_SEARCH_LIMIT_FIRST` and `W_SEARCH_APPROXIMATE` (§6.9.4), and those about the
schema, which §6.7 lists and `schema_warnings` holds too.

### 5.2 W3C SPARQL 1.1 Protocol endpoint

The route module `arango_sparql/service/routes/protocol.py` exposes:

| Method | Path | Body / Params | Behavior |
| --- | --- | --- | --- |
| `GET`  | `/sparql` | `?query=…` (URL-encoded) | Translate + execute; respond per `Accept` |
| `GET`  | `/sparql` | (no query) | Service Description as `text/turtle` |
| `POST` | `/sparql` | body: `application/sparql-query` | Translate + execute; respond per `Accept` |
| `POST` | `/sparql` | body: `application/x-www-form-urlencoded` with `query=` | Same as above |

**Concurrent requests (#80).** rdflib's SPARQL grammar is shared by every thread
and is not safe for two of them to use a part of it for the first time at once:
one overlap can leave every later parse failing until the process restarts. So
every use of it in this package goes through `arango_sparql/sparql_parse.py`,
which holds one reentrant lock around the parse alone. The module is public: a
program that also parses SPARQL with rdflib itself calls its `parse_query`,
`translate_query` and `prepare_query` in place of rdflib's, or it races this
package. A query sent to `/sparql` is parsed, translated and executed in a
worker thread, so the event loop waits neither for the lock nor for ArangoDB.
The Service Description is built in one too. Requests without a session share
one default session, built once.

**Result-format negotiation** must implement RFC 9110 §12.5.1 q-value
parsing. The default media-type preference list (used when the request
omits `Accept` or sends `*/*`) is, in this priority order:
`application/sparql-results+json`, `application/sparql-results+xml`,
`text/csv`, `text/tab-separated-values`. For `ASK` queries, the same media
types apply but the body shape is the W3C SPARQL Results "boolean" form. A
`SELECT`'s values carry the RDF term the translator knows for their column
(a declared range or geometry, a constant) and a boxed constant its own term;
other values are typed from their JSON value (§6.6, "Exact terms"; §6.9.3 for a
geometry). For
`CONSTRUCT` / `DESCRIBE` queries the response is RDF and negotiated against
`text/turtle`, `application/n-triples`, `application/rdf+xml`,
`application/ld+json`; the visitor emits a per-row list of
`{subject, predicate, object}` dicts and the route hydrates them into
an `rdflib.Graph` (set semantics dedupe duplicate triples) before
serialising in the negotiated format.

Tie-breaking rules (asserted by `tests/sparql_protocol/test_accept.py` and
`tests/protocol/test_negotiate.py`):

1. Highest q-value wins.
2. Ties broken by the order of the priority list above (so
   `Accept: text/csv;q=0.9,application/sparql-results+xml;q=0.9` returns
   XML — not CSV — because XML appears earlier in the list).
3. Ties involving `*/*` resolve to the first list entry compatible with
   the query form (SELECT/ASK ⇒ `application/sparql-results+json`;
   CONSTRUCT/DESCRIBE ⇒ `text/turtle`).
4. If no offered type matches, return **`406 Not Acceptable`** with a
   JSON body listing the supported types in `Content-Type:
   application/json`. This deliberately diverges from "always return
   JSON" because spec-compliant clients (Apache Jena `arq`) rely on 406
   to fall back.

The selected response media type is echoed in the `Content-Type` response
header; the `Vary: Accept` header is always emitted.

**SPARQL Update is out of scope for v1.0** (see §5.3). The endpoint MUST
NOT silently no-op an Update request — it returns a documented error so
spec-compliant clients can fail loudly:

* `POST /sparql` with `Content-Type: application/sparql-update`,
  *or* a SELECT-shaped body that nonetheless parses as an Update form
  (`INSERT`, `DELETE`, `LOAD`, `CLEAR`, `CREATE`, `DROP`, `COPY`, `MOVE`,
  `ADD`) — the endpoint returns **`405 Method Not Allowed`** with body:

  ```json
  {
    "error": "E_UPDATE_UNSUPPORTED",
    "code": "E_UPDATE_UNSUPPORTED",
    "message": "SPARQL Update is not supported by this endpoint in v1.x.",
    "see": "https://github.com/ArthurKeen/arango-sparql-py#non-goals",
    "supported_methods": ["GET", "POST"],
    "supported_query_forms": ["SELECT", "ASK", "CONSTRUCT", "DESCRIBE"]
  }
  ```

  The `Allow` response header is set to `GET, POST, OPTIONS`.

**Documented error responses** (the contract `tests/sparql_protocol/test_errors.py`
and `test_error_bodies.py` enforce):

| Condition | Status | Body shape | Notes |
| --- | --- | --- | --- |
| Update form (see above) | `405` | JSON `E_UPDATE_UNSUPPORTED` | `Allow` header set |
| Malformed SPARQL syntax | `400` | JSON `E_SPARQL_PARSE` | Always `application/json`, `{error, code}`; no line or column |
| Unsupported algebra (`Service`, etc.) | `422` | JSON `E_TRANSLATE_UNSUPPORTED_ALGEBRA` | Other typed refusals keep their own code (`E_SCHEMA_RESOLVE`, `E_AQL_EMIT`, `E_TRANSLATE_CROSS_TENANT_JOIN`, `E_SEARCH_INDEX_MISSING`, …) |
| `Accept` matches nothing supported | `406` | JSON listing supported types | See above |
| No schema yet (the first analysis is still running, §6.3.5) or acquisition failed | `503` | JSON `E_SCHEMA_UNAVAILABLE` | `Retry-After: 30` header |
| The text of a vector search could not be embedded (§6.9.6) | `503` | JSON `E_EMBEDDING_UNAVAILABLE` | No `Retry-After` header: the provider may be down, or not configured |
| Query timeout | `504` | JSON `E_TIMEOUT` | Includes `elapsed_ms` |
| Hard result-row cap exceeded | `200` with truncated body | Result envelope + `X-Schema-Warnings-Count` + warning header `Warning: 299 - "W_RESULT_TRUNCATED row cap <n> reached"` | §8.6 T8 |
| Query has `FROM` / `FROM NAMED`, which are not applied | `200` | Result envelope + warning header `Warning: 299 - "W_DATASET_CLAUSE_IGNORED FROM and FROM NAMED are not applied"` | §11.2 |
| Request has `default-graph-uri` / `named-graph-uri`, which are not applied | `200` | Result envelope + warning header `Warning: 299 - "W_DATASET_CLAUSE_IGNORED default-graph-uri and named-graph-uri are not applied"` | §11.2 |
| A search's limit was applied before the rest of the pattern (§6.9.4) | `200` | Result envelope + `Warning: 299 - "W_SEARCH_LIMIT_FIRST …"` | |
| A search used a vector index, which can miss a match (§6.9.4) | `200` | Result envelope + `Warning: 299 - "W_SEARCH_APPROXIMATE …"` | When several of these five apply, one header holds them all in this order, comma-separated |
| Request body too large | `413` | JSON `E_REQUEST_TOO_LARGE` | `SPARQL_PROTOCOL_MAX_BODY_BYTES` |
| Tenant header names another tenant (control plane) | `403` | JSON `E_TENANT_MISMATCH` | §8.7 |
| Project with no mapping whose analysis shows tenants (control plane) | `403` | JSON `E_PROJECT_MAPPING_REQUIRED` | §8.7 |
| Rate-limited | `429` | JSON `E_RATE_LIMITED` | No `Retry-After` header yet (§8.3) |
| Auth required (in `PUBLIC_MODE`) | `401` | JSON `E_AUTH_REQUIRED` | `WWW-Authenticate: Bearer` |

**Query timeouts and result caps**: the row cap is governed by the
`EXECUTE_RESULT_TRUNCATE_ROWS` env var (Appendix A.3); the in-process
constant `_MAX_RESULT_DOCS` (in `arango_sparql.service.models`) is bound
from it at startup. On overflow the response surfaces a
`W_RESULT_TRUNCATED` warning header (same code the RPC routes use). Hard
timeout default 30 s, overridable via `SPARQL_PROTOCOL_TIMEOUT_SECONDS`
(Appendix A.3), passed to ArangoDB as the query's `max_runtime`. Both caps
apply to every route that runs a caller's query (`/sparql`, `/execute`,
`/execute-aql`, `/profile`, `/nl-execute`) through one module,
`arango_sparql/service/execution.py`; the RPC routes answer a killed query
with `504` and `detail = {error, code: "E_TIMEOUT", timeout_s}`. Neither
cap can be switched off: a value that is not a positive number logs a
warning and the default applies.

**Session binding**: `GET /sparql` accepts `?session=<token>` (or the
existing `X-Arango-Session` / `Authorization: Bearer …` headers); `POST` uses
the same headers. In default (non-public) mode, an unbound `/sparql` request
falls back to the env-default connection so a developer's `curl /sparql` Just
Works against `localhost:8529`.

**Service Description content** must declare:
- the supported result formats listed above,
- the `sd:availableGraphs` set sourced from the cached mapping
  (one named graph per mapped collection, `urn:arango-sparql:graph:<collection>`,
  plus the default graph),
- the explicit list of supported features
  (`sd:UnionDefaultGraph`, `sd:DereferencesURIs`, the empty set for
  `sd:BasicFederatedQuery`, etc.),
- the GeoSPARQL functions of §6.9.2 as `sd:extensionFunction`, and as
  `sd:propertyFeature` each search predicate of §6.9.4 that the connected database
  has an index for, and for `fn:nearText` the service an embedding model,
- a link to this PRD as the service's `dcterms:description`.

**CORS posture for browser-resident SPARQL clients** (YASGUI, Microsoft
Ontology Playground when used as an embed, etc.): the `/sparql` route is
under the same CORS configuration as the rest of the service
(`CORS_ALLOWED_ORIGINS` env var). For public-mode deployments serving
browser editors cross-origin, operators must explicitly allowlist the
editor's origin and the response sets `Access-Control-Expose-Headers`
to include `X-Response-Time`, `X-Schema-Warnings-Count`,
`X-Aql-Bindings-Count`, `Warning`, and (when `?showAQL=true`)
`X-Aql-Query-B64`, mirroring the legacy Foxx headers so a browser-side debug panel can
read them.

### 5.3 Out-of-scope endpoints (v1)

- SPARQL Update Protocol (`POST /update`)
- Graph Store HTTP Protocol (`/graph?graph=…`)
- Federated `SERVICE` round-trips
- WebSocket / Server-Sent-Events streaming variants

---

## 6. Schema model & physical layouts

The product's hardest correctness problem is *not* SPARQL parsing or AQL
emission — those are well-defined. It is the gap between a SPARQL query
written against a *conceptual* RDF/OWL graph and the wide range of
*physical* layouts that ArangoDB customers actually use to store the same
data. This section formalises that gap.

### 6.1 Physical schema model taxonomy

`arango-sparql-py` recognises the physical models below. A real
ArangoDB database typically uses one or, increasingly, a mix of several
("hybrid").

| Style ID (in OWL `phys:mappingStyle` and JSON `physicalMapping.entities[*].style`) | Friendly name | Stored as | Read pattern |
| --- | --- | --- | --- |
| `COLLECTION` | **PG** — Property Graph | One ArangoDB document collection per OWL class | `FOR doc IN @@coll` |
| `LABEL` | **LPG** — Labeled Property Graph | One shared document collection holding multiple OWL classes, discriminated by a `typeField` (e.g. `type`, `_type`, `entityType`, `label`) — or by an **array** of labels (r2g's `labels: ["Person","Customer"]`) | `FOR doc IN @@coll FILTER doc.<typeField> == @typeValue` (scalar), `FILTER @typeValue IN doc.<typeField>` (array), see *Label fields* below |
| `RPT` | **RDF / Resource-style triples** | A triple-row collection (the legacy Foxx default was `_triples`) with `subject_uri`, `predicate`, `object_uri`, `object_value` columns and `_:` prefix for blank nodes | `FOR t IN @@triples FILTER t.predicate == @p AND t.subject_uri == @s` plus `NOT_NULL(t.object_uri, t.object_value)` to bind the object |
| `DOCUMENT` | Plain document | Document collection with no class-discriminator field; OWL class derived from collection name only | Same as `COLLECTION` |
| `LABELS` / `MULTI_LABEL` | **Label array** — arango-schema-analyzer's `LABELS`, arango-query-core's `MULTI_LABEL` (one field set) | A shared collection whose `labelsField` holds every label of a node; the class is one of them (`labelValue`, default the class's local name) | `FOR doc IN @@coll FILTER @labelValue IN doc.<labelsField>` |
| `UNION` | **Supertype** — arango-query-core's style (LDBC's `Message` = `Post` ∪ `Comment`) | No collection of its own: its members are its `rdfs:subClassOf` subclasses, nested supertypes flattened (a cycle, or no members, is a mapping error) | Every member: one collection with an any-of label test, or `FOR doc IN UNION((FOR … IN @@member1 …), …)` across collections (LDBC plan D9) |

Any other `phys:mappingStyle` on a class is refused (`E_SCHEMA_RESOLVE`), not
read as a plain collection: that is how the three styles above used to return
wrong rows with no error — a supertype scanned a collection named after it, a
label-array class had no label test (`translate/resolver.py::CLASS_MAPPING_STYLES`).

Relationship styles, attached to OWL `owl:ObjectProperty`:

| Style ID | Friendly name | Stored as | Read pattern |
| --- | --- | --- | --- |
| `DEDICATED_COLLECTION` | **PG-typed edge** | One edge collection per relationship type (the collection name *is* the relationship name) | `FOR v, e IN OUTBOUND doc @@edgeColl` |
| `GENERIC_WITH_TYPE` | **LPG-typed edge** | One shared edge collection holding multiple relationship types, discriminated by a `typeField` | `FOR v, e IN OUTBOUND doc @@edgeColl FILTER e.<typeField> == @typeValue` |
| `RPT_EDGE` | **RDF object property** | An object-property triple in the `_triples` collection (`object_uri` populated, `object_value` null) | Same as `RPT` entity read; the predicate IRI carries the relationship semantics |

Any other `phys:mappingStyle` on an object property with a
`phys:edgeCollectionName` is refused (`E_SCHEMA_RESOLVE`) when a query resolves
that property, not read as a dedicated edge collection: a misspelt
`GENERIC_WITH_TYPE` used to drop its type test and return every relationship's
edges in the shared collection, with no error
(`translate/resolver.py::RELATIONSHIP_MAPPING_STYLES`). A query with a variable
predicate resolves every edge-backed object property, so one such property
refuses it as a whole; an object property with no edge collection (for example
`FOREIGN_KEY` or `EMBEDDED`) is left out of that scan and does not.

**Relationships that carry data** (LDBC plan decision D8). RDF reifies a
relationship with its own data as a node — LDBC writes `?p :knows ?k . ?k
:hasPerson ?f ; :creationDate ?d` — while a property graph stores it as one
edge with attributes. Both styles above map it with two annotations:
- `phys:reifiedEdge "true"` on the **entry** predicate (`:knows`, which also
  carries `edgeCollectionName`): in `?s :knows ?k` the object `?k` is the edge
  document itself, so `?k`'s identity is the edge's `_uri` (the node's IRI)
  and `?k :creationDate ?d` reads the edge's attribute;
- `phys:edgeTargetOf <entry>` (repeatable) on each **exit** predicate
  (`:hasPerson` leaves `:knows` and `:hasMember`): in `?k :hasPerson ?f`, `?f`
  is the vertex at the edge's `_to` end, taken from the same traversal, and
  an `rdfs:range` keeps only vertices of that class (`:likes` reaches a Post
  by `:hasPost` and a Comment by `:hasComment`).

A triple about a relationship node waits for its entry triple in the join
order (`translate/bgp_order.py::order_bgp`) — except an exit whose object is
known (`?mem :hasPerson ?fr`): it walks the relationship whose entry triple
is in the same BGP backwards from that object, binding the edge and its
source vertex, which the entry triple then takes (LDBC IC5 reads every
forum's members otherwise). A node bound to an edge inside
UNION arms is, afterwards, only its IRI; it is read back from the edges of
the relationships that bound it in every arm, and otherwise (a node only a
VALUES row names) from the edges of a relationship its data property's
`rdfs:domain` lists (arango-query-core's convention: the relationship is the
domain of its own data). An exit whose node is not bound by an entry in the
same group pattern is refused (`E_SPARQL_UNSUPPORTED`), and so is one inside
an OPTIONAL body, which does not inherit the bound edges; an exit that does
not belong to the bound edge's relationship matches nothing, as in RDF. The construct is the RDF 1.2 one (a reifier node that is
the edge), so SPARQL 1.2's `<< ?a :knows ?b >>` / `{| |}` syntax can map onto
it once rdflib parses SPARQL 1.2; until then that syntax is a parse error.

**Collection names** reach AQL only as `@@` bind parameters, so any valid
ArangoDB name is accepted — including hyphens (`IAM-TERRAFORM-DOCS-DEMO_Relations`
on prod.demo) and extended names; only an empty name, one containing `/` or a
control character, or one over 256 bytes is refused, as a translation error
(`E_AQL_EMIT`), never a bare exception. The bind-parameter *name* is sanitized
to an identifier (`@@c1_IAM_TERRAFORM_DOCS_DEMO_Relations`); the bound value
is the real name (`translate/builder.py::bind_collection`).

**Subject identity.** A document's RDF identity — what a subject or object
variable binds to, and what joins compare — is its `_uri` when present, else its
`_id` (`collection/key`): `NOT_NULL(doc._uri, doc._id)`
(`translate/aql_text.py::subject_ref`). `_uri` is an RDF-import convention;
ordinary ArangoDB data has none, and reading `_uri` alone bound every subject to
`null` and collapsed `COUNT(DISTINCT ?s)` to 1 (issue #18; prod.demo IAM: 1
instead of 37,516). `_id` needs no invented namespace, is unique and stable in a
database, and is what the RDF results serializer already falls back to. Every
emitter builds identity through the one helper, so an edge's target vertex and a
separately-bound subject compare the same expression. A constant subject is
matched exactly — `doc._uri == @iri`, or `doc._id == @iri` for a document with no
`_uri` — in a form that keeps both indexes usable (`subject_matches`). A result
identity can be pasted back as a constant (`<aws_iam_role/0123>`). A scan
joined to a value computed at run time (a sub-select column, a VALUES row, a
probe's outer row) uses the same index-friendly form, guarded against a null
value, which `NOT_NULL(...) ==` never matched (`subject_matches_value`); for a
subject read across several collections it runs inside each arm. So does a
class opened for a subject already bound to a document (`:a :knows ?y . ?y a
:Person`, a second class for one variable or constant): it joins on the
IRI, not the document, because one IRI can be several documents (an entity of
two classes, the W3C loader's copies, one document per named graph), and the
index serves it instead of a class scan per row. Known limit:
a constant subject is still looked up in the default collection, not in the
collection its `_id` names; and `isIRI()` is false for an `_id` identity.
A constant subject given a type (`<x> a :Company`) is read where that class is
stored, inside a UNION arm, an OPTIONAL, a MINUS, an EXISTS or a sub-SELECT as
in the pattern that types it (#338; `AlgebraVisitor.new_child`, which makes the
visitor of every nested scope).

**Subjects without a type pattern.** SPARQL over a property graph rarely names
every subject's class (LDBC writes `?m :hasCreator ?p`), so the predicate
routes the subject (`translate/visitor.py`):
- an `owl:SymmetricProperty` reads each edge touching the vertex once, by
  one edge-index lookup on `_from` or `_to`
  (`AqlQueryBuilder.for_traversal`, direction `ANY`). ArangoDB's `ANY`
  traversal reached a self-loop once per direction, so `:a :knows :a` came
  back twice (#121). Required, OPTIONAL and variable-predicate (`?s ?p ?o`)
  triples all read it so (#133);
- a subject nothing has bound, with a known object, is reached by walking the
  edge `INBOUND` from that object, keeping only vertices in the subject's
  domain collections (`keep_subject_collections`). An object known only as
  a constant IRI or a value (a VALUES row, a sub-select column) is first
  looked up in its `rdfs:range` class by an indexed `_uri` match
  (`_object_document`): reading every possible subject forwards and
  comparing would scan, say, every message per friend. The declared range is
  trusted as where the object is stored, as the domain is for subjects: an
  object stored outside its range class is not found, so the triple matches
  nothing for it. A mapping the schema analyzer builds agrees with its data
  (ranges come from the edges' `_to` collections); a hand-written one must.
  A class the ontology does not declare (arango-query-core writes
  `rdfs:domain :Any` for a relationship with no `fromEntity`) stands, in a
  domain, for the default collection, where any subject no class places is
  stored: `rdfs:domain :Person, :Any` reads `Person` and the default
  collection. In a range it says nothing about where the objects are, so
  the range is not used (a walk starts from the bound document). Both warn
  (`W_SCHEMA_UNDECLARED_DOMAIN_CLASS`, `W_SCHEMA_UNDECLARED_RANGE_CLASS`);
  strict subject resolution refuses the domain fallback, as a type pattern
  on the class refuses it (#126), even when the domain also lists declared
  classes. A subject the query types itself (`?x a :Person`) does not use
  the domain and still translates (`translate/class_ranges.py::concrete_classes`).
  Permissive class resolution refuses neither: the class reads the default
  collection there too, with `W_SCHEMA_UNMAPPED_CLASS`.
  An object already bound to a document is walked from **every document
  carrying its IRI in the range** (`_every_copy`, issue #105): one IRI can
  be several documents (an entity of two classes, one per named graph) and
  the edge may point at another copy than the bound one. Each copy is
  looked up by an indexed `_uri` match in the range's collections and read
  as a document of that class: its tenant FILTER, and the active GRAPH
  scope or the strict default graph (the scope's graph, not the bound
  document's: an object bound outside `GRAPH :g` is walked inside it from
  its copy in `:g`). The bound
  document is kept when it is in none of them, and the arms are disjoint,
  so each document is walked once. With **no declared range** the walk
  starts from the bound document alone: every mapped collection would
  include ones the database may not have (ERR 1203, such as the
  `/sparql` route's default `Document`), so an edge into another copy
  there is a known limit (#105; the W3C loader's layout declares no
  ranges). An **attribute** is read likewise from the copy in its
  property's `rdfs:domain` (`attribute_source`, #120): when the bound
  document is known to be outside the domain's collections (a vertex
  walked over a property whose range is elsewhere, a union row of other
  classes), each row reads its own document and, only when that document
  is outside the domain, its copies there (a guarded lookup ArangoDB skips
  otherwise). A document known to be in the domain, or of unknown
  collection, is read alone, as before;
- otherwise the property's `rdfs:domain` opens the subject's collection
  (`_route_by_domain`): one class opens its collection, with its label test in
  LPG; an `owl:unionOf` of LABEL classes in one collection is an any-of label
  test; and a union spanning several collections (PG's Post ∪ Comment) reads
  every one of them with `FOR … IN UNION((FOR … RETURN …), …)`, each arm
  carrying its own label test and, for a constant subject, its own indexed
  `_uri` match (`_open_class_union`, LDBC plan decision D9). A `UNION`
  supertype in the domain stands for its members. One IRI stored in two
  members (a PG entity of two classes) is one subject (`translate/copies.py`).
  Once the BGP's triples have filtered the rows, a row is dropped when an
  earlier member (in name order) holds a copy with the same `_uri`, in the
  same graph (a copy in another named graph is another quad) and tenant, and
  the same value or absence for every attribute that BGP read from the row's
  own document (`drop_repeated_copies`, #124). That row then stands for
  every copy, in the union's own scope and in child scopes (a UNION arm, a
  sub-select, an OPTIONAL or EXISTS body, #148):
  - in the BGP, the first attribute read whose declared domain names only
    members (or none) is read from the row's own document and compared, as
    above: every copy that can hold it is a row of its own, so a copy with
    another value, or none, is another solution and stays. One triple
    only: a second read from the row's own document (another attribute, or
    the same one again) would have to be on the same copy as the first;
  - any other attribute read is read from every copy (`emit_attribute_across_copies`,
    #147): a second attribute triple in the BGP, one whose domain names a
    collection outside the members, and any
    read after the drop (an OPTIONAL body, a later group), a compared
    attribute's too, so each kept row pairs with every copy's value. The
    copies are looked up by `_uri`, in the same graph, tenant and graph
    scope, in the members and the collections of the property's
    `rdfs:domain` (a member's copy can hold a value outside the declared
    domain), and the triple's values are their distinct values, so a value
    two copies hold is one triple. The lookup is guarded as the probe is: a
    row with no `_uri` reads its own document and starts no subquery, and
    the lookup filters `_uri != null` so a sparse `_uri` index serves it;
  - an edge into the subject whose property declares a usable range is
    walked back from every copy in the range and in the members, or forward
    and joined on the IRI (#149);
  - a property path into the subject (`?x :p+ ?s`, `?x :p* ?s`,
    `?x :p/:q ?s`, `?s ^:p+ ?x`; its step next to the subject is an edge
    into it, `path_into_subject`) is walked the same way, from every copy
    in the members and the range, range or not, so each pair is one
    answer (#242). Kept per copy, a path answered once per copy its walks
    ended at, and `:p*`'s zero-length arm once per copy.

  Every copy is kept (each row its own solution, as before) when the query
  walks an edge out of the subject or a path out of it, reaches it by an
  edge with no usable range or a symmetric edge, uses a variable predicate
  on it, describes it, or binds `GRAPH ?g` per copy (`copies_interchangeable`).
  An edge with no usable range is right that way (each copy's row walks
  back from its own document, so an edge is the triple of the row it points
  at), but a path in the same query then walks its one-step arm back from
  the row's own document too, and misses an edge into another copy: a
  known limit, as on main.
  An attribute declared multi-valued (`phys:multiValued`) is never the one
  compared: it is read from every copy, its distinct elements, so an element
  two copies' lists share is one triple (#170 fixed for declared lists, CDF
  #220). Known limits: under `fan_out_list_values` alone an undeclared
  attribute is still compared as a whole value, so an element two copies'
  different lists share comes back once per copy (#170; declaring the list
  fixes it, without the per-row lookups for every attribute); and under the lax default graph, copies in different
  named graphs are read as separate rows, each with its own graph's values
  (pyoxigraph's union default graph pairs them across graphs). A
  row with no `_uri` (an `_id` identity names one collection's document) is
  never probed: the row's collection and `_uri` guard the probe in a
  ternary, and ArangoDB starts no subquery in the branch it does not take.
  The probe is an indexed `_uri` lookup: a member collection
  whose documents carry `_uri` needs a persistent index on it, as the copy
  and constant-subject lookups above already do; without one each union
  row scans the earlier member. The probe also filters `_uri != null`
  inside the lookup (implied by the guard, which the optimizer cannot see
  there), so a sparse `_uri` index serves it too. The translation reports
  `W_SCHEMA_URI_INDEX_MISSING` naming an earlier member when the schema
  analysis describes it, lists no persistent, hash or skiplist index on it
  whose first field is `_uri` (sparse or not; an inverted index does not
  serve the lookup), and a later member's documents carry `_uri` (an entity
  maps a property to it), since only those rows start the lookup
  (`analyze_uri_indexes`, `UriIndexes.scanned`). Only a mapping that lists
  every index counts: the service's own analysis (`source.kind ==
  "analyzer"`) or a CSI the schema analyzer wrote in reverse. A hand-written
  ontology or mapping, or a forward-produced CSI, records no indexes, so
  nothing is reported. The message says to refresh the cached analysis
  (`/schema/introspect?force=true`) after adding the index. Every route that
  translates reports it: `/translate`, `/execute`, `/explain`, `/profile`,
  the NL routes (which merge the session's analysis, as `/translate` does,
  #157) and the SPARQL Protocol route (its `X-Schema-Warnings-Count` counts
  the translation's schema advisories, which it also logs). Even with the index, a union read with
  nothing else to narrow it pays a check per later-member row (2 × 100k:
  0.16 s against 0.03 s without the check; 0.09 s on `_id`-only data,
  where the guard alone runs). Known limit: an OPTIONAL attribute held by
  only one copy still yields a row per copy.
  A repeated `rdfs:domain` or `rdfs:range` (one triple per class, as
  arango-query-core's `mapping_to_turtle` and the schema analyzer's
  `owl_export` write for a shared property) means any of the classes, like
  an `owl:unionOf`: routing, lookups and walks read all of them
  (`SchemaResolver.class_list`, issue #122).
- **A described constant** (`DESCRIBE <iri>`, alone or beside a WHERE) is
  read wherever the mapping can store it (#150,
  `SchemaResolver.store_sources`): every class's collection, resolved
  as a type pattern resolves it (a class with no `phys:collectionName` its
  local-name collection, an RPT class its `phys:triplesCollection`; a
  sharded one's whole family), in one `UNION` matched on the IRI, plus the
  default collection unless strict subject resolution is on (the non-strict
  contract keeps an IRI no class places there; a triple store has none),
  and every triples table on its subject column. Each read takes the active
  named-graph scope, as a type pattern does. A document is held to the
  tenant as a document a walk reaches is; a triples table a tenant-scoped
  RPT class uses is refused (§6.5.1). A collection without a `_uri` index
  is scanned per DESCRIBE, reported as `W_SCHEMA_URI_INDEX_MISSING` when the
  analysis says so. Every collection a class resolves to must exist (its
  `phys:collectionName`, or a fallback such as its local name or
  `_triples`): one that does not fails the DESCRIBE (ERR 1203), as a type
  pattern on that class does. The legacy service read the default collection only, which a
  mapping without one (the service's) cannot: ArangoDB refused the query.
  A bare DESCRIBE returns one row per triple, so the row count and the
  result-row cap count triples. Beside a WHERE the description is a
  sub-query, so it does not multiply the WHERE's rows; several described
  terms are flattened into one list (`APPEND(a, b, c)` had read `c` as its
  *unique* flag and dropped it).

The union refuses, with `E_SPARQL_UNSUPPORTED`, classes that disagree on
tenant scoping (one tenant filter cannot serve them) and sharded classes.
Known limit: AQL materialises every `UNION` argument, so an *unconstrained*
subject (no constant IRI, no known value to match inside the arms) holds
every member document in memory: 157 MB peak for LDBC SF0.1's 287k
messages, past a 1 GB query cap near SF1. Reading `_id` handles back with
`DOCUMENT()` was tried and is worse inside an aggregating sub-query (LDBC
IC3: 164 MB to over the cap). The planned fix is arms that return only the
attributes the query reads.
Without a domain, a subject reads the default collection, or under
`strict_subject_resolution` is refused. In a mapping that also keeps
triples tables, a subject the query never placed is instead read from the
store its predicate's domain names, or from every store, the default
collection among them on the non-strict resolver (§6.6 mixed-model row,
#191).

**Join order: a walk into the subject's class.** A type pattern on an
unbound subject normally comes before that subject's other triples: it
places the subject in its class's collection at the cost of a class scan
(`translate/bgp_order.py::iter_bgp_order`). When an edge's object is already
a document, the edge declares an `rdfs:range`, and the subject has exactly
one type pattern in the group, of a class stored as documents in one
collection, the edge is walked backwards **first** and the walk applies the
type pattern itself (`walk_back_into_class`): it starts from the object's
copies in the range (`_every_copy`) and keeps the vertices the class scan
would have read — the class's collection, label, named-graph scope and
tenant. The vertex is that class's document, never a copy tested in its
place (one IRI can be several documents; PR #101 tested the bound document
instead, gave silent wrong answers, and was reverted in #103). It is the
forward plan's (document, edge) pairs, reached from the other end; only an
edge into a copy of the object stored outside the declared range and not
the bound document is not found (the range is trusted as for any backward
walk). LDBC IC10's `OPTIONAL { ?post :hasCreator ?foaf ; a :Post }`
scanned every post per friend and timed out; it now reaches the friend's
posts (PG, LPG match the oracle), and IC4 went from 5–13 s to 0.01 s.

**Label fields** (`LABEL` style). The type test depends on the field's shape,
because each form is served by a different index (`translate/aql_text.py::
type_predicate`, issue #10): `phys:typeFieldIsArray true` → `@v IN doc.f`
(an array index `f[*]`, as r2g provisions); `false` → `doc.f == @v`; unknown →
`(doc.f == @v || @v IN doc.f)`, correct for both shapes but unable to use
either index. Live analysis records the shape with a one-row probe per LABEL
collection (`schema/acquire.py::_apply_label_shape_enrichment`), writing
`typeFieldIsArray` into the mapping and appending `phys:typeFieldIsArray` to
the analyzer's OWL, so the Workbench never takes the unknown path; a
hand-written ontology or a CSI import without the flag does. A node carrying
several labels answers every class it carries. The analyzer finds these
entities itself from arangodb-schema-analyzer 0.15 on: it groups an array type
field by its primary (first) label, where 0.14 collapsed an r2g collection
into one `Node` entity (`tests/integration/test_label_arrays_live.py::
test_the_analyzer_and_the_translator_read_label_arrays_end_to_end`). Edge type fields
(`GENERIC_WITH_TYPE`) stay scalar equality — no known producer writes array
edge types — and property paths unroll one traversal per hop, each testing its
own edge, so the "filter on `e` only constrains the last hop" trap does not
arise; `p.edges[*]` is never emitted.

**Hybrid** is not a fifth style; it is the *case where two or more of the
above coexist in one database*. Concretely, a single SPARQL query can
have one BGP triple resolve to `COLLECTION` (read a PG collection
directly), the next to `RPT` (look the same subject up in `_triples`),
and the third to `LABEL` (filter a shared collection by `typeField`) —
joined on a shared subject URI. The translator MUST emit one AQL query
that does all three and joins them with `FILTER` clauses on `_uri` (or
the equivalent triple-store subject column). Acceptance for this is
criterion §3.4.

> **Why RPT matters even when nobody is starting greenfield with it.**
> The legacy Foxx `arango-sparql` service shipped an **`rpt-translator.js`**
> that read `_triples` rows directly. Customers that adopted the legacy
> service for a SPARQL workload still have those collections live. The
> *new* contribution of `arango-sparql-py` is letting customers
> mix RPT-resident classes with PG/LPG-resident classes in one query —
> something the legacy could not do (its `processSparqlQuery` picked one
> `model` per request).

### 6.2 OWL contract (the physical-mapping vocabulary)

The translator never invents collection names. Every concrete
SPARQL→AQL translation requires an OWL/Turtle ontology produced by
[`arangodb-schema-analyzer`](https://github.com/ArthurKeen/arango-schema-analyzer)
(or hand-authored to match its annotation vocabulary). Annotations live
under either of the two `phys:` namespaces the analyzer has shipped
historically; both are accepted (see `resolver.py`):

| Annotation IRI (relative to the `phys:` prefix) | Attaches to | Carries | Read by |
| --- | --- | --- | --- |
| `mappingStyle` | `owl:Class` (entity styles) or `owl:ObjectProperty` (relationship styles) | One of the style IDs from §6.1 | `SchemaResolver.resolve_class` / `resolve_property` to dispatch the read pattern |
| `collectionName` | `owl:Class` | Document-collection name | All four entity styles (`COLLECTION`, `LABEL`, `RPT` reads from a *triples* collection still need a name, `DOCUMENT`) |
| `edgeCollectionName` | `owl:ObjectProperty` | Edge-collection name | `DEDICATED_COLLECTION`, `GENERIC_WITH_TYPE` |
| `reifiedEdge` | `owl:ObjectProperty` | `"true"`: the property's object is the edge document itself (a relationship that carries data; §6.1) | Entry predicates of reified relationships |
| `edgeTargetOf` | `owl:ObjectProperty` | IRI of a reified entry predicate (repeatable): this property leads from that relationship's edge to its `_to` vertex | Exit predicates of reified relationships |
| `typeField` | `owl:Class` *or* `owl:ObjectProperty` | Discriminator field name (e.g. `type`) | `LABEL`, `GENERIC_WITH_TYPE` |
| `typeValue` | `owl:Class` *or* `owl:ObjectProperty` | Discriminator value (e.g. `Person`) | `LABEL`, `GENERIC_WITH_TYPE` |
| `typeFieldIsArray` | `owl:Class` | `"true"` when the type field holds a list, `"false"` when it holds one value; decides which index the type test can use (§6.1) | `LABEL` |
| `labelsField`, `labelValue` | `owl:Class` | The label-array field, and this class's label in it | `LABELS`, `MULTI_LABEL` |
| `triplesCollection` | `owl:Class` | Name of the RPT-style collection holding this class's triples (defaults to `_triples`) | `RPT`, `RPT_EDGE` |
| `subjectColumn`, `predicateColumn`, `objectUriColumn`, `objectValueColumn` | `owl:Class` | Override the legacy Foxx column names if a customer renamed them | `RPT`, `RPT_EDGE` |
| `tenantField`, `tenantEntity` | `owl:Class` | Multi-tenancy scope (see §6.5) | All entity styles |
| `attributeName` | `owl:DatatypeProperty` | The stored attribute, **one literal name**: a dot is part of it (`"address.city"` is the attribute named exactly that). Absent → the IRI's local name | Every datatype-property read |
| `attributePath` | `owl:DatatypeProperty` | A value **inside a nested object**, as a JSON array with one name per level (`'["address", "city"]'`); a segment may contain a dot. Never together with `attributeName` | Every datatype-property read (issue #72) |
| `multiValued` | `owl:DatatypeProperty` | `"true"`: the attribute **holds a list**, each element one value (one triple per element). Read one row per element and matched by membership, as `fan_out_list_values` reads every attribute; every other attribute keeps whole-value equality. A value other than true/false is refused. Ignored on an object property | Every datatype-property read (CDF #220) |
| `geometry` | `owl:DatatypeProperty` | How a stored geometry is encoded, as a JSON object: `'{"encoding": "latLonPair", "fields": ["lat", "lon"]}'` (§6.9.5). Never with `attributeName` or `attributePath` for a `latLonPair`, whose place is its two `fields` | Every datatype-property read (`translate/stored_geometry.py`), and the `geof:` functions |

**A dotted name and a nested path** (issue #72). `address.city` can mean the
attribute `city` inside the object `address`, or one attribute named exactly
`address.city`; the mapping says which, never the document's shape. In a CSI
or wire mapping, `properties.<name>.field` is the literal form and
`properties.<name>.path` the nested one. A CSI document that uses `path`
declares `csiVersion` `"1.1"` (and only then, so a reader that knows only
`"1"` refuses just those documents); the reader accepts `"1"`, `"1.1"`,
`"1.2"` and `"1.3"`. Version 1.2 adds `multiValued` (a boolean) to a property mapping: the
attribute holds a list, one value per element (`phys:multiValued` above); a
`"1"` or `"1.1"` document carrying it, or a non-boolean value, is refused,
because a reader of those versions would bind the whole list as one value
(arango-schema-analyzer writes `"1.2"` only for a document that uses it).
Version 1.3 adds `geometry` and `embedding` (§6.9.5); an earlier version
carrying either is refused.
A CSI property mapping is strict in every version: besides `field` and `path`
it may hold only the descriptive extras producers write today (`type`,
`indexed`, `unique`, `required`, `role`, `sentinelValues`, `numericLike`,
`sampleValues`, `multiValued`), `geometry` and `embedding`, or an ignorable `x-` key, and anything else is refused, since
an ignored location key is how a reader answers from the wrong field
(`translate/csi.py`). The rest of a CSI document keeps the schema's additive
rule. A property that sets both forms, or a malformed path, is refused (`MappingError` at import, `SchemaResolutionError`
for an OWL annotation) rather than falling back to the local name and
answering empty. The existence check walks the same path the read uses
(`VALUE(doc, ["address", "city"]) != null`, `AqlQueryBuilder.attribute_exists`), so the two
cannot disagree. A stored `null` is no triple, exactly like a missing attribute:
a pattern that requires the property does not match the document. Scans over
every attribute (`?s ?p ?o`, a negated property path, `DESCRIBE`) do not apply
this test yet and still return a stored `null`. Known limits
of the first version: a list where an object is expected counts as absent;
and while any property is nested, or is a point in two fields, a variable predicate (`?s ?p ?o`) and a
negated property path are refused, because their `ATTRIBUTES()` scan sees top-level
attributes only and would leave such values out. DESCRIBE lists raw
attribute names and does not read the mapping, so it is unchanged.

`SchemaResolver` is the only module the visitors read these through (OWL import,
`translate/owl.py`, checks them on the way in). Visitors
call `resolve_class(iri)` and `resolve_property(iri)`; the resolver
returns a tagged dataclass (`ResolvedClass.style ∈ {COLLECTION, LABEL, LABELS,
MULTI_LABEL, RPT, DOCUMENT, UNION}`, or `None` when the ontology gives no style) and the visitor's `_emit_triple` dispatches on `style`.

### 6.3 Schema-detection pipeline

A customer rarely hands us an OWL ontology pre-authored. The mapping is
*acquired* — usually once, then cached — by introspecting their live
database. Acquisition is two-tier:

#### 6.3.1 Algorithmic detector (heuristic, no external dependency)

Module: `arango_sparql.schema.detect`

```python
def classify_schema(db, *, sample_size: int = 20) -> Literal["pg", "lpg", "rpt", "hybrid", "unknown"]: ...
def detect_rpt_pattern(db, *, sample_size: int = 20) -> dict[str, RptDetectionResult]: ...  # by collection
def build_heuristic_mapping(db, *, schema_type: str = "auto", sample_size: int = 20, now=None) -> MappingBundle: ...
```

Heuristics, in order:

1. **Per-collection sampling** — at most `sample_size = 20` documents
   per collection (cap on cost; `LIMIT @n`).
2. **RPT pattern detection** (the new layer this project adds on top
   of the analyzer's PG/LPG vocabulary): a collection looks RPT-shaped
   if ≥80 % of sampled documents carry all three of `subject_uri` /
   `predicate` / (`object_uri` ∨ `object_value`), or it is
   a non-empty collection named exactly `_triples` (the legacy Foxx name). Returns the inferred column overrides.
3. **PG vs LPG discriminator** — drawn from a tiered candidate set
   (tier 1: `type`, `_type`, `entityType`; tier 2: `label`, `labels`,
   `kind`). Tier 1 fields qualify on the 80 %-coverage rule alone.
   Tier 2 fields additionally require ≤32 distinct values, a
   low-cardinality ratio, and class-like value strings (`[A-Za-z0-9_-]+`)
   to avoid mis-classifying free-text columns.
4. **Edge classification** — typed (`GENERIC_WITH_TYPE`) vs dedicated
   (`DEDICATED_COLLECTION`) using the same discriminator rules against
   `{type, relation, relType, _type}`.
5. **Relationship endpoint inference** (cross-collection) — for every
   edge collection, `infer_edge_endpoint_index` samples `_from` / `_to`
   and resolves each handle to its entity: a `COLLECTION`-style target
   resolves to the collection's entity name directly; a `LABEL`-style
   (LPG) target is resolved per-document by a single batched read of the
   target's discriminator field, so a shared `vertices` collection
   hosting many classes still yields a precise endpoint — including the
   PG+LPG-hybrid case where an edge spans a PG collection on one side and
   an LPG shared collection on the other. `fromEntity` / `toEntity` are
   pinned only when every resolvable edge agrees; a genuinely
   polymorphic edge (or one whose endpoints land in an RPT/unclassified
   bucket) stays `"Any"` rather than guessing a majority. For RPT stores,
   `infer_rpt_object_property_relationships` instead types each object
   property's endpoints from the subject's and object's `rdf:type` rows
   (see §6.3.2), since RPT triples carry no `_from` / `_to`.
6. **Aggregate** — per-collection signals are tallied; all-PG ⇒ `pg`,
   all-LPG ⇒ `lpg`, all-RPT ⇒ `rpt`, mixed ⇒ `hybrid`.

The heuristic detector emits a `MappingBundle` (the same shape the
analyzer produces — see §6.3.2) so downstream code does not branch on
"who built this mapping". A bundle without inline OWL is read through
a synthesized graph carrying the same `phys:*` annotations, including
`labelsField` / `labelValue` (`LABELS`, `MULTI_LABEL`), a `UNION`
entity's `members` (else its conceptual `subtypes`) as `rdfs:subClassOf`,
a relationship's `fromEntity` / `toEntity` from the conceptual schema when
the physical spec has none, and each conceptual entity's properties as its
datatype properties, as arango-query-core's `mapping_to_turtle` writes
them (#126). `metadata.confidence` is fixed at `0.1` and
`metadata.reviewRequired = true` (mirrors the sister project's
heuristic-path conventions); `metadata.detectedPatterns` lists string
tags `PG_ENTITY_COLLECTION`, `LPG_LABEL`, `RPT_TRIPLES`,
`PG_DEDICATED_EDGE`, `LPG_GENERIC_EDGE`, `RPT_OBJECT_PROPERTY`.

> **2026-09-15.** `arangodb-schema-analyzer` 0.14.0 is the portfolio owner of LPG
> type detection (tier-1 names on coverage alone; candidates `@type` / `entity_type` /
> `category` / `predicate`; `_fromType` / `_toType` endpoint resolution). The local
> presence-based PG-vs-LPG discriminator in steps 3–5 above is to be retired in favour
> of consuming `LABEL` / `GENERIC_WITH_TYPE` from the analyzer's CSI; it stays a
> diagnostic fallback until that lands. The RPT layer (step 2) is unaffected.

#### 6.3.2 Analyzer-backed acquisition (preferred — the canonical path)

> **Hard dependency contract.** The
> [`arangodb-schema-analyzer`](https://github.com/ArthurKeen/arango-schema-analyzer)
> package (PyPI name `arangodb-schema-analyzer`, import name
> `schema_analyzer`; band declared in `pyproject.toml`, see §12.1) is a **first-class dependency** of
> `arango-sparql-py`, not an optional extra. Heuristic detection
> (§6.3.1) exists as a **diagnostic / dev-loop fallback only**; the
> production posture is "analyzer is installed and is the source of
> truth for all entity styles, relationship styles, statistics,
> tenancy scope, sharding profile, and OWL emission". The startup
> guard in §6.3.4 enforces this. The shipped `[analyzer]` extra in
> `pyproject.toml` declares the supported analyzer band, which MUST stay
> aligned with `arango-cypher-py`'s — see the band invariant in §12.1.
> *(2026-09-15: analyzer 0.14.0 owns LPG type detection portfolio-wide; the
> §6.3.1 heuristic discriminator is slated for retirement in favour of the
> analyzer's `LABEL` / `GENERIC_WITH_TYPE` answers.)*
>
> **No LLM by default (2026-10-08, `arango-cypher-py` parity).** The service
> constructs the analyzer without an LLM provider unless
> `SCHEMA_ANALYZER_PROVIDER` opts in (Appendix A.5); it does not inherit
> `LLM_PROVIDER` or the NL API keys. Reason, measured on prod.demo `IAM`: the
> analyzer's `timeout_ms` is a *total* budget, its physical scan alone takes
> ~7 min, so the LLM call was floored to 1 s, timed out three times and fell
> back to the baseline anyway — the LLM only ever added waiting. The baseline's
> no-LLM note is reported as `ANALYZER_BASELINE_NO_LLM` with `severity: info`,
> which the Workbench keeps out of its warning banner.

Module: `arango_sparql.schema.acquire`

```python
def acquire_mapping_bundle(
    db: StandardDatabase,
    *,
    include_owl: bool = False,
    strategy: Literal["auto", "analyzer", "heuristic"] = "auto",
    force_refresh: bool = False,
    graph_name: str | None = None,
    now: datetime | None = None,
) -> MappingBundle: ...
```

Wraps `arangodb-schema-analyzer`'s (band declared in `pyproject.toml`, §12.1) `AgenticSchemaAnalyzer.analyze_physical_schema`,
then post-processes:

1. Normalise the analyzer's `conceptualSchema + physicalMapping +
   metadata` into our `MappingBundle`, with `mapping_from_wire_dict` from
   `translate/mapping.py`: this repo's own copy of the function that
   `arango-query-core` also ships.
2. Run the algorithmic RPT detector on top of the analyzer's snapshot
   to **add `RPT` entries the analyzer would not detect on its own**
   (the analyzer only knows PG/LPG today). RPT entries are merged into
   `physicalMapping.entities` with `style = "RPT"`.
   The same pass then **synthesizes `RPT_EDGE` relationships** for each
   object property in the triples store
   (`infer_rpt_object_property_relationships`): it groups the non-`rdf:type`
   `object_uri`-bearing rows by predicate and types each relationship's
   `fromEntity` / `toEntity` from the subject's and object's `rdf:type`
   rows (a batched lookup tops up any endpoint whose class assertion fell
   outside the sample). This is the cross-collection inference the
   analyzer's Cypher-centric PG/LPG classification cannot perform and the
   bare RPT entity overlay does not attempt. The merge is additive —
   a relationship an upstream producer already declared is never
   overwritten — and the synthesized relationship names are recorded under
   `metadata.enrichmentApplied[].relationships` for observability.
3. Run edge-endpoint enrichment (`_apply_edge_endpoint_enrichment`) over
   the bundle: for any relationship whose `fromEntity` / `toEntity` is
   still `"Any"`, resolve it by sampling the edge collection's `_from` /
   `_to` (`infer_edge_endpoints_from_db`) and matching by
   `edgeCollectionName` + `typeValue`. **Strictly additive** — an
   endpoint a producer already pinned is never overwritten, and an
   ambiguous edge stays `"Any"` rather than being replaced by a guess.
   Filled relationship names are recorded under
   `metadata.enrichmentApplied[].relationships` (`kind:
   "edge_endpoint_inference"`). This closes the analyzer's
   cross-collection endpoint gap regardless of which tier produced the
   bundle, mirroring why RPT enrichment is always-on.
4. Optionally export the conceptual half as OWL/Turtle via
   `export_conceptual_model_as_owl_turtle` and attach to the bundle.

**Resolution priority on `strategy="auto"`** (matches the sister project):
analyzer wins when installed; on `ImportError` we fall back to heuristic
and attach `metadata.warnings = [{"code": "ANALYZER_NOT_INSTALLED"}]`.
Explicit `strategy="heuristic"` skips analyzer (refused under a control plane, §8.7); explicit
`strategy="analyzer"` raises if missing.

**A detected triple store has no classes of its own.** Both strategies
describe an RPT store per *triples table* (one entity named after the
table, plus its `RPT_EDGE` relationships), never per `rdf:type` class;
the analyzer's OWL export leaves the table out. Querying it by class
therefore needs an ontology that declares the data's class IRIs with
`phys:mappingStyle "RPT"` and the table's `phys:triplesCollection`.
Without one, translation refuses rather than answering nothing, with
`E_SCHEMA_RESOLVE` in both cases below.

- A **generated IRI** (`urn:arango-sparql:concept#…`, which
  `SchemaResolver.from_mapping_bundle` gives a bundle without OWL),
  written as the class of a type pattern (`?s a <…>`) or as the
  predicate of a triple pattern (an OPTIONAL's too) on a triples table,
  is refused, since the mapping resolves it to that table but no row
  stores it. The FILTER could only return no rows, and before this rule
  it did so silently. The refusal names the table.
- A **class IRI the ontology does not declare** is refused as before.
  When the schema has a triples table no declared class reads, the
  message says that if the class is stored as triples, the named table
  needs an ontology declaring it.

Where a generated IRI is only a **value compared with stored data**
(a `VALUES` row, a `FILTER` or `BIND` constant reaching `?s a ?c`, an
object constant, `DESCRIBE <…>`), the empty answer is the correct SPARQL
answer, since no stored triple holds it, and it is not refused. In a
mapping that keeps documents beside the triples tables, an untyped
subject's triple is read from the store its predicate's `rdfs:domain`
names, or from every store when the predicate has no domain or is a
variable (§6.6 mixed-model row, #191). On the library's non-strict
resolver every store includes the default `Document` collection, so a
database without one fails at execution (ERR 1203): loud, not silent.

The data's own predicate IRIs read the triples table as before, and
`?s a ?class` binds the stored types. An OPTIONAL on a subject a type
pattern opened from a triples table runs as a correlated subquery over
the table (`translate/optional_subquery.py`). It used to read a document
attribute (`doc.<name>`), which no triples row has, so every such
OPTIONAL bound nothing (found in the review of #189). An OPTIONAL over a
triples table that would re-bind a variable its own required side
already bound is refused (`E_SPARQL_UNSUPPORTED`). It overwrote the
binding instead of comparing it. Inside MINUS, one that re-binds a
variable of the outer query binds its own value and compares it, since
the right side is evaluated on its own (#194; it was refused; see the
`OPTIONAL` group scope row in §6.6). An optional triple re-binding a
variable the OPTIONAL's own required side binds in every row is skipped,
and refused when it shares the OPTIONAL with other triples (#143). An
unshared OPTIONAL variable inside MINUS, filtered or not, cannot change
the result and is translated.
Tested against pyoxigraph in
`tests/cross/test_optional_crosssubject_cross.py` and live in
`tests/integration/test_optional_triples_live.py`. Emitting one class per stored
`rdf:type` instead is a possible later change; it would need
cross-validation against pyoxigraph, since a wrong match returns wrong
rows without an error. Implemented in
`translate/rpt_triples.py::refuse_generated_iri_on_triples` and
`translate/resolver.py::triples_tables_without_classes`. Tested by
`tests/translate/test_rpt_generated_iris.py`, and live on both strategies
by `tests/integration/test_schema_live.py::test_a_detected_triple_store_is_queried_by_class_only_through_an_ontology`.

#### 6.3.3 Caching and drift detection

Module: `arango_sparql.schema.cache`

Two-tier persistence:

| Layer | Where | Keyed by | Lifetime |
| --- | --- | --- | --- |
| In-process | `SchemaCache` L1, no size cap | `db.name` — the **whole-database** bundle | TTL 3600 s (`SCHEMA_MAPPING_CACHE_TTL_SECONDS`, Appendix A.5); an expired entry is served while it refreshes (§6.3.5) |
| Persistent | `arango_sparql_schema_cache` collection in the customer's own DB (`schema/persistent_cache.py::ArangoSchemaCache`, ported from `arango-cypher-py`'s `schema_cache.py`) | one document, `_key: "mapping"`, per database | Until replaced or invalidated. Read through on an L1 miss, so a restart or redeploy serves the last analysis; written through on every analysis |

**Persistent document.** `schema_version` (format; a mismatch is a miss),
`bundle` (the canonical wire dict, OWL included), `shape_fingerprint` /
`full_fingerprint` (the *live database* fingerprints taken just before the
analysis — `null` without the analyzer), `producer`, `updated_at` (when the
bundle was built or last revalidated — the TTL counts from here, across
restarts) and `created_at`. Field names match `arango-cypher-py`'s document.

* **`producer`** (deviation from cypher, which relies on a hand-bumped format
  version): a digest of the code that builds bundles (`schema/acquire.py`,
  `schema/detect.py`, `translate/mapping.py`,
  `arango_query_core.search_catalog`) plus the analyzer version. A
  stored bundle with a different producer is still served but replaced in the
  background, so a release's schema fixes take effect without waiting for the
  database to change. The cost: an edit to those files — even a comment —
  makes the next deploy re-analyze once, in the background.
* **Best-effort.** Any failed read (no collection, no permission, a corrupt
  or foreign-format document) is a miss; a failed write — e.g. a read-only
  user, whom the server refuses the collection — leaves the service on its
  in-process cache. Neither fails a request.
* **Concurrency.** Concurrent L1 misses for one database share one document
  read (the Workbench fires introspect, statistics and OWL together).
* **Round-trip.** Equal by value, not byte-for-byte: ArangoDB returns an
  integral double as an integer (`1.0` → `1`).
* **Access.** The document is readable by anyone who can read the database —
  it describes that database's own collections — and a read-only user reads
  what an admin stored (`tests/integration/test_persistent_schema_cache_live.py`).

A named-graph scope (§6.8) is **not** a separate cache slot: the analysis
always runs over the whole database, and a scoped view is derived on read by
filtering that bundle (`schema/graph_scope.py::scope_bundle_to_graph`, a
membership-tag filter or one graph-metadata read). Binding a graph therefore
never triggers a second analysis — matching `arango-cypher-py`'s
`read_cached_mapping`. (Before 2026-10-08 each scope was analyzed separately:
`IAM_DEMO` on prod.demo took 11.6 min cold.)

Refresh policy uses the analyzer's two cheap fingerprints:

- `fingerprint_physical_shape(db)` — SHA-256 of collection list +
  doc/edge kind + index digests. **Fires when topology changes.**
- `fingerprint_physical_counts(db)` — shape fingerprint + per-collection
  `count()`. **Fires when row volume drifts** (used by `/schema/status`).

Neither covers views, whose fields and analyzers a mapping records (§6.9.5). In
a database that has a view, both are combined with `search_fingerprint(db)`: the
views' links, the inverted indexes behind `search-alias` views, and the
database's own analyzers. An index replaced by one that differs only in
`geoJson` or in its vector `params` is not noticed (arango-schema-analyzer #45).

Both are taken just before each analysis and stored with the bundle (L1 entry
and L2 document). When the TTL runs out, the background warm **checks
instead of re-analyzing** (`routes/schema.py::_revalidate_or_rebuild`, the
slow path of `arango-cypher-py`'s `get_mapping`), comparing the stored pair
with the live one (`fingerprint.py::classify_live_drift`):

| Live vs stored | Action | Cost |
| --- | --- | --- |
| Both match | Keep the bundle; restart its TTL; re-stamp the stored copy (no bundle rewrite) | Two fingerprint walks |
| Counts differ, shape matches | Keep the mapping; recount `metadata.statistics` (`acquire.py::refresh_statistics` → the analyzer's `compute_statistics`) and store | Fingerprints + one count per collection |
| Shape differs — or no stored fingerprints, or an outdated `producer` | Full re-analysis | Minutes on a large database |

The stale bundle is served throughout. A "Refresh schema" (`force`) always
re-analyzes — one requested while a check is running is queued behind it
(`schema_warm.request_rebuild`), never answered by a check that found nothing.

`/schema/status` reports the same comparison without acting on it. (Before
2026-10-13 it compared the live fingerprints with a hash of the *bundle* —
`fingerprint.py::compute_bundle_fingerprint`, a different hash domain — so
with the analyzer installed it reported `shape_changed` for every cached
schema.)

**Service collections are invisible to analysis.** The two transpilers keep
their own state in the databases they analyze: the schema caches
`arango_sparql_schema_cache` / `arango_cypher_schema_cache`
(`schema/cache.py::SCHEMA_CACHE_COLLECTIONS`) and the mined examples
`arango_sparql_examples` / `arango_cypher_examples` (§7.7,
`query_mining/store.py::example_collections`) — together
`acquire.py::service_collections`. None is a system collection (no leading
`_`), and the analyzer cannot be told to skip a collection, so before
2026-10-13 each became a class in the other service's schema — with
statistics, OWL, and an invented `SchemaCache` shard family. Every acquisition
tier now enumerates collections through `acquire.py::hide_service_collections`,
and both live fingerprints pass the same set as `exclude_collections`, so a
cache or examples write never marks a cache stale (`tests/integration/test_schema_live.py`).

#### 6.3.4 Required-analyzer guard at startup

Mirrors `arango-cypher-py`. `arango_sparql/service/app.py` calls
`_require_analyzer_unless_opted_out()` at import time. Two env vars
govern this — they are deliberately split because they answer two
different questions:

| Env var | Default | Question it answers | Failure mode when violated |
| --- | --- | --- | --- |
| `SCHEMA_ANALYZER_REQUIRED` (Appendix A.5) | `true` | "Must the analyzer be importable for the service to boot at all?" | Startup refuses (`AnalyzerStartupGuardError`) |
| `ARANGO_SPARQL_ALLOW_HEURISTIC` (Appendix A.2) | `true` (forced `false` in `PUBLIC_MODE`) | "When the analyzer is not installed, may the heuristic detector stand in for it?" | `503` from every route that needs a schema; see *As built* |

**As built.** The heuristic detector stands in only when the analyzer is **not
installed** (or a caller asks for `strategy=heuristic`). An analyzer that is
installed and fails does not fall back: its error reaches the next request
(§6.3.5).

| `SCHEMA_ANALYZER_REQUIRED` | `ARANGO_SPARQL_ALLOW_HEURISTIC` | Boot without the analyzer | `/schema/force-reacquire` |
| --- | --- | --- | --- |
| `true` | `true` (default) | refused | runs the analyzer |
| `true` | `false`, or `PUBLIC_MODE` | refused | runs the analyzer |
| `false` | `true` | boots; mappings are heuristic, with `W_SCHEMA_HEURISTIC_FALLBACK` | runs what is installed |
| `false` | `false`, or `PUBLIC_MODE` | boots | always `503 E_SCHEMA_UNAVAILABLE` |

Every route that acquires a schema obeys `ARANGO_SPARQL_ALLOW_HEURISTIC=false`
(`routes/schema.py::_no_analysis_allowed`, asserted by
`tests/test_service_schema_routes.py`). When the heuristic is not allowed:

* **Without the analyzer nothing builds a schema.** The `/schema/*` routes that
  need one answer `503 E_ANALYZER_NOT_INSTALLED` at once, and `/sparql` answers
  `503 E_SCHEMA_UNAVAILABLE`. The routes that take an ontology in the request
  (`/translate`, `/execute`, the NL routes) go on with that ontology alone, as
  they do whenever no schema is available.
* **`strategy=heuristic` is refused** (`403 E_SCHEMA_STRATEGY_REFUSED`), with the
  analyzer installed too: its result would be cached for every session on the
  database.
* **A stored heuristic mapping is not served.** It is analyzed again, or refused
  as above without the analyzer. A stored analyzer mapping is still served, also
  past its lifetime when nothing can refresh it.

With the analyzer missing, `strategy=analyzer` is a `503 E_ANALYZER_NOT_INSTALLED`
whatever this setting says. The library and the CLI do not read it.

The defaults are deliberate: a deployment without the analyzer is a conscious
operator decision, not a silent one.

The guard gates the **service** only. Importing the library
(`arango_sparql.api`, `arango_sparql.translate`, `arango_sparql.nl2sparql`)
never imports `arango_sparql.service`, so it never runs the guard, and an
`[nl]` install without `[analyzer]` can use `NlPipeline` and `nl_to_sparql`.
`arango_sparql.nl2sparql` re-exports the service's Pydantic contract models
(`NlTranslateRequest` and the rest) lazily, resolving them on first use, and
leaves them out of `__all__` so a star import is safe as well
(`tests/nl2sparql/test_import_without_analyzer.py`, issue #66). Importing the
library likewise skips the service's logging setup (`configure_observability`):
a library caller's own logging configuration decides where `arango_sparql` log
records go. Before #66 any `nl2sparql` import installed the service's handler
and set the `arango_sparql` logger to INFO.

#### 6.3.5 Request path never blocks on analysis (catalog model)

Module: `arango_sparql/service/schema_warm.py` — ported from
`arango-cypher-py`'s `catalog/warm.py` (commits 2570086 / 4e48943).

Analysis is minutes on a large database, so no request waits for it. Every
interactive schema read goes through `routes/schema.py::_read_or_warm`:

| Cache state | Response | Background work |
| --- | --- | --- |
| Fresh entry (in memory, or the stored copy after a restart) | `status: "ready"`, the (scoped) schema | none |
| Expired entry (past the TTL) | `status: "ready"`, the stale schema, `warming: true` | one drift check (§6.3.3) — re-analysis only if the structure changed |
| Entry built by other code (a previous release's stored copy) | `status: "ready"`, that schema, `warming: true` | one re-analysis |
| No entry (none in memory, none stored — §6.3.3) | `status: "pending"`, empty payload, `SCHEMA_PENDING` info note | one analysis |
| `force=true` ("Refresh schema") | `status: "ready"`, the current schema, `warming: true` (or `pending` if none) | one re-analysis |

* Warms are **deduped per database** (one analysis serves every scope) and run
  on a daemon thread with the session's authenticated handle.
* A failed background analysis is **re-raised once** to the next request,
  through the route's normal error mapping (e.g. 422 `E_*`), and the request
  after that retries — a client never polls a dead warm forever.
* Applies to `GET /schema/introspect`, `/schema/owl`, `/schema/statistics`
  (all carry `status` + `warming`), the optional schema enrichment of
  `/translate` / `/execute` (a miss means "no enrichment", never a wait), and
  the SPARQL Protocol endpoint (§5.2: a miss is `503 E_SCHEMA_UNAVAILABLE` +
  `Retry-After: 30`).
* `strategy=heuristic` is fast and stays synchronous; `POST
  /schema/force-reacquire` stays the explicit synchronous slow path.
* The UI waits with `schemaIntrospectUntilReady` (2 s → 10 s backoff, up to
  20 min; latest request wins) and shows "Analyzing schema…" meanwhile.

Not ported from cypher: the out-of-band **sidecar** (`configs/catalog.yml` +
`scripts/catalog_sync.py`) that pre-warms registered databases — a BYOC
deployment runs no second process, so the on-demand warm above is what
applies. The persistent tier (§6.3.3) covers what the sidecar is for after
the first analysis: a redeploy serves the stored schema at once. Only a
database never analyzed before still waits for its first analysis.

### 6.4 Schema HTTP surface

Mirrors the sister project's `arango_cypher.service.routes.schema` and
`arango_cypher.service.routes.owl`. Live in
`arango_sparql/service/routes/{schema,mapping}.py`.

| Method | Path | Request | Response | Notes |
| --- | --- | --- | --- | --- |
| `GET` | `/schema/introspect` | query: `?force=<bool>`, `?strategy=<auto|analyzer|heuristic>`, `?include_owl=<bool>` | `status`, `warming`, `MappingBundle` JSON, `warnings`, `source`, `cache_hit`, `elapsed_ms` + summary block + `editor_vocab` and `editor_vocab_v2` (editor vocabulary, §10.2.1) | Live acquisition; respects cache unless `force=true`. Both are `null` while pending or when the bundle's ontology names no default `:` namespace (a heuristic bundle carries no OWL); the workbench rebases its `base` onto the ontology it sends with NL requests, which the NL route reads first (§7.2) |
| `GET` | `/schema/properties` | query: `?collection=` (required), `?sample_size=` | `{collection, sample_size, properties: {<attr>: {field, type, required, sample}}}` | One collection's inferred property catalog (samples `sample_size` docs: 100 by default, at most 1000). `sample` is a stored value, left out under a control plane (§8.7) |
| `GET` | `/schema/owl` | query: `?force=<bool>`, `?strategy=` | `{classes, properties, turtle, source, warnings, elapsed_ms, status, warming}` | The schema as OWL |
| `GET`, `POST` | `/schema/summary` | body: `{mapping}` or `{ontology_ttl}` (no DB access) | conceptual summary | Used by the UI when it already has a mapping in hand |
| `GET` | `/schema/statistics` | — | `{statistics, available, last_acquired_at, status, warming}` | Cardinality, in/out degree, selectivity per relationship |
| `GET` | `/schema/status` | — | `{status, unchanged, needs_full_rebuild, current, cached, last_acquired_at}` | Schema-drift report; cheap. Live vs stored live fingerprints (§6.3.3); `status ∈ {unchanged, stats_only, shape_changed, no_cache}` |
| `POST` | `/schema/invalidate-cache` | — | `{invalidated, db_name, persistent_dropped}` | Drops the connected DB's entry from both tiers; `persistent_dropped` reports the stored document (§6.3.3) |
| `POST` | `/schema/force-reacquire` | — | fresh `MappingBundle` | Re-runs analyzer; `503` when no acquisition path is allowed — see §6.3.4 |
| `POST` | `/mapping/import-owl` | body: Turtle, RDF/XML, JSON-LD or N-Triples, or JSON `{turtle, source_notes}` | `{accepted, mapping, triple_count, warnings, source, elapsed_ms}` | Parses the ontology and returns the mapping. Stores nothing: the client sends the mapping with later requests |
| `POST` | `/mapping/export-owl` | body: `{mapping}` or `{ontology_ttl}` (422 `E_OWL_EXPORT_EMPTY` with neither) | JSON `{turtle, mime_type, triple_count, elapsed_ms}`; with an RDF `Accept`, the document itself | Renders that mapping as OWL. `Accept` picks Turtle, RDF/XML, JSON-LD or N-Triples |

Auth model: every route except `/schema/summary` requires a session
(`X-Arango-Session` or `Authorization: Bearer …`). All routes except
`/schema/status` are subject to the compute rate-limit bucket.

### 6.5 Multi-tenancy and sharding from analyzer metadata

The analyzer surfaces three blocks the SPARQL planner respects.

#### 6.5.1 `metadata.tenantScope` — per-entity tenant filter

When present on an entity, every AQL emit for that entity adds
`FILTER doc.<tenantField> == @<tenantBind>`. The bind value is sourced
from the session's `X-Tenant-Id` header (fall back to the env-default
`ARANGO_SPARQL_DEFAULT_TENANT` in dev). Every route that translates, the
plain-English ones included, takes it from `resolve_tenant_id`
(`arango_sparql/service/tenant.py`). Under a governance control plane it is the
deployment's own tenant, and a header naming another is refused (§8.7).
Otherwise the header is the caller's word: it narrows what a session's own
database login can already read. The exception is `/sparql` with no session and
`ARANGO_SPARQL_PUBLIC_MODE` off, which reads with the server's login (§5.2): a
development convenience, not for a database that holds several tenants. The filter is **emitted by the translator**, not by user
input — there is no SPARQL syntax that suppresses it (this is the
mitigation for §8.6 T12).

**A declared tenant field, and one an analysis inferred** (#335). `phys:tenantField` in an
ontology, or a flat `tenantField` on a mapping entity, is *declared*: a query on that class
with no tenant is refused (422 `E_TRANSLATE_CROSS_TENANT_JOIN`). The analyzer's nested `tenantScope`
block is *inferred*, from the names of classes and fields, so it never refuses a query:

- With a tenant (`X-Tenant-Id`, or `ARANGO_SPARQL_DEFAULT_TENANT`), the class is held to it
  as if the field were declared, on every route.
- With none, the class is read unfiltered, with the advisory `W_SCHEMA_TENANT_NOT_FILTERED`.
  The caller's own database login still decides what can be read.
- A class the analyzer links to a tenant but gives no field, or whose tenant is nested in an
  object, is read unfiltered. So is a class covering documents that keep their tenant
  differently. The advisory says so when the request names a tenant.

A class is matched by its collection and label, not its name, so another class on the same
collection is held to the tenant too, and the filter tests the stored attribute, not the
analyzer's property name. An ontology that declares any `phys:tenantField` has said which
classes are scoped; nothing is inferred beside it. The tenant's own class (`tenant_root`) is
not filtered. Under a control plane nothing is inferred: only a project's mapping names
tenant fields (§8.7). (`translate/tenant_inference.py`; the analyzer's OWL export leaves the
block out, arango-schema-analyzer#132, so it is read from the mapping.)

**Concrete example.** With this minimal mapping:

```turtle
:Person a owl:Class ;
    phys:collectionName "Person" ;
    phys:typeField "type" ;
    phys:typeValue "person" ;
    phys:tenantField "org_id" ;
    phys:tenantEntity "Org" .
```

…the SPARQL:

```sparql
SELECT ?name WHERE { ?p a :Person ; :name ?name . }
```

…translates to AQL where the tenant predicate is bound, never
interpolated:

```aql
FOR doc1 IN @@c1_Person
FILTER (doc1.type == @_p1_type || @_p1_type IN doc1.type)
FILTER doc1.org_id == @_p2_tenant
FILTER doc1.name != null
RETURN { name: doc1.name }
```

…with bind variables:

```json
{
  "@c1_Person": "Person",
  "_p1_type": "person",
  "_p2_tenant": "<resolved from X-Tenant-Id>"
}
```

**Documents a walk reaches are scoped too** (issue #118). An edge's far
vertex, the source of a backward walk, a document read from the default
collection (a subject no class places), a described constant (§6.1), and the endpoints of a
relationship node read on its own (D8, `DOCUMENT(k._from)` /
`DOCUMENT(k._to)`) are not opened by their class, so no class applies its
filter there. Each such document gets one test per tenant field, keyed by
the collection in its `_id` (and, in a shared collection, its label: the
labels scoped in that collection, looked up with `TRANSLATE(coll,
@labels_by_collection, [])`, so a non-tenant class reusing a label value in
another collection is not held to the tenant): a document of a
tenant-scoped class must carry the tenant, any other passes —
`FILTER (FIRST(SPLIT(NOT_NULL(v._id, @e), @s)) IN @tenant_colls ? v.tenant
== @tenant_id : true)`. (A per-class `(!in_class || tenant)` AND over the
hops of a `:p+` path made ArangoDB's planner run out of memory.) Without a
tenant context, documents of tenant-scoped classes are not visible to a
walk (`? false : true`), as opening such a class is refused. Classes under
several tenant roots (`phys:tenantEntity`) cannot be scoped by one tenant,
so a walk is refused in such a mapping. A mapping with no tenant-scoped
class emits nothing. The triples table of an RPT class has no tenant
column, so any read of a table a tenant-scoped RPT class uses is refused,
whichever class it reads through: a type pattern, an untyped subject
routed to a pure triple store, the cross-subject OPTIONAL, a read of every
store in a mixed mapping (#191).

**A read of several classes holds each document to its own class's
field** (#218). One read can cover several classes: a property whose
`rdfs:domain` names several, an LPG collection whose labels are different
classes, a supertype (`phys:mappingStyle "UNION"`), a mixed-store routed
read, a reverse walk into a domain, the copies of one IRI. The root of
every class the read names is committed, so classes under two roots are
refused as below.
Classes that keep the tenant in one field (whatever their roots) keep the
one indexable `FILTER doc.<tenantField> == @tenant_id`. Otherwise:

- where the read tests each document's class (its collection scan carries
  the class test), each document is tested by its class:
  `FILTER (!(<doc is a Person>) || doc.org == @tenant_id) && (!(<doc is a
  Doc>) || doc.ws == @tenant_id)`, membership being the class's label and,
  when the classes span collections, `IS_SAME_COLLECTION`. A document of a
  listed class with no tenant field passes;
- where it does not (a copy of an IRI looked up by `_uri`), the document
  may belong to a class the read does not name, so it is also tested
  against every tenant-scoped class stored in its collection, by label and
  collection: on that class's field when the class is under the query's
  tenant root (or the mapping has one root), and as not visible when it is
  under another root (the same tenant id under another root is another
  tenant) or there is no tenant context. When one field holds every scoped
  class there, listed or not, and none is hidden, the plain FILTER on that
  field applies; a class under a root it lets through before the query has
  committed one is recorded, and committing another root afterwards is
  refused (`TenantCommitment.admitted`). A query that never commits a root
  (every class it names has no `phys:tenantEntity`) sees, on that field,
  the documents carrying its tenant id under whichever single root holds
  them, as on `main` (two roots are refused, below): a tenant id is then
  not placed under any root. A property whose domain is
  under a root (`:x :pn ?z` with `rdfs:domain :Project`) read on an already
  bound subject does not commit that root. Documents of two roots admitted
  by one query are refused. Because a UNION translates its arms twice
  (once to collect their variables), an arm order that admits a root
  before another arm commits a different one is refused, while the
  opposite order answers. Otherwise "the query's root" is the root committed when
  the copies are read: on a mapping with several roots, a copy read
  translated before the query names a class under a root is refused, since
  the tenant id cannot yet be placed under a root (hiding those copies
  dropped rows depending on pattern order). The order is the translator's,
  not the text's: a sub-select or a type pattern on the same subject
  written first commits the root, and a UNION arm, EXISTS, MINUS or VALUES
  may not. Those classes commit no root, and classes in other collections
  do not matter. The dedup probe of a supertype read carries its class
  test, so a type-only read (`?s a :Agent`, ASK, COUNT) is not affected. A vertex a reverse walk
  reaches is held by the walked-document test above, and the domain
  classes' roots are committed.

Two classes in one collection with no type field to tell their documents
apart cannot be scoped differently, and such a read is refused. A document
carrying the labels of two scoped classes is held to the classes the read
tests it against: both in a read of both, one in a type pattern of one
class (`?s a :Person`), every one in a walk. Before #218 the first class's
field filtered every document (dropping the other classes' rows, and
passing a document whose other field held the tenant), the copy and
edge-range reads applied every field to every document, a supertype
spanning collections or a reverse walk into classes scoped differently was
refused, and only the first class's root was committed. Implemented in
`translate/tenant_scope.py::enforce_classes_tenant_scope` (`class_tested`,
`_unlisted_placeholder`),
called by every read of several classes (`visitor.py`, `mixed_store.py`,
`copies.py`); tested in `tests/translate/test_tenant_per_class.py` and live
in `tests/integration/test_tenant_per_class_live.py`.

**Cross-tenant joins are forbidden.** When two BGP triples touch two
entities that have different `tenantEntity` values, the translator
raises `E_TRANSLATE_CROSS_TENANT_JOIN` (HTTP 422) rather than emit a
join that could broadcast across tenant boundaries. A query commits to
one tenant root wherever its classes sit: in a UNION arm, an OPTIONAL, a
MINUS, a FILTER EXISTS / NOT EXISTS or a sub-select, before or after the
pattern on the other root, and two roots in one query are refused even
when nothing joins them (`{ ?d a :Doc } UNION { ?p a :Person }`), since
one tenant value cannot scope both (#211). The commitment is shared by
every nested scope (`translate/binding_state.py::BindingState.share_query_state`;
`tests/translate/test_tenant_commitment.py`, and live in
`tests/integration/test_tenant_commitment_live.py`).

#### 6.5.2 `metadata.multitenancy` — database-wide tenant model

Names the tenant root entity / discriminator strategy. `/schema/introspect`
passes it through in the mapping's `metadata`, and it is part of the shape
fingerprint. **Not built:** the UI affordances below (the `TenantSelector`
component exists but is not mounted). Three strategies:

| Strategy | Discriminator | UI affordance |
| --- | --- | --- |
| `field` | A column on each entity (the common case above) | Tenant selector dropdown sourced from a `tenants` collection |
| `database` | One ArangoDB DB per tenant | Tenant selector swaps `ARANGO_DB` per session |
| `none` | Single-tenant deployment | UI hides the tenant selector entirely |

#### 6.5.3 `physicalMapping.shardFamilies` — cross-shard broadcast hint

When present, AQL emit for a cross-shard query inserts a `WITH @@coll1,
@@coll2, ...` clause so the optimiser can plan the broadcast. This *is*
relevant for SPARQL because RPT-style queries against `_triples` often
need to scan multiple shard family members.

**Concrete example.** With this mapping fragment:

```json
{
  "physicalMapping": {
    "entities": {
      "Triples": {
        "style": "RPT",
        "triplesCollection": "_triples_us",
        "subjectColumn": "subject_uri",
        "predicateColumn": "predicate",
        "objectUriColumn": "object_uri",
        "objectValueColumn": "object_value"
      }
    },
    "shardFamilies": [
      ["_triples_us", "_triples_eu", "_triples_apac"]
    ]
  }
}
```

…the SPARQL:

```sparql
SELECT ?o WHERE { <urn:thing> :hasValue ?o . }
```

…emits AQL with a `WITH` clause (so the cluster optimiser can plan the
broadcast at parse time, not at execution):

```aql
WITH @@c1__triples_apac, @@c2__triples_eu, @@c3__triples_us
FOR doc1 IN UNION_DISTINCT(
  (FOR doc2 IN @@c1__triples_apac RETURN doc2),
  (FOR doc3 IN @@c2__triples_eu RETURN doc3),
  (FOR doc4 IN @@c3__triples_us RETURN doc4)
)
FILTER doc1.predicate == @_p1_pred
FILTER doc1.subject_uri == @_p2_uri
RETURN { o: NOT_NULL(doc1.object_uri, doc1.object_value) }
```

…with bind variables:

```json
{
  "@c1__triples_apac": "_triples_apac",
  "@c2__triples_eu": "_triples_eu",
  "@c3__triples_us": "_triples_us",
  "_p1_pred": "https://example.com/hasValue",
  "_p2_uri": "urn:thing"
}
```

When the analyzer reports `shardFamilies` is empty (or absent), the
translator emits the single-collection form without `WITH` and without
`UNION_DISTINCT`. This avoids the cross-shard cost on single-shard
deployments.

**A walk names every collection it may reach** (#307). A cluster refuses
a traversal that reaches a vertex collection the query did not declare
(ERR 1521), so every query that walks an edge starts with one `WITH`
naming the collections at the end it walks to: the `rdfs:range` classes
going `OUTBOUND`, the `rdfs:domain` classes going `INBOUND`, each with
every transitive `rdfs:subClassOf` descendant, a `UNION` class expanded
to its members and a shard family to all of its collections. An end the
mapping leaves open names every mapped collection. ArangoDB refuses a
`WITH` that names a missing collection (ERR 1203) on a single server
and a cluster alike, so **every class the ontology declares must have its
collection, even an empty one** — a class with no `phys:collectionName`
counts too, under its local name (`W_SCHEMA_DEFAULT_COLLECTION`).
Ontologies the schema analyzer exports meet this, as it declares only
the collections it read.

**A relationship with nothing stored behind it is refused** (#321). A
mapping bundle (a CSI document, for one) may declare a relationship in its
conceptual schema that its physical mapping does not map. A triple over it
raises `SchemaResolutionError` naming the relationship, wherever in the query
it is read. It is not read as an attribute of that name, which no document
holds. When an entity also declares a property of that name, the name is that
property. `?s ?p ?o` and a negated property set, which read what documents
hold, are unaffected.

### 6.6 Supported physical schema shapes — status table

| Shape | Status | Acceptance test |
| --- | --- | --- |
| **PG `COLLECTION`** — one OWL class ↔ one ArangoDB collection; datatype properties as top-level attributes | ✅ shipped | `tests/translate/bgp_select.yml` (every case but the `hybrid_collection_emits_type_filter` row) |
| **LPG `LABEL`** — multi-class collection with `phys:typeField`/`phys:typeValue` discriminator | ✅ shipped | `tests/translate/bgp_select.yml :: hybrid_collection_emits_type_filter` |
| **Nested property paths** (issue #72) — `phys:attributePath` / CSI `path` reads a value inside a nested object, with an existence check on the same path; `phys:attributeName` / CSI `field` stays one literal name. Required, OPTIONAL, constant-object and join triples; `?s ?p ?o` and negated paths refuse while any property is nested (§6.2) | ✅ shipped | `tests/translate/nested_paths.yml` + `tests/translate/test_translate_nested_paths_goldens.py`; `tests/translate/test_nested_field_paths.py` (mapping validation, refusals); **binding parity** vs pyoxigraph live on ArangoDB in `tests/integration/test_nested_field_paths_live.py` (both shapes, both on one document, list / string / empty object where the object should be) |
| **PG `DEDICATED_COLLECTION` edges** — OWL `ObjectProperty` resolves to a `phys:edgeCollectionName`; SPARQL traversal lowers to `FOR v, e IN OUTBOUND <s> @@edgeColl`, binding the target vertex's `_uri` to the SPARQL object (so a follow-up `?o a :Person` / `?o :name ?n` joins on `_uri` automatically). Implemented in `edges.py::emit_edge_triple` (BGP) and `visit_LeftJoin` (OPTIONAL: the block's matches are a correlated subquery the outer query iterates, padded with one `null` row, so every matching edge is its own solution — `_emit_optional_rows`; it followed the first edge only until issue #48). An OPTIONAL body evaluated as a sub-query shares with the outer pattern only the variables it binds itself (SPARQL 1.1 §18.5): a BIND, a nested group's FILTER or a sub-select in it does not read a variable only the outer pattern binds; its top-level FILTER, the left join's condition, does (#125). The scoping rule holds on every mapping; see the **`OPTIONAL` group scope** row (#194). | ✅ shipped | `tests/translate/edge_traversal.yml` + `tests/translate/test_translate_edge_traversal_goldens.py`; **binding parity** vs pyoxigraph in `tests/cross/test_edge_traversal_cross.py` (`pg_dedicated_edge` arm; OPTIONAL over a multi-edge subject in `OPTIONAL_CASES`) and live on ArangoDB in `tests/integration/test_optional_edges_live.py` |
| **LPG `GENERIC_WITH_TYPE` edges** — typed-edge traversal with discriminator FILTER (`FILTER e.<typeField> == @<typeValue>`) so multiple relationship types sharing one edge collection stay separated | ✅ shipped | `tests/translate/edge_traversal.yml` (DEDICATED + GENERIC arms exercised in both BGP and OPTIONAL); **binding parity** vs pyoxigraph in `tests/cross/test_edge_traversal_cross.py` (`lpg_generic_edge` arm) |
| **`OPTIONAL` group scope** (every mapping; #125, #194) — a group is evaluated on its own and then joined with the solutions around it by compatibility (SPARQL 1.1 §18.5, §18.3: either side unbound, or equal). In an OPTIONAL body a BIND, a nested group's FILTER or a sub-select does not read a variable only the outer pattern binds; the body's top-level FILTER, the left join's condition, does (#125). The same holds for a FILTER in any group translated after the pattern around it — a nested group, a UNION arm, a MINUS's right side: it reads only the variables its own group binds; EXISTS-substituted variables and active GRAPH variables stay visible (#107; `optional_subquery.py::group_filter_scope`). A variable the patterns around a group bind, which the group's required side does not bind in every solution and an OPTIONAL in the group does, is the group's own (#194; `optional_subquery.py::group_scoped_variables`). In `?s :knows ?x OPTIONAL { ?s :name ?n OPTIONAL { ?x :email ?m } }` the group finds `?x` through `?x :email ?m` alone, and a contact with no email gets no `?n`. That OPTIONAL's matches are those compatible with the row's value, read by an index lookup where it binds the variable in every solution. When there are none, a second subquery, the OPTIONAL with the variable free, says whether the group still has solutions of its own: then none is compatible and the row is dropped (inside an enclosing OPTIONAL's body, that body pads); otherwise the row pads. A later OPTIONAL in the same group tests against the value the group gave the variable (`?s :name ?n OPTIONAL { ?s :likes ?x } OPTIONAL { ?x :email ?m }`; `group_own_value`). A MINUS's right side is evaluated the same way, except where the probe's inline conditional add applies (every subject a document the probe opened), and the variable enters the probe's disjoint-domain guard (§8.3.4). An EXISTS substitutes the outer row into its pattern (§18.6). **Refused** (`E_SPARQL_UNSUPPORTED`): such a variable that the group's required side binds in only some solutions through something else, whose value for it is not tracked. That is a UNION arm; a VALUES column with an `UNDEF` cell (`OPTIONAL { ?s :name ?n VALUES ?x { :b UNDEF } OPTIONAL { ?x :email ?m } }`); a sub-select column its own pattern can leave unbound (`{ SELECT ?s ?x WHERE { ?s :name ?nn OPTIONAL { ?s :likes ?x } } }`); or inside MINUS an OPTIONAL the probe lowered inline (on documents, `?s :knows ?x MINUS { ?s :name ?n OPTIONAL { ?s :likes ?x } OPTIONAL { ?x :email ?m } }`). Before the review of #197, VALUES columns and sub-select columns counted as always bound and those queries bound `?n` silently (also on main). A VALUES column every row binds, and a sub-select column its pattern always binds, are substituted as before (`certain_variables`); so is a sub-select column that is a constant or a plain copy of such a variable (`SELECT ?s (?k AS ?x)`, or a trailing `BIND(?k AS ?x)`). A BIND in the group itself is never substituted, even a plain copy: the group computes its own `?x` and later OPTIONALs and the padding test that value (`?s :knows ?x OPTIONAL { ?s :name ?n OPTIONAL { ?s :likes ?k BIND(?k AS ?x) } }`; before the review of #213 the BIND target counted as always bound, and a row kept `?n` for a contact the group's `?k` did not match). Also **refused** since that review: a sub-select column computed by an expression that can raise an error (`(IF(?k = :c, ?k, 1/0) AS ?x)`, answered wrongly before) or by an aggregate (`(MIN(?k) AS ?x) … GROUP BY ?s`, which can be unbound and was answered right only by chance), and a BIND in the group that a later OPTIONAL of the group reads (`OPTIONAL { ?s :likes ?k BIND(?k AS ?x) OPTIONAL { ?x :email ?m } }`, an `AqlEmitError` before). A SELECT alias or BIND that renames a plain variable onto one already in scope is refused (§18.2.1; #145); a variable an EXISTS substitutes, or one an enclosing OPTIONAL's group binds on its own, is not in scope there. **Cost:** two subqueries per row where there was one; the second does not depend on the row's value. Measured on PG edges and a triples table with 6,000 people (`?s :knows ?x OPTIONAL { … OPTIONAL { ?x :email ?m } }`, and the form with an earlier `:likes` OPTIONAL): 0.08–0.18 s, against 0.07–0.10 s on main for the shape main answered (wrongly) and a refusal for the other. Before #194 the nested OPTIONAL read the outer `?x` and bound `?n` for a contact with no email. | ✅ shipped | vs pyoxigraph on RPT, PG and LPG in `tests/cross/test_nested_optional_scope_cross.py` (the review's `:g` cases, the refusals, and the MINUS guard, which goes red when the guard is removed); live on ArangoDB in `tests/integration/test_nested_optional_scope_live.py`; RPT MINUS re-binds in `tests/cross/test_optional_crosssubject_cross.py`; a FILTER in a nested group, a UNION arm or a MINUS's right side (#107) on the AQL interpreter in `tests/translate/test_group_filter_scope.py` and vs pyoxigraph on RPT, PG and LPG in `tests/cross/test_group_filter_scope_cross.py`; the #145 rename refusals in `tests/translate/test_translate_aggregate_goldens.py` |
| **RPT (`_triples` triple-store)** — read subject/predicate/object rows, `NOT_NULL(object_uri, object_value)` for objects (object properties read the `object_uri` column in the same triples table — no separate edge traversal), `STARTS_WITH(_, "_:")` heuristic for blank nodes. An OPTIONAL on a triples-table subject reads the table through a correlated subquery (§6.3.2; it bound nothing until the review of #189). SPARQL's compatible join (§18.3, see the compatible-join row) holds on the triples table too: a subject an earlier OPTIONAL can leave unbound joins every row of a following triple, type pattern or OPTIONAL, and then takes that row's subject (`(x == null || t.subject_uri == x)`, then `NOT_NULL(x, t.subject_uri)`); an EXISTS or MINUS probe leaves such a variable free (MINUS then removes the row only when another shared variable is bound on both sides, §8.3.4; see the compatible-join row). A MINUS / EXISTS probe keeps the outer query's triples-table subjects, so on a mapping that also has documents its triples on them read the table instead of the default `Document` collection (ERR 1203). Both fixed in #190 | ✅ shipped | `tests/translate/rpt.yml` (type patterns + datatype/object property reads); cross-model binding parity in `tests/cross/test_multimodel_cross.py` (RPT arm + cross-class joins); OPTIONAL in `tests/cross/test_optional_crosssubject_cross.py` and live in `tests/integration/test_optional_triples_live.py`; probes on a mixed mapping live in `tests/integration/test_rpt_probe_hybrid_live.py` |
| **Compatible join for unbound variables** (SPARQL 1.1 §18.3) — a variable that an earlier part of the query can leave unbound (an OPTIONAL that did not match, a VALUES `UNDEF` cell, a UNION arm that does not bind it, a sub-select column) is compatible with any value. When a later triple, type pattern, OPTIONAL or EXISTS meets it, the row joins: where the variable is unbound it matches every candidate and takes the candidate's value, and where it is bound it must equal it. This holds on every mapping and in these positions: a document subject (PG collection, LPG label, a supertype read from several collections), an edge's target vertex, the document a reverse walk starts from, a document attribute (single- or multi-valued, one row per element read), a triples-table subject or object, two such variables in one EXISTS, an EXISTS in an OPTIONAL's FILTER, and an OPTIONAL that binds such a variable (it joins it instead of being refused as a re-bind). **Index use.** Where the join opens a collection scan, the scan is split into an index lookup on `_uri` / `_id` that runs only where the variable is bound and a scan that runs only where it is null (`FOR d IN UNION((FOR a IN C FILTER (x != null && <match>) RETURN a), (FOR a IN C FILTER x == null RETURN a))`, `AqlQueryBuilder.split_scan_on_value`); a single `(x == null || <match>)` FILTER hid the match from the optimizer and scanned the collection on every row (4,000 people: 0.07 s became 4.8 s; now 0.08 s). A single-valued attribute read from a plain collection scan is split the same way only for a variable a BIND computes in the same scope and that can be unbound only through its own expression (`BindingState.rarely_unbound`: an expression that can error where its AQL is null, or one reading a variable nothing in scope binds), so an index on the attribute is kept (review of #236: `?t :age ?b` with `?b` from `?a + 1` went from 0.19 s to 2.8 s with one FILTER). The split's bound arm tests the value for null before its `FOR`, so a null value never runs the attribute's index lookup on `attr == null`. An OPTIONAL, VALUES or sub-select value, or a copy of one, keeps the FILTER: split, its often-null rows each scanned the collection (9-170x slower at 12,000 people). The split is also skipped when the value reads the scanned document itself or a variable defined after its scan, when the scan is already pinned by an equality its index can serve (`_uri`, or a plain `FILTER doc.<field> == <value>` on a data field; the graph, tenant and type fields of `SchemaResolver.structural_fields` and any `OR` test do not count), or when the attribute fans out. Known costs: a BIND that errors on most rows still splits, and its null rows scan the collection (about 4 s where one FILTER takes 2.5 s at 12,000 people); and a pin the visitor emits after the split (another triple on the same subject, translated later) is not seen, so the bound arm may use the joined attribute's index instead of the pin's (0.2 s where main takes 0.01 s). A traversal vertex has no index to keep and is joined by that FILTER. A certainly-bound join is unchanged. **A computed variable** (a BIND target or a sub-select column) is unbound where its expression is an error (§18.5): one that can error where the emitted AQL shows it as null (`expression_errors.py::can_error`: not a constant, a plain variable, `BOUND`, `EXISTS`, a `COALESCE` ending in one of those, nor a function whose AQL is never null, such as `CONCAT`, `STR`, `IRI`, `UCASE`, `SUBSTR` or an XSD cast), or that reads a variable nothing in scope binds, is joined compatibly like any possibly-unbound variable, so `{ SELECT ?s (IF(?k = :c, ?k, 1/0) AS ?x) … } ?s :likes ?x` keeps the rows where it errors (#226; joined as bound they found no match). **MINUS** (§8.3.4): the shared variables are those the MINUS body binds (`optional_subquery.py::bound_variables`: its triples, BIND targets, VALUES columns and sub-select projections); a variable the body only reads, in a FILTER or inside a sub-select that does not project it, is outside every solution's domain and shares nothing. Until #216 MINUS counted every variable read by a triple or an expression, so a variable bound only by VALUES, a sub-select column or a BIND did not count, and one only a FILTER read did (#216, #208, #212, the first shape of #209; rpt and pg). A shared variable the outer row leaves unbound is outside its domain and matches any value in the probe, and the row is removed only when some shared variable is bound on both sides, which must hold per solution of the MINUS body. That is exact, and done, when a shared variable is bound on both sides in every solution, or when the body binds every shared variable in every solution (then the probe requires one the outer row binds). When neither holds (no anchor, and some shared variable is bound only in some solutions: a VALUES row with `UNDEF`, an aggregate that can be unbound, a UNION arm, an OPTIONAL, a BIND), whether a solution overlaps the row depends on which shared variables that solution binds. The body is then evaluated on its own, without the outer row, as §8.3.4 defines MINUS, returning per solution its value for each shared variable; the probe removes a row when some solution is compatible on every shared variable and binds one the row binds too (`minus_exists.py::_emit_apart_probe`). A body that reads nothing of the outer scope (the usual case; not inside `GRAPH`) is computed once per query, in a `LET` at the top of the whole query (`AqlQueryBuilder.let_root`), also when the MINUS sits in an OPTIONAL subquery, a UNION arm or a sub-select (#234: placed at the top of that scope it was rebuilt per outer row, `?s :name ?n OPTIONAL { ?s :knows ?k MINUS { … UNION … } }` took 5.9 s on 12,000 PG people against 0.7 s). A MINUS directly inside EXISTS reads the outer row and stays per row. A child builder's root LETs reach the query only when the child is absorbed, so a translation that is tried and discarded (a UNION arm's first pass, MINUS's conditional-add attempt) leaves none behind. With one shared variable the probe is a lookup in its sorted distinct non-null values (`outer NOT IN NOOPT(SORTED_UNIQUE(...))`; a row whose variable is unbound is never in them), with several a scan of the rows per outer row (known cost: two shared variables over 4,000 right-side rows took 12 s for 12,000 outer rows on PG; correct, where main was fast and wrong on this shape). MINUS, like every join, compares stored AQL values, not RDF terms; a pair whose equal values can be different terms (`30.0` and `30`, `"A"@en` and `"A"`, a string and an IRI) has its VALUES constant boxed, or is refused, before emission (the term-join row below, #233). Between #227 and that refusal, six such MINUS shapes came back wrong, which main had answered right only because it ignored VALUES and computed columns in MINUS. Joining the outer values in instead made a solution that binds no shared variable match every row (`MINUS { VALUES ?s { UNDEF :b } }` removed all of them in the first head of #227), and a shared variable the outer row leaves unbound match nothing (`?x :name ?n OPTIONAL { ?x :likes ?s } MINUS { ?s :knows ?k VALUES ?n { "G" UNDEF } }` kept g; wrong on main). The exception is an OPTIONAL in the body that re-binds every shared variable: the conditional-add probe already tests the overlap per solution and joins on the outer values (ADR-0002 Problem 2, W3C `negation/full-minuend`), so it is kept. Inside `FILTER EXISTS` / `NOT EXISTS` the variables the outer row binds are bound on both sides of a nested MINUS, as pyoxigraph and rdflib evaluate it (the ground truth here; §18.6 read literally substitutes them as constants, which puts them in neither side's domain): each is shared and bound in every solution of the right side, so `?s :name ?n FILTER NOT EXISTS { ?t :knows ?k MINUS { ?z :email ?w } }` keeps every row, and a body evaluated apart still reads them (main took that MINUS as a no-op; an earlier head of #227 read `?s` as unbound in it). "In every solution" is decided by one walker, `optional_subquery.py::certain_variables`, which the group-scoped OPTIONAL uses too; it sees into a sub-select, so a sub-select column its own pattern always binds counts (`MINUS { SELECT ?s ?x WHERE { ?s :knows ?x } }` removes a row whose `?x` is unbound when its `?s` knows anyone). Until the code-quality review of #196–#199, MINUS had its own walker that did not look inside a sub-select, and those rows were kept (rpt, pg). Before #193 the join compared the stored value with null and dropped the row silently on PG and LPG, in object position and in EXISTS (#100; the triples-table subject was fixed in #190). Implemented in `translate/unbound_join.py::join_maybe_unbound` and `emit_unbound_join` (the one place the triple emitters write the join; a VALUES or sub-select column, where either side can be null, keeps its two-sided form in `subselect.py::_bind_outer_scope`. Callers `bind_subject`, `bind_vertex_object`, `_object_document`, the multi-collection subject, attribute and triples-table objects, the triples-table type pattern and property subject, an attribute read from every copy of an IRI (`translate/copies.py`), `translate/optional_crosssubject.py` and the routed reads of `translate/mixed_store.py`), `translate/builder.py::split_scan_on_value`, `translate/minus_exists.py` (probe state and the overlap guard) and `translate/optional_subquery.py`. Known limits: a possibly-unbound variable joined into a supertype whose member documents are not interchangeable copies (`copies.copies_interchangeable`, e.g. an edge with no declared range reaches it) stays a value join, as before #193, since its unbound rows would repeat once per copy: those rows find nothing (#210). Refused rather than answered — a `BIND` inside an OPTIONAL to a variable the outer query can leave unbound; a variable predicate in an OPTIONAL on a document subject (ADR-0002 Option B); a property path in a triples-table cross-subject OPTIONAL; an object property mapped as an attribute (no `phys:edgeCollectionName`) inside an OPTIONAL. Answered wrongly, filed: an EXISTS in a nested group of an OPTIONAL body substitutes a bound outer variable the group does not see (#200); a FILTER or nested MINUS in a MINUS body reads the outer row's value of a variable the body does not bind (#209); a MINUS body that copies a variable with BIND next to a pattern that binds another shared variable (`MINUS { ?s :likes ?y BIND(?y AS ?x) }`) overwrites the outer value, until #222, which refuses such a re-bind, merges; a value joined into a supertype stored as non-interchangeable copies repeats per copy, and the unbound rows of such a join are dropped (#210); an OPTIONAL attribute or a backward walk on another copy of an IRI (#105). | ✅ shipped (#193) | **binding parity** vs pyoxigraph in `tests/cross/test_unbound_join_cross.py` (PG, LPG, RPT, attribute, supertype arms and the review-of-#196 scope cases), `tests/cross/test_routing_cross.py` (`edge_joins_an_unbound_optional_variable`, the #100 query), `tests/cross/test_bgp_select_cross.py` (`undef_subject_before_the_pattern`); live on ArangoDB in `tests/integration/test_unbound_join_live.py` and, for MINUS over a sub-select or VALUES, `tests/integration/test_nested_optional_scope_live.py` (`minus_subselect_*`, `minus_values_*`, `minus_filter_only_variable`); the MINUS shared set in `tests/translate/test_minus_shared_variables.py`; index use (an IndexNode, one full scan) in `tests/integration/test_unbound_join_index_live.py`; emission in `tests/translate/test_unbound_join_emission.py` |
| **Joins compare terms: answered, boxed, or refused** (SPARQL 1.1 §18.3, #233) — a join, OPTIONAL, MINUS, GRAPH variable or EXISTS substitution compares RDF terms: `30` (`xsd:integer`) and `30.0` (`xsd:decimal`) are different terms, `"A"@en` is not `"A"`, and the string `"http://ex.org/a"` is not the IRI `<http://ex.org/a>`. The emitted AQL compares values, which lose those differences, so before emission `translate/term_joins.py::check_term_joins` (called by `translate` and `translate_partition`) records, per variable, the kind of term each binder gives it, and, for a join whose equal AQL values can be different terms where one side is a VALUES cell (a federation seed included), a BIND, a sub-select expression column or an aggregate, either carries the VALUES constant boxed (**Boxed**, below) or refuses the join (`E_SPARQL_UNSUPPORTED`, naming the variable, both terms and #233). It returns the constants to box as a `TermPlan` (`translate/term_boxes.py`), which the visitor applies. **Kinds**: a stored IRI (a subject, an `owl:ObjectProperty` value, a predicate or graph variable; a path's ends are typed by its steps, so in `?v ^:age ?s` the subject `?v` is an age, and past a step that can match with no step a sequence ends where the step before it does; a path that can match with no step (`:p?`, `:p*`) binds two variable ends to any node of the graph, literals included (#243; **known limit**, decided 2026-12-02: an IRI joined to such an end, a seeded closure `VALUES ?s { :a } ?s :knows* ?o`, is answered although the emitter's node set holds literals by AQL value, so a declared string whose text is that IRI matches it, until #256; a number, date or language-tagged constant there is refused), and a variable end to the constant at its other end, which is checked against the rest of the same pattern and against any other such constant (`{ 2 :age? ?o . ?t :sc ?o }`); a constant end next to a step that can be empty meets whatever that end of the path can be and the other constant end (`?s (:sc/^:knows?) 2`, `2 :knows? 2.0`, and the path form of the #206 idiom `?s a/rdfs:subClassOf* :X`, refused with it), while next to a step that must match it is the triple-pattern constant left to value comparison); a class as the store reads it (`?c` in `?s a ?c`: a class IRI on a triples table, the raw type-field value such as `"Person"` on documents (#206), so nothing constant or computed is compared with it, and the class-hierarchy idiom `?c rdfs:subClassOf* :X . ?s a ?c` is refused until #206 makes `?s a ?c` bind class IRIs on documents: CK25 golds ck25-27 and ck25-35 are strict-xfail on it in `tests/nl2sparql/eval/test_gold_transpilable.py`, decided 2026-12-02); a stored literal of a declared range (an `owl:DatatypeProperty` value, of its `rdfs:range` when that is exactly one XSD datatype or `rdf:langString`, and of unknown term when it declares several, a non-XSD one such as `rdfs:Literal`, or a union; a date or time range means the value is stored as its lexical form); a stored value of no declared range (a datatype property with none, or a property the ontology does not declare), whose term is what the result serialisers render it as: an IRI when a string has the `scheme://` shape, a plain literal for another string, an `xsd:integer` for an integral number, since ArangoDB returns `30.0` as `30`, a `geo:geoJSONLiteral` for an object that is a GeoJSON geometry (§6.9.3; a declared geometry has its declared term) (`arango_sparql/iri_shape.py::looks_like_iri`, one rule for the serialisers and the check). A join on such a value is answered as `/execute` reports it (decided 2026-12-01); it can differ from the source RDF's term, which the database does not keep, and a declared range makes it exact; a variable predicate's or negated path's object can be any stored kind, including every declared datatype property's value; a constant, whose lexical form must be one its datatype admits (`"3_0"^^xsd:integer` or `" 30 "` is not 30, and `"300"^^xsd:byte` is out of range), and a decimal that is not the value of its nearest double (`2.50000000000000001`, which AQL holds as 2.5) is of unknown term; a computed value, typed only where the emitted AQL provably computes the SPARQL value: a copy of a variable, a constant (`-1` included), `COALESCE` of those, `MIN`, `MAX`, `SAMPLE` and a `GROUP BY` key (copies of the values aggregated; which value AQL's `MIN` / `MAX` pick among strings is #83), `COUNT` (an integer; what AQL's `COUNT(DISTINCT)` counts is #255), and `+` / `-` of one value of no declared range with integer constants (W3C `bind03`). **Known limit** (decided 2026-12-02): that sum is exact only below 2^53, since AQL adds in doubles, so an untyped integer beyond it (a 64-bit id) joins the wrong row after `+` or `-`; a declared integer's sum is refused. `IF` is typed when its condition cannot error (`BOUND`, `EXISTS`), or when its else-branch is an error and its condition `x = constant` with a pair AQL compares exactly (#226's erroring columns, `IF(?k = :c, ?k, 1/0)`): with `x` unbound AQL's `null == c` is false where SPARQL errors, and both take the erroring branch. A copy joins another value of its datatype only where AQL compares that datatype by value. A BIND inside EXISTS reads the outer row; a division by the constant zero on integers and decimals is an error, so no value; an operand that is an IRI or a non-numeric literal is a type error and gives no value. Everything else computed is of unknown term, because its AQL differs from SPARQL in a way a join exposes: other arithmetic, `SUM` and `AVG` (64-bit doubles: `4/2` is not the decimal 2.0, `2**53 + 1` is inexact, a double's INF is null, which joins every row), casts (`TO_NUMBER(null)` is 0), `GROUP_CONCAT`, other `IF`, comparisons, and string, date and type functions (an error is a value in AQL, and several builtins are emitted approximately, #255). Five reviews of #245 each found another such function, so the check stopped modelling them. A float constant, a double that is not finite or is `-0`, and an integer beyond int64 are of unknown term. **Answered**: IRI with IRI; a plain string, an integer or a boolean with a stored literal of that declared range; a constant of datatype D with a stored literal declared D, for D compared by value (string, integer, boolean, decimal, double, `xsd:anyURI`, or an unzoned `xsd:date` `YYYY-MM-DD`; the integer types derived from `xsd:integer` count as `xsd:integer`, as pyoxigraph joins `"30"^^xsd:int` with `30`, and `2.0` and `2.00` are one `xsd:decimal`); a copy with the property it came from, or with another of the same value-compared datatype; with a value of no declared range, an IRI of the `scheme://` shape, a plain string constant not of that shape, an integer, a boolean, a double that is not integral (a stored non-integral number is rendered `xsd:double`), or `+` / `-` on such a value with integer constants; and any pair AQL can never find equal (a number with a string, a stored literal of a declared range being compared as a value of that datatype; a string with no digit with a stored date or time; a plain string holding neither `:` nor `/` with a stored identifier, every one being an absolute IRI, a `_:` blank node or an `_id`). **Refused** where the constant cannot be boxed (below): a language-tagged literal; a non-integer number (`30.0`, `3.0e1`) against an integer or undeclared stored value; an integer or double against a stored `xsd:decimal`; a zoned date (`Z` vs `+00:00`), dateTime or other typed literal, even against a declared range (AQL compares its lexical form, and one instant has several); a string against a stored IRI, or an IRI against a stored literal; a computed value of unknown term. A UNION is no join, and neither is a sub-select column it does not project. **Boxed** (#233 part 2, phase 1; design in `docs/architecture/proposals/term-joins-part-2.md`): a VALUES constant that no stored binder of its variable can be as a term, though their AQL values can be equal, is emitted as the array `["\u0000t", value, datatype IRI ("" for an IRI), lower-cased language]` (`term_joins.py::_never_same_term`). An AQL array never equals a stored number, string or boolean, so every join site (`==`, `IN`, the MINUS probe, EXISTS) gives the term answer without change, and stored values stay plain, so their indexes are used. Two boxes are equal exactly when they are one term (canonical value and datatype, lower-cased tag: pyoxigraph joins `30.0` with `30.00` and `"A"@en` with `"A"@EN`). Two constants of one variable whose terms differ but whose AQL values can be equal (`VALUES ?a { 30 } VALUES ?a { 30.0 }`) are both boxed. A variable that can hold a box is unboxed where it is read as a value (`visitor._value_of`): an expression (FILTER, ORDER BY, BIND, HAVING), an aggregate other than `COUNT`, a CONSTRUCT template, and the query's own result rows (`unbox_results`, set by `translate` and `translate_partition`), so `/execute` and `translate()` rows keep their shape; `/sparql` keeps a SELECT's boxes (`translate(keep_boxes=True)`) and renders each as its exact term (**Exact terms**, below). `DISTINCT` and `GROUP BY` compare the boxes first (`AqlQueryBuilder.return_object(unwrap=…)` de-duplicates in a subquery and unboxes after it), so a stored `30` and a boxed `30.0` stay two rows, as `COUNT(DISTINCT)` counts two; a sub-select's rows keep their boxes for the join outside it. Still refused: a constant one join needs compared by its value and another needs boxed; one term in two spellings AQL does not compare as one (`Z` and `+00:00`); a constant a stored value may or may not be as a term (`"A"@en` against a declared `rdf:langString`, a range of several datatypes); a copy of a constant under another name (`BIND(?a AS ?b)`, `COALESCE`, a renamed sub-select column, `SAMPLE`), since a copy is read unboxed; and `GROUP_CONCAT(DISTINCT ?x)` over a column that can hold a box (two terms, one AQL string). Term functions read a boxed constant's own term (**FILTER terms**, below). **Exact terms** (#233 part 2, phase 2): the same walk gives each result column the term of its values where every binder of it gives one literal datatype, the canonical one pyoxigraph returns (a declared range, `xsd:int` read as `xsd:integer`; a constant; a copy of either through `BIND`, `MIN`, `MAX`, `SAMPLE` or a `GROUP BY` key; `COUNT`; a language-tagged constant, with its lower-cased tag when the column has one) (`term_joins.py::_column_term`, `TermPlan.column_terms`). `translate()`, `translate_partition()`, `/translate` and `/execute` return them as a `terms` map, variable → `{"datatype": IRI, "language"?: tag}`, beside rows that keep their plain JSON values. `/sparql` renders a SELECT's values with them in JSON, XML, CSV and TSV (`service/protocol/results.py::_classify_value`), and a kept box as its own term, whatever its column's entry: a declared `xsd:decimal` 30 is `"30"^^xsd:decimal` where it was an `xsd:integer`, a declared date is an `xsd:date` where it was a plain literal, a declared `xsd:string` of IRI shape is a literal where it was an IRI, a boxed `30.0` is a decimal and a boxed `"A"@en` keeps its tag. Numbers take pyoxigraph's lexical forms for integers and decimals (`30`, `2.5`, `0.0000001`, no exponent). With `keep_boxes` a boxed constant does not count against its column, since it renders itself; without, it is one more value of it, so `VALUES ?a { 30.0 30 } OPTIONAL { ?s :age ?a }` has no `/execute` entry for `?a` and an `xsd:integer` one for `/sparql`. A value whose JSON type does not fit its column's datatype (a string under a declared `xsd:integer`, a fraction under it) is read from its value as before, not rendered ill-typed. **Known limits**: a column of several terms (an IRI or a value of no declared range among them, two datatypes, two languages, `SUM`, other computed values, a stored `rdf:langString`, which keeps no tag) is rendered from each JSON value as before, so an unjoined `VALUES ?x { 30.0 "A"@en }` gives an `xsd:integer` 30; `CONSTRUCT` and `DESCRIBE` results are typed from their JSON values as before (`results_rdf.py::_term_for_value`), and a CONSTRUCT template reads a boxed constant unboxed; and `/nl-translate` and `/nl-execute` return no `terms` map. **Not checked, answered as before by AQL value**: two stored binders (a variable that is a subject in one triple and a datatype value in another); a constant in a triple pattern (`?s :age 30.0`), since refusing it would refuse the usual way to write a lookup; and a FILTER comparison **FILTER terms** (below) cannot decide. **FILTER terms** (#233 part 2, phase 3): the same walk records every `=`, `!=`, `IN`, `NOT IN` and `sameTerm` in a FILTER, BIND, HAVING, ORDER BY, aggregate or EXISTS, with the terms each operand can be there (`term_joins.py::PendingComparison`), and `translate/term_filters.py::decide_comparisons` decides it. `=` compares values (`30 = 30.0` is true), but two literals of different kinds, or an IRI and a literal, are never equal: pyoxigraph and rdflib give false for `=` and true for `!=` (`"A" = "A"@en`, a declared date and `"2000-01-01"`, a stored IRI and the string of its text, a declared string and an IRI, a value of no declared range and a tagged literal, a date, an IRI not of the `scheme://` shape, or a string of that shape). Where every value one operand can hold is of another kind than every value of the other, the comparison is folded: `=` to false, `!=` to true, an `IN` member dropped, each still an error where an operand is unbound (`three_valued.constant`). A column that can hold a boxed constant is read with its boxes kept where every box is unequal to the constant it is compared with, so `VALUES ?n { "A"@en "B" } … FILTER(?n != "A")` keeps the tagged row. `sameTerm`, refused before, is decided by the join rules: compared by AQL value where equal values are the same term (`sameTerm(?age, 30)`), folded to false where no value of one is ever the term of the other (`sameTerm(?age, 30.0)`), a boxed constant compared as its box, and refused where the translator cannot tell (`{ ?s :age ?a } UNION { ?s :score ?a } FILTER(sameTerm(?a, 30.0))`, a stored `rdf:langString`, a computed value). **Known limits**, compared by AQL value as before: a column of several kinds (`{ ?s :code ?x } UNION { ?s :label ?x } FILTER(?x = "A"@en)`), a stored `rdf:langString` against a tagged constant (the store keeps no tag), a date against a dateTime, a datatype other than string, the numbers, boolean, date and dateTime (`xsd:anyURI`; a non-XSD datatype, where SPARQL's `=` is an error), two stored values (#278), and a computed value of unknown term (`STR(?n) = "A"@en`). Before phase 3, `FILTER(?n = "A"@en)` against a stored `"A"` matched it; pyoxigraph matches nothing. **Term functions**: `DATATYPE(x)` and `LANG(x)` return the term the walk knows where every plain value of `x` has one (a declared range, `xsd:int` as `xsd:integer`; a constant; a copy of either; `COUNT`), and a box its own datatype and language; of an IRI each is an error (`term_filters.py::decide_term_functions`, `emit_term_function`). Before, a declared decimal or double was an `xsd:integer`, a declared date an `xsd:string`, an IRI an `xsd:string`, and a boxed `"A"@en` had no language. **Known limits**, read from the AQL value as before: a value of no declared range, a stored `rdf:langString` (`LANG` is `""`, the store keeps no tag), a column of several datatypes (`VALUES ?a { 30 "A"@en }`), a computed value; and `STR`, which is AQL's `TO_STRING` of the value: pyoxigraph's form for integers, strings, booleans and most decimals, but not for a number AQL writes with an exponent (`1e-7`, which pyoxigraph gives as `"0.0000001"`). Phase 1 (**Boxed**) lifted the refusals of VALUES constants. Before this, every such join answered by AQL value (`?s :age ?a VALUES ?a { 30.0 }` returned the person aged 30; pyoxigraph returns nothing). | ✅ shipped | refusals with pyoxigraph's answer, and answered joins vs pyoxigraph on RPT, PG and LPG, in `tests/cross/test_term_joins_cross.py` (cases in `tests/helpers/term_join_cases.py`); live on ArangoDB in `tests/integration/test_term_joins_live.py`; boxed constants (pyoxigraph's answer, the box bound, and the rows) and reads of a boxed column (DISTINCT, GROUP BY, aggregates, FILTER, ORDER BY, BIND, EXISTS, MINUS, a sub-select) on RPT, PG and LPG in the same cross file and live; rule by rule in `tests/translate/test_term_joins.py`; rows as data boxed as written in `tests/translate/test_inline_values.py`; exact terms: `/sparql`'s rendered terms vs pyoxigraph's on RPT, PG and LPG in `tests/cross/test_output_terms_cross.py` (cases in `tests/helpers/output_term_cases.py`) and live in `tests/integration/test_term_joins_live.py`, the `terms` map rule by rule in `tests/translate/test_column_terms.py`, the serialisers in `tests/protocol/test_results_terms.py`, the routes in `tests/sparql_protocol/test_terms.py` and `tests/test_service_sparql_routes.py`; FILTER terms: decided comparisons, comparisons still by value and refused `sameTerm` vs pyoxigraph on RPT, PG and LPG in `tests/cross/test_term_filters_cross.py` (cases in `tests/helpers/term_filter_cases.py`) and live in `tests/integration/test_term_joins_live.py`, rule by rule in `tests/translate/test_term_filters.py`; term functions in the same files (`TERM_FUNCTIONS`) |
| **Mixed-model BGP** (RPT + PG, RPT + LPG, PG + LPG, all three). **A subject the query never placed** — bound only as a value (an earlier triple's object, a `VALUES` row, a probe's outer row), a constant IRI, or a variable seen first — in a mapping with triples tables and documents (or several triples tables) is read where its triples are (#191, `translate/mixed_store.py`). The predicate's `rdfs:domain` names the store when it declares one: `:cname` on a document class reads those documents, looked up by `_uri`; a property of a triples-table class reads that table; a domain naming a class the ontology does not declare (`rdfs:domain :Company, :Any`) reads the default collection for it on the non-strict resolver and is refused under strict resolution (`translate/class_ranges.py::concrete_classes`), as a type pattern on that class is (#126), unless class resolution is permissive. Otherwise (no domain, or a variable predicate) every store is read: each triples table on its subject column, each class's document collection on `_uri`, and, on the library's non-strict resolver, the default `Document` collection, where its contract keeps an IRI no class places (as `DESCRIBE` reads it). A database without that collection then fails with ERR 1203 rather than answer without it. Under strict subject resolution (the service) the default collection is not in the mapping and is not read. The triples are unioned as a set (`UNION_DISTINCT`) keyed on subject, object and named graph: a triple stored in two places in one graph is one triple, and one stored in two named graphs counts twice in a default graph that is their union, as pyoxigraph and the single-store readers count it. Each triple on such a subject is routed on its own, so a company whose `cname` is a document attribute and whose `email` is a triples row answers both. The `rdfs:range` of the predicate that bound the value is not used: it says what the value is, not where its other triples are. One store is read in place (an index lookup), several in a union sub-query. A variable an earlier OPTIONAL can leave unbound joins any triple there (SPARQL 1.1 §18.3), as subject or object. A variable predicate over both stores needs declared datatype properties, since without them a document's `?p` would be an attribute name among IRIs; it is refused (`E_SPARQL_UNSUPPORTED`) otherwise. Each arm is held to the graph scope on its graph field (`GRAPH <iri>`; `GRAPH ?g`: a named graph, `?g`'s once bound, either where it can be unbound) and returns that field, and inside `GRAPH ?g` the row's graph binds `?g` (#203; the arms did not bind it, so until #198 a routed read there joined across graphs and took in the default graph). Tenants: a routed read of a tenant-scoped class's documents takes that class's tenant filter, each document its own class's when the collection's classes are scoped differently (§6.5.1, #218), and a read of every store holds each document to the tenant as a walked document is (#118). So without a tenant context a domain-routed read of a tenant-scoped class is refused, while a read of every store answers without that class's documents. On the non-strict resolver an untyped document in `Document` with the same IRI as a tenant-scoped document is visible to every tenant, since `Document` is not tenant-scoped (as `DESCRIBE` reads it on `main`); strict subject resolution never reads `Document`. Before #191 the cross-subject OPTIONAL read the triples table whenever a triples-table class was in scope, so an OPTIONAL into a document answered nothing, and other shapes opened `Document` (ERR 1203) or were refused under strict subject resolution. One answer changes from `main`: a value or constant subject whose predicate has a triples-table domain now reads that table, not `Document` (`:zeta :email ?m`, with `:email rdfs:domain :Person` on a triples-table class, is empty for an untyped `:zeta` in `Document`, as it is on a document mapping whose `:Person` is a document class). Known limits: two reads of every store for first-seen subjects joined only by a value are quadratic: ArangoDB computes each union once and then loops one over the other, matching the value without an index (0.63 s at 5k people / 1k companies, 9.83 s at 20k / 4k; #201). A subject a type pattern placed reads only its own store, silently: `?x :email ?m . ?x a :Company` returns the document's email and not the triples table's, and `?x a :Company ; :name ?n` with `:name` on a triples-table class reads the document attribute and is empty or partial (#202; a document subject with a triples-table *object* property, `RPT_EDGE`, is refused, the open §3.4 gap). A string literal equal to an IRI matches that IRI's facts as a subject (`?s :nick ?x . ?x :cname ?n` with a string `?x`), as on every mapping. A document's class membership and undeclared attributes are not variable-predicate triples (variable-predicates row). Property paths on such subjects are refused as before | 🟡 v1.0 | Criterion §3.4; fixture corpus `tests/translate/hybrid.yml`; unplaced subjects: **binding parity** vs pyoxigraph in `tests/cross/test_mixed_store_cross.py` (library and strict resolver, with and without declared domains, an untyped document in the default collection) and `tests/cross/test_mixed_store_graph_cross.py` (named graphs and `GRAPH ?g`, both default-graph modes), and live in `tests/integration/test_mixed_store_live.py` (with index-use checks and the missing default collection); routing in `tests/translate/test_mixed_store_routing.py` |
| **Property-path expansion** — `SequencePath` (`:p/:q`) and `InvPath` (`^:p`) are pure desugarings in `arango_sparql/translate/paths.py`; `AlternativePath` (`:p\|:q`) and `MulPath` (`:p*`, `:p+`, `:p?`) lower to a `UNION_DISTINCT` of arms, `MulPath` up to `SchemaResolver.property_path_max_depth` repetitions (default 10); `NegatedPath` (`!:p`) is an `ATTRIBUTES` fan-out. **Refuse, never truncate (#183):** a `*` / `+` path whose answer needs more repetitions than the limit fails at run time instead of answering with the pairs found within it. The arms are bound with `LET`, the path is walked once more, and `FAIL(@…path_depth)` (ArangoDB ERR 1569, message `E_SPARQL_PATH_DEPTH: …`) stops the query when that walk reaches a pair the arms do not; the check is exact (a node first reached past the limit always puts a new node one step past it) and a cycle is not refused. It is anchored on the path's subject: with a fixed object and a free subject (`?s :p+ :b`) every subject the arms scan is checked, so a long chain elsewhere refuses the query too. Because the check is in the AQL, a caller that runs the translation itself gets the refusal as well; the service reports it as `400 E_SPARQL_PATH_DEPTH`. Before #183 such a path was silently cut at the limit. #183 also fixed `:p+/:q` (and `:p*/:q`, `:p?/:q`), whose union dropped the intermediate the next step joins on and so paired every subject with every `:q` value. Cost: the extra walk is one repetition longer than the longest arm; over edge collections it is cheap, but over document attributes ArangoDB's planner time grows about fourfold per hop (the `use-indexes` rule on the IRI join), so at the default limit the attribute shape plans about four times longer than before (0.6 s → 2.8 s for `?s :p+ ?o` on a 12-node chain). **Edge collections walked to the end (#183 follow-up):** `:p*` / `:p+` over an object property stored in an edge collection of its own, walked without an edge type test, is answered completely by one breadth-first AQL traversal per start (`FOR v, e IN 1..@depth OUTBOUND start @@edges PRUNE … OPTIONS { order: "bfs", uniqueVertices: "global" }`, `paths.py::_emit_edge_closure_arm`), with no limit and no depth check; `^:p+` is that path from the other end, and `(^:p)+` is `^(:p+)` (SPARQL 1.1 §9.3). Exactness: each vertex is reached once along a shortest path through vertices that pass the per-hop tenant test (a vertex that fails is filtered and pruned, and the prune spares the start, which ArangoDB's `PRUNE` also sees at depth 0); the start, which the walk counts as visited, is added when an in-edge reaches it from itself or a reached vertex (a cycle back for `+`); `*` adds the arms' zero-length arm. The depth bound is a bind parameter of 2^53−1, and the query refuses (`E_SPARQL_PATH_DEPTH`) if the edge collection holds more edges than that, since a walk that repeats no vertex repeats no edge. The start is opened exactly as the first hop's subject is (domain collection and class, tenant filter and commitment, named-graph scope, a constant or bound value) and the end is matched as the last hop's object is, so tenant, GRAPH, domain/range and bound/constant-end behaviour are the arms'. Paths that keep the arms and the limit: a document attribute, a shared edge collection with a type field (only a test inside the walk could keep a vertex from being reached first along another type's edge), a sequence or alternative inside the repetition, a reified relationship or exit predicate, a triple store, a path whose end is a document the query already holds while its start is free (the one-hop arm walks back from that document, which keeps one answer per copy of an IRI stored in several collections), and `:x (^:p)+ ?y` from a bound subject (the arms walk it backwards from `:x`; walked forwards it would start from every candidate `?y`; `?y :p+ :x` and `:x ^:p+ ?y` are walked). Cost on a chain (ArangoDB 3.12.12): `?s :p+ ?o` over 50 hops was 295 ms with the arms raised to 50 and is 11 ms; over 1,000 hops (500,500 pairs) 3.0 s, where the arms refuse. **The zero-length arm (#243, SPARQL 1.1 §18.4):** `*` and `?` pair a term with itself. A constant end (a literal included) or an end bound to a value is its own answer whether or not the graph holds it, and the other end takes it: `:x :p* ?o` and `?s :p* :x` both contain `:x`, and `"L" :p* ?o` is `"L"` (no step leaves a literal; `"L" :p+` is still refused). `?s :p* :x` used to scan the default collection for `:x`, and answered nothing for a term no document holds. Two free ends (`?s :p* ?o`, `?s :p* ?s`) range over every node of the graph (`translate/graph_nodes.py`), listed once per query in a root `LET`: each document of every store (`SchemaResolver.store_sources`) that has a triple, with its triples' objects (its attribute values as `?s ?p ?o` reads them, and each edge's far vertex wherever it is stored); each class's members and the class IRI, since `?s a :C` answers class membership (a `UNION` supertype's IRI for its members' too); and each triples-table row's subject and object. The arm used to range over the default collection's documents: it left out every literal, every IRI known only as an object and every subject stored elsewhere, and was refused under strict subject resolution. Each read is held to the scope the arms are: the named-graph scope (inside `GRAPH ?g` each node carries its graph and binds `?g`), and the tenant (a document as a walked document is; a class's members by the class's own filter, which commits its root as `?s a :C` does; without a tenant context a tenant-scoped class's members are not visible; a tenant-scoped triples table is refused). An end an OPTIONAL can leave unbound takes the other end's term where it is unbound, or every node when both are. Refused (`E_SPARQL_UNSUPPORTED`) where the nodes cannot be listed exactly: a mapping with reified relationships (plan D8, whose relationship nodes are edge documents), a property stored in a nested object, a collection holding classes scoped by different tenant fields (or some by none), a supertype with a triples-table member, an OPTIONAL end inside `GRAPH ?g`; tenant roots one tenant cannot scope raise `CrossTenantJoinError`; and `GRAPH ?g { ?s :p* :x }`, which needs the list of named graphs, is refused as before. The depth check of a bounded walk (`?s :p* :x` over arms) keeps its zero-length arm over the default collection, except under strict subject resolution or on a triple store, where it lists every node. Cost (ArangoDB 3.12.12, chains of 10 over 100,000 documents with two attributes each): `?s :next* ?o` 2.2 s → 3.7 s and `?s :next? ?o` 0.37 s → 1.8 s, for 100,101 more pairs; with an end bound nothing is listed (`?s :next* :n5` 2.1 s either way). pyoxigraph answers nothing for a zero-length path from or to a term the graph does not hold, against §18.4; rdflib is the oracle for those cases. | ✅ shipped | `tests/translate/property_paths.yml`; **binding parity** vs pyoxigraph on an 11-hop chain, three storage shapes (document attribute, typed shared edge collection, edge collection of its own), in `tests/cross/test_path_depth_cross.py` and live in `tests/integration/test_path_depth_live.py`; the traversal on a 50-hop chain, cycles, shared descendants, a symmetric property, tenants and named graphs in `tests/cross/test_edge_closure_cross.py` and live in `tests/integration/test_edge_closure_live.py`; routing in `tests/translate/test_edge_closure.py`; the zero-length arm (every node: literals, object-only IRIs, class membership, a supertype; a term the graph does not hold; inverse forms; `?s :p* ?s`; tenants; named graphs on PG, LPG and RPT) vs pyoxigraph, or rdflib for a term the graph does not hold, in `tests/cross/test_zero_length_path_cross.py` and live in `tests/integration/test_zero_length_path_live.py`, translation and refusals in `tests/translate/test_zero_length_path.py` |
| **Variable predicates (`?s ?p ?o`)** — RPT subject projects the predicate column directly and is W3C-spec-correct; PG/LPG/default-collection subject fans out via `FOR k IN ATTRIBUTES(doc, true)`. When the ontology declares `owl:DatatypeProperty` terms, the resolver's reverse index (`SchemaResolver.attribute_uri_map`) is bound into the query (`LET p = @attr_uris[k] FILTER p != null`) and `?p` binds to the **predicate IRI** — the W3C-spec-correct shape; local-name collisions resolve deterministically (lexically-smallest IRI) with a `W_SCHEMA_AMBIGUOUS_ATTRIBUTE` advisory. RESIDUAL CARVE-OUT (empty-ontology fallback only): with no declared datatype properties `?p` binds to the attribute **name** string. An attribute declared multi-valued (`phys:multiValued`, CDF #220) is one `?o` per element: the declared list attributes are bound once (`@list_attrs`) and each key decides at run time (`k IN @list_attrs ? FLATTEN([doc[k]]) : [doc[k]]`, membership vs `==` for a bound or constant object); under `fan_out_list_values` every attribute fans out. | ✅ shipped (v1.1 "resolver-driven URI mapping" slice landed; string fallback only when the ontology declares no properties) | `tests/translate/variable_predicate.yml` (incl. `bare_spo_with_declared_datatype_properties`); `tests/translate/multi_valued.yml`; live `tests/integration/test_multi_valued_live.py`; `tests/translate/test_attribute_uri_map.py`; live W3C aggregates/bind/functions cases now in `tests/w3c/test_w3c_live_execution.py::EXPECTED_LIVE_PASSES` |
| **Sub-SELECT (`{ SELECT … WHERE { … } }`) + `VALUES`** — both wrap in rdflib's `ToMultiSet` algebra node. Sub-SELECTs spawn a child `AqlQueryBuilder` whose counters are seeded from the parent's (`create_child` / `absorb_child` enforce disjoint alias/bind-name pools across nested scopes), translate the inner Project into a self-contained AQL block, then emit `FOR <row> IN (<inner AQL>)` at the outer level. `Slice` / `OrderBy` / `Distinct` wrappers around the inner Project are honoured, and `Distinct` is applied before `Slice` (issue #39). `VALUES` binds the inline rows as a single AQL list-of-objects (`@_pN_values`) and emits `FOR <row> IN @_pN_values`; UNDEF becomes JSON `null` per W3C semantics. When the rows are distinct, hold no `UNDEF`, and every variable is already bound by the pattern and cannot be unbound (a federation seed), each solution joins with at most one row and takes nothing from it, so the block is a semi-join instead: `LET values = NOOPT(@_pN_values)` before every FOR, and `FILTER <expr> IN values` (`[<e1>, <e2>] IN values` for several variables). `NOOPT` keeps the list a variable computed outside the loops, which ArangoDB's `sort-in-values` rule sorts once and binary-searches (a 10,000-key seed over 10,000 documents: 12.6 s as a row loop, 0.02 s as a semi-join); a subject is tested in its `NOT_NULL(_uri, _id)` form, since the rule does not sort an `IN` under `||`. Repeated rows keep the row loop (bag semantics). Shared variables between outer and inner scope produce FILTERs that enforce SPARQL's compatible join (§18.3): a side that can be unbound — a VALUES `UNDEF` cell, a sub-select column that can be unbound, a variable a failed OPTIONAL left unbound — passes when it is null (`row.n == null || row.n == doc.name`), and the variable then reads whichever side is bound (`NOT_NULL(existing, row.v)`); W3C `bindings/values4`, `5`, `7`, `8`. A VALUES block *before* the pattern that binds the same variable as a triple's subject or object keeps its `UNDEF` row too (the compatible-join row below; #100, fixed in #193). A trailing `VALUES` clause's rows can be passed as data instead of text, `translate(sparql, values=InlineValues(variables, rows))` with `URIRef`/`Literal` cells and `None` for `UNDEF` (#160). The query is still parsed by rdflib alone, with an empty data block (`VALUES (?a) { }`), and the rows are set on rdflib's own `ValuesClause` before `translateQuery`. So the algebra and the AQL are those of the same rows written as text, without the ~0.13 ms a row rdflib spends parsing them (1,000 rows: 126 ms as text, 3 ms as data). A query that already ends in `VALUES`, a row of the wrong width or given as a bare term, a cell of another type, variables given as one string, and a variable name that is not SPARQL's `VARNAME` are refused; any name a query can spell, `?straße` or `?1st`, can be given as data. | ✅ shipped | `tests/translate/subselect.yml` + `tests/translate/test_inline_values.py` (rows as data translate as written: 9 cases, the trailing-`VALUES` goldens of `subselect.yml` give their pinned AQL, a name is accepted exactly when rdflib's grammar would parse it, checked on every code point, and 18 refusals) + `tests/translate/test_translate_subselect_goldens.py` (Python interaction cases — class-bound subject, sibling sub-SELECTs alias disjointness, two-level nesting, `absorb_child` bind-collision guard); cross `tests/cross/test_bgp_select_cross.py::test_values_joins_match_oxigraph`, `tests/cross/test_partition_cross.py`. Live-executable without carve-out. |
| **`MINUS` / `FILTER EXISTS` / `FILTER NOT EXISTS`** — all three share one AQL recipe: spawn a child `AqlQueryBuilder` over the inner pattern with the outer scope's `var_to_expr` pre-seeded so shared variables turn into equality FILTERs against the outer's expressions, short-circuit the child with `LIMIT 1 RETURN 1`, then probe with `LET <p> = LENGTH((<inner>))` and FILTER `<p> == 0` (MINUS / NOT EXISTS) or `<p> > 0` (EXISTS). MINUS honours the SPARQL 1.1 §8.3.4 disjoint-vars no-op (skips emission entirely when no variable the right side binds is bound by the outer pattern; a variable the right side only reads does not count, #216); NOT EXISTS does NOT (per §17.4.1.10) — the divergence is golden-tested explicitly. A probe also keeps the outer query's document subjects: one whose probe triple no domain routes is re-read in its class's collection, joined on its IRI under the class's tenant filter (#90). | ✅ shipped | `tests/translate/minus_exists.yml` + `tests/translate/test_translate_minus_exists_goldens.py` (3 Python interaction cases — multi-shared-var MINUS, NOT EXISTS in a compound `&&` FILTER, empty-BGP CONSTRUCT WHERE refusal); outer-typed subjects (#90) in `tests/translate/test_probe_subject_routing.py`. Live-executable without carve-out. |
| **`CONSTRUCT WHERE { … }`** — template-less short-form (SPARQL 1.1 §16.2.1). The visitor walks every BGP descendant in the WHERE, collects its triples, and synthesises the implicit template before driving the existing `return_triples` path. | ✅ shipped | Bundled with the MINUS slice's golden tests above. |
| **`UNION` + `AlternativePath` (`:p\|:q`)** — both lower to the same AQL recipe via a shared two-phase emitter in `arango_sparql.translate.union_paths`: (1) probe each arm in a throwaway child to collect its bound variables; (2) emit each arm again with the full union-schema projection (vars not bound in this arm get JSON `null`); then `FOR <row> IN UNION((arm1), (arm2), …)` at the outer scope. AlternativePath is desugared to a UNION of single-triple BGPs and routed through the same emitter, so `?s :p\|:q ?o` has the same arms as the explicit `{ ?s :p ?o } UNION { ?s :q ?o }`, but combines them with `UNION_DISTINCT`, where the explicit form keeps the bag `UNION`. Outer-bound variables are pre-seeded into each arm's child visitor (mirrors MINUS / EXISTS / ToMultiSet), so shared variables become equality FILTERs into the outer scope's expressions. | ✅ shipped | `tests/translate/union_paths.yml` (5 cases) + `tests/translate/test_translate_union_paths_goldens.py` (3 Python interaction cases — `UNION_DISTINCT` for a path against the bag `UNION` for the pattern, UNION inside a sub-SELECT, per-arm FILTER isolation). Live-executable without carve-out. |
| **FILTER builtins: `IF`, `CONCAT`, `LANG`, `LANGMATCHES`** — direct AQL mappings in `_translate_expr`: `IF(c, a, b)` → `((c) ? (a) : (b))`, or, when the condition can be unbound or an error, a one-row subquery that keeps the result unbound, `CONCAT(...)` → AQL `CONCAT(...)` (rdflib stores variadic args as a Python list on `.arg`), `LANG(lit)` → `""` for a plain stored value (PG/LPG storage carries no language metadata; spec-conformant for tag-less literals) and the tag of a value stored or bound with one, `LANGMATCHES(tag, range)` → expanded RFC 4647 prefix match with the `"*"` wildcard special case. | ✅ shipped | `tests/translate/filter_builtins.yml` + `tests/translate/test_translate_filter_builtins_goldens.py` (3 Python interaction cases — CONCAT nested in IF, LANGMATCHES composed with `&&`, two BINDs sharing one empty-BGP opener). Live-executable without carve-out. |
| **Empty-BGP scope opener** — SPARQL 1.1 §18.5 says the empty BGP is the *identity* for join (one empty solution mapping). AQL has no native empty iteration, so when `visit_BGP` encounters a triple-less node AND the builder has emitted no FOR yet, it opens a degenerate `FOR <empty_alias> IN [1]` so downstream Extend / Filter / Project clauses have somewhere to attach. When a sibling pattern has already opened a FOR (`Join(BGP[], BGP[triples])`, the common `Builtin_EXISTS` shape), the empty BGP becomes a true no-op — `visit_Join` reorders to walk non-empty arms first so this stays clean. | ✅ shipped | Bundled with the FILTER builtins goldens above. |
| **Comprehensive FILTER builtin coverage** — 17 builtins added to `_translate_expr` in one slice: `DATATYPE`, `REPLACE`, `STRDT`, `STRLANG`, `STRBEFORE`, `STRAFTER`, `ENCODE_FOR_URI`, `COALESCE`, `ABS`/`CEIL`/`FLOOR`/`ROUND`, `NOW`/`YEAR`/`MONTH`/`DAY`/`HOURS`/`MINUTES`/`SECONDS`, `MD5`/`SHA1`/`SHA256`/`SHA512`, `isURI`/`isIRI`/`isBLANK`/`isNUMERIC`. Each maps to an AQL builtin (`REGEX_REPLACE`, `ENCODE_URI_COMPONENT`, `NOT_NULL` — AQL has no `COALESCE`, `DATE_*` family, hash family) or a small expansion (`STRBEFORE`/`STRAFTER` via `FIND_FIRST` + `SUBSTRING`; `DATATYPE` synthesises XSD IRIs from the Python runtime type via an `IS_BOOL` → `IS_NUMBER` → `IS_STRING` cascade). `SHA384` raises `UnsupportedSparqlError`, since AQL has no such function — silent substitution would be a worse failure mode. | ✅ shipped | `tests/translate/builtin_megabundle.yml` + `tests/translate/test_translate_builtin_megabundle_goldens.py` (3 Python interaction cases — distinct-BNode-in-same-BGP no-join, cross-BGP BNode scope isolation, SHA-384 refusal). Live-executable without carve-out. |
| **Aggregates and solution modifiers** — `COUNT(expr)` counts only the solutions where `expr` has a value (SPARQL 1.1 §18.5.1.2). AQL's `COUNT` and `COUNT_DISTINCT` count null, and an unbound variable is null, so `COUNT(expr)` emits `SUM(expr != null ? 1 : 0)` (read as `NOT_NULL(a, 0)` when ungrouped) and `COUNT(DISTINCT expr)` emits `UNIQUE(expr)` read as `LENGTH(REMOVE_VALUE(a, null))`; `COLLECT … WITH COUNT INTO` is kept only when every row binds the argument (`COUNT(*)`, or the identity of a document scanned at the top level). Aggregate arguments read the pre-COLLECT bindings (a COLLECT key alias is not visible inside `AGGREGATE`). `COUNT(DISTINCT *)` raises `UnsupportedSparqlError`. `DISTINCT` is applied before `LIMIT`/`OFFSET` at every level (`Slice(Distinct(…))`): a `RETURN DISTINCT` with a `LIMIT` is de-duplicated in a subquery and sliced outside it. Ungrouped `SUM`/`AVG` are read as 0 when the group has no rows (one `COUNT(1)` beside them): SPARQL's Sum and Avg of an empty group are 0, AQL's are null (#49). Over rows, AQL's `SUM`/`AVG` are null when a value is not a number, as SPARQL's are an error, so that null is not read as 0 and the result can be unbound, joined and compared as such (#237). A Sample is a COLLECT key only when it samples a GROUP BY variable; an explicit `SAMPLE` of anything else is an aggregate (`MAX`, which skips null as SPARQL's Sample skips an unbound value) (#58). Every GROUP BY term is a COLLECT key, projected or not: rdflib synthesises a Sample only for the GROUP BY variables a query projects, so an unprojected variable or an expression (`GROUP BY STR(?d)`) gets a key of its own, translated before the COLLECT; dropping it merges groups the query keeps apart (LDBC IC5). An unbound value inside a `SUM`/`AVG`/`MIN`/`MAX`/`GROUP_CONCAT` group is an error that makes the result unbound (SPARQL 1.1 §18.5.1): for an argument that can be unbound — an OPTIONAL binding, a UNION arm's gap, a VALUES `UNDEF`, a sub-select column, or an expression whose AQL can be null (one over such a value, or arithmetic, which `1/0` or a non-number makes null, #237) — the group's nulls are counted beside the aggregate and the read is null when there are any; a required triple's stored `null` is no triple and is still skipped (#59). After the COLLECT only its keys and aggregates are in scope (§18.2.4.1): a trailing `VALUES` on a pattern variable that is no key joins every solution, one per VALUES row, as pyoxigraph reads it (#116). | ✅ shipped (#39, #46, #49, #58, #59, #116, #237) | `tests/translate/aggregate.yml`, `bgp_select.yml`, `order_by.yml`, `subselect.yml`; cross `tests/cross/test_bgp_select_cross.py`; live `tests/integration/test_count_bound_values_live.py`, `tests/integration/test_distinct_limit_live.py`, `tests/integration/test_group_by_keys_live.py`, `tests/integration/test_aggregate_errors_live.py`; cross `tests/cross/test_aggregate_errors_cross.py`; interpreter `tests/helpers/test_aql_interp_aggregates.py` |
| **BNode existential substitution** — SPARQL 1.1 §17.4.1.10 / §18.5: blank nodes in query patterns are existentially-quantified variables scoped to the BGP. rdflib does not auto-substitute these; `visit_BGP` does the rewrite before triple emission, mapping each unique BNode label within the BGP to a freshly-minted internal `Variable` (`_bn_<bgp_id>_<label>`). Scope is per-BGP via a `bgp_counter` on `BindingState`: same label in different BGPs (e.g. across UNION arms) gets distinct internal names so cross-BGP joins do NOT fire. Predicate-position BNodes are left alone (invalid SPARQL grammar). | ✅ shipped | Bundled with the FILTER builtins goldens above. |
| **Named-graph dispatch** — `GRAPH <iri> { … }` and `GRAPH ?g { … }` are supported through a per-document `_graph` attribute convention. `visit_Graph` pushes the named-graph term (constant `URIRef` or `Variable`) onto a `graph_scope` stack on `BindingState`; every FOR opened inside the scope consults `apply_graph_scope`, which attaches `FILTER alias.<graph_field> == @g` for constant IRIs or binds `?g` to `alias.<graph_field>` for variables (sibling FORs in the same scope inherit the binding and emit equality filters, so SPARQL's "same graph variable means same graph" semantics is preserved). A document read outside a `GRAPH` scope is not reused inside it, nor one read inside it outside (#119): one IRI is a document per graph, so a subject crossing the boundary keeps its value and is joined on its IRI under the scope it is read in (`:s :name ?n . GRAPH :g { :s :name ?m }` reads `?m` from `:g`'s copy). A subject whose property declares no domain is re-read in the collection its outer document is in, not the default collection, which may not hold it; that home does not stop a routed read of every store on a mapping with a triples table (#191), so `?c a :Company GRAPH :g2 { ?c :email ?m }` also reads `:g2`'s triples-table rows (#90); UNION arms, OPTIONAL bodies and probes opened inside a scope see only its documents. `GRAPH ?g` ranges over the named graphs only (SPARQL 1.1 §13.3): a document whose `_graph` is null is in the default graph, so inside `GRAPH ?g` the scan that first binds `?g` filters it out (`FILTER alias.<graph_field> != null`); later scans join on that graph (`alias.<graph_field> == <?g>`). Before #195 the default graph's documents matched with `?g` unbound (#106 reported the same). `GRAPH <iri>` needed no change, since its equality filter never matches null. What the scope reaches: every collection scan (`open_collection`: type patterns, attribute reads, triples-table reads), the far vertex of an edge walk, the copy lookups of an IRI stored as several documents, DESCRIBE, UNION arms, a MINUS / EXISTS probe, an OPTIONAL body (inline, as a correlated subquery, or as the triples-table scan) and a sub-SELECT. Before #195 the probe, the triples-table OPTIONAL scan and the sub-SELECT read every graph, and the OPTIONAL subquery read any named graph (it hid `?g` from the body as an unshared variable, #125's rule; review of #198), so `GRAPH ?g { ?s :email ?e FILTER EXISTS { ?s :name ?n } }` passed on a `:name` stored in another graph. A `?g` that an OPTIONAL or VALUES `UNDEF` *outside* the GRAPH can leave unbound joins any named graph and takes it (SPARQL 1.1 §18.3). A sub-SELECT inside `GRAPH ?g` is matched in the graph under an internal variable (`_graph_<n>`), so a `?g` of its own stays its own (W3C `subquery/sq03`) and a projected one joins the graph (`sq02`): after a pattern that binds `?g` it is correlated with that graph, so its LIMIT or GROUP BY runs per graph; first in the group it projects the graph each row came from, which binds `?g` (`sq01`–`sq05`). This follows SPARQL 1.1 §18.6, which evaluates the group once per named graph, as rdflib does; pyoxigraph evaluates a sub-SELECT in `GRAPH ?g` over all named graphs at once and joins afterwards, so rdflib is the oracle for these cases. Refused (`E_SPARQL_UNSUPPORTED`) rather than answered wrongly, since each would need the list of named graphs or a per-graph evaluation the translation does not do: a `GRAPH ?g` group that binds `?g` only inside an OPTIONAL or not at all (a group of OPTIONAL, FILTER, BIND or a nested `GRAPH <iri>`), one whose OPTIONAL binds `?g` before its first required pattern (`GRAPH ?g { OPTIONAL { ?s :knows ?x } ?s :email ?e }`; inside a sub-SELECT first in the group as well), an OPTIONAL before the group's first required pattern when `?g` could be unbound on entry (after `VALUES ?g { UNDEF }` or an OPTIONAL outside that binds `?g`; a required pattern first is answered), a sub-SELECT with LIMIT, OFFSET or an aggregate before any pattern of the group binds `?g`, and an OPTIONAL over a triples table before `?g` is bound. Known limits: with `?g` already bound, an OPTIONAL first in the group leaves its subject unbound where it has no match, and the PG/LPG join of an unbound subject is #193's (`VALUES ?g { :g1 :g3 } GRAPH ?g { OPTIONAL { ?s :knows ?x } ?s :email ?e }` loses the `:g3` row there; RPT answers it); a graph that is not in the dataset still gives a row where the group needs none from the data (`GRAPH :nope { OPTIONAL { :a :email ?e } }`, or `VALUES ?g { :nope }` before such a group, return one row instead of none; it needs the list of named graphs, and was so before #195); an edge document's own `_graph` is not tested, only the vertices', and `?s ?p ?o` inside GRAPH does not test the far vertex of an edge it walks; a group holding only an OPTIONAL (`{ ?s :email ?e } { OPTIONAL { ?s :name ?n } }`, inside or outside GRAPH) is translated as a left join of the outer pattern rather than evaluated on its own (#194). Storage knobs on `SchemaResolver`: `graph_field` (default `"_graph"`) renames the per-document attribute; `default_graph_includes_named` (default `True` for v0.9 backward-compat) flips between lax (no filter outside a GRAPH wrapper) and strict (`FILTER alias.<graph_field> == null` outside). The wildcard-predicate skip list at `variable_predicates.SYSTEM_ATTRIBUTES_TO_SKIP` is dynamically extended with `resolver.graph_field` so `?s ?p ?o` never surfaces the named-graph IRI as a triple predicate. Layout-uniform — the same code path serves PG, LPG, and RPT collections because the layout-specific work already lives in the resolver. Storage-model rationale, alternatives considered (per-collection mapping, deferred design doc), and reversibility analysis are captured in ADR-0001 (Appendix B.1). | ✅ shipped | `tests/translate/named_graphs.yml` (covering constant/variable IRIs, multi-triple subject reuse, implicit graph joins across subjects, inside/outside mixing under lax mode, GRAPH inside sub-SELECT, and wildcard-predicate skip-list cooperation) + `tests/translate/test_translate_named_graphs_goldens.py` (3 Python interaction cases — strict-mode null filter, strict-mode no-double-filter inside GRAPH, custom-`graph_field` dual-propagation into filter AND skip list); the refusals in `tests/translate/test_graph_scope.py`. **Binding parity** on PG, LPG and RPT (the default graph plus named graphs, and one IRI's triples split across graphs) vs pyoxigraph, or rdflib for a sub-SELECT inside `GRAPH ?g`, in `tests/cross/test_named_graph_scope_cross.py` and live on ArangoDB in `tests/integration/test_named_graph_scope_live.py`; #106's cases (`graph_var_type`, `graph_exists_inside_graph`, `ng_graph_var_reverse`) in `tests/cross/test_multi_document_iri_cross.py` and its live twin. |
| **Caller-registered predicates (magic properties)** (issue #102) — a caller registers a handler per predicate IRI (`SchemaResolver(predicates={iri: handler})`); the library knows no such namespace. Jena's list shape is read on both sides, `(?entity ?score) <p> (:property "terms" 10)`; the blank-node `rdf:first` / `rdf:rest` cells are collected back before blank nodes become variables. The handler receives the subject list, the arguments, the entity's class and collection, and the searched property's physical mapping, and returns a `LoopPlan`: the entity's loop may iterate another source (an ArangoSearch view) with `SEARCH` / `OPTIONS`, add `SORT` and `LIMIT` (applied right after the loop opens, so they count the entity's own matches; refused unless it is the query's first loop), and bind its subject-list variables. A sorted loop is written in the one form ArangoDB serves from a vector index: the tests on the entity's document (class discriminator, graph and tenant scope) are one `FILTER` before the `SORT`, and a score that is both sorted by and bound is one `LET`; ArangoDB fails any other form (ERR 1554). A loop over another source than the class's collection (a view can link several) is held to that collection by the seam itself (`IS_SAME_COLLECTION`, before the plan's `SORT` / `LIMIT`), whatever the handler restricts; on the collection itself nothing is added, so a vector index still serves its `SORT`. Everything goes through bind parameters (`LoopEmitter`). The entity must be opened by a type pattern of a collection-mapped class in the same group; anything else raises `E_PREDICATE`. An unregistered IRI is an ordinary predicate, except in two reserved namespaces, where no stored property belongs and a misspelt name used to scan a collection per list cell and answer nothing: `urn:arango-sparql:fn#`, this project's search predicates (`E_PREDICATE`, naming the closest registered one), and `http://www.opengis.net/def/function/geosparql/`, GeoSPARQL's functions (`E_GEO`; §6.9.2 lists the supported ones, which are called in an expression). Such a name is refused as a predicate or in a property path, and so is a function that does not exist, anywhere in the query except a `CONSTRUCT` template (`translate/extension_iris.py`). A registered predicate inside a property path is refused too (`E_PREDICATE`): a path reads stored attributes, so the handler would never see it. `text_match_handler(indexes)` is a ready handler: every term, tokenized by the view's analyzer, must occur in the searched property's field, and terms the analyzer keeps no token of (`?`, an emoji, `²`) match nothing rather than every document (issue #159; a guard in `SEARCH`, since only the analyzer can say which terms those are); `?score` is BM25; a limit keeps the best-scored matches. Implemented in `translate/predicates.py`. | ✅ shipped | `tests/translate/test_extension_iris.py` (reserved names, in every position); `tests/translate/test_predicates.py` (the text handler and a nearest-neighbour handler written as a caller would, whole AQL and bind variables pinned, every refusal); live on ArangoDB in `tests/integration/test_predicates_live.py` (every term required, stemming and case folding, the search stays in its entity's collection, empty result, terms with no token match nothing with or without a limit, BM25 ordering, limit, join with the rest of the pattern) and, on a server with vector indexes, `tests/integration/test_vector_predicates_live.py` (the nearest-neighbour handler: scores, class and graph scope, index use) |
| **Federated `SERVICE`** — out of scope (see §2) | ❌ won't fix in v1 | — |

#### 6.6.1 Names in emitted AQL

Every name the translator writes into AQL from the query or the mapping MUST
produce AQL that parses, whatever the name. This covers SPARQL variable names,
property local names, and the mapping's column names (`phys:*Column`,
`typeField`, `tenantField`). A name is written **bare** only when ArangoDB's
lexer accepts it bare:

- it is letters, digits and `_`;
- a leading underscore is followed by a letter (`_key` and `__x` yes; `_2`, `_` and `_2a` no);
- it is not an AQL keyword, case-insensitively (`filter`, `desc`, `graph`,
  `in`, `null` and the rest of the 37 words in
  `translate/aql_text.py::AQL_RESERVED_NAMES`).

Anything else is **backtick-quoted**, both as an attribute read
(`` doc.`_2` ``, `` doc.`filter` ``) and as an object key
(`` RETURN { `desc`: … } ``). ArangoDB accepts both, and the returned document
is keyed by the plain name, so `?_2`, `?2` and `?desc` bind under their own
names. Sub-SELECT, `VALUES` and `UNION` read those keys back through the same
rule (`` row.`_2` ``). Context words that stay usable bare (`count`, `keep`,
`options`, `search`, `prune`, `to`, `current`, `new`, `old`, `at`, `least`)
keep their bare spelling.

A name AQL cannot quote is refused, never emitted bare:
- an attribute name containing a backtick or backslash raises `E_SPARQL_UNSUPPORTED`;
- an empty object key raises `AqlEmitError`.

The keyword list is ArangoDB's. `tests/integration/test_aql_names_live.py`
re-validates it against the live server, together with the object-key subset
the cross-test interpreter refuses. PR #73 and issues #75 and #76; goldens in
`tests/translate/aql_names.yml`.

### 6.7 Schema warnings (non-fatal)

When the resolver can do the right thing but the operator probably wants
to know, it emits a `W_SCHEMA_*` advisory rather than throwing. Surfaced
via `TranslateResponse.schema_warnings`, and also in `warnings` beside the
operational ones, which is the list the UI shows (§10.5). Codes that come from
acquiring the schema (`W_SCHEMA_HEURISTIC_FALLBACK`, `W_ANALYZER_ADVISORY`)
appear only in the `warnings` of the `/schema/*` routes. A result carries the advisories of its own
translation, once each, whether the resolver is new or reused
(`SchemaResolver.collecting_warnings`): a resolution served from the
resolver's cache reports its advisories again, and an earlier
translation's do not carry over (#157). A survey of the whole ontology (`triple_store_class`) reports
nothing: its advisories concern classes the query may not name, and a class
the query names reports its own. `SchemaResolver.warnings` still
accumulates for callers that read it directly. A resolver is not
thread-safe (`translate/advisories.py`): the service, the NL pipeline and
the eval harness build one per request or per pipeline. The SPARQL Protocol
route's `X-Schema-Warnings-Count` is the count of the translation's
`W_SCHEMA_*` advisories.

| Code | Trigger |
| --- | --- |
| `W_SCHEMA_UNMAPPED_IRI` | A predicate IRI is not declared in the ontology. Resolver falls back to the IRI's local name as the AQL attribute. An attribute name AQL cannot take bare (not an identifier, `_2`-shaped, or an AQL keyword; §6.6.1) is emitted **backtick-quoted** (`` doc.`phys:typeValue` ``); a name containing a backtick or backslash cannot be quoted safely and raises `E_SPARQL_UNSUPPORTED` — never bare, invalid AQL (`translate/aql_text.py::attribute_ref`, mirroring `arango-cypher-py`'s escaped-name rule). In NL generation a fallback name containing `:` is rejected instead (§7.3.2). |
| `W_SCHEMA_UNMAPPED_CLASS` | A class IRI the query names is not declared in the ontology. |
| `W_SCHEMA_AMBIGUOUS_ATTRIBUTE` | Two declared properties share a stored attribute, so a variable predicate reports one IRI for both (the lexically smallest; §6.6). |
| `W_SCHEMA_UNDECLARED_DOMAIN_CLASS`, `W_SCHEMA_UNDECLARED_RANGE_CLASS` | A property's `rdfs:domain` or `rdfs:range` names a class the ontology does not declare. |
| `W_SCHEMA_INVALID_COLLECTION`, `W_SCHEMA_INVALID_EDGE_COLLECTION`, `W_SCHEMA_INVALID_FIELD` | An imported OWL document maps a class, relationship or property to a name ArangoDB could not hold (`/mapping/import-owl`). |
| `W_SCHEMA_DEFAULT_COLLECTION` | A class is declared `owl:Class` but lacks `phys:collectionName`. Resolver falls back to the IRI's local name as the collection name. |
| `W_SCHEMA_RPT_INFERRED` | **Not built.** The RPT detector flagged a collection as triples-shaped but the OWL ontology did not declare it as such. Resolver treats it as RPT and surfaces this so the operator can either accept the inference or annotate the OWL. |
| `W_SCHEMA_HYBRID_DETECTED` | **Not built.** The mapping contains entities of two or more `style` values (e.g. one `RPT` + one `LABEL`). Informational only; useful for the UI banner. |
| `W_SCHEMA_HEURISTIC_FALLBACK` | The mapping was acquired heuristically because `arangodb-schema-analyzer` was not importable (`SCHEMA_ANALYZER_REQUIRED=false`) or the request asked for `strategy=heuristic` (§6.3.4). |
| `W_ANALYZER_ADVISORY` | Carries a free-text advisory the analyzer attached to its own `metadata.warnings` as a bare string. (Its notice that no LLM is configured has its own code, `ANALYZER_BASELINE_NO_LLM`, §6.3.2.) `acquire_mapping_bundle` normalizes such strings into this `{code, message}` shape at the bundle boundary so a string advisory cannot fail the `list[dict]` response-model validation (which previously surfaced as an opaque `500` on `/schema/introspect` against a fresh database). Informational only. |
| `W_SCHEMA_LOW_CONFIDENCE` | **Not built.** `metadata.confidence < 0.5`; the operator should review the mapping before relying on it for a production workload. |
| `W_SCHEMA_DRIFT_STATS` | **Not built.** `/schema/status` detected a counts-fingerprint change since last refresh. Cardinality-aware planning may be stale. |
| `W_SCHEMA_DRIFT_SHAPE` | **Not built.** `/schema/status` detected a shape-fingerprint change since last refresh. The mapping itself is stale; a re-acquire is recommended. |
| `W_SCHEMA_TENANT_NOT_FILTERED` | The query reads a class the analyzer marked as holding tenants' rows, and they are not filtered by tenant: the request names no tenant, or the class has no single tenant field to filter on (§6.5.1, #335). Names the class; send `X-Tenant-Id`, or declare `phys:tenantField`. |
| `W_SCHEMA_URI_INDEX_MISSING` | A union read checks a later member's rows for a copy in an earlier member by `_uri` (§6.1, #124), reads an attribute from every copy of a union row's IRI (§6.1, #147), or a `DESCRIBE <iri>` looks the IRI up in a collection (§6.1, #150), and the schema analysis shows that collection has no persistent, hash or skiplist index whose first field is `_uri`, so it is scanned once per row or per DESCRIBE. Names the collection; add the index, then refresh the analysis. Reported only from a mapping that lists indexes (the service's analysis, or an analyzer-written reverse CSI). |
| `W_SCHEMA_GEO_INDEX_MISSING` | A `FILTER` requires a geo test an index could serve (§6.9.2), and the schema analysis shows the collection has no geo index that serves the property's encoding (§6.9.5), so every document is tested. Names the collection, the attribute (or the two of a latitude/longitude pair) and the index to add; then refresh the analysis. Also reported where a GeoJSON attribute has an index made without `geoJson: true`: the query avoids it, since ArangoDB would find nothing in it. Reported from the same mappings as `W_SCHEMA_URI_INDEX_MISSING`. |

### 6.8 ArangoDB named-graph scoping (collection down-select)

> **Disambiguation.** This section is about **ArangoDB named graphs**
> (topology graphs over edge collections — the database's own concept),
> *not* RDF/SPARQL named graphs (the `GRAPH <iri>` quad dimension, which
> this service encodes as a per-document `_graph` attribute — see
> Appendix B.1 / ADR-0001). The two are orthogonal: the former scopes
> *which physical collections the schema covers*; the latter scopes
> *which quads a SPARQL pattern matches*.

A database often holds collections that are irrelevant to the queries a
user wants to run — fixtures, other applications' data, staging copies.
ArangoDB named graphs already group the collections that belong together
topologically, so the service lets a session **down-select the schema to
a single named graph** before translation, keeping the resolver's IRI →
collection space (and the NL prompt's schema context) focused.

**Session-scoped, not request-scoped.** The active scope lives on the
session (`_Session.graph_name`), set via `POST /session/graph`
(`{ "graphName": "<name>" | null }`) and discoverable via `GET /graphs`.
Binding `null` (or omitting it) clears the scope back to "all
collections". Every schema-consuming route (`/schema/*`, `/translate`,
`/execute`, `/nl-*`) reads `getattr(session, "graph_name", None)` and
filters the cached whole-database mapping to it
(`scope_bundle_to_graph`).

**Down-select algorithm** (`arango_sparql/schema/graph_scope.py`,
`scope_bundle_to_graph`): given an acquired `MappingBundle` and a graph
name, keep only the entities/relationships whose physical collections
belong to that graph, then stamp `metadata.graphScope`. Collection
membership is resolved in two passes, preferring analyzer signal:

1. **Analyzer membership tags** — when the bundle was produced by an
   analyzer that emits per-entry `physicalMapping[*].graphs` (the
   `arangodb-schema-analyzer` named-graph integration), membership comes
   straight from those tags. No live DB round-trip needed.
2. **Live graph definition** — otherwise the service reads the graph's
   vertex + edge collections directly from `db.graph(name)` and filters
   the bundle by collection name.

If the graph cannot be resolved by either path the bundle is returned
**unscoped** (fail-open to "all collections") rather than erroring — a
missing/renamed graph degrades to the pre-existing behaviour.

**Caching.** A scope is not a cache entry of its own. The cache holds the
whole-database mapping under the database name, and the scoped view is filtered
from it on each read (§6.3.3), so binding a graph never starts another analysis.

**UI.** The workbench surfaces this as a `GraphSelector` pill in the
header: "All collections" plus one entry per
named graph with its collection counts. Selecting one calls
`POST /session/graph` then re-acquires the (now scoped) schema (§10.13).

### 6.9 Search extensions: text, geospatial and vector

A query can ask for three things SPARQL 1.1 has no words for, each answered
by an ArangoDB index: tickets that *mention* a late delivery (text), sites
*within 5 km* of a depot (geo), tickets that *sound like* a phrase (vector).
This section is the contract for how they are written, what they mean and when
they are refused. ADR-0004 (Appendix B.4) says why it has this shape;
[`search_extensions_plan.md`](search_extensions_plan.md) holds the
measurements behind it and the order of work.

**Status.** Much of this section is specified before it is built. Each table
has a **Status** column: ✅ shipped, or the work package that will ship it. The
prose rules bind that work package. Until it lands, the name is refused
(§6.9.6) and never answered in part.

#### 6.9.1 Vocabulary

| Prefix | IRI | Holds |
| --- | --- | --- |
| `geo:` | `http://www.opengis.net/ont/geosparql#` | GeoSPARQL's datatypes: `geo:wktLiteral`, `geo:geoJSONLiteral` |
| `geof:` | `http://www.opengis.net/def/function/geosparql/` | GeoSPARQL's functions, called in an expression |
| `uom:` | `http://www.opengis.net/def/uom/OGC/1.0/` | Units: `uom:metre` |
| `fn:` | `urn:arango-sparql:fn#` | This project's search predicates, used as triple patterns |

Geo uses the OGC standard. No standard covers text or vector search, so those
are predicates in this project's namespace, in Jena's list shape. All of it is
ordinary SPARQL 1.1 syntax, which rdflib parses unchanged.

`geof:` and `fn:` are reserved: a name in either that nothing answers is
refused wherever it is written (§6.6, caller-registered predicates). The
library registers no `fn:` predicate itself. The service does (§6.9.4),
and an application that uses the library may register the same handlers under
names of its own, as contextual-data-fabric does with `cdf:matchesText`.

#### 6.9.2 GeoSPARQL functions

```sparql
SELECT ?site ?d WHERE {
  ?site a :Site ; :location ?loc .
  BIND(geof:distance(?loc, "POINT(13.40 52.50)"^^geo:wktLiteral, uom:metre) AS ?d)
  FILTER(?d <= 5000)
} ORDER BY ?d LIMIT 10
```

In version 1 the first argument is a variable bound to a stored geometry and
the second a constant in the query.

| Function | Constant | Stored geometry | AQL | Geo index serves | Status |
| --- | --- | --- | --- | --- | --- |
| `geof:distance(?g, c, uom:metre)` | `POINT` | a point; any other has no distance | `GEO_DISTANCE(c, g)` | `<` and `<=` a number, and nearest-first order | ✅ |
| `geof:sfWithin(?g, c)` | `POLYGON`, `MULTIPOLYGON` | any | `GEO_CONTAINS(c, g)` | a required match | ✅ |
| `geof:sfIntersects(?g, c)` | `POLYGON`, `MULTIPOLYGON` | any | `GEO_INTERSECTS(c, g)` | a required match | ✅ |
| `geof:sfContains(?g, c)` | any (§6.9.3) | a polygon; any other has no answer | `GEO_CONTAINS(g, c)` | never | ✅ |
| Every other `geof:` function; two variables (a spatial join); any other unit | — | — | — | — | refused, `E_GEO` |

Implemented in `translate/geo_functions.py`. The answers are compared with
pyoxigraph's, with and without a geo index, in
`tests/integration/test_geo_functions_live.py`.

- **The constant is written in the call.** A variable bound to a WKT constant
  by `BIND` or `VALUES` is refused in either place: AQL would see a string. A
  template blank (`bindings=`) is replaced before translation, so it may stand
  for the constant. **As built,** the first argument is checked only against the
  variable that was given the constant. One that takes it over through a second
  `BIND`, or an `IF`, is not refused: the function has no value, so a `FILTER`
  on it finds no rows.
- **`geof:distance` is a number** (`xsd:double`) and MAY be used wherever a
  number may: `FILTER`, `BIND`, `ORDER BY`, arithmetic. The other three are
  `xsd:boolean`. The distance is the great-circle distance on ArangoDB's
  sphere, which can differ from the distance on the WGS 84 ellipsoid by about
  0.5 %.
- **Only points have a distance.** GeoSPARQL's distance is the shortest one
  between two shapes; `GEO_DISTANCE` measures from the *centroid* of each. A
  point inside a stored polygon measured 33 km from it. The constant MUST be a
  `POINT`, and a stored geometry of another type MUST give no value rather than
  its centroid's distance.
- **No geometry, no answer.** Where the stored value is missing, null, not a
  geometry, or of a type the table excludes, the function has no value: an
  error in SPARQL's terms (SPARQL 1.1 §17.2). A `FILTER` drops the row, *under
  a negation too*, and `BIND` leaves the variable unbound. AQL does not do this
  by itself: `null <= 5000` and `NOT null` are both true. The translator MUST
  therefore test for null, and where the table says the index serves the query,
  the test MUST keep it. A ternary around the call and arithmetic on the
  distance both lose it. The test MUST NOT compare the result of
  `GEO_CONTAINS` or `GEO_INTERSECTS`: with a geo index, ArangoDB takes
  `GEO_CONTAINS(…) == false` or `!= null` for `GEO_CONTAINS(…)` itself.
- **Same answer with and without an index.** An index changes the cost and
  never the rows. A geo filter with no index behind it runs, with the advisory
  `W_SCHEMA_GEO_INDEX_MISSING` (§6.7).
- **An index of the wrong kind is avoided.** `geoJson` is false unless asked
  for, and ArangoDB uses such an index for a GeoJSON attribute and returns no
  rows. Where the schema analysis shows one, even beside a right one, the
  translator MUST write the form no index serves, with the advisory. A query
  translated without the service's analysis (a hand-written mapping, a CSI
  document, or the library with no bundle) cannot know, and answers as
  ArangoDB does.
- **The index serves only the query's first loop.** ArangoDB answers a geo
  index scan wrongly when it runs again for each row of an outer loop: on
  3.12.12 a distance test finds no rows after the first run, and on 3.11.14 a
  containment test never returns. So the translator MUST write the form an
  index can serve only for a condition required of the document the query's
  first loop scans. A site reached through a relationship, and a test inside
  `OPTIONAL`, `MINUS`, `EXISTS`, `UNION` or a sub-select, are answered without
  the index, and without the advisory, since an index would not help.
- **Boundaries.** A point exactly on a polygon's boundary may be reported
  inside or outside: ArangoDB counts some edges of a polygon in and others out,
  and polygons that only touch may be reported as not intersecting. OGC
  excludes the boundary from `sfWithin` and counts touching as intersecting.
  This difference is accepted (ADR-0004).
- **Edges are geodesics,** the shortest path on the sphere, not straight lines
  on a longitude/latitude map. For a polygon a few kilometres wide the
  difference is negligible. On a 20°-wide box at 60° N the top edge passes
  north of 60.2° at its middle.

#### 6.9.3 WKT constants

A constant is a `geo:wktLiteral`. It becomes a GeoJSON bind value when the
query is translated, so a bad one is refused before anything runs. Every
refusal is `E_GEO` and names the offending text. Status: ✅.

`arango-query-core` holds these rules (`geometry_from_wkt`), because
`arango-cypher-py` needs the same ones for its `arango.geo_*` functions. The
translator turns its `GeometryError` into `E_GEO`.

| Input | Rule |
| --- | --- |
| Geometry types | `POINT`, `LINESTRING`, `POLYGON` and their `MULTI` forms. `GEOMETRYCOLLECTION`, `EMPTY`, and Z or M coordinates are refused |
| Coordinates | Longitude, then latitude, in degrees (CRS84). A longitude beyond ±180 or a latitude beyond ±90 is refused; ArangoDB would accept a latitude of 91 |
| A CRS prefix | `<http://www.opengis.net/def/crs/OGC/1.3/CRS84>` is accepted and means the default. Any other is refused: EPSG:4326 puts latitude first, so ignoring it would search the wrong place |
| Ring direction | Either direction means the same polygon, as WKT defines no direction. The translator MUST write outer rings counter-clockwise and holes clockwise: ArangoDB reads a clockwise ring as *everything outside it*. The direction MUST be judged on the sphere, since a thin ring with long edges can run the other way round on a flat map |
| Rings | A ring that is not closed, has fewer than four positions, or crosses or touches itself is refused. ArangoDB would answer null for every document, and the query would come back empty |
| Several rings | A hole MUST lie inside its outer ring and in no other hole, and the polygons of a `MULTIPOLYGON` MUST NOT overlap, though one may lie in another's hole. Two rings may share a position but not an edge. For a polygon inside another, or a hole inside a hole, ArangoDB would answer *wrongly*, not null |
| The antimeridian | An edge whose ends are 180° of longitude or more apart is refused: planar WKT and a sphere disagree about which way round it goes. So is an edge from one pole to the other. The message says to cut the shape at the antimeridian into its `MULTI` form (as RFC 7946 §3.1.9 does) or, if it is really that wide, to add positions along the edge |
| Size | At most 5,000 positions, in all the different constants of a query together. Checking costs more than linear time, and a query may come from anyone |

**In the results** (✅, `arango_sparql/geometry_terms.py`), a geometry is a
`geo:geoJSONLiteral` (GeoSPARQL 1.1), not an untyped object. CSV carries its
text alone, as it does for every datatype.

- **A declared geometry** (§6.9.5) gives its column a term: WKT text is a
  `geo:wktLiteral`, and every other encoding a `geo:geoJSONLiteral`. That
  literal means longitude and latitude, so with `model: planar` or an SRID other
  than 4326 the value MUST NOT be one: it is `rdf:JSON`, or a plain string if it
  is WKT. The `terms` map of `/translate` and `/execute`, the four formats of
  `/sparql` and `DATATYPE` all say the same (§6.6, "Exact terms"). `/execute`
  rows keep the JSON object.
- **Any other value** is a `geo:geoJSONLiteral` if it is a GeoJSON geometry
  (RFC 7946 §3.1) with no `crs` member. This covers a property that declares
  nothing, `?s ?p ?o`, a column of several kinds, `CONSTRUCT` and `DESCRIBE`.
  It is off for a whole mapping that declares JSON coordinates which are not
  longitudes and latitudes, since a value does not say which kind it is.
- **The text has its members sorted by name,** so that two objects ArangoDB
  finds equal are one term. It is not the text the data was loaded from.
- **A GeoJSON constant is not compared with stored data.** The store holds an
  object and the constant is text, so it would match nothing and not say why.
  A `geo:geoJSONLiteral` or `rdf:JSON` constant in a triple pattern, or in `=`,
  `!=`, `IN` or `sameTerm`, is refused with `E_GEO`; one that `VALUES` joins to a
  stored value, with `E_SPARQL_UNSUPPORTED` (§6.6). A mapping that is one triples
  table is excepted, since it holds the text.
- **Known limits.** For a geometry the mapping does not declare, `DATATYPE` has
  no value. `isLiteral` is false for any geometry read as an object. `STR` gives
  the members in stored order. In `CONSTRUCT` and `DESCRIBE`, stored WKT is a
  plain string.
- **Tested** per format with parsers that are not ours, in
  `tests/protocol/test_results_geometry.py`, and on ArangoDB with every encoding in
  `tests/integration/test_geometry_results_live.py`; the term rules in
  `tests/translate/test_geometry_terms.py`.

#### 6.9.4 Text and vector predicates

```sparql
(?ticket ?score) fn:matchesText (:body "late delivery" 10) .
(?ticket ?score) fn:nearText    (:body "the customer is frustrated" 20) .
```

| Predicate | Subject list | Object list | Library | Service |
| --- | --- | --- | --- | --- |
| `fn:matchesText` | the entity; optionally `?score` (BM25, higher is better) | the property, the words, optionally a limit | ✅ `text_match_handler` | ✅ `service/search.py` |
| `fn:nearText` | the entity; optionally `?score` | the property, the text, `k` (required) | ✅ `near_text_handler` | ✅ `service/search.py`, where a provider is enabled |

- **The property is the text**, the one a reader would name (`:body`), never
  the attribute that holds the embedding. The mapping says which embedding and
  which model stand behind it (§6.9.5).
- **`fn:matchesText`**: every word must occur, after the analyzer of the
  property's view has tokenized both sides. Words that leave no token match
  nothing (issue #159).
- **`fn:nearText`**: the `k` entities whose embeddings are nearest the text's.
  `?score` is the index's own metric: cosine similarity and inner product rise
  with nearness, L2 distance falls, and "nearest" MUST follow the metric. A raw
  vector is not accepted in version 1. There can be fewer than `k` answers.
- **The text is embedded with the model that made the stored embeddings.** A
  different model, or a different number of dimensions, MUST be refused. The
  translator never calls a model provider: its caller supplies the embedding
  function, which is given the index with its embedding space (§6.9.5) and is
  called only when nothing else about the search is left to refuse. In the
  library (✅, `translate/near_text.py`) an embedding of another length, one
  with a value that is not a finite number, and one of all zeros where the
  metric is not L2 are refused with `E_PREDICATE`; ArangoDB scores every
  document 0 against a zero vector and would answer with any `k` of them.
- **The limit and `k` come first.** They count the entity's own matches, before
  the rest of the pattern. "The 10 nearest tickets, open ones only" takes the
  10 nearest and then drops the closed ones, so it can return fewer than 10. A
  query that does this carries the advisory `W_SEARCH_LIMIT_FIRST` (✅,
  `translate/search_limits.py`), from the library too. What narrows a search is a
  `FILTER`, `MINUS`, `VALUES`, a joined group or sub-select, a property path, a
  constant object, another type, or a variable that a second triple also matches.
  Not reported: a `FILTER` on the search's own score, which drops the matches a
  limit would drop first; `HAVING`; `OPTIONAL` and `BIND`; and a property that is
  only read (`:title ?title`), though a match without it is dropped too.
- **Scope comes before the limit.** The class discriminator, the tenant scope
  (§6.5.1) and the graph scope restrict the search *before* its limit or `k`
  is taken, so another tenant's rows neither appear nor use up places.
- **Vector results are approximate**: the index looks in some of its cells
  (`nProbe`), so a near neighbour can be missed. The handler asks for 20, and a
  caller can choose. ArangoDB's own default, 1, found 63 % of the 10 nearest on
  the scale set (15,000 documents in 100 cells); 5 found 98 % and 10 found all.
  A required test holds the default to 90 %. The response MUST say so with
  `W_SEARCH_APPROXIMATE`, in `warnings` on the RPC routes and as a `Warning: 299`
  header on `/sparql`, as `W_RESULT_TRUNCATED` is (✅; a handler of an
  application's own says so with `LoopPlan.approximate`).
- **Scores are not comparable** across predicates, properties or engines. The
  library never adds or compares them.
- One search with a limit or `k` per query in version 1, and the entity's
  loop must be the query's first (§6.6).

**In the service** (✅), every route that translates answers a search
alike: `/translate`, `/explain`, `/execute`, `/profile`, `/nl-*` and `/sparql`
give the same AQL for the same query and ontology.

- The views and vector indexes come from the session's schema analysis only
  (§6.9.5). A mapping sent with the request MUST NOT name one: it is looked up by
  the collection and the field that the request's mapping gives the property.
- **The embedding provider** (✅, `service/embeddings.py`) is any server that
  answers OpenAI's `POST /embeddings`: OpenAI itself, or Ollama, vLLM and others
  in the operator's own network. It is off by default; §17.4 states what it is
  sent, and Appendix A.6 the settings.
  - Each embedding space has its own model. A text whose space has none is
    refused, never embedded by another model.
  - The number of dimensions is checked against the index. Two models can have
    the same number, and then nothing shows that the wrong one is configured.
  - A provider that times out, cannot be reached, refuses, redirects, or answers
    with something else is `503 E_EMBEDDING_UNAVAILABLE`, never a 500. It is not
    retried.
  - Embeddings are cached in memory by model and text, so `/translate` followed by
    `/execute`, or an NL repair, asks the provider once. Failures are not cached.
  - A model that wants a prefix on a search text (E5's `query: `, for example) is
    sent the text without it, and finds less.
- With no session, or while the first analysis runs, an RPC route refuses the
  search with `E_SEARCH_INDEX_MISSING` and says to connect or retry. `/sparql`
  answers `503` then, as for any query (§5.2).
- **On the command line** (✅, `cli.py`), `arango-sparql-py translate query.rq
  --mapping-file schema.json` gives the AQL of `/translate` without a session. The
  file is a saved answer of `/schema/introspect`, or the mapping alone, and is what
  names the views and indexes. `--ontology` supplies the ontology a request would,
  and `--tenant` the tenant. A vector search still asks the embedding provider, if
  one is enabled. The AQL goes to standard output, and advisories and refusals,
  with their codes, to standard error. Without a mapping file a search is refused
  with `E_PREDICATE`.
- **Known limits.** A project's mapping under a control plane (§8.7) is an
  imported ontology, which records no indexes, so both searches are refused there. A
  BM25 score is computed from the statistics of the whole view, so its value
  depends on documents of other classes and tenants, though none of them is
  returned. The NL prompt does not offer searches yet (WP-EXT-NL-PROMPT); one the
  model writes anyway is answered.
- **Tested** on each route in `tests/sparql_protocol/test_search.py`, and on
  ArangoDB, from `/connect` to the answers, in
  `tests/integration/test_search_service_live.py` and
  `test_near_text_service_live.py`. The command line is compared with `/translate`
  in the first two. The provider is tested against a server on
  localhost, in `tests/service/test_embeddings.py`.

#### 6.9.5 Which properties can be searched

The mapping says so; it is never guessed from the shape of a document. The
keys on a CSI property mapping are those proposed in arango-schema-analyzer
#45:

| Key | Content | Status |
| --- | --- | --- |
| `geometry` | `encoding` (`geojson`, `latLonPair` with its two `fields`, `lonLatArray`, or `wkt`), `model` (`geography` or `planar`), `srid` | ✅ |
| `embedding` | On the property that holds the vectors: `of` (the text they were made from), `space` (a name for the model that made them), `metric`, `dimensions`, `index` | ✅ |

- The reader accepts a key **before** any producer writes it: a CSI property
  mapping is strict (§6.2), so a producer that went first would have every
  document refused. A document that uses either key declares `csiVersion`
  `"1.3"`. No producer writes that version yet (#45).
- `encoding` is required; `model` defaults to `geography` and `srid` to 4326.
  `fields` names the latitude's field, then the longitude's, each as one
  literal name or as a list with one name per level (`["at", "lat"]`). A key,
  value or combination this section does not name is refused when the mapping is
  read, and so is `multiValued` with an array or a pair.
- GeoJSON, a `[longitude, latitude]` array and a latitude/longitude pair are
  answered (✅). An array or a pair is turned into a GeoJSON point where it is
  read, so a join, a sub-select or a result sees one kind of geometry. A
  document without two numbers there (one missing, or an array with a height)
  has no value for the property. A property stored as WKT text is refused in a
  `geof:` function, because ArangoDB answers null for it. So is one with
  `model: planar` or an SRID other than 4326, whose coordinates are not
  longitudes and latitudes. Its value can still be selected (§6.9.3), except a pair's,
  which has no GeoJSON form. The refusal follows the value through a `BIND`, a
  sub-select, an aggregate and a property path. A geometry held in a triples
  table (`RPT`) is refused: its value is a string.
- Classes that share a property MUST store it alike. Two encodings for one
  property are refused when it is used.
- The index that serves each encoding, as a required test (§6.9.2):

  | Encoding | Geo index |
  | --- | --- |
  | `geojson` | on the attribute, with `geoJson: true` |
  | `lonLatArray` | on the attribute, with `geoJson: true` (without it, ArangoDB reads the latitude first) |
  | `latLonPair` | on the two fields, the latitude first |
- A property used in a `geof:` function with no `geometry` declaration is read
  as GeoJSON, so that a mapping written before this section works. An array
  there has no value: nothing says which coordinate comes first, and ArangoDB
  would take it as longitude, latitude.

- **`embedding` links a text to its vectors.** A query names the text
  (`:body`), and the database does not say which of a document's texts a vector
  was made from, nor by which model. So the mapping has to:
  `"bodyEmbedding": {"embedding": {"of": "body", "space": "tickets-minilm-v2"}}`.
  `of` is this project's addition to the key proposed in #45, and MUST be
  another property of the same class. `metric` is `cosine`, `l2` or
  `innerProduct`. Every part is optional; an unknown key or a malformed value is
  refused when the mapping is read. Metric and dimensions come from the index
  itself where the mapping records it, and otherwise from the declaration,
  which then also has to name the `index`. The declaration has no `phys:`
  annotation, since nothing reads one.
- **In the service the operator states the link** (✅), in `EMBEDDING_SPACES`
  (Appendix A.6): an analysis cannot know it, and a request cannot say it. It is
  given for one database, because another can have the same class and properties
  with embeddings of another model. It is added to the analysed schema where a
  session reads it, so `/schema/introspect` shows it. A link to a property the
  analysis did not find is logged once and has no effect.

**What an index serves** is recorded on the class, when the service analyses a
database, or by hand:

| Key on an entity | Content | Status |
| --- | --- | --- |
| `textIndexes` | A list of `view`, `analyzer` and `fields` (nested ones dotted). Read from `arangosearch` and `search-alias` views | ✅ |
| `indexes`, type `geo` | ArangoDB's `geoJson` flag beside `fields` and `name` | ✅ |
| `indexes`, type `vector` | ArangoDB's `params`: `metric` and `dimension` | ✅ |

A view is not listed among `indexes`: consumers take index hints from there.

A field is recorded for text search only where `fn:matchesText` would answer
rightly (§6.9.4), as a required test against a server:

- its analyzer splits text into words. `identity` compares whole values, and
  n-grams (`edgeNgram` too) match other words: "delivery" finds "deliverance";
- the analyzer stores frequencies; without them every score is 0;
- the property has one value, as far as the mapping says. ArangoDB finds words
  spread over the elements of an array, though no one value has them all.

**One catalog** (`schema/search_catalog.py`, ✅) lists the searchable
properties of each class from these keys, and nothing else, so that the
translator, the editor and the NL prompt cannot disagree.

- A geometry is listed when its declaration can be answered, with or without an
  index. Undeclared, it is listed only where a geo index made with
  `geoJson: true` serves it.
- A text with embeddings is listed as searchable by vector (`Ticket.body`). An
  embedding linked to no text is listed under its own name, and
  `fn:nearText` cannot use it.
- Text and vector need an index. When several serve one property, the first
  recorded is used: views in order of name, for an analysed database.
- A property is listed for a class only when the mapping gives that class the
  property, also where several classes share the indexed collection. A mapping
  that lists no properties, as the heuristic one (§6.3.1), has an empty catalog.
- Its rules and its reading of the database are in
  `arango_query_core.search_catalog`, which `arango-cypher-py` is to use too.
- View, index and analyzer names go to the translator only. The editor and the
  prompt get `Class.property` (§17.4).
- The service registers both handlers from it (§6.9.4). So does the
  editor's vocabulary (✅, §10.2.1). The prompt (WP-EXT-NL-PROMPT) is to follow.

#### 6.9.6 Refusals

| Code | When | Status |
| --- | --- | --- |
| `E_PREDICATE` | An unknown `fn:` name; a search predicate used as a function or in a property path; wrong arguments; an entity the seam cannot shape (§6.6) | ✅ |
| `E_GEO` | An unsupported function, unit, argument, constant (§6.9.3) or stored encoding (§6.9.5); a GeoJSON constant compared with stored data (§6.9.3) | ✅ |
| `E_SEARCH_INDEX_MISSING` | The service has no text or vector index for the property, or the server was started without vector indexes. The message names the property, the kind of index to create and the properties that can be searched, never a collection, field or view, because the repair loop sends it to the language model (§17.4). A handler registered directly through the library keeps `E_PREDICATE`, unless its caller passes `missing=` | ✅ |
| `E_EMBEDDING_UNAVAILABLE` | No embedding provider is enabled, it timed out or failed, no model is configured for the property's embedding space, or its dimensions do not match. In the service it is a 503 | ✅ |

A search never falls back to something weaker, such as a `CONTAINS` scan in
place of a missing text index.

---

## 7. NL → SPARQL pipeline

`arango_sparql/nl2sparql/` mirrors `arango_cypher/nl2cypher/` with the
deliberate differences enumerated below.

### 7.1 Top-level decisions

| Concern | Decision |
| --- | --- |
| Output language | Any SPARQL 1.1 query form. A generated SPARQL Update fails translation (422, §8.6 T9), so `/nl-translate` is read-only |
| Schema delivery to the LLM | The ontology Turtle **as supplied, including its `phys:` storage annotations** (collection names, mapping styles), then a conceptual summary (§7.2) that carries none. The system prompt says `phys:` terms are not data. No stored values, rows or credentials are sent. **Not built:** removing the `phys:` annotations before the call (§17.4). |
| LLM prompt-prefix caching | The stable system text and the ontology come first, so OpenAI's automatic prefix cache (≥1024 tokens) hits across NL turns. The Anthropic client sets no `cache_control`, so nothing is cached there. `cached_tokens` is on the `llm_call` log line (§9.2), not in the response. |
| Repair loop | Up to `max_repairs` round-trips per request (default 2, at most 5, lowered by the operator's `NL2SPARQL_MAX_REPAIRS_CAP`; see §7.3 for the algorithm and the budget). Each repair feeds the LLM the previous SPARQL plus the `SparqlError.code` + sanitised message. |
| Provider selection | Env-driven. `NL2SPARQL_PROVIDER` takes precedence over the Cypher-style `LLM_PROVIDER` so a single-shell setup that already configured the Cypher service doesn't need duplicate vars. |
| Cost accounting | Per-call USD estimate via a static pricing table (`cost.py`); the response surfaces `cost_usd` so the UI can render running totals; the metric `arango_sparql_llm_cost_usd_total` (§9.5) is the running total by provider and model (no tenant label). |
| Failure-as-outcome | Pipeline returns `PipelineOutcome` with empty `aql` + `W_NL_TRANSLATION_FAILED` warning rather than throwing. The route layer maps empty-AQL outcomes to a 422 with the same provenance fields as success, plus `warnings` holding only server-written warnings (today `W_NL_REPAIRS_CAPPED`); failure text reaches the 422 only sanitised, as `error`. |

### 7.2 Prompt structure

Every NL call assembles the prompt from four blocks **in this order**
(the order matters for prefix-cache hit-rate):

```text
1. SYSTEM block
   ─────────────
   "You are a SPARQL 1.1 expert. …" with the rules: only classes and
    properties the ontology or the summary declares, `phys:` terms are
    not data, SPARQL 1.1 only, declared prefixes, one query in a fenced
    ```sparql block (`prompt.py::_SYSTEM_PROMPT`).

2. SCHEMA block (see §17.4)
   ────────────────────────
   The ontology Turtle as supplied, then a "## Schema summary" built from the
   analyzer's mapping — each class with up to 8 of its data properties,
   then each relationship, all as prefixed names in the ontology's `:`
   namespace (the summary has no collection names, mapping styles or phys: terms):
     :Person — :name, :email
     :Organization — :name
     ?a :worksFor ?b   (?a a :Person ; ?b a :Organization)

3. EXAMPLES block (up to 3 NL ⇄ SPARQL pairs, retrieved for the
   ─────────────  question from `nl2sparql/fewshot_bank.yml`)
   Q: List all people who work for "Acme".
   A: ```sparql
      PREFIX : <https://example.com/>
      SELECT ?p ?name WHERE {
          ?p a :Person ; :name ?name ; :worksFor ?o .
          ?o :name "Acme" .
      } ```

4. USER block
   ──────────
   <user's natural-language question, plus the error on a repair>
```

Blocks 1 and 2 are the same for every question on a schema, so a provider's
prefix cache can reuse them. Blocks 3 and 4 change with the question.

The schema summary is rendered by
`arango_sparql.nl2sparql.schema_summary.build_schema_summary(bundle, namespace=…)`,
a port of `arango-cypher-py`'s `_build_schema_summary` (SPARQL prefixed names
instead of Cypher labels). The bundle is the connected session's cached analyzer
mapping (`/nl-translate`, `/nl-explain`, `/nl-execute`); it is read cache-only
and never waits on an analysis (§6.3.5), and it is omitted when there is no
session or no `:` namespace. It was load-bearing while the analyzer's OWL
export declared no datatype properties (arangodb-schema-analyzer < 0.15.1):
on prod.demo `IAM` (1,576 fields) the model guessed `:fileName` (0 rows) where
the summary gives `:file_name` (the real answer). From 0.15.1 the OWL declares
every field as `owl:DatatypeProperty` (a union domain when several classes
share a name); the summary remains the compact per-class index the prompt
leads with (`MAX_PROPS` per class, relationships with their endpoints). The cache
hit rate is `cached_tokens / prompt_tokens` on the `llm_call` log line.

### 7.3 Repair-loop algorithm

```text
PipelineOutcome run(question):
    schema      = active conceptual schema (already cached in-process)
    prompt      = build_prompt(SYSTEM, SCHEMA(schema), EXAMPLES(schema), USER(question))
    sparql      = llm.complete(prompt).strip_fences()

    for i in range(max_repairs):
        try:
            translate_result = translate(sparql)
            return PipelineOutcome.ok(
                sparql=sparql,
                aql=translate_result.aql,
                bind_vars=translate_result.bind_vars,
                warnings=translate_result.warnings,
                cost_usd=accumulated_cost(),
            )
        except (SparqlParseError, UnsupportedSparqlError, SchemaResolutionError) as e:
            repair_prompt = build_repair(prompt,
                                         previous_sparql=sparql,
                                         error_code=e.code,
                                         error_msg=sanitize(e.message))
            sparql = llm.complete(repair_prompt).strip_fences()

    return PipelineOutcome.failed(
        last_error=e,
        warning="W_NL_TRANSLATION_FAILED",
        cost_usd=accumulated_cost(),
    )
```

Properties:

* The repair loop is **bounded** — a request makes at most
  `max_repairs + 1` LLM calls. `/nl-translate`, `/nl-explain` and
  `/nl-execute` take `max_repairs` from the request body (default 2,
  validated to 0–5, so a request outside that range is rejected;
  `service/models.py`). `NlPipeline(max_repairs=…)` defaults to 2 and
  clamps to `[0, cap]`, where `cap` is the operator's
  `NL2SPARQL_MAX_REPAIRS_CAP` (Appendix A.6; unset, and at most,
  `MAX_REPAIRS_CEILING` = 5), and hands the result to arango-query-core's
  `NLQueryEngine` as `max_retries` (`nl2sparql/repair.py`). A budget the
  cap lowers is not applied silently: the response carries
  `W_NL_REPAIRS_CAPPED` naming what was asked and what was allowed (on a
  200 in `warnings`, on a 422 in `detail.warnings`), and the service logs
  a warning. `NL2SPARQL_MAX_REPAIRS` (Appendix A.6) sets the budget only
  of a `RepairLoop` built without one; the service always passes the
  request's value, so it never applies to `/nl-*`.
  Asserted by `tests/nl2sparql/test_pipeline.py`
  (`test_repair_exhausted_returns_failure_outcome`,
  `test_max_repairs_zero_disables_loop`, `TestRepairLoopBudget`,
  `TestRepairCap`) and `tests/test_service_nl_routes.py`
  (`test_nl_translate_cap_lowers_the_request_budget_and_says_so`,
  `test_nl_translate_cap_is_reported_on_a_422`).
* **Split budget** — a caller of `NlPipeline` that sets
  `max_execution_retries` gives postcondition rejections (§7.3.1) a
  budget of their own: syntax repairs spend `max_repairs`, rejections
  spend `max_execution_retries`, the loop stops when the failing kind has
  spent its own, and a request makes at most
  `1 + max_repairs + max_execution_retries` LLM calls
  (`NLQueryEngine.generate`). Unset (`None`, the default) keeps the one
  shared budget above. The service never sets it; the NL eval harness's
  feedback-retry arm does (`tests/nl2sparql/eval/feedback_retry.py`).
* Each repair sends the same system prompt again, so a provider's prefix
  cache can serve it, and adds the previous query and the typed error to
  the user turn.
* The repair prompt **never** includes raw bodies of other tenants'
  data (per §17.3 and §17.4 — only the user's own SPARQL and the
  parser's typed error code/message).
* On final failure the 422 carries the error and its code, `llm_calls`,
  `repaired`, cost and latency. It does not carry the attempts, and they
  are not logged (§17.3).

#### 7.3.1 Semantic postconditions (caller-supplied invariants)

The bounded repair loop above corrects a query that fails to **parse or
translate** (`SparqlParseError` / `UnsupportedSparqlError` /
`SchemaResolutionError`). A third class of defect escapes it: a query that
parses, translates, and returns *plausible* results while being
**semantically wrong** — an unbounded `SELECT` that streams the whole graph,
a projected variable the `WHERE` body never binds, an aggregate over the
wrong rows. No syntactic check catches these and no reviewer necessarily
sees them in a demo.

A **postcondition** is a caller-supplied invariant enforced through the
*same* bounded budget as parse and translate, unless the caller splits it
(`max_execution_retries`, §7.3). It is a small object exposing
`code`, `check(query, *, context) -> PostconditionViolation | None`, and
`prompt_section() -> str`. The mechanism is language-agnostic and lives in
the shared engine (`arango_query_core.nl.postconditions`; enforced inside
`NLQueryEngine.generate`), so `nl2sparql` and `nl2cypher` share one
implementation. Semantics:

* Postconditions run **only after** `validate()` (parse + translate)
  succeeds — a retry is never spent on an already-broken query.
* The rule is **announced once** in the cacheable system prefix
  (`prompt_section`), so the model aims to satisfy it up front rather than
  only being corrected after breaking it.
* A violation is **fed back** into the next prompt exactly like a parser
  error (`reason` + `suggested_hint`), so the loop can *correct* the query.
* The **first** violation wins; a check that **raises** is treated as a
  violation, not an outage (fail closed).
* On budget exhaustion the loop **fails closed** — it returns the failure
  (`method="llm_failed"`, reason + stable `code`), never a valid-but-wrong
  query. The `max_repairs + 1` LLM-call ceiling is unchanged;
  postconditions share it, they do not add to it, except where a caller
  sets `max_execution_retries` (§7.3), which gives them a budget of their
  own and raises the ceiling to `1 + max_repairs + max_execution_retries`.
* **Soft postconditions** (`PostconditionViolation.soft`, arango-query-core
  ≥ 0.2.3) are the one exception. A soft violation is retried like any other,
  but on exhaustion the engine returns the **first candidate whose only
  objection was soft**, instead of failing. Use it for a check like "returned
  no rows", where empty is sometimes the true answer. The objection is never
  dropped: `NlPipeline` adds a `W_NL_SOFT_POSTCONDITION` warning, and
  `nl_to_sparql` puts it in `explanation`. A hard violation, and both shipped
  invariants below (which are hard), still fail closed.

Callers pass invariants via `nl_to_sparql(..., postconditions=[...],
postcondition_mapping=...)` or, for the service pipeline,
`NlPipeline(..., postconditions=[...])`. The pipeline takes no mapping
(neither shipped invariant reads one), and with no postconditions — the
default — its loop is unchanged. Two illustrative SPARQL invariants ship in
`arango_sparql/nl2sparql/postconditions.py` — `RequireResultLimit` (every
`SELECT` must bound its result set with `LIMIT`; optional `max_rows`
ceiling) and `ForbidUnboundProjection` (every explicitly projected variable
must be bound in the `WHERE` body). Both inspect the rdflib algebra (never a
hand-rolled parser) and are scoped to `SELECT`. See **REQ-nl-postconditions**.

A third, **soft** check ships in `arango_sparql/nl2sparql/values.py`:
`ValueCheck`. Its job is a filter value the data never holds, such as
`"Active"` for a stored `active`, `"Q3"` for `2022-Q3`, or a quoted string
compared with an integer column. That query runs and returns nothing, or a
confident `0`.
- **What the caller supplies:** each property's complete distinct values
  (`PropertyValues`), keyed by the IRI local name.
- **What it checks:** each plain string literal the query compares a property
  with: a triple object, a `FILTER` `=` in the same or an enclosing group, or
  a `VALUES` row. A `!=` (or negated `=`), `IN`, `CONTAINS`, an `EXISTS` body,
  a filter outside a `MINUS` on a variable bound only inside it, a filter in a
  `UNION` branch on a variable only the other branch binds, and a filter on a
  variable a sub-`SELECT` binds but does not project (or inside a sub-`SELECT`
  on one bound only outside it) are not checked. A `VALUES` row in a `UNION`
  branch is matched to its own branch or the patterns around the `UNION`,
  never the other branch. It flags a literal that is `absent`, matches only
  in another `case`, or is the wrong `type`.
- **On a flag:** it asks for one repair, with the values in the hint. It is
  soft because a value can be absent by the question's own premise.
- **The prompt section:** `values_prompt_section` lists categorical
  properties up front (strings, at most 20 values, repeated). Place it after
  the grammar section; `announce_values=True` renders it instead at the end of
  the prompt, as postcondition sections are.
- **Values must be the asker's.** The section, the hint and the flag itself
  all reveal values. A caller with row-level access control builds them per
  call from rows the asker may read, or omits those properties.
- **Values go to the LLM provider.** This is the one library path that
  sends tenant data to the provider, which §17.4 otherwise rules out. It is
  the caller's opt-in, and the service's own routes never enable it (see
  §17.4).
- **Off by default:** without it, nothing changes.

#### 7.3.2 Built-in validation rule: mis-prefixed names

Besides parse and translate, the validate step rejects a generated query
whose undeclared property has a local name containing `:` — a prefixed name
pasted after another prefix, almost always one of the ontology's `phys:`
storage annotations (`:phys:typeValue`). Such a query translates (the
local-name fallback, §6.7 `W_SCHEMA_UNMAPPED_IRI`) yet is wrong: it reads
storage metadata as data. It fails validation with `E_NL_MISPREFIXED_TERM`
and a message explaining that `phys:` terms are not data, so the bounded
repair loop corrects it (`nl2sparql/engine_adapter.py::SparqlAdapter.validate`).
The system prompt states the same rule up front. Undeclared *plain* names
(`:file_name`) still validate: an ontology from an analyzer before 0.15.1, or a
hand-written one, may not declare every field. Observed on
prod.demo IAM, 2026-10-08 ("What are the different types of AWS security
documents available?").

### 7.4 Evaluation methodology

NL evaluation lives under `tests/nl2sparql/eval/` and is gated behind
`RUN_EVAL=1`. Its [README](../../tests/nl2sparql/eval/README.md) is the
operating manual; this is the contract.

1. **Cases.** `corpus.yml` (hand-written questions with gold SPARQL), plus
   vendored CK25 and QALD-9-plus subsets. Models, providers and judges are
   named configurations in `configs.yml`.
2. **Equivalence.** Never string equality. The default judge compares the
   canonical algebra of the generated and gold queries; the `execution` judge
   runs both in `pyoxigraph` and compares the answers.
3. **Per PR.** CI's `eval` job runs the scripted configuration, which replays
   recorded answers and needs no key. It fails when the pass rate drops below
   `baseline.json`, when a case that passed there fails, or when a new case
   does not pass.
4. **Live sweeps** against a real model are run by hand (they cost money). Their
   reports are gitignored, apart from the two generation reports committed as
   evidence.

**Not built:** pass@1 and pass@k, cost and tokens per pass, the repair rate, and a
set of at least 100 hand-curated cases stratified by class type, clause
complexity, physical model and length.

### 7.5 Query suggestions (`/nl-samples`)

The workbench seeds its NL "Ask" box with example questions so a new user
isn't faced with an empty prompt. `POST /nl-samples`
(`{ ontology_ttl?, count?, use_llm? }` → `{ queries: string[], elapsed_ms }`)
generates these from the active schema, implemented in
`arango_sparql/nl2sparql/samples.py::suggest_nl_queries`.

- **LLM-written when a provider is configured** (`use_llm`, default true,
  which the workbench sends). The schema is handed to the LLM with a
  suggestions-only system prompt; output is cleaned (`_parse_llm_lines`
  strips list markers/quotes, drops too-short or query-shaped lines) and
  capped to `count`. The model is shown class and relationship names only
  (`nl2sparql/samples.py::conceptual_brief`), never the ontology's `phys:`
  annotations or collection names — those are storage, and a prompt that
  contains them produces questions about the mapping rather than the data.
- **Schema-derived otherwise (always available).** The rule-based path
  walks the ontology via `owl_graph_view` (classes, object properties)
  and fills in templates ("Show 10 {label}", "How many {label} are there?",
  "For each {src}, show the {dst} they {verb}"). It needs no LLM and no DB, so
  suggestions work the moment an ontology is loaded, and any LLM failure falls
  back to it.
- **Rate-limited** under the NL tier (§8.3) and **endpoint-timed**
  (§9.1). The UI refetches when the `(database, ontology)` pair changes
  and merges results with the user's recent NL history into the dropdown
  (§10.12).

### 7.6 LLM provider resolution

`get_default_client()` selects a provider/model/key from the environment,
mirroring the sister `arango-cypher-py` policy so a single `.env` drives
both services:

1. **Explicit selector** — `NL2SPARQL_PROVIDER` (or generic
   `LLM_PROVIDER`), one of `openai` / `openrouter` / `anthropic`.
2. **Inference** when unset — from `NL2SPARQL_MODEL` (a `claude…` model
   ⇒ Anthropic), else from whichever key is present.
3. **Key resolution with fallback** — the `NL2SPARQL_API_KEY` variant is
   tried first, then the **de-facto-standard** `OPENAI_API_KEY` /
   `ANTHROPIC_API_KEY` / `OPENROUTER_API_KEY`. This lets an environment
   already configured for the Cypher service enable this pipeline with no
   duplicate, prefixed keys.
4. Returns `None` (⇒ the `/nl-*` routes surface `503
   E_NL_PROVIDER_UNAVAILABLE`) when no usable key can be resolved. There
   is deliberately **no** rule-based NL→SPARQL fallback — unlike NL
   *suggestions* (§7.5), translating a question without an LLM has no
   safe analogue.

**Claude models.** Claude models from Opus 4.7 on answer a non-default
`temperature` with an HTTP 400, and the Claude 5 family thinks before it
answers, which counts towards `max_tokens`. The Anthropic client therefore
sends those models no `temperature`, and defaults to 16,000 output tokens and
a 120 s timeout. Models up to Opus 4.6, Sonnet 4.6 and Haiku 4.5 keep
`temperature`, 4,096 tokens and 30 s. The older models are the ones listed in
code (`nl2sparql/client.py`), so a new model needs no change here. A reply the
model declined to give, or one whose tokens all went on thinking, is reported
as a failed LLM call and is not sent to the repair loop as a wrong query.

### 7.7 Mined examples (saved-query mining, build-time)

Ported from `arango-cypher-py` (its PRD's "Mined examples";
`arango_cypher/query_mining`). `arango-sparql-py mine-examples` turns a
database's own saved AQL — the graph visualizer's saved queries (`_queries`)
and canvas actions (`_canvasActions`), and the query editor's saves
(`_editor_saved_queries`), with their names and descriptions — into verified
NL → SPARQL examples (`arango_sparql/query_mining/`):

- a saved query whose EXPLAIN plan writes MUST NOT be executed; every source
  and candidate run is read-only, bounded server-side (30 s) and read to at most
  2 000 rows — more is *too large to compare*, never compared on a prefix;
- canvas actions run on selected nodes, so start vertices are sampled from
  vertices that have edges in the graph, from collections the action's own text
  names first;
- the LLM drafts a question and a SPARQL **SELECT** over the ontology — the
  prompt carries the NL schema summary (§7.2) and a physical → ontology name
  table, terms as `:Name` in the ontology's default namespace, values inline;
  the provider is an explicit flag (`--provider openai|anthropic|openrouter`,
  each reading its own key, then `NL2SPARQL_API_KEY`), never inferred;
- the draft is translated with the resolver the Workbench uses (the bundle's
  OWL merged with its physical mapping), run, and kept only if it returns **the
  same resources** as the saved query — not merely non-empty. SPARQL binds a
  resource's *identity* (`_uri`, else `_id`: `builder.subject_ref`), not the
  document, so the saved query's documents are mapped to those identities
  first, one `DOCUMENT()` lookup through that same expression; an edge counts
  through its endpoints (SPARQL binds no edge documents). Rows with no
  resources compare by **value** — an order-free multiset per row, since AQL
  names its columns and SPARQL its variables — floats to 6 places. Verdicts:
  `identical`, `same_vertices` (the saved query also returned edges),
  `same_values`; anything else fails. A failed draft (no JSON, not a SELECT —
  decided by rdflib's parser —, does not translate, does not run, different
  results) is fed back with its reason, up to three times;
- verified examples are stored in the mined database (`arango_sparql_examples`,
  configurable via `ARANGO_SPARQL_EXAMPLES_COLLECTION`) with provenance —
  source query and fingerprint, verdict, the mapping's shape hash
  (`bundle_shape_fingerprint`) and the model — one per saved query: re-mining
  replaces it, a query that no longer verifies loses it, a provider failure
  keeps it. The collection, like arango-cypher-py's `arango_cypher_examples`,
  is hidden from schema analysis and the fingerprints (§6.3.3);
- the service serves them without an LLM (`GET /examples`), and the Workbench
  shows them first in Sample Queries ("From this database", naming the saved
  query) and after the user's own history in the Ask suggestions (§10.12).
  They are **not** few-shot examples until an eval run justifies the prompt
  change, as in `arango-cypher-py`.
- a saved query mining has not verified is still offered as an Ask prompt.
  `GET /examples` returns `prompts`: the saved query's name
  (`query_mining/harvest.py::suggestion_prompts`). The description is not
  sent.
  Builtins (the name ends with `(default)`) and editor placeholders
  (`Untitled…`) are skipped, a query that already has a verified example
  is not repeated, and an ARN in the name is removed. The prompt
  is those words only — the query text and its bind values are not
  returned. The workbench lists them after the verified examples and
  before the schema-derived samples (§10.12), and filters them by the
  selected graph the same way it filters examples.

Tests: `tests/test_query_mining_{source,generate,store,cli}.py`,
`tests/test_examples_endpoint.py`, `ui/src/utils/minedExamples.test.ts`, and
end to end on ArangoDB `tests/integration/test_query_mining_live.py` (the real
command, real analyzer, mixed `_uri`/`_id` identities, a writing query that
never runs).

### 7.8 Ontology query templates (ADR-0018)

`translate(..., bindings=)` fills template blanks (`?name` or `$name`) the
way SHACL 2017 defines pre-binding (Appendix A): each value replaces its
variable in rdflib's parse tree before `translateQuery`
(`arango_sparql/translate/prebind.py`), so a blank works wherever a constant
does: a triple, a FILTER, a sub-query, EXISTS, a predicate or a class. The
value reaches ArangoDB as a bind parameter, never as query text. As ADR-0018
D4 requires, SHACL's rules are enforced: a query with blanks may not use
`MINUS`, `SERVICE`, `VALUES` or `AS ?blank`, and every sub-query returns
every blank. A blank named `$this`, `$shapesGraph` or `$currentShape`, or a
name the query does not use, is refused (`TemplateBindingError`,
`E_TEMPLATE_BINDING`), never translated with the blank ignored.
`arango_sparql/templates.py` checks one
template against an ArangoDB source: it refuses SPARQL Update, translates
with those bindings, and optionally executes the AQL read-only under the
mining row and time caps. A failed check is logged and skipped. Relational
and Ontop checks stay in the fabric.

---

## 8. Multitenancy & security

### 8.1 Sessions

- In-memory dict keyed by an opaque token returned from `POST /connect`.
- TTL: `SESSION_TTL_SECONDS` (default 1800 — Appendix A.3).
- Capacity: `MAX_SESSIONS` (default 100 — Appendix A.3), LRU-evicted.
- Token transport: prefer `X-Arango-Session` (the ArangoDB platform proxy
  rewrites the standard `Authorization` header before forwarding to BYOC
  containers), fall back to `Authorization: Bearer …`.

### 8.2 Public-mode posture

`ARANGO_SPARQL_PUBLIC_MODE` (`1`, `true`, `yes` or `on`) flips the service's stance from "trusted
local dev" to "untrusted internet exposure". When set:

- Session auth is mandatory on every DB-bound endpoint (including the new
  Protocol `/sparql` endpoint).
- The heuristic schema detector is not allowed (§6.3.4).
- The `/connect` SSRF guard additionally rejects RFC1918 / loopback /
  link-local / ULA literal IPs unless explicitly allowlisted via
  `ARANGO_SPARQL_CONNECT_ALLOWED_HOSTS`.

A value that is not a boolean leaves public mode **off** and logs a warning.

In every mode, CORS credentials are off when `CORS_ALLOWED_ORIGINS` is `*` (asking
for both refuses to start), and a request-validation 422 logs no body preview.

### 8.3 Rate limits

**Design (not built; *As built* below is what runs).** Two token-bucket
*families* (compute and LLM), each with two *tiers* — the request is
rate-limited at whichever tier matches first:

| Tier | Keyed by | Purpose | Default (compute / LLM) |
| --- | --- | --- | --- |
| **Pre-session** | `Authorization` header → source IP → literal `"anon"` | Protects the service when no session is bound yet (e.g. an unauthenticated `/sparql` smoke test, or a `/connect` storm). Lower default ceiling. | `COMPUTE_RATE_LIMIT_ANON_PER_MINUTE` (default `100`) / `NL_RATE_LIMIT_ANON_PER_MINUTE` (default `10`) |
| **Per-session** | Session token (`X-Arango-Session` / `Authorization: Bearer`) | Once a `/connect` succeeds, the session bucket replaces the pre-session bucket for that client. Higher default ceiling. | `COMPUTE_RATE_LIMIT_PER_MINUTE` (proposed `300`) / `NL_RATE_LIMIT_PER_MINUTE` (proposed `30`) |

In the design, a 429 response carries `Retry-After` (seconds) plus `X-RateLimit-Tier`
(`anon` or `session`) so clients can distinguish "I should authenticate"
from "I'm sending too much under my session". The pre-session ceilings
are tuned conservatively so an unauthenticated browser cannot exhaust
the per-replica session table by spamming `/connect`.

**As built** (`service/security.py` `_client_key`, `_check_*_rate_limit`;
the two-tier design above is not built). One bucket per client in each
family, `COMPUTE_RATE_LIMIT_PER_MINUTE` (100) and `NL_RATE_LIMIT_PER_MINUTE`
(10). The client is, in order:

1. under a control plane, the verified context's tenant, project and user
   (§8.7);
2. a live session this service issued, from `X-Arango-Session`, else an
   `Authorization: Bearer` session token (the key holds its SHA-256, never
   the token);
3. the client address: the peer's, or the first `X-Forwarded-For` entry when
   the peer is a proxy named in `FORWARDED_ALLOW_IPS` (uvicorn's setting,
   default `127.0.0.1`; every launcher leaves it to that variable).

A request whose `Authorization` names no live session counts against its
address, and an `X-Forwarded-For` from a peer not named there is ignored: a
client cannot buy a fresh budget by sending a new made-up header with each
request. Behind a proxy or gateway, set `FORWARDED_ALLOW_IPS` to its address;
otherwise every request without a session counts against the proxy's address.
A 429 carries no `Retry-After` or `X-RateLimit-Tier` header yet. Asserted by
`tests/security/test_rate_limit_key.py` and
`tests/security/test_forwarded_for.py`.

Endpoint coverage, as built:

| Family | Endpoints |
| --- | --- |
| Compute | `/translate`, `/validate`, `/execute*`, `/explain`, `/profile`, `/sparql`, `/mapping/*`, `/schema/*` except `/schema/status`, and `/nl-execute` |
| LLM | `/nl-translate`, `/nl-explain`, `/nl-execute` (counted in both), `/nl-samples` |

### 8.4 SSRF guard on `/connect`

- Rejects literal cloud-metadata hosts/IPs (AWS, Azure, GCP,
  Alibaba, OpenStack, DO) in every mode.
- In public mode, additionally rejects literal private IPs.
- `ARANGO_SPARQL_CONNECT_ALLOWED_HOSTS` (comma-separated host strings) names
  hosts that **skip** this guard, the metadata check included. It does not
  restrict `/connect` to them.
- Deliberately does **not** perform DNS resolution (DNS rebinding /
  blocking-IO probe risk).
- Recognises every spelling of an address that reaches it without DNS: the
  resolver reads decimal (`2852039166`), hex (`0xA9FEA9FE`), octal and short
  (`169.254.43518`) IPv4 forms, so the guard reads them the same way
  (`inet_aton`, which parses and never resolves); an IPv4-mapped IPv6 address
  (`[::ffff:169.254.169.254]`) is checked as its IPv4 address; a final dot
  (`metadata.google.internal.`) is dropped before matching. Asserted by
  `tests/security/test_ssrf_guard.py`.

### 8.5 Error redaction

All error messages reaching the client (and most reaching logs) pass through
`_sanitize_error`, which redacts URLs, IPv4 addresses with or without a port, key-value
credential forms (`password=…`, `api_key=…`), and `Authorization: …`
headers. Pydantic 422 validation responses use `_sanitize_pydantic_errors`
to additionally redact the echoed `input` field.

### 8.6 Threat model (STRIDE)

This subsection is **normative** for v1.0. Operators MUST review it
before public exposure. The **Asserted by** column names the tests that hold
each mitigation in force, or says why there are none: **Process:** (the
mitigation is the operator's or CI's) or **Not built:** (the Mitigation cell
says what is missing). `tests/security/test_threat_model_table.py` fails when
a row cites no test and says neither, or when anything this section cites
does not exist; it cannot judge whether a cited test asserts the claim, which
review does.

**Trust boundaries** (numbered for reference in the table below):

1. **Client ↔ service** — untrusted in `PUBLIC_MODE`, trusted on
   single-tenant local dev.
2. **Service ↔ ArangoDB** — service is a trusted client of ArangoDB; the
   per-tenant DB user provides the underlying authorisation.
3. **Service ↔ analyzer** (`arangodb-schema-analyzer`) — in-process
   library call; trust boundary collapses, but analyzer reaches out to
   ArangoDB on the service's behalf — see §6.3.2 hard-dependency
   contract for the allowlist.
4. **Service ↔ LLM provider, and ↔ embedding provider** (§17.4) — egress to a third-party HTTPS endpoint
   carrying user-supplied prompts; treated as semi-trusted (we trust the
   transport, not the response — see prompt-injection row).
5. **Service ↔ Prometheus / OTel collector** — in-cluster only; metrics
   port (`:9090`) MUST NOT be publicly exposed.

**STRIDE matrix.** Every row is either mitigated in v1.0 or explicitly
deferred / accepted (with rationale).

| # | Threat | STRIDE | Boundary | Vector | Mitigation in v1.0 | Asserted by |
| --- | --- | --- | --- | --- | --- | --- |
| T1 | Session-token theft / replay | **S** | 1 | Token leaked from logs, browser storage, or proxy | Tokens are opaque and 256-bit random (`secrets.token_urlsafe(32)`), new for every connection; never logged (a log line carries a 12-hex SHA-256 prefix, and the access line redacts credentials); a session ends `SESSION_TTL_SECONDS` after its last use, and expired sessions are dropped; `X-Arango-Session` is preferred over `Authorization` to avoid platform-proxy rewriting; outside a control plane the UI keeps the token in memory only and never stores it (`ui/src/api/store.ts` `saveState`) | `tests/security/test_session_tokens.py`, `tests/security/test_no_body_in_logs.py::test_no_content_or_credential_reaches_the_log`, `tests/test_log_envelope.py::test_lines_in_a_request_carry_the_hashed_session_id_never_the_token`, `tests/test_platform_session.py::TestPlatformIdentity::test_rebinds_to_a_rotated_jwt` |
| T2 | JWT replay against AOE-forwarded JWTs | **S** | 1, 4 | Captured upstream JWT replayed past expiry | The platform JWT is forwarded verbatim; python-arango refuses an expired token before using it, and the signature is left to the coordinator. A `Deprecation` header for stale JWTs is not planned (accepted below) | `tests/test_platform_session.py::TestPlatformConnect::test_unusable_token_is_a_401_not_a_crash`, `tests/test_platform_session.py::TestPlatformIdentity::test_an_unusable_rotated_token_is_refused_and_not_adopted`, `tests/test_platform_session.py::TestPlatformConnect::test_a_foreign_issuer_is_left_to_the_coordinator` |
| T3 | SPARQL request tampering in transit | **T** | 1 | MITM on a non-TLS deploy | TLS terminates in front of the service, as §15.1 describes: at the platform coordinator on BYOC, at the operator's ingress elsewhere (§17.6). `ARANGO_SPARQL_PUBLIC_MODE=1` does not check that a request arrived over TLS (accepted below) | **Process:** the operator terminates TLS at ingress (§15.1, §17.6) |
| T4 | Mapping-bundle tampering via `/mapping/import-owl` | **T** | 1 | Hostile OWL injects unintended `phys:*` annotations selecting wrong collections / leaking other tenants' data | Import needs a session, which uses the caller's own database user; the import is stateless: it returns a bundle and stores nothing. Mapped collection names are bound and field names quoted or refused (T13). Under a control plane, where every user reads with the deployment's credential, a project mapping that declares tenant fields is the only one a query is resolved in, and an ontology that adds to it is refused (§8.7, #299); with no project mapping, a database whose analysis shows tenants is not queried at all (#335). Elsewhere a mapping reaches only what the caller's own database login can read, so it is not scoped to a tenant | `tests/test_control_plane_mapping.py::test_an_ontology_that_adds_to_the_projects_is_refused`, `tests/test_service_mapping_routes.py::test_import_requires_session`, `tests/security/test_no_aql_injection.py::test_a_mapped_collection_name_only_ever_reaches_aql_as_a_bind_variable` |
| T5 | Audit / repudiation gap | **R** | 1 | User denies running query; no log trail | Per-request structured log with `endpoint`, `elapsed_ms`, `status`, `session_id` (12-hex SHA-256 prefix, §17.2) and `tenant` (when tenant logging is on, §17.2). **Process:** operators MUST persist these to comply with their own audit policy | `tests/test_log_envelope.py::test_json_mode_writes_one_json_object_per_line_with_the_envelope`, `tests/test_log_envelope.py::test_hash_session_token_is_the_first_12_hex_of_sha256`, `tests/test_log_envelope.py::test_tenant_identifiers_follow_the_switch` |
| T6 | Schema disclosure via error leakage | **I** | 1 | Translator exception text echoes column / collection names | `_sanitize_error` redacts URLs, IPv4 addresses with or without a port, `key=value` credentials and `Authorization` values in every client-facing error, and request-validation 422s redact the input they echo. A host name with a port but no scheme, and an IPv6 address outside a URL, are not redacted. The client gets the sanitised message, also in `PUBLIC_MODE` (generic messages accepted below); the log records only the code and class | `tests/security/test_error_redaction.py` |
| T7 | OWL bomb / exponential expansion in `/mapping/import-owl` | **D** | 1 | Hostile RDF/XML or Turtle that explodes during parse (entity expansion, exponential cardinality) | RDF/XML with a `DOCTYPE` or `ENTITY` declaration is refused before parsing (`translate/owl.py`), so no entity is expanded; Turtle and JSON-LD have no entities. `MAPPING_IMPORT_MAX_BYTES` (2,000,000; 413) caps the body and `MAPPING_IMPORT_MAX_TRIPLES` (200,000; 422) the parsed graph | `tests/translate/test_owl.py::test_billion_laughs_rdfxml_raises_owl_parse_error`, `tests/test_service_mapping_routes.py::test_import_rdfxml_owl_bomb_returns_422`, `tests/test_service_mapping_routes.py::test_byte_ceiling_returns_413`, `tests/test_service_mapping_routes.py::test_triple_cap_returns_422` |
| T8 | BGP-DoS via cross-product blowup | **D** | 1 | Crafted SPARQL with unbound joins forces large AQL nested loops | Every query route (`/sparql`, `/execute`, `/execute-aql`, `/profile`, `/nl-execute`) runs its AQL through `arango_sparql/service/execution.py`: ArangoDB kills the query after `SPARQL_PROTOCOL_TIMEOUT_SECONDS` (default 30, sent as `max_runtime`; a killed query is a 504 `E_TIMEOUT`), and a response materialises at most `EXECUTE_RESULT_TRUNCATE_ROWS` rows (default 10,000, with `W_RESULT_TRUNCATED`; the rest of the cursor is closed). Neither cap can be switched off; rate limits per §8.3 | `tests/security/test_query_caps.py`, `tests/test_service_sparql_routes.py::test_query_routes_answer_504_when_arango_kills_the_query`, `tests/test_service_sparql_routes.py::test_query_routes_cap_the_rows_they_return`, `tests/test_service_nl_routes.py::test_nl_execute_answers_504_when_arango_kills_the_query`, `tests/sparql_protocol/test_errors.py::test_query_timeout_returns_504_e_timeout`, `tests/sparql_protocol/test_errors.py::test_truncated_result_emits_warning_header`, `tests/integration/test_execute_endpoint.py::test_execute_aql_answers_504_when_arango_kills_a_slow_query`, `tests/security/test_rate_limit_key.py`, `tests/security/test_forwarded_for.py` |
| T9 | NL prompt-injection escalating to harmful AQL | **E** | 4 | User natural-language input contains "ignore previous… DROP …" steering the LLM | The NL pipeline asks for **SPARQL** (not AQL), and the answer is parsed and translated through the same algebra walker as user-typed SPARQL: there is no path from prompt to AQL around the parser. An answer that is a SPARQL Update, a `SERVICE` call or AQL fails translation (422) and never runs | `tests/security/test_nl_safety.py` |
| T10 | NL repair-loop blowup | **D** | 4 | Adversarial input keeps failing repair, exhausting LLM budget | Per-request `max_repairs` (default 2, at most 5: no request makes more than 6 LLM calls, §7.3), lowered for every request by the operator's `NL2SPARQL_MAX_REPAIRS_CAP` (Appendix A.6); per-client NL rate limit (§8.3); alert `SparqlLLMCostBudget` when an hour's spend passes `LLM_HOURLY_BUDGET_USD` (§9.7; it reports, and refuses nothing) | `tests/security/test_alert_rules.py::test_the_cost_alert_compares_spend_with_the_configured_budget`, `tests/nl2sparql/test_pipeline.py::TestRepairCap`, `tests/nl2sparql/test_pipeline.py::TestRepairLoopBudget`, `tests/test_service_nl_routes.py::test_nl_translate_cap_is_reported_on_a_422`, `tests/security/test_rate_limit_key.py::test_made_up_headers_cannot_buy_llm_calls_on_nl_translate`, `tests/security/test_forwarded_for.py::test_a_made_up_forwarded_for_from_an_untrusted_peer_does_not_buy_a_new_budget` |
| T11 | SSRF via `/connect` to cloud metadata | **E** | 1, 2 | Untrusted client `/connect`-s to `http://169.254.169.254/…` | §8.4 SSRF guard: literal cloud-metadata hosts rejected in every mode (unless the operator allowlists that exact host), in any spelling the resolver reads without DNS; in `PUBLIC_MODE` private IPs also rejected; **no** DNS resolution is performed | `tests/security/test_ssrf_guard.py` |
| T12 | Tenant-isolation bypass | **E** | 1, 2 | Client crafts SPARQL whose translated AQL reaches another tenant's collections | Tenant-scope filter (§6.5) is **emitted by the translator**, not by user input: there is no SPARQL path that suppresses it, and a tenant-scoped class with no tenant is refused (422). Under a control plane its value is the deployment's tenant, which the context is verified for, and a header naming another is refused (§8.7, #299); there, an analysed schema that shows tenants, which carries no filter, is refused until the project has a mapping (#335); elsewhere it is the request's `X-Tenant-Id` (else `ARANGO_SPARQL_DEFAULT_TENANT`), narrowing what the caller's own database login can read (§6.5.1) | `tests/test_control_plane_tenant.py::test_a_header_naming_another_tenant_is_refused`, `tests/test_control_plane_analysis.py::test_an_analysis_that_shows_tenants_refuses_every_query_route`, `tests/translate/test_tenant_commitment.py`, `tests/sparql_protocol/test_tenant.py::test_sparql_cross_tenant_join_returns_422`, `tests/sparql_protocol/test_tenant.py::test_sparql_without_tenant_for_scoped_class_returns_422`, `tests/integration/test_tenant_commitment_live.py::test_every_nested_read_is_held_to_the_callers_tenant` |
| T13 | SQL/AQL injection via parameter binding | **E** | 1, 2 | User supplies a value that escapes the `@bind` and lands as raw AQL | All values flow through `AqlQueryBuilder.bind(...)`, executed as python-arango bind variables; collection names are bound (`@@c…`); a mapped field name is written bare only when it is an identifier, else bound or backtick-quoted, and refused if it holds a backtick or backslash | `tests/security/test_no_aql_injection.py` |
| T14 | Metrics exposure leaking PII | **I** | 5 | Tenant labels in Prometheus reveal tenant existence to anyone scraping | Metrics are served on their own port (`METRICS_PORT`, default 9090), never the API port, for in-cluster scrape only. The `tenant` label is off unless `METRICS_LABEL_TENANT=true`, and then holds at most 100 client-supplied values (the rest are `other`); no metric carries a session; `route` is the route template, never a raw path that could name a tenant (§9.5 as built) | `tests/security/test_metrics.py` |
| T15 | Log exfiltration via `/explain` / `/profile` echoing query text | **I** | 1 | User triggers `/explain` then reads logs | Query bodies are NOT logged; only sizes (`sparql_len`, `aql_len`) and timing (§9.1) | `tests/security/test_no_body_in_logs.py` |
| T16 | Supply-chain compromise of LLM provider | **I**, **T** | 4 | Adversarial provider returns SPARQL that maliciously selects extra columns | Generated SPARQL is parsed and re-translated through the resolver, so every name it uses reaches AQL bound or quoted (T13), never as raw text. The projection is not capped (accepted below); a library caller can add `ForbidUnboundProjection` (§7.3.1); the service's routes do not | `tests/security/test_nl_safety.py::test_nl_translate_answers_with_aql_only_from_the_translator`, `tests/security/test_no_aql_injection.py` |
| T17 | Dependency CVE in `rdflib` / `pyoxigraph` / `python-arango` | **I**, **D** | n/a | Known vuln in transitive | `scripts/audit_dependencies.sh` runs `pip-audit` over the Python packages the Docker image installs (pip's resolution of `.[service,nl,cli]`, which is not the lock) and over `uv.lock`, and `npm audit --omit=dev` over the workbench; `.github/workflows/dependency-audit.yml` runs it on every pull request, on `main` and weekly. A finding fails the job; it is fixed by raising the dependency (`uv lock --upgrade-package`), or ignored only with a reviewed `--ignore-vuln` and its removal condition. **Not built:** Dependabot (the repository has Dependabot alerts and security updates off), so fixes are raised by hand | `tests/security/test_dependency_audit.py`; **Process:** the weekly audit run |
| T18 | Context-token theft or replay under a control plane | **S** | 1 | A context token copied from an address, a log or another tab | §8.7: the token travels only as `Authorization: Bearer` (never the query string or the session header); its arrival address is redacted in the access log; the UI keeps it per tab in `sessionStorage`, removes it from the address bar on arrival, and renews it before its short expiry; verified offline on every request against the control plane's keys (by the control plane's SDK) | `tests/test_control_plane_mode.py::test_the_context_travels_only_as_a_bearer_token`, `tests/test_control_plane_mode.py::test_a_context_in_the_query_string_is_not_accepted`, `tests/test_control_plane_mode.py::test_credentials_in_an_address_never_reach_the_access_log`, `tests/test_control_plane_mode.py::test_an_invalid_context_is_refused`, `ui/src/api/controlPlane.test.ts` |
| T19 | A context reaching another tenant's or project's data | **E** | 1, 2 | A valid token for another tenant, or a project binding a database on another deployment | §8.7: the deployment pins one tenant and one source and refuses the rest; a session is keyed by tenant, project, user and database, never by the token. The row-level tenant filter takes the pinned tenant's value (T12) | `tests/test_control_plane_tenant.py::test_the_filter_takes_the_deployments_tenant`, `tests/test_control_plane_mode.py::test_a_context_for_another_tenant_is_refused`, `tests/test_control_plane_mode.py::test_a_binding_on_another_source_is_never_served_from_this_one`, `tests/test_control_plane_mode.py::test_users_and_projects_get_their_own_sessions` |
| T20 | Writing through the query tool under a control plane | **T**, **E** | 1, 2 | `/execute-aql` with a REMOVE, a schema refresh writing the persistent cache, or a new route that writes | §8.7: every route is classified open, refused or served, and an unclassified route is refused; `/execute-aql` and the connect routes are refused; SPARQL Update is 405 as everywhere; the schema cache stores, re-stamps and deletes nothing in the project's database; no default database user | `tests/test_control_plane_mode.py::test_every_route_is_open_refused_or_served_exactly_once`, `tests/test_control_plane_mode.py::test_refused_routes_are_refused_even_with_a_valid_context`, `tests/test_control_plane_mode.py::test_the_schema_cache_writes_nothing_to_the_projects_database`, `tests/schema/test_persistent_cache.py::test_a_read_only_store_writes_nothing_even_where_a_copy_exists`, `tests/sparql_protocol/test_errors.py::test_post_application_sparql_update_returns_405` |
| T21 | Spending another user's budget, or an unlimited one, under a control plane | **D** | 1, 4 | Junk first `Authorization` headers, or a renewed token, to escape the rate limits on the LLM and analysis routes | §8.7: one `Authorization` header per request; limits keyed by tenant, project and user | `tests/test_control_plane_mode.py::test_a_request_carries_one_authorization_header`, `tests/test_control_plane_mode.py::test_rate_limits_count_the_user_not_the_token` |
| T22 | Search text reaching an embedding provider nobody chose | **I** | 4 | A vector search sends the text to a third party by default, after a redirect, or through a log line, a metric or an error | Off unless `EMBEDDING_ENABLED=true`, and a value that is not a boolean counts as off; the address has no default and no request can name one; a redirect is not followed; the language model's keys are never used for it. The provider gets only what §17.4 lists. Neither the text, its embedding nor the key is logged, counted or echoed, also when the provider's own error quotes them. **Accepted:** the provider sees the text, and any caller who may query can send one, within the compute rate limit | `tests/service/test_embeddings.py`, `tests/security/test_no_body_in_logs.py::test_a_vector_search_logs_neither_the_text_nor_its_embedding`, `tests/sparql_protocol/test_search.py::test_every_route_embeds_the_text_and_gives_the_same_aql` |
| T23 | A search disclosing another tenant's documents | **I** | 1, 2 | A limit or `k` filled by another tenant's better matches, or a request that names a view or index of its own | The tenant and class restrict the search before its limit (§6.9.4), and views and indexes come from the analysis only. **Accepted:** a BM25 score is computed from the whole view, so a score can change with other tenants' documents, though none is returned | `tests/sparql_protocol/test_search.py::test_the_tenant_restricts_a_search_before_its_limit_on_every_route`, `tests/sparql_protocol/test_search.py::test_a_request_cannot_name_a_view_of_its_own`, `tests/integration/test_search_service_live.py::test_a_limit_counts_only_the_tenants_own_matches`, `tests/integration/test_near_text_service_live.py::test_k_counts_only_the_tenants_own_nearest` |

**Threats explicitly accepted / deferred:**

* **TLS termination** — operator-responsibility (§15.1, §17.6). The
  service does not check that a request arrived over TLS, even in
  `PUBLIC_MODE` (T3): it would have to trust the proxy's
  `X-Forwarded-Proto`, which adds nothing where the proxy is the TLS
  endpoint, as on BYOC.
* **Stale platform JWTs (T2)** — no `Deprecation` header. python-arango
  refuses an expired token before any request, and the coordinator checks
  the signature on the first call, so a stale token is refused rather than
  warned about.
* **Error detail in `PUBLIC_MODE` (T6)** — translation errors keep their
  sanitised message rather than a generic one. `_sanitize_error` removes
  URLs, addresses and credentials; the class, property and collection
  names left in a message come from the ontology and query the caller
  sent, and a generic message would cost public users the only clue to
  what to fix.
* **NL projection width (T16)** — not capped. A question names no
  variables, so there is nothing to cap against; every variable an answer
  projects is translated through the resolver (T13), and the caller's own
  database user bounds what it can read.
* **Authentication of `/health/*` probes** — accepted: probes are
  unauthenticated to keep K8s manifests simple, and they are not
  rate-limited. The body shape (§9.6) deliberately exposes only version
  + dependency-up info, never tenant data.
* **Cross-replica session theft via shared backend** — N/A in v1.0
  (sessions are per-replica). Will be re-evaluated when v2 ships the
  Redis backend.
* **Side-channel timing attacks on token compare** — accepted; tokens
  are 256-bit random; theoretical timing-leak window is below
  exploitable threshold given network jitter.

**Process commitment.** This matrix is reviewed (and updated) once per
MINOR release. Any new RPC route added in §5.1 MUST be evaluated against
each STRIDE category in the same PR — checked in review.

### 8.7 Under a governance control plane

A governance control plane hosts tools on one address, each under a path prefix, and opens
them in a project's context: a short-lived signed token naming the user and roles, the tenant,
the project, its database bindings and its ontology, verified offline with the control plane's
published keys through its Python SDK (`control_plane_sdk`). Setting `CONTROL_PLANE_URL` puts
the service in this mode (`arango_sparql/service/control_plane.py`); without it nothing below
applies and the service is unchanged.

- **The context is the only credential.** Every request that reaches a route carries it as
  `Authorization: Bearer`. `/connect`, `/connect/platform` (and its diagnostics),
  `/disconnect`, `/connections` and `/connect/defaults` are refused (403, with the reason), as
  is a token in the query string (`/sparql?session=`) or the `X-Arango-Session` header.
- **One tenant, one source.** The deployment names the tenant it serves
  (`ARANGO_SPARQL_TENANT`) and the control plane's id for the ArangoDB deployment its own
  credential reaches (`ARANGO_SPARQL_SOURCE`, with `ARANGO_URL`, `ARANGO_USER`,
  `ARANGO_PASSWORD`; a read-only user is enough, and there is no default user). The service
  refuses to start without them or without the SDK. A context for another tenant is refused; a project binding on another
  source is never served from this one (409); a project with several bindings here is refused
  rather than guessed until the UI can choose.
- **The tenant filter takes the deployment's tenant** (#299). Every user reads with the
  deployment's credential, so the row filter of §6.5.1 may be all that separates tenants. Its
  value is `ARANGO_SPARQL_TENANT`, which every accepted context is for, or
  `ARANGO_SPARQL_ROW_TENANT` when the rows carry another id for that tenant; one value serves
  every project on the deployment. `ARANGO_SPARQL_DEFAULT_TENANT` is not read. A request whose
  `X-Tenant-Id` names another tenant is refused (403 `E_TENANT_MISMATCH`), so a mistake is
  seen rather than answered with other rows (`service/tenant.py`, asserted by
  `tests/test_control_plane_tenant.py`). The filter is the service's, not ArangoDB's: tenants
  that must be separated whatever this service does need a database each.
- **Sessions.** A session opens on the project's database binding on first use, with the
  deployment's credential, and is kept like any session. It is keyed by tenant, project, user
  and database, not by the token, so a renewed token keeps it, and two users or two projects
  never share one.
- **Querying reads.** Every route is classified (`OPEN`, `REFUSED`, `SERVED` in
  `control_plane.py`), a test pins the classification against the app's own routes, and a
  route left unclassified is refused. `/execute-aql` is refused: caller-written AQL can change
  the data. SPARQL Update is 405 as everywhere (§5.2). The schema cache stays in memory: its
  persistent copy (§6.3.3) is neither created, written nor deleted in a project's database.
- **The property catalog shows no stored values** (#299). `/schema/properties` reads the first
  documents of any collection it is given, with no tenant filter (§6.5.1), so in this mode it
  leaves out `sample`, the stored value it otherwise returns for each property. Property names,
  types and `required` still come from every tenant's documents.
- **No credential in the access log.** The values of `ctx`, `session` and `token` query
  parameters are redacted in uvicorn's access log, in every mode: a tool's first link carries
  `?ctx=`, and `/sparql` takes `?session=` off a control plane.
- **One credential per request, limits per user.** A request with more than one
  `Authorization` header is refused (400). Rate limits (§8.3) count the context's tenant,
  project and user, so a renewed token does not get a fresh budget.
- **The UI.** It asks `/control-plane/mode` first. In this mode it takes `?ctx=` into
  `sessionStorage` for the tab, removes it from the address bar, sends it on every call,
  renews it two minutes before expiry through the control plane's `POST /api/context` on the
  same address, asking for this tool again since a context is issued for one tool, and
  retrying every 15 seconds while the token is valid. The tool id (`query`) is the server's
  `TOOL_ID`, the one its contexts are verified for; `/control-plane/mode` returns it as `tool`,
  so the page never keeps its own copy. A browser that refuses storage keeps
  the context for the page load. The editor, ontology, history and dismissed
  schema warnings are kept in `sessionStorage` under the context's project, so a tab given a
  context for another project starts clean. There is no
  connect dialog: the bar shows the project, the user and the database. Opened without a
  context it says to open it from a project; a refused context says the session ended.
- **The language model** is the deployment's (§7); the ask bar says questions go to it.
- **The project's terms.** When the control plane serves the project's ontology joined to where
  its data lives (OWL with `phys:collectionName`, `phys:attributeName` and
  `phys:edgeCollectionName`, read through its SDK's `project_mapping` with the request's
  context), that is the session's schema. It is read when the session opens and again after
  `MAPPING_REFRESH_SECONDS` (60), and it is never replaced by an analysis of the database,
  whose terms would differ. Its conceptual half (classes with their data properties,
  relationships with domain and range) is derived from the OWL, for the NL prompt and the
  editor; a class inherits the data properties of the classes above it. A request that brings
  no ontology of its own (the plain-English routes included) is resolved, and prompted, in it.
  `POST /schema/invalidate-cache` makes the next request read it again (the UI's Refresh
  schema button does not call it, so there it is at most that old); `/schema/status` reports
  nothing to rebuild; a forced re-analysis keeps it. A project with no such mapping, or one
  that maps no class, is introspected as without a control plane, and may be refused a query
  (below). If the mapping cannot be read, a
  session that has one keeps it, and one that has none answers 503.
- **A project's tenant fields cannot be mapped away** (#299). When that mapping has a
  `phys:tenantField`, it is the only ontology a query is resolved in, whatever the request
  sends: another could map a second class to the same collection and read it with no tenant
  filter. A request ontology (`ontology_ttl` or `mapping.ttl`) that states anything the
  project's does not is refused (403 `E_ONTOLOGY_NOT_PROJECTS`), so an edit is not silently
  ignored; one that repeats the project's, or part of it, is accepted, since the page sends its
  editor's text with every query. A project whose mapping has no tenant field keeps ontology
  editing (`service/mapping.py`, asserted by `tests/test_control_plane_mapping.py`). Only a
  mapping can name tenant fields; what an analysis shows is the next rule.
- **A project whose analysis shows tenants needs a mapping before it is queried** (#335). A
  project with no mapping is queried through an analysis of its database. The analyzer marks
  tenants by name (`tenantScope`, `metadata.tenantScopeReport`), which is evidence that
  several tenants may share the database but not enough to filter by: a class reached only
  through links has no field, and the field may name the project's own customers. So every
  query route, `/sparql` and the plain-English ones included, refuses it (403
  `E_PROJECT_MAPPING_REQUIRED`), judging the whole database whatever graph is selected. A
  mapping with `phys:tenantField` filters; one without it says every row is the project's to
  read. Until an analysis exists a query is a 503 `E_SCHEMA_UNAVAILABLE` with `Retry-After`,
  never answered in the request's own ontology. The heuristic detector does not look for
  tenants: `strategy=heuristic` is refused (403 `E_SCHEMA_STRATEGY_REFUSED`), a stored
  heuristic schema is analysed again, and a deployment without the analyzer needs a mapping
  for every project it queries. The schema can still be browsed
  (`service/analysed_tenants.py`, asserted by `tests/test_control_plane_analysis.py`).
  **Limit:** by default the analyzer sees tenants only when a class is named `Tenant`
  (`SCHEMA_ANALYZER_TENANT_ROOT_NAMES` adds names). A database that several tenants share
  under other names is not detected, and MUST be given a mapping.
- **Questions are recorded.** Each question that runs (`/execute`, `/profile`, `/nl-execute`,
  `/sparql`) is recorded in the project's history through the SDK's `record` with `asked`:
  who asked comes from the context; the event carries the SPARQL that ran and, when the query
  was generated from plain English and run unedited, the question's words (the UI sends them as
  `question` on `/execute` and `/profile`; `/nl-execute` has its own). The service vouches for
  the words, not the caller: they are recorded only when this session's `/nl-translate`
  generated that query from them (the last 64 kept); other words are dropped and the query is
  recorded as written. It is recorded after the query runs and before the answer is returned,
  and a question that cannot be recorded is not answered (503 `E_QUESTION_NOT_RECORDED`, no rows). The graph view's run (`graph: true`) of
  a question the session recorded in the last ten minutes is the same question and is not
  recorded again; any other graph run is, and its event carries the widened SPARQL that
  produced its rows (`service/recording.py`). Translating and explaining
  run nothing and record nothing.
- **Not yet:** choosing among several databases.

---

## 9. Observability

### 9.1 Endpoint timing logs

Every route except the health probes logs a single structured line at completion
via `log_endpoint_timing(endpoint, elapsed_ms, *, status="ok", **extras)`. Every
line has `endpoint`, `elapsed_ms` and `status`. Extra keys per route family:

| Family | Extra keys |
| --- | --- |
| `/translate` | `sparql_len`, `aql_len`, `warnings` |
| `/execute*`, `/profile` | `translate_ms` (not `/execute-aql`), `exec_ms`, `rows`, `truncated` |
| `/explain` | `translate_ms`, `explain_ms` |
| `/nl-*` | `nl_len`, `sparql_len`, `aql_len`, `warnings`, `llm_calls`, `cost_usd`, `repaired` (`provider` and `model` are on the `llm_call` lines, §9.2) |
| Error paths | `status="error"`, `code=<E_*>` (`/connect` logs `error_type` instead; a failed `/nl-*` generation has no `status="error"`) |

### 9.2 LLM call logging

Every NL pipeline LLM call emits a structured log via `log_llm_call(...)`
carrying `provider`, `model`, `prompt_tokens`, `completion_tokens`,
`cached_tokens`, `cost_usd`, `latency_ms`. The call `/nl-samples` makes is not
logged this way or counted in the metrics. A future cost-aggregator can derive per-tenant
spend without code changes.

### 9.3 Schema warnings

Translation responses carry a separate `schema_warnings` projection so a
client can tell `W_SCHEMA_*` codes from operational advisories like
`W_RESULT_TRUNCATED`. The general `warnings` array holds both, and is what the
workbench shows.

### 9.4 Performance budgets (v1.0 SLOs)

The following budgets define v1.0 SLOs, but enforcement is **tiered**
per ADR-driven decisions D-08/D-09 (04-CONTEXT.md): only the fast,
deterministic, in-process rows are CI-blocking; the Docker/LLM/noisy
rows are report-only. CI **fails** on a CI-blocking row if its p95, the best
of three rounds, is more than 25% over the target below on the standard hardware profile (GitHub Actions
`ubuntu-latest`, 2 vCPU / 7 GiB RAM, ArangoDB 3.12 single-server in
Docker, default config). Report-only rows produce a checked-in
`LATENCY_REPORT.md` from a local/on-demand run, reviewed by humans — the
> 25% threshold is advisory for these rows, not CI-gating. Local
measurement uses the benchmark suite under `tests/perf/` (added in
v1.0).

| Budget | Target (p50) | Target (p95) | SLO (p99) | How measured | Tier |
| --- | --- | --- | --- | --- | --- |
| **`/translate` cold** (warm process, cold mapping) | ≤ 25 ms | ≤ 60 ms | ≤ 120 ms | `tests/perf/test_translate_latency.py`: one simple `SELECT`, 3 rounds of 120 iterations. **Not built:** a workload covering all §6.6 shapes | **CI-blocking** |
| **`/translate` warm** (the same query and ontology again; there is no AST cache) | ≤ 5 ms | ≤ 12 ms | ≤ 25 ms | Same workload, second iteration | **CI-blocking** |
| **`/execute` overhead** (translate + dispatch, excluding AQL exec) | ≤ 35 ms | ≤ 80 ms | ≤ 150 ms | `tests/perf/test_execute_overhead.py`, AQL pinned to `RETURN 1` | **CI-blocking** |
| **`/sparql` GET** (W3C protocol, JSON results, 1k-row payload) | ≤ 60 ms | ≤ 150 ms | ≤ 300 ms | `tests/perf/test_sparql_protocol_latency.py` | Report-only |
| **`/nl-translate` (single LLM round-trip, no repair)** | n/a | ≤ 3.5 s | ≤ 8 s | `tests/perf/test_nl_latency.py` against `gpt-4o-mini` | Report-only |
| **`/schema/introspect` (analyzer-backed, cache miss, ≤ 1k collections)** | ≤ 800 ms | ≤ 2.5 s | ≤ 5 s | `tests/perf/test_schema_introspect_latency.py` | Report-only |
| **`/schema/introspect` (cache hit)** | ≤ 5 ms | ≤ 15 ms | ≤ 30 ms | Same | Report-only |
| **Memory ceiling, idle** | n/a | ≤ 250 MiB RSS | n/a | `tests/perf/test_memory_idle.py` | Report-only |
| **Memory ceiling, 100 concurrent `/execute`, 10k-row payloads** | n/a | ≤ 1.5 GiB RSS | n/a | `tests/perf/test_memory_load.py` | Report-only |
| **Concurrency ceiling** (no error budget burn at 100 concurrent `/execute` against pinned AQL) | n/a | ≥ 100 concurrent | n/a | `tests/perf/test_concurrency.py` | Report-only |
| **Result-streaming chunk size** (W3C protocol, JSON) | n/a | first byte ≤ 200 ms | n/a | `tests/perf/test_first_byte.py` | Report-only |

**CI-blocking (3 rows):** `/translate` cold, `/translate` warm,
`/execute` overhead — fast, deterministic, in-process (no Docker, no
LLM), so they fit the per-PR path with the generous 25% tolerance
surviving shared-runner jitter (D-08).

**Report-only (8 rows):** `/sparql` GET, `/nl-translate` (needs a live
LLM key never placed in CI), `/schema/introspect` (both rows), memory
idle/load, concurrency, first-byte — Docker/LLM/noisy rows that run as
a local/on-demand suite producing `LATENCY_REPORT.md` (D-09).

Out-of-scope budgets (deferred to v1.1+): query-cache hit rate, sub-100ms
NL pipeline latency (LLM-bound), federated `SERVICE` (out of scope per
§2).

Realistic-workload performance (translation and AQL execution of the LDBC
SNB reads on the RPT, LPG and PG layouts) is measured by the §13.6 harness.
It is **report-only** and sets no budget here.

### 9.5 Metrics & tracing format

The service emits **Prometheus-format metrics** on a separate port (default
`9090`, override `METRICS_PORT`) at `GET /metrics`. The metrics port is
**not** the API port — operators MUST NOT expose it publicly. The metrics
endpoint requires no authentication; it is intended for in-cluster scrape
only.

| Metric (counter unless noted) | Labels | Notes |
| --- | --- | --- |
| `arango_sparql_requests_total` | `route`, `status_code`, `tenant` | Tenant label opt-in via `METRICS_LABEL_TENANT=true` (defaults off — see §17.2) |
| `arango_sparql_request_duration_seconds` *(histogram)* | `route`, `status_code` | Buckets `[5ms, 10ms, 25ms, 50ms, 100ms, 250ms, 500ms, 1s, 2.5s, 5s, 10s]` |
| `arango_sparql_translate_aql_size_bytes` *(histogram)* | `feature_set` | `feature_set` = comma-sorted list of `BGP`,`OPT`,`FILTER`,`AGG`,`BIND`,`ORDER`,`UNION`; `none` for a query that uses none |
| `arango_sparql_warnings_total` | `code` (e.g., `W_SCHEMA_DEFAULT_COLLECTION`) | One increment per warning emission |
| `arango_sparql_errors_total` | `code` (e.g., `E_TRANSLATE_UNSUPPORTED_ALGEBRA`), `route` | |
| `arango_sparql_schema_acquisitions_total` | `outcome` (`hit`/`miss`/`fail`/`fallback_heuristic`) | `hit`: a request served from the cache. The rest: an analysis that ran |
| `arango_sparql_schema_cache_size` *(gauge)* | `tier` (`l1_inproc`) | Database schemas held in this process |
| `arango_sparql_llm_calls_total` | `provider`, `model`, `outcome` (`ok`/`repair`/`fail`) | |
| `arango_sparql_llm_cost_usd_total` | `provider`, `model` | Cumulative; rate gives per-second spend |
| `arango_sparql_embedding_calls_total` | `model`, `outcome` (`ok`/`fail`) | Texts sent to the embedding provider (§6.9.4). One answered from the cache is not counted. Each call also logs an `embedding_call` line with its model, status and latency |
| `arango_sparql_llm_hourly_budget_usd` *(gauge)* | — | `LLM_HOURLY_BUDGET_USD`, for alert `SparqlLLMCostBudget` (§9.7) |
| `arango_sparql_active_sessions` *(gauge)* | — | |
| `arango_sparql_build_info` *(gauge)* | `version`, `git_sha`, `python_version` | Always `1`; for build-tagging |

**As built** (`arango_sparql/service/metrics.py`, asserted by
`tests/security/test_metrics.py` and the `*metrics*` tests beside each route's).
The listener starts with the app (its
lifespan), so every launcher gets it, once per process; a port already in use
logs a warning and the API keeps serving, so with `WORKER_COUNT>1` only the
first worker is scraped. `METRICS_NAMESPACE` replaces the `arango_sparql`
prefix. Every metric above exists. `active_sessions` and `schema_cache_size`
are read at scrape time. `build_info`'s `git_sha` is `unknown` because nothing
in a deployed image records its commit yet.
`errors_total` counts every response with status 400 or more by the `code` in
its JSON body (`detail.code`, or `code` in the SPARQL Protocol's flat body):
`HTTP_<status>` when there is none or the body is not JSON or exceeds 64 KiB,
`other` when the value is not an `E_*` code; successful bodies are never read.
`llm_calls_total`'s `outcome` is `ok` for a pipeline run's first call,
`repair` for each repair call and `fail` for a call that raised; the NL routes
count a run's calls as soon as it returns, so `/nl-execute` counts them even
when its AQL then fails. `llm_cost_usd_total` adds the estimate of
`nl2sparql/cost.py`, 0 for an unpriced model; `provider` and `model` come from
server configuration, never a request. LLM calls the schema analyzer makes, and
the one `/nl-samples` makes, are not counted.
`translate_aql_size_bytes` observes, in UTF-8 bytes (buckets 256 bytes to
256 KiB), each translation a route answers with; a repair attempt the NL
pipeline discarded is not one. `feature_set` follows the algebra
(`translate/features.py`): `HAVING` is a `FILTER`, `SELECT (?a + 1 AS ?b)` a
`BIND`. `warnings_total` counts the warnings of those translations and of the
NL pipeline, a truncated result, an OWL import, and a schema analysis: once
when it runs, not each time its cached result is served. Entries of severity
`info`, and the `SCHEMA_PENDING` a polling client gets, are not warnings; a
malformed code counts as `other`. `schema_acquisitions_total` counts a request
served from the cache as `hit`, and each analysis that ran, forced ones
included, as one of `miss` (it succeeded), `fallback_heuristic` (the analyzer
was unavailable) or `fail`. A request answered `pending` counts nothing, and
neither does a control-plane project mapping, which is never analyzed.
`schema_cache_size` has no `l2_arango` tier: the persistent cache is one
document in each customer database (§6.3.3), so it has no size this process
could report without querying every database on each scrape.
`route` is the matched route template (`/mapping/{name}`), never the raw path:
a request no route matched, including one a middleware such as the
control-plane gate refused, is `unmatched`, and the bundled UI is `ui`. The
request middleware is the outermost one, so refusals are counted. With
`METRICS_LABEL_TENANT=true` the `tenant` value comes from the client's
`X-Tenant-Id`, so at most 100 distinct values are kept (`MAX_TENANT_LABEL_VALUES`)
and the rest count as `other`; a request with no tenant has `tenant=""`.

**Not built:** OpenTelemetry tracing. The design is opt-in via
`OTEL_EXPORTER_OTLP_ENDPOINT`: a span for every route plus child spans for
`translate`, `aql_exec`, `schema_acquire`, `llm_call`, `repair_loop`, named
`arango_sparql.<phase>`, honouring inbound W3C `traceparent` headers.

**Structured logs** go to stdout, one event per line. By default each line
is plain `key=value` pairs; `ARANGO_SPARQL_LOG_JSON=1` switches to one JSON
object per line, for log-aggregation pipelines (Datadog / Loki / Splunk).
uvicorn's access and error loggers go through the same handler, so the
stream has one shape. The JSON envelope
(`arango_sparql/service/observability.py`, asserted by
`tests/test_log_envelope.py`):

```json
{
  "ts": "2026-05-05T16:11:00.123Z",
  "level": "INFO",
  "logger": "arango_sparql.service.endpoint",
  "correlation_id": "<X-Request-Id, or a minted UUID>",
  "msg": "endpoint_timing",
  "service": "arango-sparql-py",
  "version": "1.0.0",
  "session_id": "<sha256-prefix; only when the request carries a session token>",
  "tenant": "<tenant id; only when tenant logging is on, §17.2>",
  "endpoint": "/translate",
  "elapsed_ms": 17.4,
  "status": "ok",
  "...route-specific keys per §9.1": "..."
}
```

`ts` through `version` are on every line; a record's own field never
overwrites them. `session_id` and `tenant` are on every line written inside a
request, not only the timing line. The route is named `endpoint`, as in
`arango-cypher-py`. Trace and span ids are not logged: the service has no
tracing yet, and the fields arrive with it. uvicorn writes its access line
while sending the response, so it carries the request's `correlation_id` and
`session_id`; its address has credential and query-text parameters redacted
(§17.3). The service owns uvicorn's access and error loggers: an operator's
`--log-config` for them does not survive the app's import, and `main.py`
starts uvicorn with `log_config=None` so uvicorn sets only their levels.

Tenant and session ID inclusion are governed by §17.2 (Privacy). The
`key=value` default suits local development; production deployments MUST
set `ARANGO_SPARQL_LOG_JSON=1` (every BYOC bundle bakes it).

### 9.6 Health probes

Two endpoints support Kubernetes-style probes. Neither requires authentication
or is rate-limited.

| Endpoint | Probe type | Returns 200 when… | Returns 503 when… |
| --- | --- | --- | --- |
| `GET /health` | **Liveness** | The process answers | Never |
| `GET /health/ready` | **Readiness** | The default ArangoDB (`ARANGO_URL`) answers `/_api/version` within 2 s, or none is configured (`arango: "unconfigured"`) | It does not (`arango: "unreachable"`) |

`/health` returns `{status, service, version, analyzer_version}` and
`/health/ready` returns `{status, version, arango}`. The workbench reads
`/health` for its bug report (§10.19).

**Not built:** a startup probe that waits for the first schema analysis, and
readiness checks of the analyzer or the LLM provider.

### 9.7 Dashboards & alerts

The repo ships Prometheus alerting rules (`ops/prometheus/alerts.yaml`,
checked against the exported metrics by `tests/security/test_alert_rules.py`).
**Not built:** the reference Grafana dashboards (`ops/grafana/`). Operators are
free to substitute their own. The reference rules, each evaluated per scrape
`job` and summed over its replicas:

| Alert | Severity | Condition | Suggested response |
| --- | --- | --- | --- |
| `SparqlHighErrorRate` | page | `sum(rate(arango_sparql_errors_total[5m])) / sum(rate(arango_sparql_requests_total[5m])) > 0.05` for 10 min (every status of 400 or more counts) | Check error code distribution; likely schema regression |
| `SparqlSlowTranslate` | ticket | `histogram_quantile(0.95, sum by (le)(rate(arango_sparql_request_duration_seconds_bucket{route="/translate"}[5m]))) > 0.06` for 15 min | Mapping cache miss storm? Check `arango_sparql_schema_acquisitions_total{outcome="miss"}` |
| `SparqlSlowExecute` | ticket | Same shape, route=`/execute`, p95 > 0.5s for 15 min | AQL plan regression; profile via `/profile` |
| `SparqlSchemaAcquisitionFailures` | page | `rate(arango_sparql_schema_acquisitions_total{outcome="fail"}[5m]) > 0.1` for 5 min | Analyzer down or contract drift; see §12.1 lockstep policy |
| `SparqlLLMCostBudget` | ticket | `sum(increase(arango_sparql_llm_cost_usd_total[1h])) > arango_sparql_llm_hourly_budget_usd`, the gauge that exports `LLM_HOURLY_BUDGET_USD` (a rule cannot read a variable) | Either prompt regression or NL abuse; check spend by provider and model, and the `llm_call` log lines |
| `SparqlNoSessions` | info | `arango_sparql_active_sessions == 0` for 24 h on a non-staging deploy | Possible deploy / DNS / auth misconfig |
| `SparqlReadinessFailing` | page | `probe_success{job="arango-sparql-py-ready"} == 0` for 2 min, from a blackbox_exporter probe of `/health/ready` (its JSON is not a scrape target, so `up` would always be 0) | See §15.6 runbook |

The dashboards, when built, correspond 1:1 with the metrics in §9.5 and the
alerts above, as version-controlled JSON, not screenshots.

---

## 10. UI / Workbench

The shipped UI under [`ui/`](../../ui/) is a single-page Vite + React +
TypeScript application that mirrors `arango-cypher-py`'s workbench
component-for-component, with the deliberate substitutions called out
below. It is the *primary* tool for human users (developers, data
modellers, ontology authors) — the third-party-tool compatibility
matrix in §11 covers the other primary surface (machine SPARQL
clients).

**Scope.** The workbench is a **debug and demo surface** for the
translation service — a single operator, one ArangoDB credential per
browser session. Multi-user auth, server-side per-user state, and
collaboration are explicitly out of scope; when the connected database is
multi-tenant the UI *surfaces* the backend tenant scope (§10.6) but is
not itself an authz boundary.

The canonical layout target is the **chat-first workbench shell** (§10.0),
adopted from the sister project's `query_workbench_shell_spec.md`. The
component contracts in §10.2–§10.7 remain in force but are *surfaced
through* the shell's disclosure levels rather than all being visible at
once. The migration from the legacy split-pane layout is done
([`implementation_plan.md`](implementation_plan.md), **WP-UI-SHELL**).

### 10.0 Workbench shell model (chat-first, progressive disclosure)

The workbench is organised as a **conversational shell with progressive
disclosure** — the same three-level model the sister project ships, so a
developer who knows one workbench knows both. Power surfaces are hidden by
default and revealed on demand, not laid out as a permanent wall of
panels and buttons.

| Level | Surface | Components | Default |
| --- | --- | --- | --- |
| **L0 — Conversation** | NL "Ask" composer + results | `ChatComposer` (§10.14) + `ResultsPanel` (§10.5) | **Always visible** |
| **L1 — Query Inspector** | SPARQL (source) + AQL (target) editors and power actions (Translate / Run / Explain / Profile) | `QueryInspector` (§10.15) wrapping `SparqlEditor` (§10.2) + `AqlEditor` (§10.3) | **Closed** (drawer between the composer and the results) |
| **L2 — Workspace panels** | Ontology/mapping, clause outline, samples, history, preferences | `MappingPanel` (§10.4), `ClauseOutline`, `SampleQueries`, `QueryHistory`, `SettingsMenu` (§10.16) | **Closed** (gear popover + modals) |

**Header** shrinks to **title + `ConnectionDialog` + `GraphSelector`
(connection context) + `ThemeToggle` + gear**. Everything else
(samples, history, outline, ontology toggle) moves into the `SettingsMenu`
gear (§10.16). **Not built:** a `TenantSelector` in the header (the component
exists but is not mounted).

**The Send pipeline.** Submitting the composer (Enter) runs one
orchestrated pipeline; Shift+Enter inserts a newline. A pure helper
`ui/src/utils/pipeline.ts::planSend(connected)` returns the intent
`{ translate: true, run: connected }`: the NL question is always
translated (NL → SPARQL → AQL), and executed only when a session is
connected. A status strip reports staged progress
("Generating SPARQL…" → "Transpiling to AQL…" → "Running…"). When
disconnected, Send still produces SPARQL + AQL, and the strip says it
generates and transpiles only — it never dead-ends. **Not built:** cancelling
a pipeline in flight.

**Disclosure defaults are session-only.** The inspector and ontology
panel open from the shell (or auto-open on the relevant error — §10.9)
and a hard refresh returns to the clean L0 default. The editor panes' sizes
and which of them is open are remembered across reloads (`qi_*` keys in
`localStorage`).

**Deliberate exception to `ui-architecture.mdc`.** The object-centric
workspace rule "persistent zones — resizable, never collapsed" does
**not** apply to this focused query tool: the shell *intentionally* lets
the editor (L1) and workspace (L2) surfaces collapse to zero, because a
query workbench benefits from progressive disclosure over an always-on
three-zone canvas. This exception is scoped to the `/` workbench route
only.

### 10.1 Editor stack — versions and dependency contract

The UI pins the same CodeMirror 6 / Lezer family as the sister
project (UI parity is easier when both workbenches live on the same
toolchain):

| Package | Pin | Why |
| --- | --- | --- |
| `codemirror` | `^6.0.2` | Editor framework |
| `@codemirror/state`, `@codemirror/view`, `@codemirror/language`, `@codemirror/commands` | latest 6.x | Core extensions |
| `@codemirror/autocomplete` | `^6.20.1` | Schema-aware completion |
| `@codemirror/search`, `@codemirror/lint` | latest 6.x | Find-replace, future linting hook |
| `@lezer/common`, `@lezer/highlight`, `@lezer/lr` | latest 1.x | Stream parsers + highlight tags |
| `@codemirror/legacy-modes` | latest 6.x | The SPARQL stream mode |
| `n3` | see `ui/package.json` | Turtle parsing in the browser |
| `cytoscape` | `^3.33.2` | Default graph rendering in `CytoscapeGraph`, and the schema graph |
| `@cgv/core`, `@cgv/react` | vendored `ui/vendor/*.tgz` | Conceptual result canvas. Packed from [conceptual-graph-visualizer](https://github.com/arango-solutions-org/conceptual-graph-visualizer); not published to a registry |

AQL has a custom `StreamLanguage` (`ui/src/lang/aql.ts`), because it deviates
substantially from SQL tokenisation. SPARQL uses CodeMirror's own
`@codemirror/legacy-modes/mode/sparql`.

### 10.2 SPARQL editor (`ui/src/components/SparqlEditor.tsx`)

Achieves **parity with `arango-cypher-py`'s `CypherEditor.tsx`** and
adds the three SPARQL-specific affordances.

| Capability | Source |
| --- | --- |
| `StreamLanguage` for SPARQL 1.1 (keywords, IRIs, prefixed names, `?var` and `$var` variables, blank-node labels `_:`, language tags `@en`, datatype suffixes `^^xsd:int`, `<...>` IRI literals, comments) | `ui/src/lang/sparql.ts` (wraps `@codemirror/legacy-modes/mode/sparql`) |
| Syntax highlighting via the theme-aware `editorTheme` (`HighlightStyle` mapping `keyword`, `string`, `number`, `function`, `variableName`, `special(variableName)`, `typeName`, `lineComment`, `blockComment`, `operator`, `bracket`, `punctuation`) | `ui/src/components/theme.ts` (shared with AQL editor) |
| **Schema-aware completion** (the central differentiator vs hand-typing), driven by the editor vocabulary `/schema/introspect` serves (§6.4) — the same per-class list the NL prompt is grounded on (§7.2), so completion never offers a property on a class the model is not told owns it. The rules are the shared editor core's (§10.2.1); CodeMirror shows the core's ranked items as given (`filter: false`): | `ui/src/lang/sparqlComplete.ts` over `arango_sparql/editor/sparql_editor_core.js` |
| — after `?` / `$` → variable names already in the query | |
| — after a concept prefix (`:` by default, or any prefix the query binds to the vocabulary's base) → the subject's class properties when the query declares the subject's class (`?s a :Class`), otherwise every class's properties, then the classes | |
| — after `<` plus any prefix of the vocabulary's base → the same, in full-IRI spelling (`<base…Name>`), and the bare namespace (alone inside a `PREFIX` line) | |
| — after `a ` (the SPARQL `rdf:type` shorthand) → classes only | |
| — a bare word → keywords, built-in functions and prefix names (declared + well-known) | |
| — a prefix bound to another namespace (e.g. `xsd:`) → nothing | |
| **Hover** — the CURIE under the cursor expands to its full IRI (document prefixes override well-known ones); a search predicate or `geof:` function also shows its signature and what it does | `ui/src/lang/sparqlComplete.ts` (`sparqlHoverInfo`) |
| **Search extensions** — completion, help and marked mistakes for `fn:` and `geof:` (§10.2.1). With no word typed, the menu opens on `Ctrl-Space`, or by itself inside a search's bracket. The query is checked shortly after an edit or a new schema | `ui/src/lang/sparqlComplete.ts` (`applyExtension`, `sparqlDiagnostics`), `SparqlEditor.tsx` |
| **Format** — header button and `Shift-Alt-F`: the shared formatter (§10.2.1) pretty-prints the query, moving only whitespace; disabled when nothing would change, including any query with a `#` comment | `App.tsx`, `SparqlEditor.tsx` |
| Bracket matching, close brackets, fold gutter, search | Standard CodeMirror extensions |
| **PREFIX manager** — pure-SPARQL affordance not present in Cypher editor: adds prefixes the query uses but does not declare, and well-known ones. **Not built:** listing and removing declared prefixes, and suggesting the analyzer's namespaces | `ui/src/components/PrefixManager.tsx` |
| **Parameter panel** — same role as `arango-cypher-py`'s `ParameterPanel`: a JSON object sent as `params`, which become AQL bind variables. It does not fill `VALUES` or bind SPARQL variables | `ui/src/components/ParameterPanel.tsx` |
| **Clause outline** — regex-based outline of `SELECT` / `WHERE` / `OPTIONAL` / `FILTER` / `BIND` / `ORDER BY` / `LIMIT` etc.; click-to-jump | `ui/src/components/ClauseOutline.tsx` (already present, adapted to SPARQL clauses) |
| Workbench keymap — `Mod-Enter` translate, `Shift-Enter` run, `Mod-Shift-E` explain, `Mod-Shift-P` profile, `Mod-K` command palette | `SparqlEditor.tsx`; `Mod-K` in `App.tsx` |
| **Not built:** cross-pane line correspondence — hovering a line in the SPARQL editor would highlight the corresponding AQL line(s), and vice versa. The map's code is here, unused; it needs a source map in `TranslateResponse`, which the translator does not emit (WP-UI-CORR) | `ui/src/utils/correspondenceMap.ts` |

### 10.2.1 Shared editor core and editor vocabulary

Two syntax-directed SPARQL editors run **one** set of rules: this
workbench's CodeMirror editor and the contextual-data-fabric (CDF) demo's
dependency-free textarea editor (issue #68). The rules live in
`arango_sparql/editor/sparql_editor_core.js`, shipped in the wheel: pure
functions of (query text, caret offset, vocabulary) for suggestions
(`suggest`), highlighting tokens and concept classification (`tokenize`,
`classifyConcept`), prefix / variable / CURIE helpers, and `formatSparql`.
Each editor keeps its own shell — painting, menu, bracket pairing, keys —
because merging the shells would force CDF onto a build step and CodeMirror,
or the workbench off CodeMirror.

* **Loading.** The file is a plain script (no `import`/`export`) that
  registers `globalThis.SparqlEditorCore` (and `module.exports` under
  CommonJS). The workbench imports it for its side effect through the typed
  wrapper `ui/src/lang/sparqlEditorCore.ts`; CDF inlines
  `arango_sparql.editor.editor_core_js()` into its page, from its pinned
  install (CC-9). A rule fix therefore reaches CDF only through a release and
  a reviewed pin bump.
* **Editor vocabulary v1** — `{"base": <concept namespace IRI>, "classes":
  {<Class>: {"props": [...], "source": <owning source>, "kind": <source
  kind>}}}`, defined by `arango_sparql.editor.EditorVocabV1` (extra keys,
  names the core cannot write as `prefix:name`, and a base that would break
  out of `<…>` are rejected). This library's producer, `editor_vocab()`, lists every data
  property (uncapped) and every object property on its domain class (all
  classes for an `Any` domain), from `arango_sparql.schema.vocabulary` — the
  derivation `build_schema_summary` (§7.2) also uses, so the prompt's classes
  and properties are always a subset of the editor's. CDF keeps its own
  multi-source producer (it federates sources this library cannot see) and
  validates it against the model. A shape change is a new contract name
  (`editor-vocabulary/v3`) in the model, the core's `VOCAB_CONTRACTS`, and
  CDF's M9 spec §3.1.
* **Editor vocabulary v2** (✅, `EditorVocabV2`) is v1 and `extensions`: the
  search predicates and GeoSPARQL functions of §6.9 (`editor/extensions.py`).
  Each has its name, usual prefix and namespace, its arguments, a signature, a
  sentence of help, the template a completion inserts, and in `properties` the
  `Class.property` names it can be used on, never a collection, field or view.
  - The core takes both versions, and with v1 behaves as before.
  - The service sends v2 as `editor_vocab_v2` beside `editor_vocab`, so an older
    client keeps working. A predicate's `properties` are those its handler can
    answer on this database now: `fn:nearText` has none without an embedding
    provider, and is then described and not offered.
  - A template is written with full IRIs. The core shortens each with the
    query's own prefix, else with the usual one, which it asks the shell to
    declare, else not at all, when the query uses that prefix for something else.
  - CDF may add `extensions` to its own vocabulary through its pin; its M9 spec
    §3.1 has to say so first.
* **What the core does with v2** (`suggest`, `hoverInfo`, `diagnose`):

  | Where | What the editor does |
  | --- | --- |
  | Where a predicate goes | Offers the searches the subject's class can answer, one for each property; without a class, every one, with its class |
  | In a search's brackets | Offers only properties it can search |
  | In an expression | Offers the `geof:` functions, on the variables bound to a known geometry |
  | The unit of `geof:distance` | Offers `uom:metre` |
  | An accepted search or function | Inserts the template with the caret where the user writes next, and declares the missing prefixes |
  | Hover | Shows the signature, the help and the IRI |
  | A mistake | Marks an *error*, which the translator would refuse: an unknown `fn:` or `geof:` name, a wrong number of arguments (`fn:nearText` without `k`), a subject with no class. Marks a *warning* for a property this database cannot search, since the query may bring an ontology of its own |

  A search still being typed is not marked. Parsing and every other rule stay the
  translator's: no mark does not mean that the query is accepted.
* **Tests.** `tests/editor/` runs the core under node in CI (a missing node
  fails there rather than skipping), including CDF's former formatter tests;
  `tests/editor/test_editor_extensions.py` asks the core and the translator the
  same queries: all the editor inserts translates, and all it calls an error is
  refused.
  `ui/src/lang/sparqlEditorCore.test.ts` pins the typed wrapper to the
  runtime object. CI's `ui` job runs the workbench's lint, vitest suite and
  production build (which type-checks), so the CodeMirror glue is gated too.

### 10.3 AQL editor (`ui/src/components/AqlEditor.tsx`)

The AQL editor is a **wholesale port** of `arango-cypher-py`'s
`AqlEditor.tsx`. The user explicitly asked for the AQL functionality
to be borrowed; this section names every feature carried over so the
port is a checklist, not a rewrite.

| Capability | Carried over | Notes |
| --- | --- | --- |
| Custom `StreamLanguage` for AQL with snippet-aware completion (`FOR`, `FILTER`, `COLLECT`, `LIMIT`, `RETURN`, `FOR v, e IN OUTBOUND`, etc.) | ✅ verbatim | `ui/src/lang/aql.ts` (port of `cypher-py`'s file with the same name) |
| Static keyword + function completion (full AQL keyword list + the AQL function library) | ✅ verbatim | |
| Snippet completion via `snippetCompletion(...)` for the multi-line forms | ✅ verbatim | |
| **`var.property` schema-driven completion** — when a `FOR v IN @@coll` is in scope and `@@coll` resolves to a known class via the active mapping, suggest property names from the OWL class | ✅ verbatim | Reuses `setAqlSchemaContext({ entities, relationships, bindVars })` from `physical_mapping` |
| `_from` / `_to` / `_key` / `_id` completion when the FOR target is an edge collection | ✅ verbatim | |
| `@bind` and `@@coll` value resolution from the bind-vars JSON | ✅ verbatim | |
| `bracketMatching`, `closeBrackets`, `foldGutter`, `indentOnInput`, `drawSelection`, `dropCursor`, `highlightSpecialChars`, `indentWithTab`, `search` | ✅ verbatim | |
| **Heuristic AQL formatter** — explicit "Format" button runs `formatAql()` (tokenise-by-whitespace + clause-based reindent) | ✅ verbatim | `formatAql()` from `AqlEditor.tsx` |
| **Bind-variable inspector** — collapsible footer rendering `JSON.stringify(bindVars, null, 2)` when non-empty, read-only | ✅ verbatim | |
| **Edit-and-rerun-as-AQL** — manual edits to the AQL pane can be re-executed without re-translating from SPARQL, via the existing `/execute-aql` endpoint (§5.1) | ✅ verbatim, **with the alignment fix**: the v1.0 implementation reads the live CodeMirror document on Run rather than the reducer's cached `state.aql`, fixing the cypher-py bug where stale state could be re-run after editing | This is the one case where we deliberately diverge to fix a bug; tracked in v1.0 deliverables |
| Same `editorTheme` (day/night via `--cm-*` tokens) | ✅ verbatim | |

### 10.4 Mapping panel (`ui/src/components/MappingPanel.tsx`)

A Turtle editor and a graph view of the same ontology:

- **Turtle view**: the ontology in force, editable; it is what translation
  and NL requests send.
- **Graph view** via `SchemaGraph`, showing conceptual entities and
  relationships (§10.18).
- **OWL roundtrip**: **Import** → `POST /mapping/import-owl` (reads `.ttl`,
  `.owl` and `.turtle` files), **Export** → `POST /mapping/export-owl`, saved
  as Turtle. For the RDF/XML that Microsoft Ontology Playground reads, call
  the route directly (§11.3).
- **Not built:** a "shard families" summary, class and property IRIs in the
  graph's tooltips, and RDF/XML export from the button.

### 10.5 Results panel (`ui/src/components/ResultsPanel.tsx`)

Three permanent tabs (**Table**, **JSON**, **Graph**) plus two
conditional tabs (**Explain** when `explainPlan` is present,
**Profile** when `profileData` is present). Carry-over from
`cypher-py`:

- **Table view**: dynamic columns, row index, sticky header,
  sentinel-string rendering (`NULL`, `N/A`, etc.) with hover
  explanation, CSV / JSON export.
- **JSON view**: pretty-printed `JSON.stringify` (the tab bar downloads CSV or JSON).
- **Graph view**: drawn from the query's own patterns. The view runs
  the last query again with `graph: true` (`/execute`), once per run: a
  plain SELECT is widened to `SELECT DISTINCT *` without `ORDER BY`,
  `LIMIT` or `OFFSET`, and the response carries the query's triple
  patterns, each with its kind from the schema (`type`, `relationship`,
  `property`; `translate/graph_shape.py`). Of the widened rows, the view
  keeps those behind the table's rows, so a limited table draws the
  entities behind its own rows, not another cut of the solutions; when
  the widened run reaches the result cap, the header says so. Each
  entity in the rows is a node, labelled by its name or title and
  coloured by its class; each relationship pattern is an edge; each
  property pattern a value on its node; a variable predicate
  (`?s ?p ?o`) is read from the row (`ui/src/utils/graphShape.ts`). A
  pattern inside `OPTIONAL` or a `UNION` branch carries `when`: the
  variables only its group binds, and it is drawn for a row only when
  the row binds one of them. A group that binds no variable of its own
  cannot be traced to its rows and is left out, as are `MINUS` and
  `FILTER [NOT] EXISTS`, which are conditions, not facts. So a question
  that projects only names still draws the entities behind them and how
  they connect. A query that cannot be widened safely (an aggregate,
  `GROUP BY`, `VALUES`, an expression in the projection, a subquery),
  and a raw AQL run, fall back to drawing the rows: nodes/edges
  extracted from `_id` / `_from` / `_to` in result rows. Node inspector side panel
  on click; **literal-collapse toggle** (SPARQL-specific addition, on
  the Cytoscape renderer): when SELECT bindings include both IRI nodes
  and literal nodes, the toggle hides literal nodes and re-anchors them
  as labels on the parent IRI node. Literal-rich SELECT result sets are
  otherwise unreadable in graph form. The tab offers two renderers,
  **Cytoscape** (the default) and **Conceptual**
  (`ui/src/components/ConceptualGraph.tsx`). Cytoscape colours a node by
  its class name or namespace. Conceptual draws the same shaped result
  with `@cgv/react`: `ui/src/utils/conceptualGraph.ts` turns the result
  and the ontology in force (`ontologyTtl`) into the canvas's types and
  writes no styles of its own. Every class gets a colour and a shape
  from its place in the class tree, so a subclass looks related to its
  parent; an entity of several classes is drawn as its most specific
  one; an entity whose class the ontology lacks is drawn grey and
  counted in the legend, with the class it claimed. The switch stays
  disabled until the graph run has the entities behind the rows. Node
  ids are the store's document ids (or `_uri`, when the document has
  one). The packages are the vendored tarballs in `ui/vendor`.
- **Explain view**: a table of plan nodes (type, estimated rows and cost);
  fallback to raw JSON.
- **Profile view**: execution statistics and per-stage timing bars.
  **Not built:** heuristic warnings (full scans, low selectivity).
- **WarningsBanner** at top, fed from `TranslateResponse.warnings`, which
  includes the schema advisories of §6.7. **Not built:** a distinct icon for
  them, from `TranslateResponse.schema_warnings`.

### 10.6 Connection dialog (`ui/src/components/ConnectionDialog.tsx`)

- On mount, tries the platform login (`/connect/platform`, §15.8); only where
  that is unavailable does it seed URL / database / username / password from
  `getConnectDefaults()`, and connect once if a password is present.
- After connect: lists databases, then runs schema introspection
  (`GET /schema/introspect`). Its warnings (e.g. `W_SCHEMA_HEURISTIC_FALLBACK`)
  show in a dismissible page banner and block nothing.
- "Refresh schema" bypasses the cache
  (`GET /schema/introspect?force=true`).
- **The ontology in the editor** goes with every query. A schema load on
  connect (and so on every reload) puts the schema's ontology there, unless the
  user wrote, changed or imported one for that database (`ontologyEditedFor`,
  `ui/src/api/store.ts`): the saved copy of an earlier analysis can declare
  other classes than the schema just loaded, and the samples (§10.7) would
  then be refused. "Refresh schema" and a graph choice always replace it.
- **Not built:** a tenant selector in the header, shown when
  `metadata.multitenancy` indicates a tenant root entity and remembered in
  `localStorage` keyed by `(url, database)`, as the sister project does.

### 10.7 Sample queries, history, command palette

- **Sample queries**: the database's mined examples (`GET /examples`, §7.7),
  then queries written from its schema (`GET /sample-queries`,
  `arango_sparql/schema/sample_queries.py`). There is no fixed list: the
  service refuses a class the database does not have, so none would run
  everywhere. Selecting a sample loads it into the SPARQL editor.
  - They use the largest class, and the relationship with the most edges whose
    two classes are known, by the analyzer's counts; an empty class or
    relationship is not used. They cover a list, a count, a text filter, a
    grouping, a relationship, an `OPTIONAL`, a count per subject, a property
    path over a relationship from a class to itself, and two relationships in a
    row.
  - Each is first translated as `/translate` would for the same request, and
    left out if that refuses it. Whether two relationships meet is not in the
    schema, so that one is also run, for at most a second, on up to three
    pairs, and offered when it has a row.
  - Descriptions and queries hold class, relationship and property names only,
    never a count, a stored value or a collection.
- **The editor's first query** is the first of these, once the schema is
  loaded, and the next database's after a switch
  (`ui/src/utils/schemaSamples.ts`). It is empty for a database with no sample,
  and never replaces what the user wrote or generated. Before a connection the
  editor holds a comment.
- **Query history**: `localStorage` workbench key
  `"sparql-workbench"` persists
  `{sparql, starterSparql, ontologyTtl, ontologyEditedFor, params, history, nlHistory}`, each history with a
  50-entry cap. `HistoryEntry` shape:
  `{sparql: string, timestamp: number, aqlPreview: string}` (first
  120 chars of AQL). Selecting an entry restores the SPARQL
  (re-translation is a separate user action). Questions asked are kept in
  `nlHistory`.
- **Command palette**: `Mod-K` opens a searchable command palette: translate,
  run, explain, profile, the panels, the result tabs and refresh schema.

### 10.8 Theme

The workbench uses the **Arango palette** and a **day / night** pair,
matching `arango-cypher-py` file-for-file:

* **Palette.** `ui/src/palette.css` re-points every Tailwind colour
  variable to Arango tokens (Arango Green `#006532` / hover `#005329` /
  light-green `#f4fef2` for primary and active states; Arango neutrals for
  gray; `#da1a20` for errors). Component classes stay as written; the
  palette does the theming.
* **Day / night.** Day is the default; night is opt-in. The active theme
  lives on `<html data-theme="light|dark">`, set by `ui/src/theme/theme.ts`
  and remembered per viewer under `localStorage["arango-sparql.theme"]`.
  `ui/index.html` applies the stored choice before first paint, so the page
  never flashes the wrong theme. The header's moon/sun button
  (`ThemeToggle`) switches it.
* **Editors and canvases follow the theme.** CodeMirror reads `--cm-*`
  tokens (`components/theme.ts` → `editorTheme`); the result and schema
  graphs take labels, edges and selection colours from
  `ui/src/theme/graphPalette.ts` and restyle in place on a toggle
  (positions and zoom survive).

This replaces the earlier single-dark-theme stance (and its
system/dark/light cycle in the Settings menu).

**Workbench shell (deployed parity).** The header is one row, as in the
sister project: title · `CLUSTER` host · `DATABASE` picker · schema status ·
**Refresh schema** · **Disconnect** on the left; the `GRAPH` scope pill
(named graph or "All collections"), the theme toggle and Settings on the
right. Below the composer the collapsible Query Inspector (SPARQL · AQL)
precedes the results. "Refresh schema" re-reads `GET /schema/introspect`
with `force=true`; picking a graph re-reads it unforced for the new scope —
both with `include_owl`, so the ontology that drives translation and NL
follows the scope.

### 10.9 Operational states

The target: every component renders four explicit states. **Not built:** the
skeleton placeholders and progress bar, "What to try", "Copy diagnostic"
(**Report a problem**, §10.19, covers it), "Re-run with higher cap", toasts, and
a Playwright suite asserting each state is reachable.

| State | When | What renders |
| --- | --- | --- |
| **Loading** | Async work in flight (`/translate`, `/execute`, `/schema/introspect`, `/nl-translate`, OWL import) | Skeleton placeholders matching the eventual layout (table column widths, graph canvas), `aria-busy="true"` on the parent, top-of-page indeterminate progress bar |
| **Empty** | No data yet (no SPARQL written, results panel before first run, mapping panel pre-introspection) | Friendly call-to-action, sample-query suggestion, link to the relevant `docs/howto/` page |
| **Error** | API returned 4xx/5xx, network error, `PipelineOutcome.failed`, OWL parse failure | Banner with error code (`E_*` from §5.1), redacted message (per §8.5), "What to try" suggestion, "Copy diagnostic" button (copies code + sanitised message + correlation ID) — never the raw stack trace |
| **Partial** | Result truncation, `W_SCHEMA_HEURISTIC_FALLBACK`, `W_RESULT_TRUNCATED`, NL repair-loop succeeded after retries | Inline warning (distinct icon for schema vs operational), explicit count ("showing 10,000 of N rows"), "Re-run with higher cap" affordance where applicable |

Toast notifications (top-right) are reserved for **transient
acknowledgements** (saved to history, prefix added, OWL exported).
Persistent failures live in inline error states, not toasts.

### 10.10 Accessibility (a11y)

The workbench commits to **WCAG 2.1 AA** conformance for the v1.0
release. **Not built:** the checks in the last column, unless it says
otherwise; the repository has no Playwright or axe-core. Concrete commitments:

| Surface | Commitment | How it is to be verified |
| --- | --- | --- |
| Keyboard navigation | All actions reachable without a mouse; focus-visible ring on every focusable element; tab order matches reading order; `Esc` dismisses every overlay | A Playwright case traverses every primary action by `Tab`+`Enter` |
| Colour contrast | Text + UI component contrast ≥ 4.5:1; large text ≥ 3:1; non-text contrast ≥ 3:1 (covers both the day and night palettes — verified, not assumed) | `axe-core` in Playwright |
| Screen-reader labels | All icon-only buttons have `aria-label`; all editors have a visible label and `role="textbox"`; result tables expose row/col headers; status changes are announced via `aria-live="polite"` | Playwright |
| Reduced motion | Respect `prefers-reduced-motion` — disable canvas auto-centring animation, panel slide transitions, and the loading-bar pulse | Implemented in `ui/src/index.css`; a Playwright case sets the media query and asserts no `transition` / `animation` styles compute |
| Editor a11y | CodeMirror 6 ARIA defaults preserved; completion popup is `role="listbox"` with arrow-key navigation; hover docs are reachable via `Mod-K` (not hover-only) | Manual audit checklist |
| Forms (connection dialog, prefix manager, params) | Every input has a programmatic label; errors are linked via `aria-describedby`; submit on `Enter` only inside an explicit form context | Playwright |
| Internationalisation hooks | User-visible strings move to `ui/src/i18n/en.ts` as components are touched (many still sit in the components); component code uses `t("key")` indirection. **No translations ship in v1.0** — the indirection ensures we don't have to refactor when they do (post-v1.0) | `npm run check:i18n` (`ui/scripts/check-i18n.mjs`) lists strings not moved yet. Advisory: it never fails, and CI does not run it |

Non-goals for v1.0: full RTL support, voice-control optimisation,
high-contrast theme variant. These are tracked under v1.1.

### 10.11 UI performance budgets

Targets for the shipped UI. **Not built:** measuring them. The plan is
Lighthouse CI and Playwright, per PR, on a shared-runner snapshot with throttled
"Mobile slow 4G" + 4× CPU slowdown; today CI's `ui` job lints, tests and builds.

| Budget | Target | How measured |
| --- | --- | --- |
| First Contentful Paint (FCP) | ≤ 1.8 s | Lighthouse, `Performance > FCP` |
| Largest Contentful Paint (LCP) | ≤ 2.5 s | Lighthouse, `Performance > LCP` |
| Time to Interactive (TTI) | ≤ 3.5 s | Lighthouse, `Performance > TTI` |
| Total Blocking Time (TBT) | ≤ 300 ms | Lighthouse, `Performance > TBT` |
| Cumulative Layout Shift (CLS) | ≤ 0.10 | Lighthouse, `Performance > CLS` |
| JS bundle (gzipped, app + vendor) | ≤ 600 KiB | `vite build` size report |
| First-row render after `/execute` 1k-row response | ≤ 200 ms | Playwright |
| Cytoscape graph initial layout, 500 nodes / 1000 edges | ≤ 1.5 s | Playwright |
| Editor keystroke latency, 5k-line SPARQL document | ≤ 16 ms p95 | Playwright (synthetic typing benchmark) |
| Mode switch (lens / table ↔ graph / SPARQL ↔ AQL pane focus) | ≤ 80 ms | Playwright timing assertion |

Once measured, a regression > 25 % on any budget is to fail CI, and a smaller
one to surface as a non-blocking comment on the PR.

### 10.12 NL "Ask" bar & suggestions

What the composer (§10.14) does with a question. It began as a single-line
"Ask" bar above the SPARQL editor. Behaviour:

- **Send** (button or Enter) calls `POST /nl-translate` with the
  question and the active `ontology_ttl`; on success it populates both
  the SPARQL and AQL panes and records provenance in the store
  (`sparqlSource = "nl_pipeline"`, plus `NlInfo` telemetry: llm_calls,
  cost_usd, latency_ms, repaired). A spinner + status line reflect the
  in-flight/last-call state; an error banner shows the structured error
  (e.g. `503 E_NL_PROVIDER_UNAVAILABLE` when no provider is configured).
- **Suggestions dropdown** merges the user's recent NL history
  (persisted in local state, deduped), then the database's verified mined
  examples for the selected graph (`/examples`, §7.7), then the saved-query
  prompts for queries mining has not verified (§7.7), then schema-derived
  examples from `/nl-samples` (§7.5). It refetches examples when the
  `(database, ontology)` pair changes; a graph switch filters the prompts
  already loaded.
- Manual edits to the SPARQL pane reset provenance to
  `sparqlSource = "user"`, so the telemetry never misattributes a
  hand-written query to the LLM.

### 10.13 Graph selector

A `GraphSelector` pill in the header lets
the user scope the workbench to one ArangoDB named graph (§6.8). It lists
"All collections" plus every graph from `GET /graphs` with its number of
collections and of edge collections. Selecting an entry calls `POST /session/graph` and then
re-acquires the now-scoped schema (so the graph view, IRI resolution, and
NL prompt context all narrow together). Loading and error states are
rendered inline on the pill; clearing returns to the full-database scope.

### 10.14 Chat composer (`ui/src/components/ChatComposer.tsx`) — L0

The always-visible L0 surface (§10.0). It is the evolution of the flat NL
"Ask" bar (§10.12) into the primary entry point of the shell:

- Multi-line input; **Enter = Send** the full pipeline (`planSend`,
  §10.0), **Shift+Enter = newline**. Send is disabled on an empty
  composer and while a pipeline is in flight, when it shows a spinner.
- A **status strip** (`role="status"`) reports the staged pipeline
  progress and, when disconnected, that Send generates and transpiles only.
- The suggestions dropdown (recent NL history + mined examples + saved-query prompts + `/nl-samples`, §10.12)
  anchors to the composer. The active graph scope shows in the header pill
  (§10.13).
- Provenance is recorded exactly as §10.12 specifies
  (`sparqlSource = "nl_pipeline"`, `NlInfo` telemetry); a manual edit in
  the inspector resets it to `"user"`.

### 10.15 Query inspector (`ui/src/components/QueryInspector.tsx`) — L1

A **collapsible drawer** between the composer and the results, closed by default, that hosts the
editors and power actions previously always-on in the split-pane layout:

- SPARQL (source, §10.2) and AQL (target, §10.3) editors in a
  **drag-resizable split**; each pane independently collapsible. Height
  and split ratio persist across reloads (`qi_height`, `qi_split`,
  `qi_sparql_open`, `qi_aql_open`).
- Power actions live here, not in the header: **Translate**, **Run**,
  **Explain**, **Profile**, **Format AQL**, and AQL **edit-and-rerun**
  via `/execute-aql` reading the live editor document (§10.3).
- **Auto-opens on error** (toggle in `SettingsMenu`, default on).
  **Not built:** focusing the pane the error belongs to and highlighting the
  offending line.

### 10.16 Settings menu (`ui/src/components/SettingsMenu.tsx`) — L2 gear

A single **gear popover** in the header that consolidates what used to be
a row of header buttons, keeping the shell decluttered:

- **Panel triggers:** Ontology/mapping (§10.4), Conversation, Clause outline, Sample
  queries, Query history, Command palette (`Mod-K`, §10.7), and
  **Report a problem** (§10.19).
- **Behaviour toggle:** open the inspector on error. The theme switch is in the
  header (§10.8). The sister project's auto-translate, auto-run and NL-direct
  toggles are left out on purpose: Send runs the whole pipeline.
- Preferences that affect persistence are stored per the §10.7 keys;
  purely-visual toggles are session-only.

### 10.17 Schema-catalog readiness UX

Schema acquisition can be slow on first touch (§6.3), so the UI must
**never show an indefinite spinner** on connect or graph-scope change.
The connect / introspect flow reflects the catalog's readiness:

- `GET /schema/introspect` may report `status: "pending"` while the
  analyzer warms; the client polls (`schemaIntrospectUntilReady`) instead
  of blocking, and the store carries `schema.refreshing` /
  `schema.analyzing`.
- While pending, the connection bar shows "Analyzing schema…" in amber, and
  a message says so if polling gives up. **Not built:** a banner with
  **Check again** and **Analyze now** (force-reacquire) actions.
- This is the L0-visible counterpart of the operational states in §10.9
  and pairs with the `W_SCHEMA_*` advisories in §6.7 / `SchemaWarningBanner`.

### 10.18 Schema-graph scalability

`SchemaGraph` / `CytoscapeSchemaGraph` (§10.4) must stay legible on real
ontologies (hundreds of classes/properties). Required affordances,
mirroring the sister project's schema-graph work:

- **Relationship bundling** — object properties sharing the same
  (domain, range) class pair render as one bundled arc, expandable on
  click to the individual predicates.
- **Edge-volume weighting** — arc thickness reflects instance
  cardinality from analyzer statistics (§6.5) when available. As built, only
  when the editor holds no ontology; with one, arcs are uniform.
- **Search / filter** — a class/property search box highlights and
  focuses matches; non-matches dim.
- **Click-to-expand** — clicking a bundle or class reveals its members
  incrementally rather than rendering the full graph up front.

### 10.19 Report a problem (`ui/src/components/ReportProblem.tsx`)

Ported from `arango-cypher-py` (its PRD's "Report a problem" requirement;
`ui/src/utils/bugReport.ts`, `focusReturn.ts`). The Workbench MUST offer
"Report a problem" in the settings menu (§10.16) and beside the query error
banner and the NL → SPARQL error banner; the report files the error of the
banner it was opened from (from the menu: whichever error is showing).

* It builds a GitHub issue for `arango-solutions-org/arango-sparql-py` — a
  **public** repository — and opens GitHub's pre-filled new-issue page in the
  user's own browser: no token in the service, nothing filed until the user
  submits it there, and **Copy** for users without a GitHub account (when the
  clipboard is unavailable, the full report is shown selected for copying).
* The user sees and can edit the full text first. Their own "What happened"
  text is kept apart from the generated details, so changing an option never
  discards it.
* By default a report carries only the app and analyzer versions
  (`GET /health` reports `service`, `version` and `analyzer_version` — the
  same keys as `arango-cypher-py`), the error and the browser, under a fixed
  title ("Arango SPARQL problem").
* Errors can quote the query, so the error is reduced by default: quoted text
  (straight, backtick and typographic quotes, not apostrophes in prose) and
  long digit runs are masked, and an IRI written outside quotes keeps only its
  local name (`<http://acme.example/ont#salary>` → `<…#salary>`) — an IRI's
  namespace usually names the organisation. That IRI rule is this repo's
  addition; cypher's cut of the "attempted query" is not ported, because this
  service does not append the attempted query to a failed generation's
  error text.
* The SPARQL, the AQL and the unreduced error are included only when the user
  ticks "include my query"; the dialog warns that other values can still
  appear and must be checked.
* A report too long for GitHub's link limit (7000 characters) is shortened —
  the user's own text first, then the details from the end, so the versions
  always survive — the dialog says so, and Copy keeps the full text.
* Keyboard: focus starts in "What happened", Tab stays in the dialog, Escape
  closes it, and focus returns to what opened it — or to the Settings button
  when a menu item did (`focusReturn.ts`).

Tests: `ui/src/utils/bugReport.test.ts`, `focusReturn.test.ts`,
`tests/test_service_sparql_routes.py::test_health_reports_what_a_bug_report_needs`.

---

## 11. Third-party tool compatibility (the SPARQL Protocol audience)

With the W3C Protocol endpoint (§5.2), *machine* clients are
the second primary user (alongside the human workbench in §10). This
section pins the compatibility matrix.

### 11.1 Compatibility matrix

| Client | Use case | Talks to | Required behaviour | Status |
| --- | --- | --- | --- | --- |
| **Protégé 5.x** (Stanford, free, JVM desktop OWL editor) | Browse / edit / query the ontology backed by a live ArangoDB | `GET/POST /sparql` | Default `Accept` is `application/sparql-results+xml` for SELECT and `application/rdf+xml` for CONSTRUCT/DESCRIBE; expects `text/turtle` for `GET /sparql` Service Description | Documented (`docs/howto/protege.md`). **Not yet:** a recorded run with Protégé, or a smoke test |
| **[Microsoft Ontology Playground](https://github.com/microsoft/Ontology-Playground)** (Microsoft Fabric IQ family, static React app) | Author / inspect / share OWL ontologies; Microsoft Fabric IQ-style RDF/XML round-trip | **No live SPARQL** — file-based: user exports OWL/RDF/XML from `arango-sparql-py` then imports into Playground (or vice versa) | `POST /mapping/export-owl` must support `Accept: application/rdf+xml` returning OWL 2 RDF/XML with classes, datatype properties, object properties (with cardinality restrictions). Round-trip via `POST /mapping/import-owl` accepting the same media type | Verified by `tests/integration/test_ontology_playground_roundtrip.py` (loads a Playground catalogue ontology, imports it, re-exports, asserts triple-bag equality) |
| **YASGUI** (browser-based SPARQL editor; embeddable JS widget) | Lightweight SPARQL prototyping in a browser | `GET/POST /sparql` (CORS) | `application/sparql-results+json`; needs CORS preflight; reads `X-Response-Time` header for the timer chip | Documented (`docs/howto/yasgui.md`). **Not yet:** a recorded run |
| **`rdflib.SPARQLWrapper`** (Python) | Programmatic SPARQL from Python notebooks / scripts | `POST /sparql` (`application/sparql-query`) | All four W3C result formats; honours the wrapper's `setReturnFormat(JSON)` etc. | Verified by `tests/integration/test_sparqlwrapper_smoke.py` |
| **Apache Jena `arq` CLI** (JVM SPARQL CLI) | Smoke-test queries from a shell | `POST /sparql` | Same as `rdflib` | Documented (`docs/howto/arq.md`); no automated test |
| **Oxigraph CLI / pyoxigraph SPARQL client** | Cross-validate against the W3C reference impl | `POST /sparql` | Same | Not tested as a client. (`pyoxigraph` is the reference store in `tests/cross/`, in process, not through `/sparql`) |
| **TopBraid Composer** (TopQuadrant, commercial, OWL editor — listed as AOE's editor parity target, not an `arango-sparql-py` direct target) | Some users may try it against our endpoint | `GET/POST /sparql` | Default behaviour as Protégé | Best-effort; unverified |
| **SPARQL Update clients** | Write back to the store | — | n/a | **Out of scope** (§2 + §5.3) |

### 11.2 Protégé-specific compatibility notes

- **Default `Accept` header for SELECT** is `application/sparql-results+xml`,
  not JSON. The Protocol endpoint MUST serve XML correctly even when
  the JSON path is the daily-driver shape — `tests/protocol/` includes
  XML conformance cases.
- **Service Description fetch on first connect**: Protégé issues
  `GET /sparql` with `Accept: text/turtle` to discover capabilities;
  the response must declare the absence of `sd:BasicFederatedQuery`
  and the absence of `sd:UpdateLanguage` so Protégé hides those
  affordances in its UI. Failing to declare these absences makes
  Protégé show greyed-out menus that emit confusing errors.
- **Named graphs**: `GRAPH` patterns are supported (§6.6, ADR-0001).
  **Not built:** `FROM <…>` / `FROM NAMED <…>`, and the protocol's
  `default-graph-uri` / `named-graph-uri` parameters. They are ignored, and the
  query reads the whole dataset. For `FROM` and `FROM NAMED` the answer says so
  with `W_DATASET_CLAUSE_IGNORED`: in `warnings` on the RPC routes and in the
  library's result, naming the graphs, and as a `Warning: 299` header on
  `/sparql` (`translate/dataset_clause.py`). The two parameters, in the URL or in
  a form body, get the same code in that header.
- **Auth**: `/sparql` takes a session token from `POST /connect`, as
  `Authorization: Bearer …`, `X-Arango-Session` or `?session=`; outside public
  mode a request without one uses the env-default connection (§5.2).
  **Not built:** Basic auth, which Protégé's connect dialog sends. A client
  that cannot set a header can put `?session=` in the endpoint URL.

### 11.3 Microsoft Ontology Playground compatibility notes

The Playground is a static, browser-resident, zero-backend React app
that reads/writes **RDF/XML**. Its production target is **Microsoft
Fabric IQ** (Microsoft's enterprise data-fabric ontology platform).
Compatibility with `arango-sparql-py` is therefore *file-based*, not
live-SPARQL:

- The user exports the active mapping as RDF/XML with
  `POST /mapping/export-owl` and `Accept: application/rdf+xml`
  (`docs/howto/ontology-playground.md`; the workbench's Export button saves
  Turtle) and imports the file in Playground's "Import RDF" dialog.
- Conversely, the user can author an ontology in Playground, export
  it as RDF/XML, and import via `POST /mapping/import-owl` with
  `Content-Type: application/rdf+xml`.
- The RDF/XML emitter must respect Microsoft Fabric IQ's expected
  serialisation (OWL 2 classes, `owl:DatatypeProperty` /
  `owl:ObjectProperty` with cardinality `owl:Restriction` blocks).
  v1.0 ships with a `tests/integration/test_ontology_playground_roundtrip.py`
  case that loads one of Playground's official catalogue ontologies
  (e.g. *Cosmic Coffee Company*), imports it, re-exports it, and
  asserts triple-bag equality (modulo blank-node renaming).

> **Future opportunity** (post-v1.0): if Microsoft Fabric IQ ships a
> queryable SPARQL endpoint that the Playground can target live, we
> revisit the file-based integration and add a CORS-tuned
> Playground-targeted `/sparql` deployment guide.

### 11.4 Connectivity recipes (`docs/howto/`)

Each tool gets a one-page how-to under `docs/howto/`: prerequisites, connecting,
a first `SELECT`, an `ASK`, the Service Description, and for the GUI tools a
transcript section that a person fills in from a real run (still empty for
Protégé and YASGUI).

| Recipe | Covers |
| --- | --- |
| `docs/howto/protege.md` | Default `Accept: application/sparql-results+xml`; the Service Description fetch; a Bearer header for the session |
| `docs/howto/ontology-playground.md` | File-based round trip via `/mapping/{import,export}-owl` with RDF/XML |
| `docs/howto/yasgui.md` | Embedding; the CORS allowlist (`CORS_ALLOWED_ORIGINS`) |
| `docs/howto/sparqlwrapper.md` | A Python script with a Bearer session; result formats |
| `docs/howto/arq.md` | Apache Jena's `rsparql` against `/sparql` |

**Not built:** recipes for the Oxigraph CLI and for `arango-ontoextract`
(deployment topology, JWT forwarding, CORS, the OWL round trip); a CI check that
each recipe's first query is the one its smoke test runs; a sample dataset in
`docker compose up` for those queries.

A `docs/howto/index.md` table-of-contents lists every recipe with a
single-line "what's special" summary, so an operator can find the
right page in one click.

---

## 12. Cross-project integration

`arango-sparql-py` is not built in a vacuum. Three sister projects in
the ArangoDB semantic stack either depend on it or feed it:

```
                    ┌─────────────────────────────┐
                    │ arangodb-schema-analyzer    │
                    │ (PyPI: arangodb-schema-     │
                    │  analyzer; band in pyproject)│
                    └──────────────┬──────────────┘
                                   │ MappingBundle + OWL
                                   ▼
   ┌─────────────────┐       ┌─────────────────────┐       ┌──────────────────┐
   │ arango-         │       │                     │       │                  │
   │ ontoextract     │ ◄───► │  arango-sparql-py   │ ◄───► │ arango-cypher-py │
   │ (LLM-driven OWL │       │  (this project)     │       │ (sister Cypher   │
   │  extraction +   │       │                     │       │  transpiler;     │
   │  curation)      │       └─────────────────────┘       │  shared mapping) │
   └─────────────────┘                                     └──────────────────┘
```

### 12.1 `arangodb-schema-analyzer` (upstream — we depend on it)

Already covered in §6.3; restated here for the integration map:

- **Pinned dependency**: the supported band is declared in `pyproject.toml`
  (extra `[analyzer]`, included in `[service]`), **not here**. It runs from the
  oldest release whose output we read up to an exclusive ceiling, several minors
  later, and MUST stay aligned with `arango-cypher-py`'s band: the two are co-installed in sibling dev venvs (CDF installs this package and the analyzer directly, not cypher-py — verified 2026-09-15) and
  mutually exclusive bands are unsatisfiable — a lower ceiling silently
  downgrades a co-installed newer analyzer and breaks its consumers (observed
  2026-09-06, CDF `make seed`). Raising the band is therefore a coordinated
  change across both repositories, never a unilateral one. "Aligned" means
  precisely: the two bands **share a ceiling and overlap**; a floor may lead in
  one repo while it adopts a fix release first (arango-cypher-py raised to 0.14.1
  on 2026-10-05; this repo followed on 2026-10-13 for the same IAM
  relationship-naming fix). **Enforced** by `tests/test_analyzer_band_parity.py`,
  which reads the sister band from `references/arango-cypher-py` or, in CI, from
  GitHub, and fails on a differing ceiling or non-overlapping bands (issue #8).
  The startup guard's install hint (`ANALYZER_VERSION_RANGE`) is pinned to the
  declared band by `tests/test_service_startup_guard.py`.
- **The deployed version is the locked one when `uv` is present**: the
  BYOC bundle ships `uv.lock` (`scripts/package_arango_manual.sh`), and the
  bundle's `entrypoint` runs `uv sync --frozen` from it whenever `uv` is on
  the pod. Raising the band then only *admits* a version; production moves
  to it when `uv lock --upgrade-package arangodb-schema-analyzer` lands and
  the service is redeployed (observed 2026-10-16: #34 raised the band to
  admit 0.15, and production stayed on the locked 0.15.0 until #36 locked
  0.15.1). Without `uv`, `entrypoint` falls back to `pip install -e`, and
  the Docker image (`Dockerfile`) installs with pip too; both ignore the
  lock and resolve the newest version the band admits.
- **Consumed contracts**:
  - `AgenticSchemaAnalyzer.analyze_physical_schema(db, ...)` →
    canonical `AnalysisResult`.
  - `export_mapping(analysis, target="cypher")` → wire-format
    `MappingBundle` we feed into `SchemaResolver`.
  - `export_conceptual_model_as_owl_turtle(...)` → Turtle for the
    `/mapping/export-owl` endpoint.
  - `fingerprint_physical_shape(db)`, `fingerprint_physical_counts(db)`
    → cache invalidation.
- **Safety env vars enforced upstream** that we must respect when we
  invoke the analyzer in-process: `SCHEMA_ANALYZER_ALLOWED_HOSTS`,
  `SCHEMA_ANALYZER_CACHE_ROOT`. **Not built:** nothing here sets or
  reads them (Appendix A.5).
- **Lockstep upgrades**: when the analyzer ships a minor version that
  changes `physicalMapping` shape, our `mapping_from_wire_dict`
  changes in the same release window. CI installs the newest release the
  band admits. **Not built:** a job on the floor.
- **Requested upstream for search (§6.9.5)**: the `geometry` and `embedding`
  keys on a property mapping, detected from geo and vector indexes
  (arango-schema-analyzer #45, open). This project's reader accepts them
  first, in a CSI document of version 1.3; the analyzer writes them after that release. ArangoSearch views are
  not part of #45.

### 12.2 `arango-ontoextract` (downstream — it depends on us)

[`arango-ontoextract`](https://github.com/ArthurKeen/arango-ontoextract)
(AOE) is the LLM-driven OWL extraction and curation platform.
**Today** AOE is AQL-primary (talks to ArangoDB via `python-arango`,
stores ontologies via ArangoRDF's PGT mapping, exports OWL/Turtle
through its REST `GET /api/v1/ontology/{ontology_id}/export`
endpoint). Its PRD lists "Read-only SPARQL endpoint for standard RDF
tooling (Protégé, reasoners). Possible via Oxigraph sidecar or
ArangoDB RDF adapter" as **Open Question Q7** — `arango-sparql-py`
**is the answer to that open question**.

Concrete integration commitments (v1.0 acceptance, criterion §3.11):

| AOE need | `arango-sparql-py` provides | How |
| --- | --- | --- |
| "Point Protégé / a reasoner at our ontologies" | `GET/POST /sparql` over the same ArangoDB connection AOE writes to | Operator runs both services against the same DB; AOE provides the OWL via its export endpoint or via this project's `/mapping/import-owl` |
| "Get a Turtle/RDF-XML rendering of the active mapping for Microsoft Ontology Playground" | `POST /mapping/export-owl` with `Accept: text/turtle` or `application/rdf+xml` | §11.3 |
| "Push a curated OWL back to the live mapping" | `POST /mapping/import-owl` | OWL parser handles Turtle, RDF/XML, JSON-LD, N-Triples |
| "Stay tenant-isolated when AOE is multi-tenant on `org_id`" | `tenantScope` enforcement at AQL emit (§6.5) | AOE forwards its JWT (with the `org_id` claim) as `Authorization: Bearer …`; **Not built:** reading the claim from the JWT; until then the caller sends the tenant as `X-Tenant-Id` (§6.5.1) |
| "Cross-origin browser editor in the AOE frontend can call us" | CORS-allowlist the AOE origin; expose the same headers AOE expects (`Authorization`, `Content-Type`, `X-Request-ID`) | `CORS_ALLOWED_ORIGINS`; every request header is allowed |
| "Validate proposed ontology edits against existing data before promotion" | `POST /validate` (parse-only) for syntactic checks; `POST /sparql` with ASK queries for instance-data assertions; `POST /explain` for plan inspection | AOE's promotion workflow can chain these calls before flipping a `Draft` ontology to `Active` |
| "Reverse the dependency for offline analysis: AOE owns the OWL, we own the live SPARQL" | The same `MappingBundle` shape is portable between the two | Both projects consume `mapping_from_wire_dict`; AOE-authored bundles validate-load via `/mapping/import-owl` |

**Not built:** a how-to recipe for this integration, due with v1.0,
covering: (a) the recommended deployment topology (both services
behind one ingress, sharing one ArangoDB), (b) JWT token forwarding,
(c) the CORS configuration, (d) the bidirectional OWL roundtrip, and
(e) the AOE-side configuration changes (a single env var pointing to
this project's `/sparql` URL is the entire integration).

### 12.3 `arango-cypher-py` (sister — shared substrate)

Not a dependency in either direction. Both depend on the shared
`arango-query-core` package, and are otherwise sisters:

- **Shared `MappingBundle` wire shape** (camelCase / snake_case via
  `mapping_from_wire_dict`) — the same fixture corpus exercises both
  projects (`tests/schema/fixtures/*.export.json` is portable).
- **Coupled analyzer band** — both depend on `arangodb-schema-analyzer` as an
  in-process library and are routinely co-installed, so their declared bands
  MUST intersect. This is the one hard coupling between the two repositories
  (§12.1); a unilateral bump in either breaks the other's consumers silently,
  by downgrade rather than by error.
- **Shared UI patterns** — §10 explicitly mirrors the sister's
  workbench so a developer fluent in one is immediately productive
  in the other.
- **Shared core** (`arango-query-core`, on PyPI, a core dependency here): the NL
  engine, its postconditions and few-shot retrieval, the conceptual mapping model,
  the WKT rules of §6.9.3 and the search catalog of §6.9.5 live there. The
  translator imports the WKT rules when it loads. Translating MUST need no extra; `[nl]` adds only what the NL engine
  needs. The resolver, the schema cache, the fingerprint policy and the analyzer
  integration are still separate in each project; moving them is a v1.x
  carve-out, not a v1.0 deliverable.

---

## 13. Conformance & testing

### 13.1 Test categories

| Category | Marker | Typical runtime | Gate |
| --- | --- | --- | --- |
| Translator unit + golden | unmarked | < 5 s | per-PR (CI-blocking) |
| Service routes (FastAPI TestClient) | unmarked | < 5 s | per-PR (CI-blocking) |
| NL2SPARQL pipeline (scripted client) | unmarked | < 5 s | per-PR (CI-blocking) |
| Cross-validation vs `pyoxigraph` | `cross` | < 5 s | per-PR (CI-blocking) |
| Schema-detection unit (heuristic + analyzer mocks + RPT) | unmarked | < 5 s | per-PR (CI-blocking) |
| Schema-fixture corpus (`tests/schema/fixtures/*.export.json`) | unmarked | < 5 s | per-PR (CI-blocking) |
| W3C DAWG translation-only harness | `w3c` | ~ 15 s | nightly (`w3c-nightly.yml`); the 100 % coverage gate (`w3c-coverage` job) is per-PR (CI-blocking) |
| W3C live-execution harness (Docker) | `w3c` + `integration` | ~ 60 s | per-PR (CI-blocking: `EXPECTED_LIVE_PASSES` and a floor on live passes) + nightly |
| Schema-detection live (Docker, against seeded PG/LPG/RPT/hybrid datasets) | `schema_live` + `integration` | ~ 30 s | per-PR (CI-blocking) |
| Performance budget enforcement (§9.4 SLOs) | `perf` | ~ 60 s | per-PR for the three in-process rows (CI-blocking; p95 more than 25 % over the §9.4 target fails); the rest are report-only |
| Security testing (each row corresponds to a §8.6 STRIDE row) | `security` | ~ 30 s | per-PR (CI-blocking) |
| Dependency CVE scan (`pip-audit`, `npm audit --omit=dev`) | n/a (CI step) | < 60 s | `scripts/audit_dependencies.sh` in `.github/workflows/dependency-audit.yml` (pull requests, `main`, weekly); §8.6 T17 |
| NL eval | `eval` | minutes | gated on `RUN_EVAL=1`; the scripted, key-free configuration is per-PR (CI-blocking); live models are run by hand |
| Vector search live (`arangodb-vector`: a second ArangoDB started with `--vector-index`; compose profile `vector`) | `integration` | < 30 s | per-PR (CI-blocking; fails rather than skips when `ARANGO_VECTOR_URL` is set and the server is unusable) |
| LDBC SNB ledger ratchet (translation tier, no data; §13.6) | `ldbc` | < 5 s | per-PR (CI-blocking) |
| LDBC SNB execution vs oracles (SF0.1, three layouts, Docker; §13.6) | `ldbc` + `integration` | minutes | nightly + on-demand (non-blocking; feeds the ledger) |

**Security testing rows.** Every file in `tests/security/` carries the
`security` marker and runs in the fast suite. Rows of §8.6 whose tests live
elsewhere name them in that row's **Asserted by** cell.

| Test file | Asserts (§8.6 row) |
| --- | --- |
| `test_no_aql_injection.py` | T13, T4, T16 — property-based (Hypothesis): literals, IRIs and caller bind values reach AQL only as bind variables (identical AQL for any value); mapped collection names bound, field names bare only when identifiers |
| `test_ssrf_guard.py` | T11 — `/connect` refuses cloud-metadata hosts in every spelling, and private addresses in `PUBLIC_MODE`, without contacting them or resolving a name |
| `test_dependency_audit.py` | T17 — the dependency audit covers the extras the Docker image installs and the workflow runs every check, on changes and weekly |
| `test_error_redaction.py` | T6 — `_sanitize_error` patterns, nested and request-validation redaction, a `/connect` failure |
| `test_session_tokens.py` | T1 — 256-bit tokens new per connection; expiry refuses, drops and prunes; use extends a session |
| `test_metrics.py` | T14 — no `tenant` label unless opted in, and then at most 100 values; no session label; `route` is the template; the API port does not serve `/metrics` |
| `test_alert_rules.py` | T10 — every metric, label and label value in `ops/prometheus/alerts.yaml` is one the service exports; the cost alert compares spend with `LLM_HOURLY_BUDGET_USD`, which a bad value cannot switch off |
| `test_nl_safety.py` | T9, T16 — an LLM answer that is an Update, a `SERVICE` call or AQL is refused and never runs |
| `test_query_caps.py` | T8 — the runtime limit and row cap every query route uses: settings cannot switch them off, a killed query is a 504, a truncated cursor is closed |
| `test_rate_limit_key.py` | T8, T10 — the rate limits count a live session or the address, not any `Authorization` value |
| `test_forwarded_for.py` | T8, T10 — `X-Forwarded-For` sets the address the rate limits count only from a proxy named in `FORWARDED_ALLOW_IPS`; every launcher leaves the trusted proxies to it |
| `test_no_body_in_logs.py` | T1, T15, §17.3 — no query content, credential or (in public mode) tenant reaches a log line |
| `test_threat_model_table.py` | §8.6 itself — every row cites tests that exist, or is marked **Process:** / **Not built:**; this table matches the directory |

### 13.2 W3C ground-truth strategy

- **Translation-only harness** (`tests/w3c/test_w3c_query_evaluation.py`)
  parses every DAWG query and asks the visitor to emit AQL. Anything that
  raises `UnsupportedSparqlError` or `SchemaResolutionError` becomes an
  `xfail` with the exception's message as the reason; the
  `tests/w3c/analyze_coverage.py --write` aggregator turns the xfail
  reasons into `COVERAGE_REPORT.md`'s top-N XFAIL table, which is the
  prioritisation source-of-truth for visitor work.
- **Live-execution harness** (`tests/w3c/test_w3c_live_execution.py`,
  Docker-gated) loads the case's RDF data into a fresh per-test collection
  set, executes the translated AQL against ArangoDB, and compares cursor
  results against the W3C-expected ones. SELECT/ASK bindings are compared
  against `.srx`, `.srj`, `.tsv` and result-set `.ttl` files (blank nodes
  up to isomorphism); CONSTRUCT/DESCRIBE output is compared with the
  expected Turtle graph by RDF isomorphism. A mismatch on a case listed in
  `EXPECTED_LIVE_PASSES` (known to pass) is a hard failure, so a regression
  cannot slide back unnoticed; a mismatch on any other case is reported as
  `xfail`, with the divergence as the reason. `tests/w3c/LIVE_FAILURES.md`
  lists every one with its classification (generated from
  `LIVE_FAILURE_LABELS.json`).
- **Cross-validation harness** (`tests/cross/`) runs the same SPARQL
  against `pyoxigraph` (the W3C-conformant Rust triplestore via Python
  bindings) and against a tiny in-memory AQL-subset interpreter
  (`tests/helpers/aql_interp.py`) that consumes our translator output.
  The interpreter evaluates AQL as ArangoDB 3.12 does, never as SPARQL
  would: where the two differ it follows behaviour measured on a live
  ArangoDB and pinned in `tests/helpers/test_aql_interp_aggregates.py`
  (the other `test_aql_interp_*.py` files test what the interpreter can
  run), because an interpreter that applies SPARQL semantics passes wrong
  AQL (#39, #46, #47, #48). A translation fix also lands a live test on a
  real ArangoDB under `tests/integration/`. When the fix changes results,
  the test compares with pyoxigraph, or with expected rows written out by
  hand only where pyoxigraph cannot express the case. When the fix is for
  a syntax or naming error, the test checks that ArangoDB accepts and runs
  the AQL. Some earlier fixes predate this rule: `test_label_arrays_live.py`
  compares with hand-written rows, and #146, #171 and #175 have no live
  test.
  Bindings must match by bag (or by order, for `ORDER BY` cases). This
  is the fastest way to catch a translator bug — every visitor change
  should land with at least one cross case. The core modules, so that the
  same ground truth covers every physical model and the subtler algebra
  constructs (the directory holds many more, one per concern):
  - `test_bgp_select_cross.py` — the **PG** (collection-per-class)
    model across the full clause matrix (BGP, FILTER, BIND, OPTIONAL,
    aggregates, joins, ORDER BY).
  - `test_minus_exists_cross.py` — **MINUS / NOT EXISTS / EXISTS** on the
    permissive Document model. These lower to a correlated
    `LET p = LENGTH((<probe>))` + `FILTER p {==0|>0}`; the interpreter
    grew a probe executor (multi-line `LENGTH((…))`, correlated outer
    scope, scalar `RETURN`) so the previously goldens-only translations
    are now binding-validated.
  - `test_minus_optional_cross.py` — **MINUS containing OPTIONAL** (the
    W3C `full-minuend` / `part-minuend` cases, ADR-0002 Problem 2). The
    SPARQL §18.2.5.2 conditional-add + §8.3.4 disjoint-domain overlap
    truth table is too subtle to trust to goldens, so it is pinned
    against pyoxigraph on the real W3C data (under a PG ontology so the
    `?a a :Min` / `?d a :Sub` type patterns resolve to real FOR loops).
  - `test_optional_crosssubject_cross.py` — **RPT-native cross-subject
    OPTIONAL** (ADR-0002 Problem 1, Option A). A cross-subject OPTIONAL
    binds its subject only as a value, so on RPT it lowers to a
    `[null]`-padded left-join scan of the triples table; the interpreter
    grew a row-list correlated subquery (`LET x = ( … RETURN {…} )`) and
    a FOR-over-inline-expression op to execute it. Validated over a
    shared RPT triples store for the fan-out, single-match, and
    no-match→null-pad cases.
  - `test_edge_traversal_cross.py` — **edge-collection traversal** of an
    object property the *other* two modules map inline. The same
    `Project ⋈ Person` join is stored as a **`DEDICATED_COLLECTION`**
    edge (bare `OUTBOUND`) and a **`GENERIC_WITH_TYPE`** edge
    (`OUTBOUND` + discriminator FILTER); both must match pyoxigraph,
    so the interpreter grew an `OUTBOUND` op resolving `_from`/`_to`
    handles to vertex documents.
  - `test_multimodel_cross.py` — the **PG / LPG / PG+LPG-hybrid / RPT**
    models in parallel over the BGP/FILTER/DISTINCT/ORDER-BY core *and*
    cross-class joins, all four stores derived from one source-of-truth
    dataset so they cannot drift. This is where the structural-
    divergence risk lives: LPG adds a `typeField` discriminator FILTER,
    RPT self-joins the `_triples` table on `subject_uri` reading objects
    via `NOT_NULL(object_uri, object_value)`, and the **hybrid** maps
    one class PG (own collection) and another LPG (shared `vertices` +
    discriminator) so a `Project ⋈ Person` join straddles both physical
    styles in one query. The cross-check proves every model emits
    identical bindings for identical facts — the storage shape is
    invisible to the result.
- **Where pyoxigraph has no answer, the spec's value is written out.**
  `date ± duration` (XPath `op:add-yearMonthDuration-to-date` and its
  family) is lowered by `translate/date_arithmetic.py`, not by ArangoDB's
  `DATE_ADD`, which answers in UTC with `.000`, overflows a month end
  (`2020-01-31` + `P1M` → `2020-03-02`) and drops the input's zone (#123).
  The shift runs on the input's local clock (months first, the day clamped
  to the new month's length, then the day-time part in milliseconds) and
  is written back in the input's form: a date stays a date (`2020-02-29`),
  the zone is kept (`2020-01-02T09:30:00+02:00`), and the seconds are
  canonical. A comparison with a shifted date compares instants
  (`DATE_TIMESTAMP`, read only after a shape test, so a non-date is null
  without a warning), never strings; so do ORDER BY and MIN / MAX of one,
  or of a variable BIND bound to one, on either side of a UNION, OPTIONAL,
  MINUS, EXISTS or sub-SELECT (#337;
  `tests/integration/test_child_scope_live.py`). A UNION variable counts as
  one only when every arm that binds it binds a shifted date, since another
  arm's value may be no date. A literal of another type (a plain
  string, a number) is never a shifted date's equal: `!=` holds, every
  other operator is an error. A day the month does not have, or a result
  outside ArangoDB's years 0–9999, is unbound; `24:00:00` is the next day.
  Fractions finer than a millisecond are truncated (ArangoDB's resolution). pyoxigraph (0.5.9) returns nothing
  for a year-month duration added to a date or dateTime, so
  `tests/integration/test_date_arithmetic_live.py` checks those against
  XPath's values; the day-time cases are checked against pyoxigraph. Known limit: a comparison with no shifted side
  (`?t < "…"^^xsd:dateTime`) still compares the stored lexical forms, which
  is right only when they share one form (LDBC's do; #131), and keeps the
  comparison indexable.

### 13.3 Schema-detection corpus

Lives at `tests/schema/fixtures/*.export.json`, mirroring the sister
project's `tests/fixtures/mappings/` layout (same JSON wire shape). The
v1.0 corpus must include at least:

| Fixture name | Style mix | Provenance |
| --- | --- | --- |
| `pg.export.json` | All `COLLECTION` entities, all `DEDICATED_COLLECTION` edges | Carry-over from `arango-cypher-py` |
| `lpg.export.json` | All `LABEL` entities, all `GENERIC_WITH_TYPE` edges | Carry-over from `arango-cypher-py` |
| `hybrid.export.json` | Mixed `COLLECTION` + `LABEL`; mixed edges | Carry-over from `arango-cypher-py` |
| `rpt.export.json` | All `RPT` entities; legacy `_triples` collection | **New for `arango-sparql-py`** — covers the legacy Foxx Foxx layout |
| `rpt_pg_hybrid.export.json` | Some `RPT`, some `COLLECTION` | **New** — exercises §3.4 (mixed-model BGP) |
| `rpt_lpg_hybrid.export.json` | Some `RPT`, some `LABEL` | **New** — exercises §3.4 |
| `rpt_pg_lpg_hybrid.export.json` | All three styles in one mapping | **New** — the full hybrid case |
| `multitenant.export.json` | `metadata.tenantScope` populated; `metadata.multitenancy` populated | Carry-over from `arango-cypher-py` |
| `sharded.export.json` | `physicalMapping.shardFamilies` populated | Carry-over from `arango-cypher-py` |

For each fixture, the harness asserts (all four contracts are now hard
asserts in `tests/schema/test_fixtures.py`, parametrized across every
fixture — contracts #3 and #4 were promoted from xfail stubs in the
multi-model cross-validation slice):

1. The bundle parses through `mapping_from_wire_dict` round-trip.
2. The `SchemaResolver` correctly resolves the IRIs the fixture's
   conceptual half declares (no `MAPPING_NOT_FOUND`).
3. The translator emits non-empty AQL for a type-pattern per entity in
   the fixture, and that AQL references the entity's resolved physical
   collection — across PG (`@@<collection>`), LPG (shared collection +
   `typeField` discriminator), RPT (`triplesCollection`), the three
   RPT/PG/LPG hybrids, multitenant (tenant-scoped `FOR`, threaded with
   a tenant context), and sharded (cross-shard `WITH`). An RPT entity's
   generated IRI is refused instead (§6.3.2); its type pattern is emitted
   for a data class IRI declared with the entity's physical mapping.
4. For RPT fixtures (including `sharded`), the emitted AQL references
   the fixture's declared `triplesCollection` and the legacy Foxx
   column overrides (`subject_uri` / `predicate` / `object_uri`), read
   from the fixture's own physical spec rather than hard-coded. The
   query names a data class IRI declared with that spec, as an ontology
   for a triple store would (§6.3.2).

### 13.4 Legacy Foxx round-trip regression — RETIRED

**Historical note:** this section originally described a planned
`tests/legacy_roundtrip/` Docker-Compose harness comparing bindings
between legacy Foxx `arango-sparql` and `arango-sparql-py` query-by-query
against `references/arango-sparql/tests/fixtures/sparql/`, gated on
≥ 90% of translatable fixtures passing (acceptance criterion §3.7).

That harness is **retired by ADR-0003 (Appendix B.3)** — never built.
Legacy Foxx `arango-sparql` is deprecated, so parity against it is no
longer a v1.0 acceptance gate. The W3C DAWG suite (§13.5, 100% of
in-scope query-eval coverage — CI-asserted) is the sole correctness gate
going forward. No
Foxx harness, no vendored Foxx fixtures, no `tests/legacy_roundtrip/`
exists or will be built. (`tests/legacy/test_legacy_semantic_parity.py` runs
queries copied from the legacy test suite against pyoxigraph. It needs
`references/arango-sparql`, is skipped without it, and gates nothing.)

### 13.5 Coverage targets per release

Rows `v0.1` to `v0.17` are translator slices, not package releases. The columns
after the first percentage were counted as each slice landed; from `v0.12` on,
"Cross cases" holds the XFAILs left instead.

| Slice or release | W3C query-evaluation | Cross cases | Goldens | Schema fixtures | Legacy round-trip parity |
| --- | --- | --- | --- | --- | --- |
| v0.1 (initial) | 15.0 % | 39 | 50+ | 0 | 0 % |
| v0.2 (after `SequencePath` / `InvPath`) | 17.0 % | 39 | 60+ | 0 | 0 % |
| v0.3 (after variable-predicate `?p` slice) | 27.3 % | 39 | 70+ | 0 | 0 % |
| v0.4 (after `ToMultiSet` + `VALUES` slice) | 32.8 % | 39 | 84 | 0 | 0 % |
| v0.5 (after `Minus` + `EXISTS` / `NOT EXISTS` + `CONSTRUCT WHERE` slice) | 36.4 % | 39 | 94 | 0 | 0 % |
| v0.6 (after `Union` + `AlternativePath` slice) | 37.9 % | 39 | 98 | 0 | 0 % |
| v0.7 (after FILTER builtins + empty-BGP slice) | 41.5 % | 39 | 107 | 0 | 0 % |
| v0.8 (after builtin megabundle + BNode existentials slice) | 60.1 % ✅ (v1.0 §3.1 threshold cleared) | 39 | 154 | 0 | 0 % |
| v0.9 (after `visit_Graph` named-graphs slice) | 63.6 % ✅ (v1.0 §3.1 threshold cleared, +3.5 pp) | 39 | 161 | 0 | 0 % |
| v0.10 (after `MulPath :p*` / `:p+` / `:p?` slice closes the remaining property-path bucket) | 67.6 % (+4.0 pp) | 39 | 171 | 0 | 0 % |
| v0.11 (after FILTER builtins megabundle — `SUBSTR` / `URI` / `RAND` / `UUID` / `STRUUID` / `BNODE`) | 70.4 % (+2.8 pp) | 39 | 178 | 0 | 0 % |
| v0.12 (opt-in permissive class resolution collapses the `schema` XFAIL bucket) | 90.1 % ✅ (+19.7 pp; the 53 `schema` XFAILs were a harness artefact — degrading unknown class IRIs to `default_collection` mirrors how unmapped property IRIs already degrade, and matches SPARQL's open-world semantics) | 25 | 228 | 0 | 0 % |
| v0.13 (long-tail algebra slice: `isLITERAL` alias, `TZ`, native `SHA256`, forward-only `NegatedPath`) | 92.1 % (+2.0 pp; 5 W3C tests closed across four small algebra gaps; the SHA256 rejection was an outdated assumption — ArangoDB AQL ships `SHA256()` as a first-class string function) | 20 | 233 | 0 | 0 % |
| v0.14 (SPARQL §17.2.1 unbound-in-expression + UNION-scope propagation fix) | 94.1 % (+2.0 pp; 5 W3C tests closed: `_translate_expr` now emits `null` + `W_UNBOUND_VARIABLE_IN_EXPR` warning for truly-unbound variables per SPARQL §17.2.1 error semantics — fixes FILTER / BIND / COALESCE / DATATYPE / arithmetic uniformly via AQL null-propagation; separately, `union_paths._spawn_child` now propagates `graph_scope` so GRAPH variables don't drop on UNION descent — fixes pp35) | 15 | 238 | 0 | 0 % |
| v0.15 (long-tail correctness batch: empty `IN`/`NOT IN`, nested-`MulPath` collapse, XSD constructor casts) | 95.3 % (+1.2 pp; 3 W3C tests closed: empty-set `IN ()`/`NOT IN ()` rdf:nil handling — `notin01`; nested transitive-path modifier collapse `((:p)*)*` → `:p*` — `pp37`; XSD `Function`-node casts `xsd:double`/`xsd:integer`/… — `agg-err-02`) | 12 | 241 | 0 | 0 % |
| v0.16 (`Builtin_TIMEZONE` → xsd:dayTimeDuration) | 95.7 % (+0.4 pp; 1 W3C test closed: `TIMEZONE(?dt)` returns an xsd:dayTimeDuration via lexical-offset substring math — `Z`/`±00:00` → `PT0S`, `-08:00` → `-PT8H`, `+05:30` → `PT5H30M`, no-timezone → error→null/unbound — `functions/timezone-01`) | 11 | 242 | 0 | 0 % |
| **v0.17 (MINUS+OPTIONAL conditional-add, ADR-0002 Problem 2)** | **96.4 % (+0.7 pp; 2 W3C tests closed: `negation/full-minuend` + `negation/part-minuend`. An OPTIONAL inside MINUS re-binding an already-bound variable is a SPARQL §18.2.5.2 conditional-add (compat FILTER, not a fresh binding) plus a §8.3.4 disjoint-domain overlap guard. Binding-validated vs pyoxigraph in `tests/cross/test_minus_optional_cross.py`; the AQL-subset interpreter now executes the `LET = LENGTH((…))` probe, which also retro-fitted cross-validation onto the previously goldens-only MINUS/EXISTS suite.)** | **9** | **244** | **0** | **0 %** |
| Reclassified 2026-09-10 (federation and result-format cases counted out of scope) | **100 % of in-scope (239/239)**, held by CI since | | | 9 | waived |
| **v1.0 (acceptance)** | **≥ 25 %** ✅ | **≥ 80** | **≥ 100** ✅ | **full corpus incl. RPT + RPT-hybrid** ✅ | waived (ADR-0003) |
| v1.1 | 35 % ✅ (property paths shipped) | 100 | 130 ✅ | + property-path-aware fixtures | waived (ADR-0003) |

**Reading the v0.1 W3C number.** `tests/w3c/analyze_coverage.py` runs every
query against an *empty* resolver (`SchemaResolver.from_turtle("",
default_collection="Document")`, and since `v0.12` with
`permissive_class_resolution=True`) — the W3C DAWG corpus uses ad-hoc test
data per case, so a global resolver would not match anything. As a
result, the 15.0 % headline counts only queries the **visitor accepts
without any schema knowledge** (BGP/PROJECT/FILTER/etc. over the
fall-back default collection). Slices that depend on a populated
resolver (RPT visitor, tenant scoping, `shardFamilies` fan-out) are
correct and golden-tested, but do not bump this number directly.

**XFAIL bucket breakdown (as of latest report).** The report's
**XFAIL implication summary** table categorises every translation-only
XFAIL into one of three buckets:

| Bucket | Count | What it means for the roadmap |
| ------ | -----:| --- |
| `algebra` | **0 in-scope** | No in-scope visitor gaps remain — every in-scope query-evaluation case translates (239/239). The 9 cases formerly counted here were re-examined (2026-09-10) and found to be entirely **out-of-scope**, now lifted out of the query-eval denominator by `analyze_coverage.py`: **7 federation** (`ServiceGraphPattern` ×4 + `OPTIONAL`-body-`ServiceGraphPattern` ×1 + 2 `SparqlParse` recursion failures that are themselves deeply-nested SERVICE queries — the whole W3C `service/` manifest) and **2 result-format** serialization tests (`tvs02` TSV / `jsonres02` JSON — siblings of the excluded CSV suite; their `OPTIONAL` query is incidental). Both classes are counted out-of-scope alongside the Protocol / Service-Description / CSV suites. (The 2 OPTIONAL-rebind-in-MINUS cases — ADR-0002 Problem 2 — were closed at v0.17.) |
| `schema` | 0 | Empty-resolver artefact, collapsed at v0.12 by `permissive_class_resolution=True` on the harness's `SchemaResolver` — unknown class IRIs degrade to `default_collection` instead of raising, matching SPARQL's open-world semantics and mirroring how `resolve_property` already handles unmapped property IRIs. Non-zero counts here would indicate a regression in the permissive path. |
| `rdflib` | 14 | rdflib's parser disagrees with the W3C grammar on negative-syntax tests. Out of scope short of patching rdflib upstream. |

**Current state (reclassified 2026-09-10): 100 % of in-scope
query-evaluation (239/239), 0 in-scope `algebra` XFAILs.** The §3.1
≥ 25 % bar was met ten slices ago (v0.3, 27.3 %); the long-tail
algebra work then closed the `schema` bucket (v0.12), four small
gaps (v0.13), the §17.2.1 unbound-in-expression semantic + a
GRAPH-through-UNION fix (v0.14), a batch of three correctness gaps
(v0.15), `Builtin_TIMEZONE` (v0.16), and the OPTIONAL-rebind-in-MINUS
cluster (v0.17). What then remained as "9 algebra XFAILs" was
re-examined and found to be entirely **out of scope**: **7 federation**
(`ServiceGraphPattern` ×4 + `OPTIONAL`-body-`ServiceGraphPattern` ×1 +
2 nested-SERVICE queries on which rdflib's parser recurses without bound,
reported as `E_SPARQL_UNSUPPORTED` rather than as a parse error since the
query is valid: `translate/parser.py`, RDFLib/rdflib#3082) and **2 result-format serialization tests**
(`tvs02` TSV / `jsonres02` JSON — siblings of the already-excluded CSV
result-format suite; their `OPTIONAL` query is incidental). Neither
class is a translation test, so `analyze_coverage.py` now counts them
out-of-scope (categories `FEDERATION` / `RESULT_FORMAT`), consistent
with the Protocol / Service-Description / CSV suites, and
`tests/w3c/test_coverage_gate.py` **asserts** a 100 % in-scope floor.

The §3.1 30 %-ratio sub-clause is thereby **trivially satisfied** —
there are no in-scope algebra XFAILs to concentrate.

**Cross-subject `OPTIONAL` on the Document/PG model** (ADR-0002 Problem 1)
shipped later for a constant predicate: `?s :knows ?o . OPTIONAL { ?o :name ?n }`
becomes a correlated subquery (`arango_sparql/translate/optional_subquery.py`,
WP-LDBC-OPT). With a variable predicate (`OPTIONAL { ?o ?p2 ?o2 }`) it is still
refused outside RPT, and no in-scope W3C case needs it (the 2 cases once
attributed to it are result-format tests).

| Slice | Algebra XFAILs unlocked | Approximate W3C bump | Notes |
| --- | ---: | ---: | --- |
| ✅ `OPTIONAL` re-binds variable inside MINUS | 2 | +0.7 pp (shipped v0.17) | **Done — ADR-0002 Problem 2.** OPTIONAL inside MINUS re-binding an already-bound variable (`full-minuend`/`part-minuend`) is a model-independent §18.2.5.2 conditional-add (compat FILTER) + §8.3.4 disjoint-domain overlap guard. `visit_LeftJoin` + `_translate_probe`; goldens (`minus_optional_*`) + pyoxigraph parity (`tests/cross/test_minus_optional_cross.py`). |
| ✅ `OPTIONAL` cross-subject — RPT-native (Option A) | 0 (harness is Document) | +0 pp (shipped v0.17) | **Done — ADR-0002 Problem 1 Option A.** Cross-subject OPTIONAL (`?s :knows ?o . OPTIONAL {?o ?p2 ?o2}`) on RPT lowers to a `[null]`-padded left-join scan of the triples table (`optional_crosssubject.py`); variable predicate binds the predicate column directly (spec-correct). Goldens + pyoxigraph parity (`tests/cross/test_optional_crosssubject_cross.py`). Scores 0 W3C points because the harness runs Document/PG, not RPT — pure spec-faithfulness for real RPT deployments. |
| 🟡 `OPTIONAL` cross-subject — Document/PG (Options B/C) | 0 in-scope | n/a | **Constant predicates shipped** as a correlated subquery (`optional_subquery.py`, WP-LDBC-OPT; §6.6). A variable predicate on a cross-subject OPTIONAL is still refused outside RPT. No in-scope W3C case needs it: the two once attributed to it (`tvs02`/`jsonres02`) are result-format tests, counted out of scope. |
| `ServiceGraphPattern` + OPTIONAL-body-ServiceGraphPattern + SERVICE parse-recursion | out of scope | n/a | Federated SPARQL (`SERVICE`). Out of scope for v1.0 — dispatches to a remote endpoint, no AQL analog. The whole W3C `service/` manifest (7 cases) is counted out-of-scope, like the Protocol / Service-Description suites; the two `SparqlParse` "maximum recursion depth" failures are both SERVICE queries (bumping `sys.setrecursionlimit` would let them parse, then they'd re-XFAIL on `ServiceGraphPattern` anyway), so they travel with federation. Revisit only in a post-v1.0 federation slice. |

*Already shipped:* `SequencePath` (`:p/:q`) + `InvPath` (`^:p`)
contributed +2.0 pp (v0.1 → v0.2). **The variable-predicate
`?s ?p ?o` slice** (v0.2 → v0.3) contributed +10.3 pp via an
`ATTRIBUTES(doc, true)` fan-out for unbound / PG-class-bound
subjects and direct predicate-column projection for RPT-bound
subjects. **The sub-SELECT + `VALUES` slice** (v0.3 → v0.4)
contributed +5.5 pp (+14 W3C tests; 27.3 % → 32.8 %) by spawning
a child `AqlQueryBuilder` with seeded counters
(`create_child` / `absorb_child` ensure disjoint alias/bind-name
pools across nested scopes), translating the inner Project into a
self-contained `FOR <row> IN (<inner AQL>)` block, and binding
`VALUES` rows as a list-of-objects (`@_pN_values`) for inline
data. **The `Minus` + `EXISTS` / `NOT EXISTS` + `CONSTRUCT WHERE`
slice** (v0.4 → v0.5) contributed +3.6 pp (+9 W3C tests;
32.8 % → 36.4 %) by reusing the same child-builder primitives to
emit `LET <p> = LENGTH((<inner LIMIT 1 RETURN 1>))` probes with
the outer scope's `var_to_expr` pre-seeded for shared-variable
joins, plus a one-line BGP-walk for the template-less
`CONSTRUCT WHERE` short-form. **The `Union` + `AlternativePath`
slice** (v0.5 → v0.6) contributed +1.5 pp (+4 W3C tests;
36.4 % → 37.9 %) by adding a two-phase emitter
(`arango_sparql.translate.union_paths._emit_union_of_arms`) that
probes each arm in a throwaway child to discover its bound
variables, then re-emits each arm with the full union-schema
projection and concatenates via AQL `UNION(…)`; AlternativePath
desugars to a UNION of single-triple BGPs and shares the emitter
(it has combined them with `UNION_DISTINCT` since; §6.6). **The FILTER builtins +
empty-BGP slice** (v0.6 → v0.7) contributed +3.6 pp (+9 W3C
tests; 37.9 % → 41.5 %) by adding `Builtin_IF`, `Builtin_CONCAT`,
`Builtin_LANG`, and `Builtin_LANGMATCHES` (with full RFC 4647
prefix-match expansion) to `_translate_expr`, plus a one-row
`FOR <empty_alias> IN [1]` opener for the empty BGP so
`BIND`-only / `WHERE { }` queries have a scope to attach Extend
/ Filter / Project clauses to; `visit_Join` reorders to walk
non-empty arms first so the opener stays a true no-op inside
EXISTS / MINUS / Union probes. **The builtin megabundle + BNode
existentials slice** (v0.7 → v0.8) contributed +18.6 pp (+47
W3C tests; 41.5 % → 60.1 %) — the project's single biggest jump
— by landing 17 more FILTER / projection builtins in one slice
(`DATATYPE`, `REPLACE`, `STRDT`, `STRLANG`, `STRBEFORE`,
`STRAFTER`, `ENCODE_FOR_URI`, `COALESCE`, the
ABS/CEIL/FLOOR/ROUND numeric quartet, the NOW + DATE_*
seven-piece date family, MD5/SHA1/SHA512, and the
isURI/isIRI/isBLANK/isNUMERIC type-introspection trio) plus the
SPARQL §17.4.1.10 / §18.5 blank-node existential substitution in
`visit_BGP` (BNodes in subject / object slots become internal
`_bn_<bgp_id>_<label>` Variables scoped per-BGP, so same-label
joins fire within a BGP but distinct-BGP existentials stay
independent across UNION arms). The cascade explanation: the
W3C corpus combines multiple builtins per test, and earlier
per-builtin XFAIL counts undercounted the cascade — every test
that needed two of these unblocked simultaneously when the
whole set landed. **The `visit_Graph` named-graphs slice**
(v0.8 → v0.9) contributed +3.5 pp (+9 W3C tests; 60.1 % →
63.6 %) by adopting a per-document `_graph` attribute storage
convention (ADR-0001), a `graph_scope` stack on `BindingState`,
and a layout-uniform `apply_graph_scope` hook in
`open_collection`. Constant graph IRIs compile to one
`FILTER alias._graph == @g` per FOR; variable graph IRIs bind
to `alias._graph` on first occurrence in scope and emit
equality FILTERs against the canonical binding on subsequent
FORs (preserving SPARQL's "same graph variable means same
graph" semantics across sibling subjects). Storage knobs:
`SchemaResolver.graph_field` (default `"_graph"`) and
`default_graph_includes_named` (default `True`, lax). The
slice also extends the wildcard-predicate skip list at
`variable_predicates.SYSTEM_ATTRIBUTES_TO_SKIP` with
`resolver.graph_field` so `?s ?p ?o` never surfaces the
graph IRI as a triple predicate (the silent-leak case
ADR-0001 §Consequences calls out). The 2 property-path tests
in the original Graph bucket (`pp06`, `pp07`) cleared the
GRAPH hurdle and now XFAIL on the next blocker
(`MulPath :p*`), shifting the bump into the next slice's
budget. All slices are live-executable without carve-out, so
no new entries land in
`tests/w3c/test_w3c_live_execution.py::SKIP_REASONS`.
**The `MulPath` property-paths slice** (v0.9 → v0.10)
contributed +4.0 pp (+10 W3C tests; 63.6 % → 67.6 %) by
lowering `:p+` / `:p*` / `:p?` into an AQL `UNION(...)` of
fixed-length path arms bounded by the new
`SchemaResolver.property_path_max_depth` knob (default 10).
The zero-hop arm (for `:p*` / `:p?`) emits an identity
triple over the bound subject's collection without a
`FOR doc IN ... FILTER doc.<attr> != null` guard; subsequent arms
chain via `_path_<n>` aliases that the union emitter filters
out of the final RETURN projection. (Issue #183 later made a
`*` / `+` path longer than the knob fail at run time with
`E_SPARQL_PATH_DEPTH` instead of being cut off silently, and a
follow-up walks one over an edge collection of its own as a single
traversal with no limit; see the §6.6 property-path row.) **The FILTER builtins
megabundle** (v0.10 → v0.11) contributed +2.8 pp (+7 W3C
tests; 67.6 % → 70.4 %) by adding `Builtin_SUBSTR`
(SPARQL §17.4.3.3 — 1-based start translated to AQL's
0-based `SUBSTRING` via `(start) - 1`, optional `length`
slot detected via `"length" in expr.keys()` to dodge
rdflib's `CompValue.get` returning the key-name string for
missing slots), `Builtin_URI` / `Builtin_IRI`,
`Builtin_RAND`, `Builtin_UUID`
(`CONCAT('urn:uuid:', UUID())` to match SPARQL's IRI shape),
`Builtin_STRUUID`, and `Builtin_BNODE` (no-arg form emits
`CONCAT('_:b', UUID())` for a fresh BNode; arg form emits
`CONCAT('_:b', MD5(TO_STRING(arg)))` for SPARQL §17.4.2.2's
required determinism). **The permissive class resolution
slice** (v0.11 → v0.12) contributed +19.7 pp (+50 W3C
tests; 70.4 % → 90.1 %) — the project's single biggest
jump — not by porting any new visitor method but by
collapsing the entire `schema` XFAIL bucket. The new
opt-in `SchemaResolver(permissive_class_resolution=True)`
makes unknown class IRIs degrade to `default_collection`
+ a `W_SCHEMA_UNMAPPED_CLASS` warning, mirroring how
`resolve_property` already handles unmapped property IRIs.
Semantically defensible — SPARQL is open-world, so an
unknown class returning zero rows is the spec-correct
answer, not a translation error. Strict mode remains the
default (production callers see no behaviour change); the
W3C translation-only harness opts in. The schema bucket
went from 53 XFAILs to 0; algebra bucket rose from 22 to
25 because three queries that previously failed at
schema-resolution now make it to the algebra step and
expose real visitor gaps (correct signal, not regression).
**The long-tail algebra slice** (v0.12 → v0.13)
contributed +2.0 pp (+5 W3C tests; 90.1 % → 92.1 %) by
landing four small algebra gaps in one batch: (a) a
``Builtin_isLITERAL`` alias of the existing
``Builtin_isLiteral`` so the uppercase rdflib algebra
spelling (W3C ``struuid01``) shares the same emission;
(b) ``Builtin_TZ`` as a pure substring-extraction
ternary (``Z`` / ``[+-]HH:MM`` / ``""``) since our
storage model carries dateTimes as bare strings;
(c) ``Builtin_SHA256`` reverted from the v0.7-era
rejection to a direct ``SHA256(arg)`` emission after
verifying against the current arango.ai "String
functions in AQL" docs that ArangoDB AQL ships
``SHA256()`` as a first-class function; and (d)
``NegatedPath`` forward-only via an ``ATTRIBUTES(doc,
true) FILTER k NOT IN [<system attrs>, <graph_field>,
<resolved negated attrs>]`` fan-out that mirrors the
v0.3 variable-predicates emitter — sharing
``SYSTEM_ATTRIBUTES_TO_SKIP`` and the resolver
``graph_field`` so the wildcard-leak guarantees compose.
Inverse arms (``!(^:p)``) and RPT subjects cleanly
XFAIL with greppable messages so the next slice has
obvious targets.

**The unbound-in-expression + UNION-scope slice**
(v0.13 → v0.14) contributed another +2.0 pp (+5 W3C
tests; 92.1 % → 94.1 %) by closing what initially
looked like a uniform 5-XFAIL FILTER bucket but on
inspection turned out to be two distinct bugs of
opposite character. The first (4 of 5) was a
*missing semantic* — SPARQL §17.2.1 specifies that
an unbound variable referenced in an expression
evaluates to an "error" value, which the surrounding
operator handles per its own rules (FILTER → row
excluded, BIND → row kept with target unbound,
COALESCE → skip to next arg, DATATYPE / arithmetic
→ propagate to leave target unbound). The visitor
was raising ``UnsupportedSparqlError`` at the first
unbound-variable lookup, blocking translation
entirely; the fix is in
``_translate_expr``'s Variable branch — return the
AQL literal ``null`` (which propagates through
AQL the same way SPARQL's "error" propagates,
since ``null == X``, ``null + 1``, and ``FILTER null``
all behave exactly as the SPARQL spec requires) and
emit a ``W_UNBOUND_VARIABLE_IN_EXPR`` warning on
the builder so an operator can distinguish a typo
(``?nove`` vs ``?nova``) from a deliberate
COALESCE-defaulted reference. Fixes W3C
``bind/bind04``, ``entailment/bind04``,
``functions/coalesce01``, and
``project-expression/projexp06`` uniformly with one
change.

**Correction logged here for posterity (#125):** AQL's
``null`` does not propagate as SPARQL's error does:
``null == X`` and ``null != X`` are booleans,
``null + 1`` is 1, ``CONCAT(null, "x")`` is ``"x"``. An
expression that needs the value of a variable nothing
binds is now recognised at translation time and emitted
as ``null`` as a whole
(``translate/expression_errors.py``: ``BOUND``,
``COALESCE``, ``IF``, ``EXISTS``, and ``&&`` / ``||``
with a non-error operand are excepted); the warning is
kept.

**And for a variable unbound in only some rows (#238):**
an OPTIONAL, a VALUES ``UNDEF``, a UNION arm or an
erroring BIND leaves ``null`` in those rows, where
``null != X`` and ``null < 1`` are true and
``!(null == X)`` is true. Where an operand can be null
(``expression_errors.can_be_null``), a comparison,
``!``, ``IN`` / ``NOT IN``, ``&&`` and ``||`` are emitted
with SPARQL's error rules (``translate/three_valued.py``):
null when an operand is, except that ``&&`` is false when
an operand is false and ``||`` true when one is true. An
operand that cannot be null keeps the plain AQL.
A builtin or XSD cast (all but ``BOUND``, ``COALESCE``,
``IF`` and ``EXISTS``) is null when an argument that can be
null is (``three_valued.strict_call``, #255): AQL's
``LOWER(null)`` is ``""``, ``LENGTH(null)`` and
``TO_NUMBER(null)`` 0, where SPARQL's builtin is an error
that leaves a BIND unbound.

The second bug (1 of 5, ``pp35``) was a real
*scope-stack propagation* defect in
``union_paths._spawn_child``: child visitors spawned
for UNION arms copied ``var_to_expr`` from the outer
scope but NOT ``graph_scope`` / ``var_to_rpt_class``
/ ``tenant_entity`` / ``tenant_bind_placeholder``,
so a ``GRAPH ?g { ?s :p1* ?t }`` whose inner BGP
desugared into a UNION (MulPath does that) saw the
``?g`` term dropped on UNION descent — the child
arm's ``apply_graph_scope`` never fired, ``?g``
was never bound, and the surrounding FILTER reported
``?g`` as unbound. Fix is one literal copy per
state field. Independent verification: the WAS-XFAIL
bucket now reads exactly the same set of UNION-arm
emissions you'd expect to see from a hand-translated
``GRAPH ?g { ?s :p1*OR_NOTHING ?t }``, with each
arm projecting ``docN._graph`` as the union row's
``g`` column and the outer scope binding ``?g`` to
``row<N>.g``. Both fixes are pinned by goldens in
``extend.yml``, ``filter.yml``, and
``named_graphs.yml``, plus a dedicated Python test
on the warning emission (the AQL byte-shape is
indistinguishable from a legitimate ``BIND(IRI() AS
?z)`` that happens to yield null at runtime — only
the warning disambiguates).

**The long-tail correctness batch** (v0.14 → v0.15)
added +1.2 pp (+3 W3C tests; 94.1 % → 95.3 %) by
closing three independent, well-scoped gaps in one
slice — the same "small, verifiable, reversible"
shape as v0.13:

1. **Empty `IN` / `NOT IN`** (``functions/notin01``).
   rdflib represents the empty candidate list
   ``?x IN ()`` not as ``[]`` but as the ``rdf:nil``
   ``URIRef``. Because ``URIRef`` subclasses ``str``,
   the old ``for item in expr.other`` silently walked
   the IRI's *characters*, each of which has no
   ``.name`` attribute — surfacing as the cryptic
   ``FILTER expression has no .name attribute: str``.
   Fix: detect ``expr.other == RDF.nil`` and normalise
   to an empty AQL list, so ``x NOT IN []`` is always
   true and ``x IN []`` always false — SPARQL
   §17.4.1.9's empty-set contract.

2. **Nested transitive-path collapse**
   (``property-path/pp37``, ``((:P)*)*``). rdflib nests
   one ``MulPath`` inside another for stacked modifiers;
   ``_emit_mul_path`` rejected the inner ``MulPath``.
   Fix: a ``_combine_mul_modifiers`` fold that reduces
   any nesting to a single equivalent modifier
   (``? ∘ ? → ?``; any pairing involving ``*``/``+``
   → ``*`` if either side admits a zero-hop, else
   ``+``), looped so arbitrarily deep nesting flattens
   before expansion. Pinned not by a 200-line UNION
   golden but by a *semantic-equivalence* test: each of
   the nine modifier pairs (plus a triple-nest) must
   translate byte-identically to its single-modifier
   equivalent.

3. **XSD constructor casts** (``aggregates/agg-err-02``,
   ``xsd:double(?p)``). IRI-named function calls parse
   to a ``Function`` algebra node (distinct from
   ``Builtin_*``); the visitor had no dispatch for it.
   Fix: ``filter_builtins.translate_function`` maps the
   XSD cast IRIs to AQL coercions — numeric casts →
   ``TO_NUMBER``, the bounded-integer family → a
   truncate-toward-zero ternary (FLOOR for non-negative,
   CEIL for negative — NOT a bare FLOOR, which would
   round ``-3.7`` to ``-4`` instead of ``-3``), string →
   ``TO_STRING``, boolean → ``TO_BOOL``, dateTime/date →
   lexical ``TO_STRING`` passthrough. The dispatch lives
   in ``filter_builtins`` (not ``visitor.py``, already
   over the 1500-line cap) reached via a one-line branch.

This batch is what pushed the largest algebra XFAIL
bucket past the §3.1 30 % ratio guideline (4/12 =
33.3 %) — a benign denominator-shrink artefact, since
the bucket is the deliberately-deferred SERVICE
federation work and its absolute count (4) is
unchanged. See the §3.1 row note for why the
sub-clause's intent is not violated.

**The `Builtin_TIMEZONE` slice** (v0.15 → v0.16)
added +0.4 pp (+1 W3C test; 95.3 % → 95.7 %) by
implementing SPARQL §17.4.5.10. ``TIMEZONE(?dt)``
looks superficially like the already-shipped
``Builtin_TZ`` but differs in two ways that matter:
it returns an **xsd:dayTimeDuration** value (``PT0S``
/ ``-PT8H`` / ``PT5H30M``) rather than the raw lexical
offset string, and it **raises an error** (leaving the
binding unbound) when the dateTime has no timezone —
where ``TZ`` returns ``""``. The implementation reuses
TZ's flattened-storage substring extraction (the
dateTime is a bare lexical string, so no AQL
``DATE_*`` calls) then formats the ``±HH:MM`` offset
into an ISO-8601 duration with a ``CONCAT`` of
conditionally-elided H/M components, and maps the
no-timezone case to AQL ``null`` (the visitor's
standard error→unbound convention). Pinned by an
exact-AQL golden in ``filter_builtins.yml`` and
verified against all four W3C ``timezone-01`` rows
(``Z`` and ``+00:00`` → ``PT0S``, ``-08:00`` →
``-PT8H``, no-tz → unbound) plus extra edge cases
(``+05:30`` → ``PT5H30M``, ``+05:00`` → ``PT5H``,
``-00:30`` → ``-PT30M``).

**Correction logged here for posterity:** an earlier
revision of this section claimed the TIMEZONE fix
would "restore the §3.1 ratio headroom". That was
wrong — closing a *non-federation* XFAIL shrinks the
algebra denominator and *raises* the deferred SERVICE
bucket's share (4/12 = 33.3 % → 4/11 = 36.4 %). The
ratio sub-clause can only be satisfied by shipping the
federation slice itself; this is now stated correctly
in the §3.1 row and the slice-priority intro.

**The MINUS+OPTIONAL slice** (v0.16 → v0.17) added
+0.7 pp (+2 W3C tests; 95.7 % → 96.4 %) by closing
ADR-0002 **Problem 2** — an `OPTIONAL` inside `MINUS`
that re-binds a variable the outer side already bound
(`negation/full-minuend`, `negation/part-minuend`).
Per SPARQL §18.2.5.2 the optional triple is a
*conditional add* (a compatibility test, not a fresh
binding): `visit_LeftJoin` emits
`(<inner> == null || <outer> == null || <inner> == <outer>)`
and records the re-bind in `optional_rebind_sink` instead
of rejecting. Per §8.3.4, because the shared variables are
bound *only* by optionals, the probe also needs a
disjoint-domain *overlap* guard (the OR of
`<inner> != null && <outer> != null && <inner> == <outer>`)
so a `?d` that matches nothing does not vacuously delete
every outer row. As the §3.1 reasoning predicts, the ratio
sub-clause worsened (4/11 = 36.4 % → 4/9 = 44.4 %) — this
is the expected, accepted effect of closing a non-federation
gap. The fix was binding-validated against pyoxigraph rather
than golden-pinned only: the AQL-subset interpreter learned
to execute the correlated `LET = LENGTH((…))` probe, which
also retro-fitted cross-validation onto the previously
goldens-only MINUS / EXISTS suite
(`tests/cross/test_minus_exists_cross.py`,
`tests/cross/test_minus_optional_cross.py`).

**The RPT cross-subject OPTIONAL slice** (v0.17, ADR-0002
Problem 1 Option A) added **+0 pp** to the W3C number by
design — and that 0 is the point. A *cross-subject* OPTIONAL
binds its subject only as a value (the object of a prior
triple, e.g. `?s :knows ?o . OPTIONAL { ?o ?p2 ?o2 }`), never
as a document. On RPT this is trivial and spec-correct: a
`[null]`-padded left-join scan of the triples table
(`arango_sparql/translate/optional_crosssubject.py`), with the
variable predicate `?p2` projecting the predicate column
directly (the IRI binding the flattened `Document` model
cannot produce). `visit_LeftJoin` detects the case (subject in
`var_to_expr` but not `var_to_doc_alias`, RPT mode active; in a
mapping that also has documents, only when the subject's triple can be
in one triples table alone, #191) and
routes to the emitter. PG/LPG/default cross-subject OPTIONALs were
still refused at that slice; constant predicates have shipped since. It scores 0 W3C points
because the harness runs the Document/PG model, not RPT — so
`tsv02`/`jsonres02` stayed XFAIL (both are now counted out of scope) —
but it gives real RPT deployments correct behaviour, and it is
binding-validated, not goldens-only: the AQL-subset interpreter
gained a row-list correlated subquery (`LET x = ( … RETURN
{…} )`) and a FOR-over-inline-expression op to execute the
`[null]`-pad, cross-checked against pyoxigraph
(`tests/cross/test_optional_crosssubject_cross.py`) for the
fan-out, single-match, and no-match→null-pad cases.

The v0.3 carve-out is closed: with declared datatype properties, a
variable predicate binds `?p` to the predicate IRI
(`SchemaResolver.attribute_uri_map`; §6.6). Only an ontology that declares
none still binds the attribute name. `SKIP_REASONS` in
`tests/w3c/test_w3c_live_execution.py` now holds only cases that need
inference.

### 13.6 LDBC SNB benchmark (validation + performance)

**Status: in progress (proposed 2026-10-23; harness implemented
2026-10-24).** Research, baseline probe, decisions, findings and work
packages are in [`ldbc_benchmark_plan.md`](./ldbc_benchmark_plan.md); work
package status is in `implementation_plan.md` (`WP-LDBC-*`).
The sister project specifies the same harness for Cypher
(`arango-cypher-py` PRD §12.1).

The LDBC Social Network Benchmark's reference SPARQL queries, run on its
generated data, are a fourth evidence tier. They sit beside the goldens, the
W3C DAWG suite (language coverage on tiny graphs) and the `pyoxigraph`
cross-validation (hand-built corpora). They are realistic multi-hop SPARQL
written by someone else, run against millions of triples in every physical
layout.

- **LDBC-1 Corpus.** The 21 SNB Interactive v1 reads (IS1–IS7, IC1–IC14) are
  vendored **verbatim** from the GraphDB reference implementation in
  `ldbc/ldbc_snb_interactive_v1_impls`, pinned to an upstream commit, with
  Apache-2.0 attribution. These are the only SNB queries with a SPARQL
  reference.
  - Verbatim files MUST NOT be edited.
  - An adaptation is a separately labelled variant, with a stated reason. For
    example, a standard-SPARQL rewrite of a GraphDB extension, or of a
    construct that `pyoxigraph` rejects.
  - Verbatim and variant outcomes are reported separately.
  - The update operations are out of scope: this service rejects SPARQL Update
    (§5.2).
- **LDBC-2 Layouts.** Every read is measured on three layouts:
  - **RDF** (`RPT`, collection `triples`: ArangoDB reserves leading-underscore
    names for system collections, so the legacy Foxx `_triples` cannot be
    created);
  - **LPG** (`LABEL` + `GENERIC_WITH_TYPE`);
  - **PG** (`COLLECTION` + `DEDICATED_COLLECTION`).

  All three, and the oracle, load **one normalised dataset**: the published
  Turtle with symmetric `snvoc:directKnows` materialised and blank nodes
  skolemised. One deterministic, idempotent loader does the work.
  - Each load MUST verify that per-class and per-relationship counts are equal
    across the RDF source and the three layouts.
  - Each layout has a committed mapping fixture.
  - The mapping acquired live from each layout is diffed against its fixture.
- **LDBC-3 Outcome ledger.** Each read × layout records one state per tier.
  The passing path is `translates` → `executes` → `matches_oracle`; any other
  state is terminal and carries a reason:
  - **Translation:** `fails_closed`, `parse_error`, `out_of_subset` (a vendor
    extension with no standard equivalent), `crash` (an exception that is not
    a typed refusal: always a defect).
  - **Execution:** `execution_error` (ArangoDB rejected the AQL), `timeout`
    (the per-query time limit), `resource_limit` (the per-query memory limit).
  - **Oracle:** `translates_wrong` (the answer differs from the oracle's),
    `oracle_unavailable` (the oracle refused, timed out or failed, so the
    answer is unchecked), `oracle_disagrees` (the two oracles disagree: a
    query-text defect; needs the second oracle, LDBC-4).

  A per-cell ratchet in the default suite (translation tier, no data) MUST fail
  CI when a cell leaves a passing state or an improvement goes unrecorded.
- **LDBC-4 Oracles.** There are two oracles, both automated:
  - **`pyoxigraph`** runs the same SPARQL text on the same normalised data. It
    is the translator's oracle (hard rule 5).
  - **LDBC's published Interactive v1 validation parameters** check the SPARQL
    text itself. They interleave updates with reads, so each answer applies
    only at its point in the update stream: `python -m tests.ldbc.replay`
    applies the inserts (IU1–IU8, written as the Turtle models them) to a copy
    of the normalised oracle store, in file order, and checks each sampled
    read there (plan §2.4). The short reads IS1–IS5 and IS7 are checked this
    way; IS6 is opt-in (pyoxigraph does not answer it in 10 minutes). For the
    complex reads, and on the ArangoDB layouts, pyoxigraph is still the only
    oracle.
  - The oracle MUST NOT make network calls: a query that uses `SERVICE` is
    refused, not sent.

  Ordered comparison applies only when the query's ordering is total.
- **LDBC-5 Fail closed.** `translates_wrong` is a defect, and it takes priority
  over unsupported features. A construct the translator cannot lower correctly
  MUST raise `UnsupportedSparqlError`, not emit plausible AQL.
- **LDBC-6 Performance.**
  - **What is timed:** translation time is reported separately from execution
    time. For each read × layout × scale factor, the harness reports p50/p95/p99
    after warm-up, with server-side execution time and an `EXPLAIN` plan
    digest.
  - **What is recorded with each run:** the environment (versions, hardware,
    scale factor, data digest, git SHA).
  - **Where results go:** they are emitted as JSON. Published prose is
    generated from them, never hand-copied.
  - **Gate:** report-only (§9.4 tiering).
- **LDBC-7 Fair use.** Every published number MUST carry "These are not LDBC
  Benchmark Results" and attribution. The harness MUST NOT be described as an
  implementation of an LDBC Benchmark.
- **LDBC-8 Scale.**
  - CI runs the translation ratchet only, which needs no data.
  - SF0.1 (the smallest published Turtle: 27 MB compressed, 4.0 M triples) runs
    nightly, downloaded on demand with a pinned SHA-256 and cached. It is never
    vendored.
  - SF1 and larger run manually.

---

## 14. Release roadmap

This roadmap is organised by milestone (v0.x → v1.0 → v1.1 → v1.2 →
v2). For each milestone we list:

* **Theme** — the one-line "shape" of the release.
* **Exit criteria** — every item is mapped to a §3 success-criterion
  number where one applies. Shipping the milestone means every exit
  criterion's CI signal is green on `main`.
* **Out of scope** — explicit list of common requests that do *not*
  block this milestone (so reviewers can see what we're not doing).
* **Sequencing notes** — when ordering matters (e.g. blocked by
  upstream `arangodb-schema-analyzer`).

Calendar dates are deliberately omitted; this is an OSS roadmap and we
target *order* and *exit criteria*, not Gantt charts.

### v0.x (current — v1 prep)

**Theme.** Foundations — the visitor surface, the service shell, and
the development loop.

| Exit criterion | §-ref | Status |
| --- | --- | --- |
| Visitors: BGP / Filter / Project / Distinct / Slice / OrderBy / AskQuery / Extend / LeftJoin / AggregateJoin / Join | §3.1 | ✅ |
| RPC routes per §5.1 | §3.6 | ✅ |
| NL2SPARQL pipeline + routes | §3.11 (precursor) | ✅ |
| Schema warnings + resolver | §3.5 | ✅ |
| W3C translation-only + live harnesses | §3.1 | ✅ |
| Cross-validation harness vs `pyoxigraph` | §3.1 | ✅ |
| Public-mode posture / sessions / rate limits / SSRF guard / redaction | §3.8, §3.13 | ✅ |
| MIT LICENSE, CONTRIBUTING, SECURITY, CI workflow | §3.16 | ✅ |
| Initial PRD published; Round 1 (ops + security spines) + Round 2 (hardening + spec-fill) + Round 3 (TOC + glossary + RFC 2119 conventions) + Round 4 (cross-section consistency + Appendix A coverage) PRD revisions on `main` | n/a | ✅ |

**Landed in 0.x ahead of v1.0.** The W3C SPARQL Protocol (`/sparql`), the RPT
visitor, tenant enforcement at AQL emit, performance budgets, the threat model,
the workbench, and the PyPI releases (from 0.2.0, 2026-09-21).

### v1.0 (the "complete SPARQL service" milestone)

**Theme.** Everything in this PRD's §3 acceptance table is green.

**Sequencing.** The translator deliverables (`Translator + protocol`,
`Physical-model coverage`) and the schema layer are independent and
land in parallel. UI / 3rd-party / cross-project work blocks on the
W3C Protocol endpoint shipping. Operations spine (perf budgets,
observability, deployment, runbook) and security spine (threat-model
test enforcement, security-testing rows) gate the public release tag.

In the lists below, ✅ marks what has shipped; **Open** marks what has not.

**Translator + protocol**

- ✅ W3C SPARQL 1.1 Protocol endpoint (§5.2)
- ✅ Service Description response (`text/turtle`)
- ✅ Result-format content negotiation (JSON / XML / CSV / TSV)
- ✅ Edge-collection traversal in `visit_BGP` for both `DEDICATED_COLLECTION`
  and `GENERIC_WITH_TYPE` styles — shipped (`edges.py::emit_edge_triple`
  + `visit_LeftJoin`; goldens in `tests/translate/edge_traversal.yml`). The
  object-property edge-traversal XFAIL bucket is at zero in
  `tests/w3c/COVERAGE_REPORT.md`.
- ✅ ASK / SELECT response in W3C SPARQL Results shapes
- ✅ W3C query-evaluation coverage ≥ 25 % — at 100 % of in-scope
  translation (239/239; federation + result-format counted out-of-scope)
  and 71.7 % live-execution (137/191 on 2026-12-26,
  `tests/w3c/LIVE_FAILURES.md`; CI fails below 124)
- ✅ Full nightly W3C workflow on `main` — shipped
  (`.github/workflows/w3c-nightly.yml`); the per-PR evaluation gate
  (`EXPECTED_LIVE_PASSES`) runs in `ci.yml`'s `integration` job

**Physical-model coverage**

- ✅ `RPT` style in the resolver, visitor, and AQL builder (read
  `_triples`-style rows; `NOT_NULL(object_uri, object_value)`;
  blank-node `STARTS_WITH` heuristic) — shipped
  (`resolver.py`, `rpt_triples.py::emit_rpt_*`, goldens in
  `tests/translate/rpt.yml`)
- ✅ Mixed-model BGP support (a single SPARQL BGP whose triples touch two
  or more of `COLLECTION` / `LABEL` / `RPT`, joined on `_uri` /
  `subject_uri`)
- ✅ Resolver reads `phys:mappingStyle` and the `phys:triplesCollection` /
  `phys:*Column` family of OWL annotations
- ~~Hybrid-schema parity with the legacy Foxx fixtures (criterion §3.7)~~
  waived (ADR-0003)

**Schema layer** (✅ all shipped)

- `arango_sparql.schema.detect.classify_schema` (heuristic, returns one
  of `pg | lpg | rpt | hybrid | unknown`)
- `arango_sparql.schema.detect.detect_rpt_pattern` (RPT detector that
  layers on top of the analyzer's PG/LPG output)
- `arango_sparql.schema.acquire.acquire_mapping_bundle` (analyzer-backed
  with heuristic fallback; `strategy ∈ {auto, analyzer, heuristic}`)
- `arango_sparql.schema.persistent_cache.ArangoSchemaCache` (persistent in
  `arango_sparql_schema_cache` collection; two-tier with the in-process
  `schema.cache.SchemaCache`)
- `_require_analyzer_unless_opted_out()` startup guard, gated by
  `SCHEMA_ANALYZER_REQUIRED` (boot-time) + `ARANGO_SPARQL_ALLOW_HEURISTIC`
  (heuristic allowed) — the four combinations documented in §6.3.4
- Schema HTTP surface: `/schema/{introspect, properties, summary,
  statistics, status, invalidate-cache, force-reacquire}` +
  `/mapping/{import-owl, export-owl}` (§6.4)
- Multi-tenancy: `tenantScope` enforcement at AQL emit; `X-Tenant-Id`
  session header
- Sharding: `physicalMapping.shardFamilies` honoured in cross-shard AQL

**UI / Workbench (§10)** — detailed work-package tracking lives in
[`implementation_plan.md`](implementation_plan.md) (**WP-UI-\***). All of it has
shipped except where an item says **Open**.

- **Chat-first workbench shell (§10.0, WP-UI-SHELL):** `ChatComposer`
  (L0), collapsible `QueryInspector` (L1), `SettingsMenu` gear (L2), and
  the `planSend` pipeline helper — the header reduced to
  title + connection + graph + theme + gear
- **Schema-catalog readiness UX (§10.17):** polling with an "Analyzing
  schema…" cue instead of an indefinite spinner. **Open:** the banner with
  **Check again** and **Analyze now**
- **Schema-graph scalability (§10.18):** relationship bundling, search,
  edge-volume weighting, click-to-expand
- SPARQL editor (`SparqlEditor.tsx`) at parity with `arango-cypher-py`'s
  `CypherEditor.tsx` (custom StreamLanguage, schema-aware completion,
  hover docs, clause outline, `Mod-Enter` / `Shift-Enter` /
  `Mod-Shift-E` / `Mod-Shift-P` keymap)
- AQL editor (`AqlEditor.tsx`) wholesale-ported from the sister project
  including snippet completion, `var.property` schema-aware completion,
  `_from`/`_to`/`_key`/`_id` for edges, heuristic format button,
  bind-variable inspector, and the **edit-and-rerun-as-AQL alignment
  fix** (Run reads the live editor document, not stale reducer state)
- PREFIX manager panel (SPARQL-specific affordance)
- Mapping panel with OWL roundtrip (`/mapping/import-owl`,
  `/mapping/export-owl`)
- Results panel with a literal-collapse toggle on the graph tab, and a Cytoscape | Conceptual switch (Conceptual styles the same result from the ontology)
- Connection bar with platform login (no dialog on BYOC), auto-defaults, schema introspection.
  **Open:** the tenant selector
- `localStorage` workbench (`"sparql-workbench"`) with 50-entry history
- `Mod-K` command palette
- Arango palette with day/night themes (§10.8)

**Third-party tool compatibility (§11)**

- Verified-compatible with **Protégé 5.x** (Service Description fetch,
  XML SELECT results, ASK boolean, CONSTRUCT/DESCRIBE RDF responses).
  **Open:** a recorded run or a smoke test
- ✅ Verified-compatible with **Microsoft Ontology Playground**
  (RDF/XML round-trip via `/mapping/{import,export}-owl`); smoke test
  in `tests/integration/test_ontology_playground_roundtrip.py`
- ✅ **`rdflib.SPARQLWrapper`** (smoke test). **Open:** recorded runs for
  **YASGUI**, **Apache Jena `arq`** and the **Oxigraph CLI**
- One-page how-tos under `docs/howto/` for each tool. **Open:** the Oxigraph CLI

**Cross-project integration (§12)**

- **Open:** `arango-ontoextract` integration recipe under `docs/howto/`:
  bidirectional OWL roundtrip, JWT forwarding, CORS, deployment
  topology
- AOE PRD Q7 ("Read-only SPARQL endpoint for standard RDF tooling")
  marked as resolved with a back-link to this PRD
- ✅ Shared schema-fixture corpus with `arango-cypher-py` (the fixtures
  in `tests/schema/fixtures/` are the same shape both projects parse
  via `mapping_from_wire_dict`)

**Release**

- ✅ First public PyPI release (§3.16): 0.2.0, 2026-09-21
- ✅ Schema-detection corpus complete (PG, LPG, RPT, all four hybrid
  permutations, multi-tenant, sharded — §13.3) (§3.5)
- ~~Legacy round-trip parity ≥ 90 % (§13.4) (§3.7)~~ waived (ADR-0003)
- **Open:** all seven recipes published (§11.4; five are) (§3.10)
- **Open:** SBOM artefact attached to v1.0 git tag (§17.6) (§3.16)
- **Open:** operational runbook published (§15.6) (§3.16)
- **Open:** compliance-mapping document published (`docs/compliance/`) (§17.6) (§3.14)

**Out of scope for v1.0** (deferred or non-goal — listed so reviewers
can see what we're not doing):

- SPARQL Update — explicit non-goal (§2, §5.3); endpoint returns 405.
- `SERVICE` keyword for federation — non-goal (§2); deferred to v2.
- WebSocket / SSE streaming variants — deferred to v2.
- TopBraid Composer verified-compatibility — deferred to v1.1
  (best-effort at v1.0).
- Self-hosted-LLM connector recipe (Ollama / vLLM) — deferred to
  v1.1.
- Cross-replica session backend (Redis) — deferred to v2 (v1.0 keeps
  in-process sessions per §15.4).
- Moving the resolver, schema cache, fingerprint policy and analyzer
  integration into `arango-query-core` — deferred to v1.x (§12.3).

### v1.1 (depth on translation + UI polish)

**Theme.** Translation depth (the high-value missing visitors) and
the workbench polish that v1.0 deferred.

| Exit criterion | §-ref / Notes |
| --- | --- |
| Property-path expansion — close remaining `MulPath` (`:p+`, `:p*`, `:p?`), `AlternativePath` (`:p\|:q`), and `NegatedPath` (`!:p`) buckets | ✅ shipped early (§6.6) |
| `visit_ConstructQuery` (RDF output: `text/turtle` / `application/n-triples` / `application/rdf+xml` / `application/ld+json`) | ✅ shipped early (§5.2) |
| W3C query-evaluation coverage ≥ 35 % | ✅ 100 % of in-scope (§13.5) |
| UI light theme | §10.8 — **delivered early** (Arango palette + day/night, cypher-py parity) |
| "Schema-discovered prefix" autocompletion in the SPARQL editor | §10.2 (analyzer namespaces → typed prefix suggestions) |
| TopBraid Composer compatibility verified | §11.1 best-effort row promoted to verified |
| `arango-query-core` extraction | 🟡 The package is published and holds the NL engine and mapping model; the rest is open: §12.3 (shared resolver / cache / fingerprint / analyzer integration with `arango-cypher-py`) |
| Self-hosted-LLM connector recipe (Ollama, vLLM) | §17.4 closing paragraph |
| Light-theme a11y audit complete | §10.10 expanded to cover both themes |

**Out of scope for v1.1.** SPARQL Update
(non-goal); federation (v2).

**Editorial follow-up tracked here.** §6 of this PRD has grown to about
1,400 lines. v1.1 may split
it into a normative §6 conceptual section + a separate `docs/architecture/
schema-mapping-reference.md` containing the OWL contract tables and
schema-shape status table — keeping §6 short while preserving the
detail for operators. This is a documentation refactor, not a
behavioural change; deferred to v1.1 because (a) the cross-references
are settled and don't need to move during v1.0, and (b) the §6 content
changes frequently as new physical models land — splitting now would
multiply the per-PR maintenance cost.

### v1.2 (graph dispatch)

**Theme.** Named graphs and variable predicates — the SPARQL features
that need a fundamentally different AQL emission strategy.

| Exit criterion | §-ref / Notes |
| --- | --- |
| `visit_Graph` — named-graph routing to per-graph collections or to a graph-name attribute discriminator | ✅ shipped early, by attribute (§6.6, ADR-0001) |
| ✅ `Variable predicates` — attribute-name to predicate-URI mapping landed early (v1.x): `SchemaResolver.attribute_uri_map` + `@attr_uris` bound reverse map; string fallback only for property-free ontologies | §6.6 row promoted from 🟡 v1 partial → ✅ |
| Graph Store HTTP Protocol (`/graph?graph=…`) | §5.3 row promoted to in-scope |
| W3C query-evaluation coverage ≥ 50 % | ✅ 100 % of in-scope (§13.5) |
| `arango-query-core` first stable (1.0) release; both projects already consume its 0.3.x | §12.3 |

**Out of scope for v1.2.** Federation; Redis session backend.

### v2 (federation + scaling, only if customer-driven)

**Theme.** Multi-database federation and horizontal scale-out. Gated
on customer demand — not pursued speculatively.

| Exit criterion | §-ref / Notes |
| --- | --- |
| `SERVICE` keyword for cross-ArangoDB federation | §2 (currently non-goal); §6.6 row promoted |
| Cross-process session backend (Redis) | §15.4 (currently per-replica) |
| Streaming response variants (WebSocket, SSE) | §5.3 row promoted |
| Major-version SemVer bump (breaking-change window for unrelated cleanup) | §16 |

**Out of scope for v2.** SPARQL Update remains non-goal — v2 is about
read scale, not write semantics. (If a customer needs Update, that's a
v3 conversation.)

---

## 15. Deployment & operations

This section is normative for v1.0 — operators should be able to ship the
service into a real cluster from this spec alone.

**Not built:** the Kubernetes manifests (`ops/k8s/`), the Helm chart
(`ops/helm/`), the sizing calculator, the cache-warming script, the example
values file and the runbook file that this section describes. They are v1.0
deliverables; [`ops/`](../../ops/) holds only `prometheus/alerts.yaml` today. The
deployment in use is BYOC (§15.8).

### 15.1 Reference deployment topologies

| Topology | When to use | Notes |
| --- | --- | --- |
| **Single container, single ArangoDB** | Local dev, demos, AOE single-tenant install | The `Dockerfile` (API on `:8000`, metrics on `:9090`), one Uvicorn worker. `docker-compose.yml` starts ArangoDB only, for development and tests. |
| **K8s `Deployment`, 2+ replicas, in-cluster ArangoDB cluster** | Default production | Replicas behind a `Service`; in-process session affinity required (see §15.4). **Not built:** the reference manifest. |
| **K8s `Deployment`, 2+ replicas, ArangoOasis (managed)** | Production with managed ArangoDB | Same as above; uses Oasis JWT. **Not built:** a CA bundle setting (`ARANGO_CA_BUNDLE_PATH`, Appendix A.4). |
| **Sidecar in AOE pod** | When AOE is the only consumer | One-replica deployment co-located with AOE; UDS or `localhost` only. |

The reference Helm chart is to be the source of truth, with the plain
manifests generated from it for operators who don't run Helm.

**TLS terminates in front of the service.** The service itself speaks plain
HTTP and does not check how a request reached it. On BYOC (§15.8) clients
reach it through the platform coordinator's HTTPS endpoint
(`https://<coordinator>:8529/_service/uds/…`), which forwards to the container
inside the cluster. Every other topology puts it behind the operator's TLS
ingress or load balancer, and its port is never exposed to clients directly.
A deployment that untrusted clients reach over plain HTTP is outside this
design (§8.6 T3, §17.6): session tokens and platform JWTs travel in request
headers.

### 15.2 Resource sizing guidance

| Profile | CPU | Memory | Replicas | Workload |
| --- | --- | --- | --- | --- |
| **Dev / demo** | 0.5 vCPU | 512 MiB | 1 | < 10 RPS, < 100 active sessions |
| **Small prod** | 1 vCPU | 1 GiB | 2 | < 50 RPS, < 1k active sessions |
| **Default prod** | 2 vCPU | 2 GiB | 3 | < 200 RPS, < 5k active sessions |
| **Heavy NL workload** | 4 vCPU | 4 GiB | 3+ | NL pipeline dominates; LLM I/O is the bottleneck |

These figures are derived from the §9.4 budgets at p95 with 30% headroom.
They are estimates: no load test backs them yet, and the session counts need
`MAX_SESSIONS` raised from its default of 100 (Appendix A.3).

### 15.3 Process model

**As built**, the service is one Uvicorn process with Uvicorn's own shutdown and
keep-alive behaviour, and one `python-arango` client per session. **Not built:**
the settings below (`WORKER_COUNT`, `GRACEFUL_TIMEOUT`, `KEEPALIVE`,
`ARANGO_POOL_SIZE`; Appendix A) and failing readiness on SIGTERM. The design:

* **HTTP server**: Uvicorn (ASGI). Default `WORKER_COUNT=1` per replica;
  K8s scales out via replicas, not workers, so each replica has a single
  in-process session table (see §15.4 for the implication).
* **Graceful shutdown**: SIGTERM triggers (a) flip readiness probe to
  failing, (b) drain in-flight requests up to `GRACEFUL_TIMEOUT`
  (default 30 s), (c) close ArangoDB connection pool, (d) exit. K8s
  `terminationGracePeriodSeconds` MUST be ≥ `GRACEFUL_TIMEOUT + 5 s`.
* **HTTP keep-alive**: `KEEPALIVE` default 5 s.
* **Connection pool**: `python-arango` connection pool sized
  `ARANGO_POOL_SIZE` (default 16); per-tenant DB handles are
  pool-multiplexed.

### 15.4 Session affinity

Sessions are **in-process**; the `/connect` → `session_id` binding lives
in a per-replica dict. K8s `Service` MUST use one of:

1. **`sessionAffinity: ClientIP`** (the default for the reference manifest) —
   simple; works for all clients including Protégé, Microsoft Ontology
   Playground (file-based, but issues `/mapping/*` RPCs), AOE.
2. **Cookie-based affinity at an ingress controller** (NGINX, Istio) —
   needed when clients sit behind a shared NAT.

Cross-replica session sharing is explicitly **out of scope for v1.0**.
The Redis-backed session store is a v2 roadmap item (§14).

### 15.5 Storage requirements

| Data | Where | Sizing |
| --- | --- | --- |
| **Schema cache (L1, in-process)** | RAM | ≤ 50 MiB per active mapping. No size cap; entries expire by TTL (§6.3.3) |
| **Schema cache (L2, ArangoDB)** | The analyzed database itself, collection `arango_sparql_schema_cache` (not system-prefixed — §6.3.3) | One document per database (the latest analysis, OWL included), overwritten in place — no eviction needed |
| **Mined examples** (only where `mine-examples` has run, §7.7) | The analyzed database, collection `arango_sparql_examples` | One document per verified example: the question, the SPARQL and the saved AQL |
| **Logs** | stdout (operator-collected) | ~ 2 KiB / request avg; size your log aggregator accordingly |
| **Metrics scrape** | Prometheus (operator-managed) | < 200 series per replica (mostly histogram buckets) |

### 15.6 Operational runbook

The canonical plays (**not built:** a runbook file with one play per page):

| Symptom | First diagnostic | Likely root causes | Remediation |
| --- | --- | --- | --- |
| `SparqlSlowTranslate` fires | `arango_sparql_schema_acquisitions_total{outcome="miss"}` rate | Mapping cache invalidation storm (DDL on tenant DB); analyzer slow | Pin analyzer version; warm cache via `/schema/force-reacquire`; investigate analyzer-side index |
| `SparqlSchemaAcquisitionFailures` fires | The logs and `/schema/status`; `/health` reports `analyzer_version` | Analyzer failing; analyzer version mismatch | Fix or redeploy (the analyzer runs in process); if mismatch, see §12.1 lockstep policy |
| `/sparql` 5xx for one tenant only | Logs filtered to that tenant | Mapping bundle for that tenant has unsupported physical shape | Inspect the mapping (`GET /schema/owl` on a session for that database); raise `W_SCHEMA_*` to user |
| LLM cost spike | `arango_sparql_llm_cost_usd_total` per (provider, model) | Repair-loop blowup; tenant abuse | Per-tenant rate-limit. The repair budget is per request (`max_repairs`, at most 5, §7.3); set `NL2SPARQL_MAX_REPAIRS_CAP` to lower it for every request (responses then carry `W_NL_REPAIRS_CAPPED`) |
| OOM kill | RSS trend per replica | `EXECUTE_RESULT_TRUNCATE_ROWS` raised far above its default and a tenant is shipping huge `CONSTRUCT` payloads | Lower `EXECUTE_RESULT_TRUNCATE_ROWS` (it cannot be switched off); raise replica memory |
| Readiness flapping | `/health/ready` body | ArangoDB slow or unreachable: the probe is one request with a 2 s limit | Check ArangoDB cluster health and the network path to it |
| Translate succeeds but execute returns 0 rows | `/explain` response | Mapping selected wrong collection (heuristic fallback); shard-key mismatch | Check `W_SCHEMA_DEFAULT_COLLECTION`; force analyzer-backed mapping |

The runbook is part of the v1.0 acceptance set — every alert in §9.7
MUST have a corresponding play.

### 15.7 Backup, DR, and migration

* **Service state**: stateless modulo the schema-cache L2 collection
  (`arango_sparql_schema_cache`, one document per database) and the mined
  examples (`arango_sparql_examples`, where mining has run). Loss is
  non-fatal — the next request re-analyzes in the background, and examples can
  be mined again. Operators may exclude both from backup.
* **Tenant data**: not owned by this service; backed up by ArangoDB's
  own DR (Hot Backup, `arangodump`).
* **Configuration**: environment variables (Appendix A) are the only
  persisted config. Version-control them, without the secrets.
* **Cross-region failover**: out of scope; defer to ArangoDB DC2DC.
* **Schema-cache rebuild after region failover**: the first
  request per database starts a background analysis (§6.3.5). Operators may
  pre-warm with `POST /schema/force-reacquire`.

### 15.8 BYOC deployment (ArangoDB Container Manager)

The standalone deployment: one process serving the `/sparql` + NL API and,
optionally, the workbench UI, run by the ArangoDB Platform's Container
Manager alongside a customer's cluster. Operator procedure:
[`docs/BYOC_DEPLOYMENT.md`](../BYOC_DEPLOYMENT.md). Tooling:
`scripts/package_arango_manual.sh` (build) and the shared
[`arango-byoc-deploy`](https://github.com/ArthurKeen/arango-byoc-deploy) tool
(pre-flight, upload, swap, verify), configured in `[tool.arango-byoc]` in
`pyproject.toml` and pinned in the `deploy` dependency group. `arango-cypher-py`
uses the same tool under an equivalent contract (its PRD §13).

* **Bundle.** The service MUST ship as a flat `.tar.gz`, not an image, with
  `entrypoint` at the archive root. Line 1 of `entrypoint` MUST begin with
  the literal token `entrypoint`: the platform runs
  `python /project/<first word of that file>`, so a shebang or docstring
  there breaks boot. The build MUST leave the operator's local `.env` out of the
  bundle (it bakes one of its own, with `ARANGO_SPARQL_LOG_JSON` and `ROOT_PATH`
  and no secrets) unless an operator opts in explicitly (`PACKAGE_INCLUDE_ENV=1`), because a local
  `.env` typically holds API keys and database passwords. That opt-in MUST
  copy only settings the service reads (Appendix A), MUST copy all of them
  but the exceptions `tests/test_byoc_package.py` names with their reasons,
  and MUST print the names it leaves out.
* **Mount prefix.** The platform serves the instance under
  `/_service/uds/_db/<db>/<instance>/` (or `/_service/uds/_global/<instance>/`).
  The service MUST run with `ROOT_PATH` set to that prefix. Routes answer
  without it, because the platform proxy strips the prefix before the request
  arrives. What breaks is every URL the service builds for itself. Without
  `ROOT_PATH`, the `/docs` page fetches the *cluster's* `/openapi.json`
  instead of this service's. The value MUST reach the process through the
  bundle's `.env` or the Container Manager's per-service environment. The
  deploy API's `env` map is platform metadata and does not reach the
  container; this was observed deploying `arango-cypher-py` to prod.demo on
  2026-09-28, on the same platform.
* **UI.** When a built bundle is present (`ARANGO_SPARQL_UI_DIR` names a
  directory holding `index.html`), the service MUST mount it at the app root,
  after every API route, so it never shadows one. It MUST use relative asset
  URLs (Vite `base: "./"`), so the page loads under any prefix without a
  rebuild. With no bundle, the service is exactly the bare API. `index.html`
  MUST be served `Cache-Control: no-cache, no-store, must-revalidate` (it
  names the content-hashed bundle, so a cached shell would keep running the
  previous release after a redeploy); the hashed files under `assets/` are
  `public, max-age=31536000, immutable`. The UI MUST derive its API base from
  the page's own path (the mount), never assume the origin root — otherwise
  every call, including `/connect/platform`, reaches the cluster instead of
  the service.
* **Root.** With the UI bundled, the service MUST answer `GET` at its bare
  mount root, because that is where the platform's app launcher opens it.
* **Verification.** After a deploy, verification polls `<mount>/health` until
  it returns 200, then MUST fail closed unless each of these checks passes:
  * With a UI, the mount root returns 200, and every asset the page
    references loads from under the mount.
  * `openapi.json` reports the expected release: on `update`, the release
    being deployed; on `rollback`, the target build's release (a build
    without a `-<n>` suffix is reported *unverified*, exit code 2); on a
    standalone `verify`, the version given with `--expect-version`.
  * `/health` returns 200.

  Pre-flight refuses a bundle whose `entrypoint` does not start with the
  literal token, and one whose baked `ROOT_PATH` is missing or is not the
  prefix the deploy will mount at.
* **Platform login (no dialog).** Behind the platform gateway the Workbench
  MUST open its session from the signed-in platform user, not a credentials
  form. The gateway forwards that user's platform JWT as `Authorization:
  Bearer`, and the operator injects the coordinator address as
  `ARANGO_DEPLOYMENT_ENDPOINT`; the service opens the ArangoDB session with the
  JWT (`auth_method="jwt"`) **server-side**, so no password reaches the
  browser. `GET /connect/platform` reports availability and the default
  database (the instance's mount DB → `ARANGO_DB` → `_system`); when available,
  the UI calls `POST /connect/platform` on load and the user only picks a
  database and a graph (or all collections). A platform session re-binds to the
  caller's forwarded JWT on every request, because the gateway rotates it. The
  path is on by default and disabled with `ARANGO_SPARQL_PLATFORM_AUTH=off`;
  off the platform the service falls back to `/connect/defaults` and the manual
  dialog. Mirrors `arango-cypher-py`'s platform-login contract. The
  operator-injected endpoint serves a cluster-CA certificate the container does
  not trust by default; the operator injects that CA as `ARANGO_DEPLOYMENT_CA`
  (a path, or the PEM text) and TLS to the endpoint is verified against it, and
  left unverified only when no CA is injected.
  `ARANGO_SPARQL_PLATFORM_CA_BUNDLE` / `ARANGO_SPARQL_PLATFORM_VERIFY_TLS`
  override (Appendix A). The `/sparql` protocol endpoint resolves its session
  separately but MUST apply the same rule as every other route: a platform
  session's request without the caller's forwarded JWT is refused (401), never
  served on the stored one, and a rotated JWT re-binds the session.
* **Background work as the same user.** The forwarded JWT expires, and a
  background schema analysis can run for minutes. When the injected
  integration sidecar (`INTEGRATION_HTTP_ADDRESS[_FULL]`) names the caller
  (`/_integration/authn/v1/identity`), the analysis runs on a token minted for
  that user (`/_integration/authn/v1/createToken`, lifetime
  `ARANGO_SPARQL_SIDECAR_TOKEN_LIFETIME_S`, default 3600), minted only when an
  analysis starts. A token is never minted without a named user (the sidecar
  would default to root); without one the analysis keeps the request's token.
  `POST /connect/platform` returns the user it identified.
* **Platform diagnostics.** `GET /connect/platform/diagnostics` reports what
  the platform provides (endpoint, CA, TLS policy and a direct request under
  it, the forwarded login, the sidecar's identity and a 60-second minted token
  tried against the endpoint), never a token or a claim value. In a browser,
  sign in to the platform at `/ui/` first.
* **Update.** The platform has no in-place update, so an update MUST upload
  the new build *before* deleting the running service. A bad artifact then
  fails while the old version is still serving.

---

## 16. Versioning & upgrades

This section is the **API stability and upgrade contract**. v1.0 ships
with this contract frozen for the life of the v1.x line.

### 16.1 Service version & SemVer

The service follows **SemVer 2.0.0**:

* **MAJOR** bump → breaking change to RPC routes (§5.1), W3C protocol
  responses (§5.2), schema-cache record shape (§15.5), or environment
  variable semantics (Appendix A) — accompanied by a migration guide.
* **MINOR** bump → backwards-compatible additions: new RPC routes, new
  query-feature support, new env vars (with safe defaults), new metrics,
  new warning codes.
* **PATCH** bump → bugfixes, internal refactors, doc-only changes.

The `arango_sparql.__version__` constant, the `arango_sparql_build_info`
metric, the `/health` and `/health/ready` bodies and `info.version` in
`/openapi.json` all carry the same version string.

### 16.2 RPC API stability

RPC routes (§5.1) and the W3C protocol (§5.2) are the **public API**.
Stability tiers per route group:

| Route group | Tier | Compatibility commitment |
| --- | --- | --- |
| `/translate`, `/execute`, `/validate`, `/connect`, `/disconnect`, `/health/*` | **Stable** | No breaking changes within v1.x. Field additions only. |
| `/sparql` (W3C protocol) | **Stable** | W3C spec is the contract; we add formats but never break existing ones. |
| `/schema/*`, `/mapping/*` | **Stable** | Same; the OWL contract in §6.2 is the on-the-wire contract. |
| `/nl-*` | **Beta** | Response field shape may change in MINOR versions until v1.2. Documented in the release notes. |
| `/explain`, `/profile` | **Beta** | Response shape passes through ArangoDB's own format; that pass-through is stable, but additional fields we layer on top may change. |
| `/connect/defaults` | **Internal** | UI-facing; not a stability commitment. |

Beta routes are still SemVer-respected (i.e., we never break them in a
PATCH) but reserve the right to evolve in MINOR releases with a
deprecation note in the release notes two MINOR versions ahead.

### 16.3 Deprecation policy

Deprecated routes / fields / env vars:

1. Are marked in the GitHub release notes under a `Deprecated` heading the
   release they enter deprecation.
2. Continue to work for **two MINOR versions** before removal in the
   next MAJOR.
3. **Not built:** emit a `Deprecation` HTTP response header (RFC 9745) per request
   touching the deprecated surface.
4. **Not built:** increment a `arango_sparql_deprecated_calls_total{surface="..."}`
   counter so operators can quantify migration progress.

### 16.4 Schema-cache forward/backward compatibility

The L2 cache record (§15.5) carries a `schema_version` integer field.
The service reads the record on the first request that needs it; one whose
`schema_version` does not match the current code is **treated as a miss**
(re-acquired in the background) — never read with risky
coercion. Operators may drop a stale cache with
`POST /schema/invalidate-cache`.

This ensures upgrade from v1.x → v1.y is always zero-downtime.

### 16.5 Upgrade procedure

The supported upgrade path is **rolling restart** (the default for K8s
`Deployment` with `RollingUpdate` strategy):

1. Operator publishes new image / Helm release.
2. K8s rolls one replica at a time:
   * New pod comes up. (**Not built:** a startup probe that waits for the
     first schema analysis, §9.6.)
   * `/health/ready` passes; ingress shifts traffic.
   * Old pod's `/health/ready` flips to failing; drains; exits within
     `GRACEFUL_TIMEOUT` (**not built**, §15.3).
3. Existing sessions on rolled-out replicas are lost (clients receive
   401 and re-`/connect`). UI handles this transparently;
   3rd-party clients (Protégé, AOE) MUST re-connect.

Downgrade is supported within MINOR versions only (e.g., v1.2.3 → v1.2.0
is OK; v1.2.0 → v1.1.0 is **not** supported and may discard cache).

### 16.6 Lockstep with upstream `arangodb-schema-analyzer`

See §12.1 — the analyzer pin is a hard dependency. Upgrade order:

1. Bump `arangodb-schema-analyzer` in our `pyproject.toml`.
2. Run `tests/test_analyzer_band_parity.py`, `tests/test_service_startup_guard.py`
   and `tests/integration/test_schema_live.py` against the new pin; CI must be
   green.
3. Cut a MINOR release of `arango-sparql-py`.
4. Operators upgrade `arango-sparql-py` (the new pin comes in
   transitively); no separate analyzer upgrade is needed (it's a Python
   library, not a service).

### 16.7 Database compatibility matrix

| Component | v1.0 supported range | Notes |
| --- | --- | --- |
| **ArangoDB** | 3.11 LTS, 3.12 (default), 3.13 (when GA) | CI runs 3.12 only; 3.11 is not tested |
| **ArangoDB, vector search** (§6.9.4) | Tested on 3.12.12, started with `--vector-index` | Without the flag the server has no `APPROX_NEAR_*` functions. The patch version is pinned in the tests because the rules for using a vector index changed within 3.12 |
| **Python** | 3.11, 3.12 (default), 3.13 | CI runs 3.11 and 3.12; 3.13 is not tested |
| **Node.js** (UI build only) | 20.19+, 22.12+ | What Vite 8 needs; CI builds on 22. The UI build artefact is what ships |
| **`arangodb-schema-analyzer`** | Declared in `pyproject.toml` | Band invariant in §12.1 — must stay aligned with `arango-cypher-py` |
| **`rdflib`** | `>=7.0` | No ceiling is declared |
| **`pyoxigraph`** | `>=0.3.22,<0.5.14` (test-only, `dev` extra) | 0.5.14 leaves `duration + dateTime` unbound (no such case in its evaluator), so it answers nothing where ArangoDB is right; the ceiling rises when a release evaluates it (#286). CI installs with pip, not from `uv.lock`, so the ceiling is what pins it |

When dropping a component version, MAJOR bump applies.

---

## 17. Privacy & data handling

This section is **normative** for v1.0. It is the data-protection
contract operators agree to when they deploy the service into a
multi-tenant or regulated environment.

### 17.1 Data inventory

The service handles five classes of data. The classification governs
log-redaction, metric-labelling, and retention rules below.

| Class | Examples | Persistence | Notes |
| --- | --- | --- | --- |
| **A. Tenant query content** | SPARQL request bodies, NL prompts, AQL produced, query results | None (request-scoped), with two exceptions: §17.3 | Never written to disk by this service; only sizes (`sparql_len`, `aql_len`, `rows`) are logged |
| **B. Tenant identifiers** | Tenant IDs, ArangoDB DB names, OWL graph IRIs that name tenants | None | Per-request log inclusion is governed by §17.2 below |
| **C. Authentication material** | Bearer tokens, JWT payloads, ArangoDB passwords from `/connect` | None. In memory only: a session holds its authenticated ArangoDB client, and a platform session the forwarded JWT, until it ends | Never logged; redacted by `_sanitize_error` |
| **D. Schema metadata** | `MappingBundle` payloads, OWL turtle, schema fingerprints | L1 (in-process) + L2 (collection `arango_sparql_schema_cache` inside the analyzed database) | Per-database; the stored copy never leaves the database it describes |
| **E. NL pipeline byproducts** | LLM prompts, completions, repair attempts | Optionally cached prompt-prefix; never logged in full | `prompt_tokens` / `completion_tokens` / `cost_usd` are metrics-only |

### 17.2 Tenant ID & session ID inclusion in logs/metrics

Default-OFF for both metrics and logs. Operators opt in **per surface**:

* **Logs (both formats, §9.5)**:
  * Tenant identifiers — the `tenant` field, and database, graph and
    collection names wherever a line carries them (as a field, or
    formatted into the message) — controlled by
    `ARANGO_SPARQL_LOG_INCLUDE_TENANT` (default `false` in `PUBLIC_MODE`,
    `true` otherwise; a value that is not a boolean counts as `false`).
    When off, the fields are dropped and a name in a message reads
    `[tenant]`. A call site that formats a name into its message marks it
    with `arango_sparql._privacy.tenant_name`.
  * `session_id` field — always the **first 12 hex chars of
    SHA-256(session_token)**, never the raw token or any part of it.
    Provides correlation without a stolen-log-replay risk. The same hash
    names the importing session in an imported mapping's `source_notes`.
* **Metrics (Prometheus, §9.5)**:
  * `tenant` label — controlled by `METRICS_LABEL_TENANT` (default
    `false`). Off because Prometheus retention is typically 14d–1y and
    label cardinality persists through that window. When on, at most 100
    distinct (client-supplied) values are labelled; the rest are `other`.
  * No session-level metric labels at any opt-in (cardinality risk).
* **Not built:** OpenTelemetry spans (§9.5). When they are:
  * `tenant` attribute — controlled by `OTEL_INCLUDE_TENANT` (default
    `false`).
  * `session_id` attribute — same hashed shape as logs, default `true`.

### 17.3 Query-content handling (the strongest guarantee)

The service **never** persists raw SPARQL bodies, AQL bodies, NL prompts,
LLM completions, or query results — neither to its own state nor to
operator-visible logs. This is a hard architectural constraint, not a
config knob. Two features store a question and its queries by design,
each only where an operator turns it on:

* **Under a governance control plane** (§8.7), every question that runs is
  recorded in the control plane, with its words and its SPARQL
  (`service/recording.py`).
* **`mine-examples`** (§7.7) stores verified examples (question, SPARQL, saved
  AQL) in the database they were mined from.

How the constraint is held:

* `_sanitize_error` keeps credentials out of error messages.
* The endpoint timing log (§9.1) emits sizes (`sparql_len`, `aql_len`,
  `rows`), not bodies.
* The metric vocabulary (§9.5) has no body-content metrics.
* `/explain` and `/profile` echo bodies in **responses** (the user
  asked) but never to logs.
* uvicorn's access log redacts the `query` and `update` parameters of
  an address (`GET /sparql?query=…`), as it does credentials.
* Error lines log an error's code and class, not its message: a parse
  error names the offending token and a schema error the IRI. The 422
  handler logs each failed field's path and error type, never the body
  or pydantic's `input` (for a missing field, the whole body); the caller
  still gets the full errors in the response.
* `tests/security/test_no_body_in_logs.py` plants markers in every place
  content enters — the SPARQL text (at its start and its end), the
  ontology, the NL question, the model's answer, returned rows, raw AQL,
  the password, the session token and the database name — drives every
  content-taking route with them in both log formats and both modes, and
  asserts none reaches a line. Every route must answer 200, so none
  passes by failing early. Failing requests are driven too — a parse
  error on a marker token, a schema error on a marker IRI, a body with a
  misspelled field — and a seeded batch of 200 generated queries through
  `/translate` and `/validate` widens the SPARQL inputs.

There is no exception: no setting re-enables body logging. (An earlier
draft's `DEBUG_LOG_QUERY_BODIES` was never built.)

### 17.4 NL pipeline data flow to third parties

The NL pipeline (§7) sends user-supplied prompts to an external LLM
provider (OpenAI / Anthropic / OpenRouter). The data sent:

* The user's natural-language prompt verbatim.
* The conceptual schema for the active tenant (class names, property
  names, cardinality hints).
* On a repair, the query the model wrote and the sanitised error.
* **NEVER**: tenant data, query results, JWTs, ArangoDB credentials,
  raw OWL turtle (only the conceptual half of the `MappingBundle`).

**As built, the last item is not met.** The prompt holds the ontology Turtle as
supplied, with its `phys:` annotations: collection names, mapping styles, type
and tenant field names (`nl2sparql/prompt.py`; §7.2). The rest of the list
holds. **Not built:** stripping the `phys:` terms before the call. `/nl-samples`
already sends class and relationship names only.

Two more paths reach an LLM provider, neither through the `/nl-*` routes and
both off unless an operator starts them: the schema analyzer, when
`SCHEMA_ANALYZER_PROVIDER` is set (§6.3.2), and the `mine-examples` command,
which sends saved AQL queries (§7.7).

**One opt-in library exception: property values (§7.3.1).** A library
caller that passes `ValueCheck` from `arango_sparql/nl2sparql/values.py`
to `nl_to_sparql` sends the provider the property values it supplies. They
appear in the values section, in the repair hint, and implicitly in whether
a literal is flagged.
* **The service's own `/nl-*` routes never construct it**, so the list above
  holds for the HTTP API.
* **The caller who opts in takes on the obligations above for that data:**
  * a provider whose data handling fits the data;
  * values built from rows the asker may read;
  * no values from properties that must stay in-tenancy.
* **Exposing it through the service** would need its own operator setting,
  off by default. Until that setting exists, the routes do not expose it.
* **Signed off** by Arthur Keen on 2026-11-13, as written. Known caller:
  `contextual-data-fabric` (M5 FR-24), behind its own `CDF_NL_VALUES`
  operator setting, off by default.

**Vector search (§6.9.4) has a second destination: an embedding provider**
(`service/embeddings.py`).
* The service sends the provider the search text of an `fn:nearText` pattern,
  the name of the model and the number of dimensions, where one is configured.
  Nothing else: no schema, query, tenant, database or user.
* It is off by default. An operator enables it with settings of its own
  (`EMBEDDING_*`, Appendix A.6), separate from the NL ones: neither feature uses
  the other's switch, address or key. Until then `fn:nearText` is refused.
* The operator names the address. There is no default, and a redirect to another
  one is not followed.
* The search text and its embedding stay out of logs, metrics and errors, as
  query bodies do (§17.3). They are kept in the process's memory, for at most
  `EMBEDDING_CACHE_SIZE` texts; `0` keeps none.
* The embedding is a bind variable of the AQL, so a caller sees it in `bind_vars`,
  and ArangoDB receives it with the query.
* To keep all data in-tenancy, leave it off or name a provider inside the
  tenancy.

Operator obligations when enabling NL:
* Choose a provider whose data-handling policy matches the operator's
  jurisdiction. (**Not built:** a page listing the providers and their DPAs.)
* If the operator must keep all data in-tenancy, configure **no provider key**
  (`NL2SPARQL_API_KEY`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`,
  `OPENROUTER_API_KEY`) and leave `SCHEMA_ANALYZER_PROVIDER` unset.
  `/nl-translate`, `/nl-explain` and `/nl-execute` then return 503
  `E_NL_PROVIDER_UNAVAILABLE`, and `/nl-samples` uses its templates.
* To turn the feature off whatever keys are configured, set
  `NL2SPARQL_ENABLED=false`. All four `/nl-*` routes then return 503
  `E_NL_DISABLED`, before a session is read or a provider called. It does not
  cover the schema analyzer's own provider (`SCHEMA_ANALYZER_PROVIDER`).

The repo will ship a self-hosted-LLM connector recipe (Ollama, vLLM) in
v1.1 to give operators a fully in-tenancy NL option.

### 17.5 Retention & deletion

* **Service state**: stateless modulo the L2 schema cache and the mined
  examples (§15.5).
* **Both are stored in the database they describe** — when that database is
  deleted (operator action), they disappear with it.
* **Logs**: retention is operator-owned (the service writes to stdout).
  Operators are encouraged to set their log aggregator's retention per
  their compliance regime (typically 30–90 days; longer if SOX / HIPAA
  apply).
* **Metrics**: retention is operator-owned (Prometheus / Cortex / Mimir).
* **Right-to-erasure**: when a tenant exercises GDPR Art. 17 (or
  equivalent), the operator deletes the tenant DB; the service's L2
  cache is purged transitively. Logs are purged via the operator's log
  aggregator. There is no service-level "forget tenant" button — the
  service has no first-class identity store.

### 17.6 Compliance posture

The service is **compliance-neutral** by design — operator deployments
inherit their broader environment's compliance regime (HIPAA, GDPR,
SOC 2, FedRAMP, …). Concrete commitments:

* No PII is collected by the service itself (only operator-supplied
  tenant IDs, which the operator controls).
* No telemetry is emitted to project maintainers (no anonymous usage
  pings; the service makes zero outbound calls except (a) ArangoDB,
  (b) a configured LLM or embedding provider (§17.4), (c) on the Arango Platform, the
  integration sidecar (§15.8), and (d) the control plane, when it runs
  under one (§8.7)).
* Encryption-at-rest is delegated to the underlying ArangoDB deployment
  (Hot Backup honours encrypted-at-rest config).
* Encryption-in-transit is operator-responsibility (TLS termination at
  ingress per §15.1).
* **Not built:** an SBOM generated by CI on every release tag (CycloneDX
  format).

**Not built:** a compliance-mapping document (`docs/compliance/`) that maps each commitment
above to the relevant SOC 2 trust-service-criteria controls, GDPR
articles, and HIPAA Security Rule §164.312 implementation
specifications. It is a v1.0 deliverable.

---

## 18. Glossary

Terms are alphabetised; reference the section where each first appears.

| Term | Definition |
| --- | --- |
| **AOE** | Short for [`arango-ontoextract`](https://github.com/ArthurKeen/arango-ontoextract) — the LLM-driven OWL extraction and curation platform. AOE is downstream of `arango-sparql-py` (it consumes our SPARQL endpoint as the answer to its PRD's open question Q7). See §12.2. |
| **AQL** | ArangoDB Query Language — the canonical query language for ArangoDB |
| **`arango-cypher-py`** | The sister project — Cypher → AQL transpiler. Shares the `MappingBundle` shape, the schema fixture corpus, and the workbench architecture with this project. |
| **`arango-query-core`** | The Python package `arango-cypher-py` and `arango-sparql-py` share: the NL engine and the conceptual mapping model. The resolver, schema cache, fingerprint policy and analyzer integration are still carried by each (§12.3). |
| **AgenticSchemaAnalyzer** | The class in `arangodb-schema-analyzer` (PyPI) that introspects an ArangoDB database and emits a `MappingBundle`. The repo is now `arango-schema-analyzer` (<https://github.com/ArthurKeen/arango-schema-analyzer>); `arango-schema-mapper` and `arango-schema-extractor` are retired names for the same project. |
| **ArangoRDF PGT** | The Property Graph Translation that AOE uses to store OWL ontologies in ArangoDB (one collection per OWL class, one edge collection per object property). Different from this project's RPT physical model — but a `MappingBundle` describing an AOE-stored ontology will use `style "COLLECTION"` / `"DEDICATED_COLLECTION"`, which is exactly what our resolver already understands. |
| **axe-core** | [Open-source accessibility-testing engine](https://github.com/dequelabs/axe-core) by Deque Systems. Planned for the §10.10 a11y checks; not in use yet. |
| **CodeMirror 6** | Editor framework used in the workbench; pinned at `^6.0.2` with the same family of `@codemirror/*` packages as the sister project. |
| **`ConceptualGraph`** | UI component (`ui/src/components/ConceptualGraph.tsx`) that draws the result graph from the ontology: colour and shape come from each class's place in the class tree. The second renderer on the Graph tab; Cytoscape stays the default. Vendored from [conceptual-graph-visualizer](https://github.com/arango-solutions-org/conceptual-graph-visualizer). |
| **CORS** | Cross-Origin Resource Sharing — the browser security mechanism that gates which origins may call the service from JS. Set by `CORS_ALLOWED_ORIGINS` and `ARANGO_SPARQL_CORS_CREDENTIALS` (Appendix A.8). |
| **CycloneDX** | An [OWASP standard](https://cyclonedx.org/) for Software Bill of Materials documents. Planned: one per release tag (§17.6). |
| **`CytoscapeGraph`** | UI component (`ui/src/components/CytoscapeGraph.tsx`) that renders SELECT result rows as an interactive graph; the default renderer on the Graph tab. SPARQL build adds a literal-collapse toggle for literal-rich result sets. |
| **DAWG** | Data Access Working Group — the W3C group whose SPARQL 1.1 evaluation test suite is the conformance ground-truth |
| **`fingerprint_physical_shape`** | Cheap structural fingerprint (collections + index digests) — invalidates the mapping cache when topology changes |
| **`fingerprint_physical_counts`** | Shape fingerprint extended with per-collection `count()` — distinguishes "same schema, different volume" from "schema unchanged" |
| **GDPR Art. 17** | EU [General Data Protection Regulation Article 17](https://gdpr-info.eu/art-17-gdpr/) — the "right to erasure" / "right to be forgotten". §17.5 documents how operators satisfy it: delete tenant DB → cascading L2-cache + log purge. |
| **GeoSPARQL** | The OGC standard for geospatial data in SPARQL. Its filter functions (`geof:`) are how a query here asks about distance and containment (§6.9.2). |
| **Helm chart** | Package format for Kubernetes deployments. Planned as the source of truth for Kubernetes deployments (§15.1); not built yet. |
| **HIPAA Security Rule §164.312** | US healthcare-data security regulation. A compliance-mapping document is planned (§17.6), tying our concrete commitments to its implementation specifications. |
| **Hybrid schema** | An ArangoDB schema that uses two or more of the physical models (`COLLECTION` / `LABEL` / `RPT` / `DOCUMENT`) at the same time. *Not* a fifth model — just the case where the bundle's `physicalMapping.entities[*].style` values are mixed. |
| **JWT** | JSON Web Token (RFC 7519). The auth-bearer format AOE forwards into the SPARQL service when the deployment uses upstream-issued tokens (§12.2 row 4); for these and for platform sessions we never validate signatures, only forward (§8.6 T2). A control plane's context token is different: its signature is verified on every request (§8.7). |
| **K8s probes** (liveness / readiness / startup) | Kubernetes-style health checks; the service has the first two (§9.6). Liveness restarts a stuck pod; readiness gates ingress traffic; startup gates the readiness check during long warm-up windows. |
| **LDBC SNB** | The Linked Data Benchmark Council's Social Network Benchmark. Its Interactive v1 workload has a SPARQL reference implementation and a Turtle data set. We use it as a validation and performance corpus (§13.6), not as an audited benchmark. |
| **Lighthouse CI** | [Google's automated web-performance testing tool](https://github.com/GoogleChrome/lighthouse-ci). Planned for the §10.11 budgets; not in use yet. |
| **LPG** | Labeled Property Graph — physical model where one shared collection holds multiple OWL classes, discriminated by a `typeField`. OWL annotation: `phys:mappingStyle "LABEL"`. |
| **LRU** | Least-Recently-Used cache eviction policy. Used by the session table when `MAX_SESSIONS` overflows (§8.1). |
| **magic property** | A predicate that runs a search instead of matching stored triples, such as `fn:matchesText` (§6.9.4). Registered by a caller, never built into the library. |
| **`MappingBundle`** | The wire-format dict returned by both the heuristic detector and the analyzer: `{conceptualSchema, physicalMapping, metadata, owl_turtle?}`. The `arango_sparql.translate.resolver.SchemaResolver` consumes the `physicalMapping` half. |
| **`mapping_from_wire_dict`** | Spelling normaliser (snake_case ↔ camelCase) shared with the sister project. Single entry-point for parsing analyzer output and OWL-derived mappings. |
| **Microsoft Fabric IQ** | Microsoft's enterprise data-fabric ontology platform; targets RDF/XML as its OWL serialisation. The Microsoft Ontology Playground is a Microsoft-maintained reference / learning app for Fabric IQ ontologies. |
| **Microsoft Ontology Playground** | [Static React app](https://github.com/microsoft/Ontology-Playground) for authoring / inspecting / sharing OWL ontologies in the Microsoft Fabric IQ family. Compatibility with `arango-sparql-py` is file-based (RDF/XML round-trip via `/mapping/{import,export}-owl`). See §11.3. |
| **OpenTelemetry / OTLP** | The CNCF observability framework and its [OTLP wire protocol](https://opentelemetry.io/docs/specs/otlp/). Tracing is not built yet (§9.5, Appendix A.7). |
| **OWL bomb** | An adversarial OWL/RDF document crafted to cause runaway resource consumption during parse (entity expansion, exponential cardinality). Mitigated at `/mapping/import-owl` via byte and triple caps (§8.6 T7). |
| **`pass@k`** | NL-evaluation metric: fraction of cases that pass within k LLM attempts (k = 1 → no repair; k > 1 → up to `k - 1` repair attempts). Not reported yet; see §7.4. |
| **PG** | Property Graph — physical model where each OWL class lives in its own ArangoDB collection. OWL annotation: `phys:mappingStyle "COLLECTION"`. |
| **`p50` / `p95` / `p99`** | Latency percentiles: the 50th, 95th, and 99th percentile of a distribution. The §9.4 SLO table uses p95 as its primary threshold. |
| **Prometheus** | The de-facto open-source metrics scrape protocol and time-series database. v1.0 emits Prometheus-format metrics on a separate port (§9.5). |
| **prompt injection** | An attack class where adversarial natural-language input steers an LLM toward unintended output. v1.0 mitigation: the NL pipeline emits SPARQL (not AQL) which is then parsed and translated through the same algebra walker as user-typed SPARQL (§8.6 T9). |
| **Property-based test** | A test that generates many random inputs from a property declaration (typically via the [Hypothesis](https://hypothesis.readthedocs.io/) library on the Python side) and asserts an invariant holds across all of them. Used in `tests/security/` for §8.6 T13 (no AQL injection). |
| **Protégé** | Stanford's free, JVM-based, desktop OWL editor — the canonical third-party SPARQL Protocol client; see §11.1 and §11.2. |
| **`pyoxigraph`** | Python bindings for the Rust [Oxigraph](https://github.com/oxigraph/oxigraph) RDF store; used here as the W3C-compliant reference triplestore for cross-validation |
| **PVC** | Persistent Volume Claim — a Kubernetes-native request for a piece of durable storage. Planned for the analyzer's cache root on Kubernetes (Appendix A.5). |
| **RFC 2119** | [IETF best-practice doc](https://www.rfc-editor.org/rfc/rfc2119) defining MUST / MUST NOT / SHOULD / SHOULD NOT / MAY for normative spec language. This PRD's normative sections use those keywords. |
| **RFC 9110** | [IETF HTTP Semantics](https://www.rfc-editor.org/rfc/rfc9110) — the source for §5.2's Accept-header q-value parsing rules. |
| **RFC 9745** | [IETF Deprecation HTTP Header](https://www.rfc-editor.org/rfc/rfc9745). To be sent on every request touching a deprecated surface; not built yet (§16.3). |
| **RPC routes** | The service's native JSON contract (§5.1), distinguished from the W3C SPARQL Protocol endpoint (§5.2) |
| **RPT** | Resource-style triples / RDF physical layout — a triple-row collection (legacy default name `_triples`) with `subject_uri` / `predicate` / `object_uri` / `object_value` columns. The legacy Foxx `arango-sparql` service's default storage shape. OWL annotation: `phys:mappingStyle "RPT"`. |
| **SBOM** | Software Bill of Materials — a machine-readable inventory of every dependency in a release artefact. Planned, one per release tag (§17.6). |
| **`SchemaResolver`** | The single module in `arango_sparql.translate.resolver` that reads OWL `phys:*` annotations and dispatches the visitor's read pattern by `style`. |
| **Schema warning** | A non-fatal advisory emitted by `SchemaResolver` or the schema-detection layer when a resolution succeeds via fallback or the operator should review a low-confidence inference; carries a `W_SCHEMA_*` code |
| **SemVer 2.0.0** | The [Semantic Versioning 2.0.0 spec](https://semver.org/spec/v2.0.0.html). The service follows MAJOR.MINOR.PATCH semantics with the per-route stability tiers documented in §16.2. |
| **Service Description** | The W3C-spec'd Turtle document a SPARQL endpoint returns from `GET /sparql` (no query) advertising its capabilities |
| **`shardFamilies`** | Optional `physicalMapping` block from the analyzer naming the related shards a cross-shard query must broadcast across. The translator emits a `WITH @@coll1, @@coll2, …` clause when present. |
| **SLO** | Service Level Objective — a quantitative reliability/performance target the service commits to. The §9.4 table defines v1.0 SLOs for translate latency, execute overhead, etc. |
| **SOC 2** | American Institute of CPAs trust-services-criteria framework for service organisations. A compliance-mapping document is planned (§17.6), showing which controls our concrete commitments satisfy. |
| **SSRF** | Server-Side Request Forgery — an attack class where the service is induced to make outbound requests to internal hosts on behalf of an attacker. The `/connect` SSRF guard mitigates this (§8.4, §8.6 T11). |
| **STRIDE** | Microsoft-coined threat-classification taxonomy: **S**poofing, **T**ampering, **R**epudiation, **I**nformation disclosure, **D**enial of service, **E**levation of privilege. The §8.6 threat model is organised by STRIDE rows. |
| **`tenantScope`** | Per-entity metadata block from the analyzer naming the tenant discriminator field. When the request names a tenant, the translator inserts `FILTER doc.<tenantField> == @<tenantBind>` for every read of that entity; a field declared with `phys:tenantField` also refuses a request that names none (§6.5.1). |
| **TCK** | Test Compatibility Kit — the openCypher equivalent of DAWG, used by the sister project `arango-cypher-py` |
| **TopBraid Composer** | Commercial OWL editor by TopQuadrant — listed as the parity target for AOE's *own* built-in ontology editor (not as an `arango-sparql-py` direct target). Treated as a best-effort SPARQL client at v1.0; promoted to verified at v1.1. |
| **WCAG 2.1 AA** | [W3C Web Content Accessibility Guidelines](https://www.w3.org/TR/WCAG21/) version 2.1, conformance level AA. The v1.0 UI accessibility commitment (§10.10). |
| **WKT** | Well-Known Text, the OGC notation for a geometry (`POINT(13.4 52.5)`). How a constant geometry is written in a query (§6.9.3). |
| **YASGUI** | Browser-based SPARQL query editor; embeddable JS widget. See §11.1. |

---

## Appendix A. Configuration reference

**This appendix is normative.** Every environment variable the service
reads is listed here, and a row for a variable nothing reads yet starts
its description with **Not implemented:** — it documents a planned
setting, and setting it does nothing. `tests/test_config_appendix.py`
fails CI in both directions: a variable the `arango_sparql` package or
the BYOC `entrypoint` reads that no row lists, and a row nothing reads
that is not marked (or one marked that is now read). Rows under A.9 are
checked against `ui/`, and under A.10 against `tests/` and the CI
workflows.

Conventions: env var names are `SCREAMING_SNAKE_CASE`; precedence is
*explicit env > `.env` file > built-in default*; booleans accept
`1`/`true`/`yes` and `0`/`false`/`no` (case-insensitive). Do not write
`on`/`off` elsewhere: only `ARANGO_SPARQL_PUBLIC_MODE`, `NL2SPARQL_ENABLED`,
`ARANGO_SPARQL_ALLOW_HEURISTIC`, `ARANGO_SPARQL_LOG_INCLUDE_TENANT`, `METRICS_*`
and `ARANGO_SPARQL_PLATFORM_*` read them. All but the last read their value
through `arango_sparql/_env.py::read_flag`, which logs one that is not a boolean.

### A.1 Service & process

| Env var | Default | Required? | Description |
| --- | --- | --- | --- |
| `ARANGO_SPARQL_PORT` | `8001` | no | **Not implemented:** nothing reads this variable yet. The port comes from `PORT` (below). API port (Uvicorn bind) |
| `ARANGO_SPARQL_HOST` | `0.0.0.0` | no | **Not implemented:** nothing reads this variable yet. The bind address comes from `HOST` (below). API bind address |
| `WORKER_COUNT` | `1` | no | **Not implemented:** nothing reads this variable yet. Uvicorn workers per replica; raise only when scaling vertically (most operators scale via K8s replicas) |
| `GRACEFUL_TIMEOUT` | `30` | no | **Not implemented:** nothing reads this variable yet. Seconds to drain on SIGTERM |
| `KEEPALIVE` | `5` | no | **Not implemented:** nothing reads this variable yet. HTTP keep-alive seconds |
| `ARANGO_SPARQL_LOG_LEVEL` | `INFO` | no | Level of the `arango_sparql` logger: one of `DEBUG`/`INFO`/`WARNING`/`ERROR` |
| `ARANGO_SPARQL_LOG_JSON` | `false` | no | `false`: plain `key=value` lines (dev). `true`: one JSON object per line (§9.5); required in production. Accepts `1`/`true`/`yes`. |
| `ARANGO_SPARQL_LOG_INCLUDE_TENANT` | `true`, or `false` when `ARANGO_SPARQL_PUBLIC_MODE=true` | no | Whether log lines name tenants, databases, graphs and collections (§17.2). A value that is not a boolean counts as `false`. |
| `BOOTSTRAP_SCHEMA` | `false` | no | **Not implemented:** nothing reads this variable yet. If `true`, `/health/startup` waits for first `schema/introspect` to warm |
| `HOST` | `0.0.0.0` | no | Bind address of `arango-sparql-py serve` |
| `PORT` | `8000` | no | Port of `arango-sparql-py serve` (the Docker image passes `--port 8000`) and of the BYOC `entrypoint`'s uvicorn |
| `BACKEND_PORT` | `8000` | no | BYOC `entrypoint`: the port when `PORT` is unset |
| `ROOT_PATH` | empty | set by the platform | ASGI root path when the service is mounted under a prefix (`/_service/uds/_db/<db>/…`); a platform session opens on the mount's database (§15.8) |
| `ARANGO_SPARQL_UI_DIR` | empty; the BYOC `entrypoint` sets the bundled `ui/dist` | no | Directory holding the built UI's `index.html`, served beside the API. Empty serves the API only; a path without `index.html` logs a warning |
| `ARANGO_SPARQL_SKIP_STARTUP_GUARD` | `false` | no | Skips the import-time check that the analyzer is installed (`SCHEMA_ANALYZER_REQUIRED`, A.5). For tests |
| `ARANGO_SPARQL_SKIP_INSTALL` | `false` | no | BYOC `entrypoint`: skip installing dependencies at start, for an image that already has them |
| `UV_BINARY` | empty (found on `PATH`) | no | BYOC `entrypoint`: path to `uv` when `PATH` lacks it |
| `ARANGO_SPARQL_ALLOW_LOOPBACK` | `false` | no | BYOC `entrypoint`: debug-only bypass of its refusal to start when `ARANGO_URL` points at localhost |

### A.2 Public-mode posture (multitenancy/security)

| Env var | Default | Required? | Description |
| --- | --- | --- | --- |
| `ARANGO_SPARQL_PUBLIC_MODE` | `false` | no | Hosted multi-tenant posture — disables connect defaults, requires explicit `/connect` for every session (see §8.2) |
| `ARANGO_SPARQL_CONNECT_ALLOWED_HOSTS` | empty | no | Comma-separated hosts that **skip** the `/connect` SSRF guard (§8.4), such as a private ArangoDB in `PUBLIC_MODE`. It does not restrict `/connect` to them |
| `ARANGO_SPARQL_DEFAULT_TENANT` | empty | no | Tenant ID for a request without an `X-Tenant-Id` header (§6.5.1). Empty: no tenant, so a class with a declared tenant field is refused, and one whose field an analysis inferred is read unfiltered with a warning. Not read under a control plane |
| `ARANGO_SPARQL_ALLOW_HEURISTIC` | `true` | no | Whether the heuristic detector may stand in for an analyzer that is not installed (distinct from the startup gate `SCHEMA_ANALYZER_REQUIRED` in A.5). Forced `false` in `PUBLIC_MODE`. When `false`, every route that acquires a schema refuses instead, and `strategy=heuristic` is a 403; see §6.3.4. |
| `MAPPING_IMPORT_MAX_BYTES` | `2000000` (≈ 2 MB) | no | OWL-bomb defence (§8.6 T7): byte ceiling on `/mapping/import-owl` request bodies. Exceeding returns 413. |
| `MAPPING_IMPORT_MAX_TRIPLES` | `200000` | no | OWL-bomb defence (§8.6 T7): post-parse triple-count ceiling. Exceeding returns 422 `E_OWL_TOO_LARGE`. |
| `ARANGO_SPARQL_EXPOSE_DEFAULTS_PASSWORD` | `false` | no | `/connect/defaults` returns the `.env` password too (a single-user dev convenience). That endpoint is 404 in `PUBLIC_MODE` |
| `CONTROL_PLANE_URL` | empty | no | When set, the service runs as a project's query tool under a governance control plane (`service/control_plane.py`): the control plane's signed context token is the only credential, a session opens with the deployment's own credential (`ARANGO_URL`, `ARANGO_USER`, `ARANGO_PASSWORD`), routes that run caller-written AQL or change how the service connects are refused, and the boot-time database bootstrap is skipped |
| `ARANGO_SPARQL_TENANT` | empty | yes when `CONTROL_PLANE_URL` is set | The one tenant the deployment serves under a control plane; a context for another tenant is refused |
| `ARANGO_SPARQL_ROW_TENANT` | `ARANGO_SPARQL_TENANT` | no | Under a control plane, the value rows carry for the deployment's tenant in their `phys:tenantField`, when it is not the tenant's own id (§8.7) |
| `ARANGO_SPARQL_SOURCE` | empty | yes when `CONTROL_PLANE_URL` is set | The control plane's id for the ArangoDB deployment the service's credential reaches; a binding on another source is never served |
| `CONTROL_PLANE_HOME` | `/` | no | Where a user who arrived without a context is sent to open a project |

### A.3 Sessions, rate limits, and execution caps

| Env var | Default | Required? | Description |
| --- | --- | --- | --- |
| `SESSION_TTL_SECONDS` | `1800` | no | Idle TTL before session eviction |
| `MAX_SESSIONS` | `100` | no | Per-replica session cap; the least recently used is evicted on overflow |
| `COMPUTE_RATE_LIMIT_PER_MINUTE` | `100` | no | Per-client (keyed by the live session, else the client address; under a control plane by user and project; §8.3 as built) ceiling on the compute routes (listed in §8.3) |
| `COMPUTE_RATE_LIMIT_ANON_PER_MINUTE` | `100` | no | **Not implemented:** nothing reads this variable yet. There is no separate pre-session tier: the per-client limit above also covers a caller with no session, keyed by its IP. Pre-session ceiling (keyed by `Authorization` → IP → `"anon"`) on the same endpoints (§8.3 tier 1) |
| `NL_RATE_LIMIT_PER_MINUTE` | `10` | no | Per-client (keyed by the live session, else the client address; under a control plane by user and project; §8.3 as built) ceiling on `/nl-*` (§8.3) |
| `FORWARDED_ALLOW_IPS` | `127.0.0.1` | behind a proxy | Read by uvicorn: the proxies (addresses, CIDRs, comma-separated) whose `X-Forwarded-For` is believed as the client address the rate limits count (§8.3 as built). Set it to the proxy or platform gateway in front of the service; `*` lets any client choose that address |
| `NL_RATE_LIMIT_ANON_PER_MINUTE` | `10` | no | **Not implemented:** nothing reads this variable yet. There is no separate pre-session tier: the per-client limit above also covers a caller with no session, keyed by its IP. Pre-session ceiling on `/nl-*` (§8.3 tier 1) |
| `SPARQL_PROTOCOL_TIMEOUT_SECONDS` | `30` | no | ArangoDB `max_runtime`, in seconds, for every route that runs a caller's query (`/sparql`, `/execute`, `/execute-aql`, `/profile`, `/nl-execute`); a killed query answers 504 `E_TIMEOUT`. A value that is not a positive number logs a warning and 30 applies (§5.2, §8.6 T8) |
| `SPARQL_PROTOCOL_MAX_BODY_BYTES` | `1048576` (1 MiB) | no | Largest `/sparql` POST body; a larger one gets 413 |
| `EXECUTE_RESULT_TRUNCATE_ROWS` | `10000` | no | Most rows any query route materialises, read once at startup; past it the response carries `W_RESULT_TRUNCATED` and the cursor is closed. A value that is not a positive integer logs a warning and 10000 applies (§5.2, §8.6 T8) |

### A.4 ArangoDB connection (dev-mode defaults)

These apply only outside `PUBLIC_MODE` (in `PUBLIC_MODE` the client
supplies them per `/connect`).

| Env var | Default | Required? | Description |
| --- | --- | --- | --- |
| `ARANGO_URL` | empty | no | Coordinator URL (`https://<host>:8529`). Preferred over `ARANGO_HOST` / `ARANGO_PORT` / `ARANGO_PROTOCOL` by `/connect/defaults` and the CLI; the deployment's own credential under a control plane (A.2); the fallback endpoint of a platform session (below). The BYOC `entrypoint` refuses to start when it points at localhost |
| `ARANGO_HOST` | `localhost` | no | |
| `ARANGO_PORT` | `8529` | no | |
| `ARANGO_PROTOCOL` | `http` | no | With `ARANGO_HOST` and `ARANGO_PORT`, builds the `/connect/defaults` URL when `ARANGO_URL` is unset |
| `ARANGO_DB` | `_system` | no | Connect-defaults database. When set to a dedicated database (e.g. `sparql-to-aql`), `python main.py` **auto-creates it on boot** if missing — see the bootstrap note below. |
| `ARANGO_USER` | `root` | no | |
| `ARANGO_PASSWORD` | empty | no | Documented dev-only default; never use in prod |
| `ARANGO_PASS` | empty | no | Deprecated alias of `ARANGO_PASSWORD`, read only when that is unset; logs a deprecation warning once. Removed at 1.0 |
| `ARANGO_USE_TLS` | `false` | no | **Not implemented:** nothing reads this variable yet. |
| `ARANGO_CA_BUNDLE_PATH` | empty | no | **Not implemented:** nothing reads this variable yet. Path to PEM bundle for ArangoOasis or self-signed clusters |
| `ARANGO_POOL_SIZE` | `16` | no | **Not implemented:** nothing reads this variable yet. python-arango connection pool size per tenant |
| `ARANGO_SPARQL_SKIP_DB_BOOTSTRAP` | `false` | no | Opt out of the boot-time `ARANGO_DB` auto-create (below). For operators who provision databases out-of-band. |
| `ARANGO_AUTH_METHOD` | `jwt` for an `https` URL, else `basic` | no | The CLI's authentication to ArangoDB: `basic` or `jwt` |
| `HTTPS_PROXY` / `HTTP_PROXY` / `ALL_PROXY` / `https_proxy` / `http_proxy` / `all_proxy` | empty | no | Standard proxy variables, honoured by the HTTP client. When a connection fails at a proxy, the error's hint names the ones set |

**Platform sessions (BYOC, §15.8).** On the Arango Platform the Workbench
opens a session from the gateway-forwarded platform JWT — no credentials form.
These are server/operator configuration, never taken from a request:

| Env var | Default | Required? | Description |
| --- | --- | --- | --- |
| `ARANGO_SPARQL_PLATFORM_AUTH` | `auto` (on) | no | `off`/`0`/`false`/`no` disables platform sessions entirely (the manual connect dialog still works) |
| `ARANGO_DEPLOYMENT_ENDPOINT` | empty | injected by the platform operator | Coordinator address a platform session connects to; falls back to `ARANGO_URL`. A platform session is available only when this (or `ARANGO_URL`) is set *and* the request carried a forwarded JWT |
| `ARANGO_SPARQL_PLATFORM_CA_BUNDLE` | empty | no | PEM path for the cluster CA that signs the operator endpoint's certificate; when set, TLS to the endpoint is verified against it |
| `ARANGO_DEPLOYMENT_CA` | empty | injected by the platform operator | The CA that signs the injected endpoint's certificate (a path, or the PEM text); the endpoint is verified against it unless an override says otherwise |
| `INTEGRATION_HTTP_ADDRESS_FULL` / `INTEGRATION_HTTP_ADDRESS` | empty | injected by the platform operator | The integration sidecar: names a token's user, and mints tokens for background work |
| `ARANGO_SPARQL_SIDECAR_TOKEN_LIFETIME_S` | `3600` | no | Lifetime of a token minted for background work (minimum 60) |
| `ARANGO_SPARQL_PLATFORM_VERIFY_TLS` | `auto` | no | `on` insists on TLS verification; `off` disables it. `auto` verifies an explicitly configured `ARANGO_URL` against the system trust store, and the operator-injected endpoint against `ARANGO_DEPLOYMENT_CA` (unverified when none is injected) |

**Database bootstrap.** ArangoDB never auto-creates a database, so
pointing `ARANGO_DB` at a fresh database would otherwise fail every
`/connect` until it is created by hand. When started with `python main.py`
(not by `arango-sparql-py serve`, the Docker image or the BYOC `entrypoint`),
and **only outside `PUBLIC_MODE`**, the service runs a best-effort
`maybe_bootstrap_configured_database()` that creates `ARANGO_DB` via the
`_system` catalogue when it is missing (`_system` itself is skipped —
it always exists). It is *best-effort*: any connection/permission
failure is logged and swallowed so an ArangoDB outage can never stop
the translation-only service from starting. Suppressed entirely in
`PUBLIC_MODE` (public deployments provision databases explicitly), under a
control plane (`CONTROL_PLANE_URL`), or
when `ARANGO_SPARQL_SKIP_DB_BOOTSTRAP=true`. The same logic is exposed
out-of-band as `scripts/ensure_database.py` for explicit/demo
provisioning.

### A.5 Schema acquisition & cache

| Env var | Default | Required? | Description |
| --- | --- | --- | --- |
| `SCHEMA_MAPPING_CACHE_TTL_SECONDS` | `3600` | no | How long a cached `MappingBundle` is trusted without a check; counts from the last analysis or check, across restarts. An expired entry is still **served** while a background drift check revalidates it — a re-analysis only if the database's structure changed (§6.3.3, §6.3.5) |
| `SCHEMA_ANALYZER_PROVIDER` | empty (no LLM) | no | Opt-in LLM for the schema analyzer: `openai` / `anthropic` / `openrouter`. **Unset by default — the analyzer runs its deterministic baseline, as in `arango-cypher-py`.** Not inherited from `LLM_PROVIDER` or the API keys (those belong to NL). See §6.3.2 |
| `SCHEMA_ANALYZER_MODEL` | provider default | no | Model for the opt-in analyzer LLM |
| `SCHEMA_ANALYZER_TIMEOUT_MS` | `180000` | no | The analyzer's **total** budget (physical scan + LLM call); only matters with `SCHEMA_ANALYZER_PROVIDER` set — the LLM call gets what the scan leaves (floored at 1 s by the analyzer) |
| `SCHEMA_L1_CACHE_MAX_BYTES` | `268435456` (256 MiB) | no | **Not implemented:** nothing reads this variable yet. In-process mapping cache cap |
| `SCHEMA_CACHE_MAX_ENTRIES` | `200` | no | **Not implemented:** nothing reads this variable yet. **Not read.** Reserved from an earlier L2 design; the shipped L2 tier holds one document per database (§6.3.3), so there is nothing to cap |
| `SCHEMA_ANALYZER_REQUIRED` | `true` | no | **Startup** gate (distinct from `ARANGO_SPARQL_ALLOW_HEURISTIC` in A.2). When `true`, the service refuses to boot if `arangodb-schema-analyzer` is not importable. See the table in §6.3.4. |
| `SCHEMA_ANALYZER_ALLOWED_HOSTS` | empty | no | **Not implemented:** nothing reads this variable yet. Subset of `CONNECT_ALLOWED_HOSTS` analyzer may also reach (defaults to the same allowlist) |
| `SCHEMA_ANALYZER_CACHE_ROOT` | `/var/cache/arango-schema-analyzer` | no | **Not implemented:** nothing reads this variable yet. Analyzer-side cache root; mount as PVC in K8s |

### A.6 NL → SPARQL pipeline

| Env var | Default | Required? | Description |
| --- | --- | --- | --- |
| `NL2SPARQL_ENABLED` | `true` | no | Master switch — disables the entire `/nl-*` family when `false` (503 `E_NL_DISABLED`; §17.4). A value that is not a boolean counts as `false`. |
| `NL2SPARQL_PROVIDER` | inferred | no | One of `openai`/`anthropic`/`openrouter`. When unset, inferred per §7.6. |
| `LLM_PROVIDER` | empty | no | Generic provider selector honoured as a fallback when `NL2SPARQL_PROVIDER` is unset (§7.6) |
| `NL2SPARQL_MODEL` | provider default | no | Model name within the provider (`gpt-4o-mini` for OpenAI, `claude-sonnet-5-6` for Anthropic) |
| `NL2SPARQL_API_KEY` | empty | no | Provider key override; takes precedence over the standard `*_API_KEY` vars below (§7.6) |
| `NL2SPARQL_BASE_URL` | provider default | no | Override the provider base URL (vLLM / Ollama / Azure-OpenAI) |
| `NL2SPARQL_TIMEOUT` | `30`; `120` for current Claude models | no | Seconds per LLM call, for every provider; an explicit `timeout=` wins. Claude models that think before they answer (§7.6) get the higher default |
| `NL2SPARQL_MAX_REPAIRS` | `2` | no | Repair budget of a `RepairLoop` built without one, clamped to 0–5 (`nl2sparql/repair.py`). The service passes each request's `max_repairs` (default 2, 0–5) instead, so this does not limit `/nl-*` requests (§7.3) |
| `NL2SPARQL_MAX_REPAIRS_CAP` | `5` | no | The most repairs any request gets, 0–5 (`nl2sparql/repair.py`). A request's `max_repairs` above it is lowered to it, and the response carries `W_NL_REPAIRS_CAPPED`; a value that is not an integer logs a warning and leaves 5. The default changes nothing (§7.3, §8.6 T10) |
| `NL_PROMPT_PREFIX_CACHE_BYTES` | `67108864` (64 MiB) | no | **Not implemented:** nothing reads this variable yet. Prefix-cache cap |
| `LLM_HOURLY_BUDGET_USD` | `5.00` | no | The hourly LLM spend, in US dollars, that alert `SparqlLLMCostBudget` allows (§9.7), exported as `arango_sparql_llm_hourly_budget_usd`. Reporting only: no call is refused for it. `0` alerts on any spend; a value that is not an amount uses the default |
| `OPENAI_API_KEY` | empty | yes when provider=openai | Also used to **infer** OpenAI when no provider is set (§7.6) |
| `ANTHROPIC_API_KEY` | empty | yes when provider=anthropic | Also used to infer Anthropic when no provider is set (§7.6) |
| `OPENROUTER_API_KEY` | empty | yes when provider=openrouter, unless `OPENAI_API_KEY` is set | Also used to infer OpenRouter when no provider is set (§7.6) |
| `OPENAI_MODEL` / `ANTHROPIC_MODEL` / `OPENROUTER_MODEL` | empty | no | Read only to label NL log lines with a provider and model when `NL2SPARQL_PROVIDER` / `NL2SPARQL_MODEL` are unset (`service/observability.py`). The client does not read them: it calls `NL2SPARQL_MODEL` or the provider default, so a log line can name a model the call did not use |
| `ARANGO_SPARQL_FEWSHOT_MODE` | `auto` | no | Few-shot retrieval: `auto` (dense when the `[dense]` extra is installed, else BM25), `dense` (fails without the extra), `bm25` |
| `ARANGO_SPARQL_EXAMPLES_COLLECTION` | `arango_sparql_examples` | no | Collection of verified examples mined from saved queries, kept in the database they were mined from (`query_mining/store.py`) |

**The embedding provider of `fn:nearText`** (§6.9.4, §17.4). None of these falls
back to a setting above.

| Env var | Default | Required? | Description |
| --- | --- | --- | --- |
| `EMBEDDING_ENABLED` | `false` | no | Whether search texts may be sent to the provider. A value that is not a boolean counts as `false` |
| `EMBEDDING_BASE_URL` | empty | yes when enabled | The address before `/embeddings`, such as `https://api.openai.com/v1` or `http://ollama:11434/v1` |
| `EMBEDDING_API_KEY` | empty | no | Sent as `Authorization: Bearer`. A server that needs no key gets none |
| `EMBEDDING_SPACES` | empty | yes when enabled | JSON: for each embedding space its `model`, optionally the `dimensions` to ask the model for, and the `texts` it covers, as `{database: {"Class.text": "embedding property"}}` (§6.9.5) |
| `EMBEDDING_TIMEOUT_SECONDS` | `10` | no | Seconds to connect to the provider, and to wait for data each time. A value that is not a positive number logs a warning and the default applies |
| `EMBEDDING_CACHE_SIZE` | `1000` | no | Texts whose embeddings are kept in memory, about 12 KB each at 1,536 dimensions; `0` keeps none |

While it is enabled, a missing or malformed `EMBEDDING_BASE_URL` or
`EMBEDDING_SPACES` turns the whole feature off, with one error in the log that
names the mistake; callers are told only that it is not set up correctly.

**Key precedence (§7.6).** For the selected provider the key is read from
`NL2SPARQL_API_KEY` first, then the matching standard variable
(`OPENAI_API_KEY` / `ANTHROPIC_API_KEY` / `OPENROUTER_API_KEY`). This is
why none of the standard keys is unconditionally required — an
environment configured for the sibling Cypher service enables this
pipeline as-is. When no usable key resolves, `/nl-*` return `503
E_NL_PROVIDER_UNAVAILABLE` while the rest of the service (translate,
execute, schema, rule-based `/nl-samples`) keeps working.

### A.7 Observability

| Env var | Default | Required? | Description |
| --- | --- | --- | --- |
| `METRICS_ENABLED` | `true` | no | Whether the metrics listener starts (§9.5). A value that is not a boolean logs a warning and the default applies |
| `METRICS_PORT` | `9090` | no | Separate port for Prometheus scrape at `/metrics` (NEVER expose publicly). A value outside 1–65535 logs a warning and 9090 applies |
| `METRICS_NAMESPACE` | `arango_sparql` | no | Metric-name prefix. A value that is not a Prometheus name logs a warning and the default applies |
| `METRICS_LABEL_TENANT` | `false` | no | Add a `tenant` label to `requests_total`, at most 100 distinct values (§9.5, §17.2). A value that is not a boolean counts as `false` |
| `LOG_INCLUDE_TENANT` | `true` outside `PUBLIC_MODE`; `false` in `PUBLIC_MODE` | no | **Not implemented:** nothing reads this variable yet. The setting that works is `ARANGO_SPARQL_LOG_INCLUDE_TENANT` (A.1). Whether the JSON log envelope (§9.5) carries the `tenant` field. Privacy-default per §17.2. |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | empty | no | **Not implemented:** nothing reads this variable yet. When set, OpenTelemetry tracing is enabled |
| `OTEL_SERVICE_NAME` | `arango-sparql-py` | no | **Not implemented:** nothing reads this variable yet. OTel service-name attribute |
| `OTEL_TRACES_SAMPLER_ARG` | `0.1` | no | **Not implemented:** nothing reads this variable yet. Default 10 % sampling |
| `OTEL_INCLUDE_TENANT` | `false` | no | **Not implemented:** nothing reads this variable yet. Whether OTel spans carry a `tenant` attribute (§17.2). Off by default — sampling means tenant-identifying spans persist for the trace-store retention window. |

### A.8 CORS & 3rd-party tool integration

| Env var | Default | Required? | Description |
| --- | --- | --- | --- |
| `CORS_ALLOWED_ORIGINS` | `*` | no | Comma-separated origin allowlist (e.g., `https://yasgui.example.com,https://aoe.example.com`), or `*`: any origin, without credentials (see `ARANGO_SPARQL_CORS_CREDENTIALS`). Pin a list in production |
| `ARANGO_SPARQL_CORS_CREDENTIALS` | unset | no | Credentialed CORS. Unset: on for an origin list, off for `*` (with a warning). `true` together with `*` refuses to start; `false` turns it off |
| `CORS_ALLOWED_HEADERS` | `content-type,accept,authorization` | no | **Not implemented:** nothing reads this variable yet. Augment as needed for client-specific headers |
| `CORS_EXPOSE_HEADERS` | `x-arango-sparql-warnings,x-arango-sparql-version,deprecation` | no | **Not implemented:** nothing reads this variable yet. Browser clients (YASGUI, AOE) can read these |
| `JWT_FORWARD_ENABLED` | `false` | no | **Not implemented:** nothing reads this variable yet. Forward upstream JWT to ArangoDB (used by AOE; see §12.2) |

### A.9 UI build (compile-time, set in CI)

| Env var | Default | Required? | Description |
| --- | --- | --- | --- |
| `VITE_BASE_PATH` | `/` | no | **Not implemented:** nothing reads this variable yet. UI base path when served from a sub-path |
| `VITE_API_BASE_URL` | empty | no | **Not implemented:** nothing reads this variable yet. Override API origin for cross-origin UI deployments |
| `SPARQL_API_TARGET` | `http://localhost:8001` | no | Dev-server (`vite.config.ts`) proxy target for every API path. Override when the backend runs on an alternate port (e.g. `http://localhost:8002` when `:8001` is taken by the sibling Cypher service). |

### A.10 Test-only & internal

The two switches most people need; the harnesses read more (`tests/ldbc/`,
`tests/w3c/`).

| Env var | Default | Required? | Description |
| --- | --- | --- | --- |
| `RUN_INTEGRATION` | `false` | no | Opt-in for the live-ArangoDB test suite |
| `RUN_EVAL` | `false` | no | Opt-in for the NL2SPARQL evaluation suite (incurs LLM cost) |

---

## Appendix B. Decision records (ADRs)

Architecture Decision Records folded in from the former
`docs/architecture/decisions/*.md` files (which now redirect here). Each
records a net-new design decision the modern Python service owns — i.e.
one with no legacy-Foxx behaviour to port. Where an ADR and the main body
disagree, the main body wins; ADRs are the rationale of record.

### B.1 ADR-0001 — Named graphs encoded as a per-document `_graph` attribute

- **Status:** Accepted — **Date:** 2026-05-20 — **Owner:** arango-sparql-py
- **Related code:** `arango_sparql/translate/visitor.py::visit_Graph`,
  `arango_sparql/translate/resolver.py::SchemaResolver.graph_field`

> This is about **RDF/SPARQL named graphs** (the `GRAPH` quad dimension),
> distinct from the **ArangoDB named graphs** used for schema down-select
> in §6.8.

#### Context

SPARQL 1.1 datasets are *quads* — `(subject, predicate, object, graph)` —
and the `GRAPH <iri> { … }` / `GRAPH ?g { … }` constructs scope triple
patterns to (or surface) the named-graph component.

The legacy Foxx service `arango-sparql` has **zero** named-graph support
(no `GRAPH` handling in `pgt-translator.js` or `rpt-translator.js`).
There is no porting recipe to consult; this is a net-new design decision.

ArangoDB does not have a native "named graph per document" notion —
"named graphs" in ArangoDB refer to *topology graphs* over edge
collections, not to RDF named graphs. So we pick how to encode the graph
dimension ourselves, and it has to work across all three storage layouts:

(*Corrected 2026-12-26: the LPG and RPT lines had their definitions wrong; §6.1
has the taxonomy.*)

- **PG (Property Graph)** — one collection per RDF class; subjects are
  documents, attributes are object values.
- **LPG (Labeled Property Graph)** — one shared collection holds several
  classes, told apart by a type field.
- **RPT** — one triples collection with subject, predicate and object
  columns; triples are first-class documents.

#### Decision

Encode RDF named graphs as a **per-document `_graph` attribute** on every
document in every collection that participates in SPARQL translation.

- `_graph: <iri>` means "this triple/document is in named graph `<iri>`".
- `_graph: null` (or absent) means "default graph".
- The attribute name is configurable via `SchemaResolver.graph_field`
  (default `"_graph"`).

`visit_Graph` is **layout-agnostic**: it pushes a graph scope onto
`BindingState`, and every triple emission consults the active scope to
add `FILTER doc._graph == @g` (constant IRI) or `LET ?g = doc._graph`
(variable IRI). Whether `doc` came from a PG class collection, an LPG
edge collection, or an RPT predicate collection is irrelevant — the
resolver handled that upstream.

#### Considered alternatives

- **B — Per-collection graph membership** (tag each collection with a
  `graph_iri`). *Rejected:* only works for PG; `GRAPH ?g` would explode
  into an O(N graphs) UNION; real ETL ingests multiple graphs into one
  collection; and — decisively — Strategy A leaves B accessible later as
  a resolver-side optimisation, whereas B → A would require migrating
  every document. Pick the choice that doesn't foreclose its alternative.
- **C — Stub `visit_Graph` and defer.** *Rejected:* zero W3C coverage
  bump, blocks cascading `subquery`/`property-path`/`exists` work, and
  the decision is cheaply reversible so there's no benefit to deferring.

#### Consequences

- **Positive:** one `visit_Graph` serves PG/LPG/RPT (new layouts inherit
  it free); `(S,P,O,G)` maps 1:1 to how quad-stores physically encode
  quads; ~11 XFAIL W3C tests become reachable (≈ +4.4 pp); a single
  collection can host docs from any number of named graphs; `_graph` is a
  plain indexable string attribute.
- **Negative:** one extra `FILTER doc._graph == @g` per triple in a
  `GRAPH` scope (mitigate by indexing `_graph`); default-graph
  strict-vs-lax is a spec-deferred dataset choice — v0.9 defaults to
  **lax** (`default_graph_includes_named=True`) to avoid churning goldens
  and to keep legacy data queryable, with a knob to flip to strict; any
  ingestion path that omits `_graph` produces default-graph docs (by
  design).
- **Neutral:** no legacy behaviour to migrate; W3C live-execution tests
  need fixtures that populate `_graph` (the translation-only harness does
  not).

#### Implementation notes & references

- `SchemaResolver` gains `graph_field: str = "_graph"` and
  `default_graph_includes_named: bool`. `BindingState` gains a
  `graph_scope` stack (`visit_Graph` pushes/pops). Each FOR-emitting
  visitor consults the active scope. A future
  `should_filter_graph(collection, graph_iri)` is the seam for Strategy B.
- SPARQL 1.1 §8.3 "Querying the Dataset"; W3C DAWG cases impacted:
  `subquery/sq01-sq05`, `subquery/sq07`, `property-path/pp06`, `pp07`,
  `pp34`, `pp35`, `exists/exists02`; see §6.6.

### B.2 ADR-0002 — Cross-subject `OPTIONAL` (LeftJoin) emitter

- **Status:** **Partially resolved.** Problem 2 (OPTIONAL-rebind inside
  MINUS) **shipped** 2026-06-02. Problem 1 **Option A** (RPT-native
  cross-subject OPTIONAL) **shipped** 2026-06-02 — golden-pinned and
  pyoxigraph-cross-validated (`tests/cross/test_optional_crosssubject_cross.py`).
  Problem 1 **Options B/C** were **deferred to post-v1.0** (see the §13.5
  slice-priority table).
- **Update (2026-12-26):** Options B/C are superseded for a constant predicate:
  WP-LDBC-OPT lowers a cross-subject OPTIONAL on Document, PG and LPG to a
  correlated subquery (`translate/optional_subquery.py`, §6.6). Only the
  variable-predicate form is still refused outside RPT.
- **Date:** 2026-05-28 (resolutions 2026-06-02) — **Owner:** arango-sparql-py
- **Related code:** `visitor.py::visit_LeftJoin`,
  `translate/optional_crosssubject.py` (shipped Option A emitter),
  `translate/variable_predicates.py`, `resolver.py::SchemaResolver`

#### Context — two problems sharing one visitor

Four W3C DAWG query-eval tests remained XFAIL behind `visit_LeftJoin`'s
two defensive rejections, splitting into two semantically distinct
problems:

- **Problem 1 — cross-subject OPTIONAL** (`csv-tsv-res/tsv02`,
  `json-res/jsonres02`): `SELECT * WHERE { ?s ?p ?o OPTIONAL { ?o ?p2 ?o2 } }`.
  The OPTIONAL's subject `?o` is bound by the required side only as a
  *value* (not a doc the translator opened a `FOR` over), and the body
  uses a *variable predicate* `?p2`.
- **Problem 2 — OPTIONAL re-binds an already-bound variable, inside
  MINUS** (`negation/full-minuend`, `negation/part-minuend`): an OPTIONAL
  mentions a variable already in scope, which per §18.2.5.2 acts as a
  *conditional add* (compatibility test), not a fresh binding.

**Decisive insight — difficulty is storage-model-dependent.** The "which
collection does `?o` range over?" question (what makes Problem 1 hard)
only exists in flattened document models:

| Model | Cross-subject OPTIONAL hard? | Why |
|---|---|---|
| **RPT** | **No — trivial & spec-correct** | `?o ?p2 ?o2` is a plain left-join scan over the triples collection; `?p2` is just the predicate column. RPT *is* a triple table. |
| **PG** | **Yes — genuinely ambiguous** | `?o` is a URI with no class annotation; must find which collection holds `_uri == ?o`, then fan `?p2` over `ATTRIBUTES(doc)`. |
| **LPG** | **Mostly like PG** | Same `_uri → collection` problem; discriminator only helps if `?o`'s type is known (it isn't). |
| **Default `Document`** | **Tractable but lossy** | One collection, so "which collection" collapses — but the variable predicate inherits the carve-out (`?p2` binds the attribute *name*, not the IRI), so it translates but is a live-execution XFAIL. |

This is why the W3C number (≈ 100 % on the flattened `Document` model)
and the "right" design pull apart: closing `tsv02`/`jsonres02` *in the
harness* means the lossy Document/PG emulation (Option B), but the clean
spec-faithful implementation is the RPT one (Option A) — which the
harness never exercises.

#### Options (Problem 1)

- **Option A — RPT-native left-join only (SHIPPED 2026-06-02).** Emit the
  standard left-join-via-subquery idiom against the triples collection:

  ```aql
  LET _opt = (FOR t IN @@triples
              FILTER t.<subject_uri> == <o_expr>
              RETURN { p2: t.<predicate>, o2: t.<object_value> })
  FOR _row IN (LENGTH(_opt) > 0 ? _opt : [null])
    // bind ?p2 = _row.p2, ?o2 = _row.o2 (both null when no match)
  ```

  Spec-correct including the variable predicate; multi-row OPTIONAL
  preserved; reversible (B/C addable later). Moves the W3C harness number
  by **0** (harness is Document/PG, not RPT) — a pure correctness
  investment. `visit_LeftJoin` detects the RPT cross-subject case
  (single-triple body, no inner FILTER, subject in `var_to_expr` but not
  `var_to_doc_alias`, `var_to_rpt_class` non-empty; since #191, in a
  mapping that also has documents, the subject's triple must be in one
  triples table alone) and routes to
  `optional_crosssubject.py`; everything else still raises a structured
  rejection. Verified by byte-for-byte goldens plus pyoxigraph binding
  parity (fan-out, single-match, no-match→null-pad).
- **Option B — Default/single-collection emulation (the W3C-moving
  option).** Correlated subquery over the default collection on
  `doc._uri == <o_expr>`, fan `?p2` over `ATTRIBUTES(doc)`,
  `[null]`-pad. Closes `tsv02`/`jsonres02` (+0.8 pp) **but** inherits the
  variable-predicate carve-out, so those become live-execution XFAILs —
  it moves the gap rather than closing it. *Deferred.*
- **Option C — Full multi-model with `_uri → collection` resolution.**
  Correct across all models, but largest scope (new resolver index +
  UNION-cost story) — disproportionate for two tests. *Deferred.*

#### Problem 2 — RESOLVED (2026-06-02)

Model-independent. The fix: an OPTIONAL object variable that is already
bound emits a *conditional equality* rather than rejecting. Two parts:

1. **Conditional add (§18.2.5.2).** `BindingState.optional_rebind_sink`
   switches `visit_LeftJoin` out of "reject re-bind" mode inside a MINUS
   probe; each re-binding optional triple emits a compatibility FILTER
   `(<inner> == null || <outer> == null || <inner> == <outer>)` and
   records `(var, inner_value, outer_bound)` — no fresh binding. An
   optional triple re-binding a variable the OPTIONAL's own required side
   binds in every row is skipped, and refused when it shares the OPTIONAL
   with other triples (#143).
2. **Disjoint-domain exemption (§8.3.4).** A MINUS inner row only removes
   an outer row when they share ≥ 1 bound variable; `_translate_probe`
   adds an overlap guard when every shared variable is bound by an
   optional (omitted when a required inner triple already FILTERs
   equality). Verified with goldens plus pyoxigraph parity on real W3C
   data, executed by the AQL-subset interpreter (`LET = LENGTH((…))`).

#### Decision & consequences

Problem 2 was taken first (model-independent, no lossiness, no
collection-resolution dependency). Problem 1 Option A followed because
the interpreter's correlated-subquery capability generalised to the
row-list + `[null]`-pad shape, removing Option A's "ships untested
end-to-end" blocker. Options B/C stay deferred with federation: closing
`tsv02`/`jsonres02` in the harness requires the lossy emulation, the §3.1
coverage bar is already cleared by 71 pp, and the ratio sub-clause can
only be fixed by shipping federation regardless. Net: W3C query-eval
coverage moved 95.7 % → 96.4 % (Problem 2); Option A moves it by 0;
remaining `visit_LeftJoin` branches keep raising structured
`UnsupportedSparqlError`s (never silently-wrong AQL).

**References:** SPARQL 1.1 §18.2.5.2, §17.4.1; W3C DAWG `csv-tsv-res/tsv02`,
`json-res/jsonres02`, `negation/full-minuend`, `negation/part-minuend`;
`mapping.py` `EntityStyle`/`RelationshipStyle`; Appendix B.1 (per-document
`_graph` precedent); §13.5 slice-priority table.

### B.3 ADR-0003 — Legacy Foxx parity retired (Foxx deprecated)

- **Status:** **Resolved — retired, not built.** Legacy Foxx `arango-sparql`
  is deprecated; the W3C DAWG suite (100% of in-scope query-eval coverage,
  CI-asserted) is the sole correctness ground truth going forward.
- **Date:** 2026-07-27 — **Owner:** arango-sparql-py
- **Related sections:** §3.7 (waived), §13.4 (describes the retired harness)

#### Context

`arango-sparql-py` was originally scoped (§3.7, §13.4) to prove parity
against the legacy JS Foxx service `arango-sparql` it replaces: a
Docker-Compose two-service round-trip comparing bindings query-by-query
against `references/arango-sparql/tests/fixtures/sparql/`, gated on
≥ 90% of translatable fixtures passing.

That legacy Foxx service is **deprecated**. Validating parity against a
dying reference has little ongoing value now that the W3C DAWG suite
independently proves SPARQL→AQL correctness at 100% of in-scope query-eval
coverage — a stronger, spec-grounded, continuously-enforced signal than
a frozen snapshot of a service being retired. Continuing to gate v1.0 on
Foxx parity would mean building and maintaining a two-service Docker
harness (`tests/legacy_roundtrip/`, vendored Foxx fixtures) whose sole
purpose is bit-for-bit agreement with code that will not receive further
investment.

#### Decision

**Retire REQ-foxx-parity as a v1.0 acceptance gate.** No Foxx harness, no
vendored Foxx fixtures, no `tests/legacy_roundtrip/` is built. The W3C
DAWG suite (§13.5) is the sole correctness ground truth for the
SPARQL→AQL transpiler going forward. `.planning/ROADMAP.md` Phase 4
Success Criterion 1 is struck; `.planning/REQUIREMENTS.md` marks
REQ-foxx-parity `Retired` (not `Pending`); §3.7 and §13.4 are amended in
place to record the retirement rather than describe an unbuilt harness.

#### Considered alternatives

- **Build the harness anyway, best-effort.** *Rejected:* sinks execution
  budget into parity with a deprecated service instead of the live
  interoperability/performance work the rest of Phase 4 delivers, for a
  correctness signal the W3C suite already provides more rigorously.
- **Keep the requirement Pending indefinitely (silent scope cut).**
  *Rejected:* an undocumented scope cut is a repudiation risk — silently
  dropping a numbered acceptance criterion with no auditable rationale.
  This ADR + the REQUIREMENTS.md/ROADMAP.md citations make the retirement
  traceable instead.

#### Consequences

- **Positive:** Phase 4 execution budget redirects to the interoperability
  and performance verification work that has ongoing value (third-party
  tool compat, `arango-ontoextract` own-half contract, tiered perf SLOs);
  no two-service Docker harness or vendored Foxx fixture corpus to
  build or maintain.
- **Negative:** no independent empirical measurement of behavioral
  drift between `arango-sparql-py` and the legacy Foxx service exists or
  will exist; any Foxx-specific quirk not covered by the W3C suite could
  diverge silently. Accepted because Foxx is deprecated and not a
  reference worth chasing.
- **Neutral:** REQ-foxx-parity is retired, not failed — v1.0 acceptance
  no longer depends on it.

#### Implementation notes & references

- `.planning/ROADMAP.md` Phase 4 Success Criterion 1 struck with a
  `STRUCK` annotation citing this ADR.
- `.planning/REQUIREMENTS.md` REQ-foxx-parity bullet and traceability-table
  row both read `Retired`, citing ADR-0003 (Appendix B.3).
- PRD §3.7 acceptance row amended to note the Foxx-parity criterion is
  waived per ADR-0003; §13.4 body replaced with a short historical note
  pointing at this ADR and at §13.5 (W3C DAWG coverage) as the sole
  correctness gate.

### B.4 ADR-0004 — Search extensions: standard GeoSPARQL, and registered predicates for text and vector

- **Status:** Accepted — **Date:** 2026-12-25 — **Owner:** arango-sparql-py
- **Specifies:** §6.9
- **Follows:** contextual-data-fabric (CDF) ADR-0013, *Text, vector and
  geospatial search predicates*, accepted 2026-10-30

#### Context

ArangoDB has full-text, geospatial and vector indexes, and SPARQL 1.1 has no
way to ask for them. CDF decided how its conceptual SPARQL names these
searches, and which repository owns which part: GeoSPARQL and a hook for
registered predicates belong here, the keys that describe a geometry or an
embedding belong in `arango-schema-analyzer`, and the `cdf:` predicates belong
in CDF. The hook shipped first (issue #102). What was left to decide is what
this project's own users write, in the workbench, over `/sparql` and through
the NL pipeline, and what the answers mean.

#### Decision

1. **Geo is OGC GeoSPARQL**, as filter functions. No geo names of our own.
2. **Text and vector are predicates under `urn:arango-sparql:fn#`**, matching
   the project's existing `urn:arango-sparql:` IRIs, with the shapes and local
   names of CDF's `cdf:matchesText` and `cdf:nearText`. The library reserves
   the namespace but registers nothing in it; the service does.
3. **Vector search takes the text of the question only** in version 1, not a
   raw vector.
4. **A geo filter with no index behind it runs, with an advisory.** The answer
   is still right, only slower. CDF refuses this case, since an unindexed scan
   across a federation is its concern (its CC-11).
5. **ArangoDB's treatment of a polygon's boundary is accepted** and documented,
   rather than corrected at the cost of the index.
6. **The service's embedding provider is off by default** and enabled per
   deployment, because a question's text then leaves the service (§17.4).
7. **Where ArangoDB's function means something else than the standard's, the
   difference is closed or refused**, never passed on. Measured on ArangoDB
   3.12.12, this covers distance to anything but a point, the direction of a
   polygon's ring, and a missing geometry (§6.9.2, §6.9.3). Decision 5 and the
   geodesic edges are the two accepted exceptions.

#### Considered alternatives

- **Functions named after AQL's** (`fn:geoDistance`), as `arango-cypher-py`
  offers. *Rejected:* a standard exists, other tools already write it, and
  `pyoxigraph` evaluates part of it, which gives the tests a ground truth.
- **Text and vector as `FILTER` functions.** *Rejected:* an index search
  replaces the entity's loop and binds a score. A function that returns a
  boolean can do neither.
- **`SERVICE` with a search IRI,** as Stardog offers. *Rejected:* `SERVICE` is
  out of scope (§2), and refusing it is part of the threat model (§8.6, T9).
- **Adopting CDF's `cdf:` names.** *Rejected:* that namespace names the
  fabric's concepts, and this project does not know them.
- **Passing AQL's geo functions through unchanged.** *Rejected:* decision 7.

#### Consequences

- **Positive:** geo queries are portable, and a query moves between CDF and this
  service by changing one prefix.
- **Positive:** a misspelt or unsupported name is refused instead of running as
  a query over stored attributes.
- **Negative:** version 1 is narrower than ArangoDB. Distance to a polygon,
  spatial joins, and searching by an entity's own vector are refused.
- **Negative:** three repositories have to move in order. This project reads the
  new CSI keys before the analyzer writes them.
- **Neutral:** near a polygon's boundary, answers can differ from another
  GeoSPARQL engine's.

#### Implementation notes & references

- The plan, its measurements (F1–F23) and work packages:
  [`search_extensions_plan.md`](search_extensions_plan.md).
- Shipped so far: `translate/predicates.py` (the hook and the text handler) and
  `translate/extension_iris.py` (the reserved names).
- OGC GeoSPARQL 1.0 and 1.1; RFC 7946 (GeoJSON); SPARQL 1.1 §17.2 and §17.6
  (errors in filters; extension functions).

---

## Appendix C. Inception narrative

> Folded in from the former `vision.md` (which now redirects here). This
> is the original v0 design memo that motivated the project — the *why*
> and the high-level technical bets. Where it and the main PRD body
> disagree, the body wins; this is kept as the historical record because
> it explains decisions the PRD takes for granted.

Transitioning `arango-sparql` from a Foxx service to a Python-based
microservice (`arango-sparql-py`) while adopting the patterns established
in `arango-cypher-py` is a logical, strategic move: a standalone service
can leverage rich Python ecosystems for both the Semantic Web
(RDF/SPARQL) and AI (the NL capabilities).

#### C.1 Core transpiler: parsing and AST (SPARQL → AQL)

`arango-cypher-py` used ANTLR4 to parse Cypher. For SPARQL we have a
massive Python advantage: **`rdflib`** ships a complete, compliant SPARQL
1.1 parser. Instead of porting `src/lib/sparql-parser.js` and managing a
grammar/AST, pass SPARQL strings to
`rdflib.plugins.sparql.parser.parseQuery()`, which returns a reliable AST
(Algebra). A Python transpiler then walks this AST and uses an AQL query
builder (porting the JS `src/lib/aql-query-builder.js`) to emit AQL.

#### C.2 Utilizing `arango-schema-mapper`

The OWL schema bridges the user's conceptual graph and the physical
ArangoDB schema — an even more natural fit for SPARQL, which inherently
queries RDF/OWL. Strategy: (1) have `arango-schema-mapper` generate the
OWL ontology of the ArangoDB schema; (2) load it into an `rdflib.Graph`
at startup; (3) during transpilation, resolve query URIs against that
in-memory ontology to find the physical collection/property. The OWL
ontology replaces the legacy hardcoded `rpt-translator.js` /
`pgt-translator.js` mapping configs, making the transpiler schema-aware.

#### C.3 Natural language to SPARQL (NL2SPARQL)

`arango_cypher/nl2cypher/` is the template for `arango_sparql/nl2sparql/`.
Provide the LLM with the OWL ontology (LLMs read Turtle well) and instruct
it to *"Generate a SPARQL 1.1 query based on the following RDF/OWL schema.
Return only the SPARQL."* Keep the few-shot prompting and evaluation
pipelines, adapted to compare expected vs. generated SPARQL.

#### C.4 Rigorous testing & reference databases

The SPARQL TCK equivalent is the **W3C SPARQL 1.1 Evaluation Test Suite**
(DAWG) — hundreds of queries, input RDF, and expected bindings — run via a
harness analogous to the Cypher TCK runner. For the reference store, use
**Oxigraph** (`pyoxigraph`): embedded, strictly W3C-compliant, fast, no
separate container; Apache Jena Fuseki is the server-based alternative.

#### C.5 UI and frontend

The React/Vite/TypeScript `ui/` is highly reusable. Swap the Cypher
syntax highlighter for SPARQL (CodeMirror's
`@codemirror/legacy-modes/mode/sparql`). For graph visualization, RDF is
all triples (properties are nodes too), so add a UI toggle that
"collapses" literal nodes into properties on the subject node to keep the
Cytoscape graph readable.

#### C.6 Suggested execution plan

1. **Scaffold** — clone `arango-cypher-py`, rename to `arango_sparql`,
   rip out `_antlr`, replace with `rdflib`.
2. **Translate API** — port `aql-query-builder.js` to Python; build the
   AST walker over `rdflib` parser output.
3. **Integrate mapper** — feed the OWL representation into the translator
   context so URIs resolve dynamically.
4. **Test suite** — add Oxigraph; download the W3C suite; write the
   `tests/w3c/` runner comparing Oxigraph vs. ArangoDB output.
5. **NL2SPARQL** — adapt the LLM prompts to emit SPARQL from Turtle.
6. **UI** — adapt the frontend for SPARQL syntax and RDF-style rendering.

---

*Last updated alongside the PRD-rewrite commit on `main` (post `v0.1.0`
tag) — consolidated `vision.md` (Appendix C) and the `decisions/` ADRs
(Appendix B) into this single PRD. When this document drifts from the
code, the code wins — open a PR to re-sync.*
