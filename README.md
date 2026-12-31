# arango-sparql-py

[![CI](https://img.shields.io/github/actions/workflow/status/arango-solutions-org/arango-sparql-py/ci.yml?branch=main&label=CI&logo=github)](https://github.com/arango-solutions-org/arango-sparql-py/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/python-3.11%20%7C%203.12-blue?logo=python&logoColor=white)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![W3C DAWG](https://img.shields.io/badge/W3C%20DAWG%20query%20eval-100%25-brightgreen)](tests/w3c/COVERAGE_REPORT.md)

> **Status: pre-1.0, active development**, published on
> [PyPI](https://pypi.org/project/arango-sparql-py/). The translator, the HTTP
> service with its W3C SPARQL 1.1 Protocol endpoint (`/sparql`), the NL
> pipeline and the workbench UI all ship today. See
> [`docs/architecture/PRD.md`](docs/architecture/PRD.md) for the full v1 spec,
> scope, and release milestones.

Python-native **SPARQL 1.1 → ArangoDB AQL** transpiler and FastAPI
microservice. Modernizes the legacy JavaScript Foxx
[`arango-sparql`](https://github.com/ArthurKeen/arango-sparql) service and
deliberately mirrors the architecture of its sister project
[`arango-cypher-py`](https://github.com/ArthurKeen/arango-cypher-py), so a
developer fluent in one repo can read the other immediately.

## Why this exists

ArangoDB is a multi-model database with a powerful native query language
(AQL), but lots of teams have invested in **SPARQL** — for ontology-driven
data, federated knowledge graphs, or simply because their data already
lives as RDF/Turtle. `arango-sparql-py` lets those teams point a
SPARQL 1.1 query at ArangoDB without first re-modeling their data:

1. The query is parsed by [`rdflib`](https://rdflib.readthedocs.io/)
   (W3C-grade SPARQL 1.1 parser).
2. IRIs in the query are resolved to ArangoDB collection / property names
   through a mapping of the physical schema: one you supply (OWL/Turtle or
   JSON), or one the service reads from the database with
   [`arango-schema-analyzer`](https://github.com/ArthurKeen/arango-schema-analyzer).
3. The algebra walker emits parameterized AQL with bind variables (no
   string interpolation, no injection vector).
4. Optionally: the AQL is executed against ArangoDB and results are
   surfaced back as bindings.

Cross-validation against [`pyoxigraph`](https://pyoxigraph.readthedocs.io/)
(W3C-conformant Rust triplestore via Python bindings) keeps every
translation honest.

## Example: SPARQL in → AQL out

```sparql
PREFIX : <http://ex.org/>
SELECT ?n ?title WHERE {
  { ?p   a :Person  ; :name  ?n }
  { ?prj a :Project ; :title ?title ; :owner ?p }
}
ORDER BY ?n LIMIT 10
```

translates to:

```aql
FOR doc1 IN @@c1_Person
FILTER doc1.name != null
FOR doc2 IN @@c2_Project
FILTER doc2.owner != null
FILTER doc2.owner == NOT_NULL(doc1._uri, doc1._id)
FILTER doc2.title != null
SORT doc1.name ASC
LIMIT 10
RETURN { n: doc1.name, title: doc2.title }
```

with `bind_vars = {"@c1_Person": "Person", "@c2_Project": "Project"}`, under a
mapping that puts each class in a collection of its own and declares no edge
collection for `:owner`, so the owner's IRI is read from the project document.

## Architecture at a glance

| Concern               | Implementation                                                       |
| --------------------- | -------------------------------------------------------------------- |
| SPARQL parsing        | `rdflib.plugins.sparql.parser.parseQuery` + Algebra translation      |
| AQL emission          | Parameterized AQL builder (port of legacy `aql-query-builder.js`)    |
| Schema mapping        | `MappingBundle` / CSI v1 from [`arango-schema-analyzer`](https://github.com/ArthurKeen/arango-schema-analyzer) is the contract of record; its OWL/Turtle export is one serialisation of it |
| HTTP service          | FastAPI (`arango_sparql.service`) — mirror of [`arango_cypher.service`](https://github.com/ArthurKeen/arango-cypher-py) |
| NL → SPARQL           | LLM-backed pipeline (`arango_sparql.nl2sparql`) on the shared [`arango-query-core`](https://github.com/arango-solutions-org/arango-query-core) engine, with cost accounting + repair loop |
| Reference triplestore | [`pyoxigraph`](https://pyoxigraph.readthedocs.io/), embedded, W3C-compliant — used as cross-validation gold |
| Test harnesses        | `pytest` + W3C SPARQL 1.1 DAWG runner (`tests/w3c/`) + cross-validation suite |
| Frontend              | Vite + React + TypeScript, CodeMirror SPARQL mode, Cytoscape.js graph view and an ontology-styled conceptual canvas |

## Quickstart

```bash
git clone https://github.com/arango-solutions-org/arango-sparql-py.git
cd arango-sparql-py

# 1. Install (or, with plain pip: pip install -e ".[dev,nl,service]").
#    The `dense` extra is left out: it adds PyTorch, for dense few-shot retrieval.
uv sync --extra dev --extra nl --extra service

# 2. Run the smoke tests (no DB needed)
uv run pytest -q -m "not integration and not w3c and not eval"

# 3. Boot the service (defaults to http://localhost:8000)
uv run python main.py

# 4. (optional) Stand up ArangoDB for /execute round-trips
#    (http://localhost:8532, user root, password rootpw)
docker compose up -d

# 5. (optional) Integration tests, against that local ArangoDB only: a
#    non-local ARANGO_URL (e.g. from a .env) is refused unless
#    ARANGO_TEST_ALLOW_REMOTE=1
RUN_INTEGRATION=1 uv run pytest -q -m integration

# 6. (optional) Translate a query file from the CLI
uv run arango-sparql-py translate query.rq --ontology my-schema.ttl
#    or with a saved answer of /schema/introspect, which text and vector
#    search need (docs/howto/search-indexes.md)
uv run arango-sparql-py translate query.rq --mapping-file schema.json
```

> **Dedicated database (no manual setup).** Point `ARANGO_DB` at a
> database other than `_system` (e.g. `ARANGO_DB=sparql-to-aql` in
> `.env`) and the service **auto-creates it on first boot** when it is
> missing — `main.py` runs a best-effort provisioning step outside
> public mode. ArangoDB never auto-creates databases, so this saves a
> manual step before `/connect` works. To provision out-of-band instead,
> run `uv run python scripts/ensure_database.py`; to disable the boot
> step, set `ARANGO_SPARQL_SKIP_DB_BOOTSTRAP=1`.

> **Under a governance control plane.** Set `CONTROL_PLANE_URL` and the
> service becomes a project's query tool: the project's signed context is
> the only credential, a session opens on the project's database with the
> deployment's own credential, and routes that connect elsewhere or run
> caller-written AQL are refused. A project whose database shows several
> tenants needs a mapping before it can be queried. Build the image with
> `control-plane.Dockerfile` (it needs the control plane's Python SDK as a
> named build context). See [PRD §8.7](docs/architecture/PRD.md#87-under-a-governance-control-plane).

> Sibling-repo work (porting from the legacy Foxx service or mirroring
> patterns from `arango-cypher-py`)? Run `./scripts/setup_references.sh`
> to symlink them under `references/`. Symlinks are gitignored — they
> only matter for AI agents and porting work.

## HTTP surface (current)

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` / `POST` | `/sparql` | W3C SPARQL 1.1 Protocol endpoint: content-negotiated results (JSON / XML / CSV / TSV; RDF for `CONSTRUCT` / `DESCRIBE`), and the Service Description on a `GET` with no query |
| `GET`  | `/health`, `/health/ready` | Liveness; readiness (pings ArangoDB) |
| `POST` | `/connect`, `/disconnect` | Open / close an ArangoDB session |
| `GET`  | `/connect/defaults`, `/connections` | Connection defaults for the UI; open sessions |
| `GET` / `POST` | `/connect/platform` | Session as the signed-in ArangoDB Platform user (`/connect/platform/diagnostics` explains a failure) |
| `GET`, `POST` | `/graphs`, `/session/graph` | List named graphs; scope the session to one |
| `POST` | `/translate`, `/validate` | SPARQL → AQL without running it; parse-only check |
| `POST` | `/execute`, `/execute-aql` | Run SPARQL; run AQL with the same session |
| `POST` | `/explain`, `/profile` | AQL execution plan; per-stage profile |
| `GET` / `POST` | `/schema/*` | Introspect, export and refresh the schema mapping (PRD §6.4) |
| `POST` | `/mapping/import-owl`, `/mapping/export-owl` | OWL round-trip of the mapping |
| `POST` | `/nl-translate`, `/nl-explain`, `/nl-execute`, `/nl-samples` | LLM-backed NL → SPARQL → AQL, and suggested questions |
| `GET`  | `/examples` | Example questions mined from the database's saved queries |
| `GET`  | `/control-plane/mode`, `/control-plane/context` | Whether a governance control plane is in use, and the project it opened |

[PRD §5](docs/architecture/PRD.md#5-http-surface) is the contract for each route.

## SPARQL conformance

W3C SPARQL 1.1 DAWG translation-only coverage at `main`
([`COVERAGE_REPORT.md`](tests/w3c/COVERAGE_REPORT.md)):

| Category | Coverage |
| --- | --- |
| Syntax (positive) | **100.0 %** (63/63) |
| Syntax (negative) | **67.4 %** (29/43; the 14 xfails are rdflib parser-permissiveness gaps, not translator gaps) |
| Query evaluation | **100.0 %** (239/239 in scope; federation and result-format tests are counted as out of scope) |

This measures which queries translate. What they answer is measured
separately, by running the same tests against a live ArangoDB: 137 of 191 pass,
and [`LIVE_FAILURES.md`](tests/w3c/LIVE_FAILURES.md) gives the cause of each
failure.

[`docs/SPARQL_SUPPORT_SCORECARD.md`](docs/SPARQL_SUPPORT_SCORECARD.md) lists
every SPARQL 1.1 feature with its status and restrictions. A construct the
translator does not support raises a typed error (`UnsupportedSparqlError`).
Known cases that translate but can answer differently from SPARQL are
[open issues](https://github.com/arango-solutions-org/arango-sparql-py/issues).

## Repository layout

```
arango_sparql/
  api.py                # public translate() entry point
  cli.py                # typer CLI (translate, serve, mine-examples)
  errors.py             # typed SparqlError hierarchy (E_SPARQL_*, E_SCHEMA_RESOLVE, …)
  partition.py          # translate_partition(): one leg of a federated query
  templates.py          # check query templates against a mapping
  _env.py               # central env-var resolver (ARANGO_PASSWORD, …)
  translate/
    parser.py           # rdflib parser wrapper
    visitor.py          # one visit_<NodeType> per Algebra op
    builder.py          # parameterized AQL query builder
    resolver.py         # IRI → ArangoDB collection / property resolver
    …                   # one module per concern (paths, term_joins, geo_functions, …)
  schema/               # schema detection, analyzer-backed acquisition, caches
  editor/               # shared SPARQL editor core and its vocabulary
  query_mining/         # mines saved AQL queries for example questions
  nl2sparql/            # NL → SPARQL pipeline (adapters over arango-query-core)
  service/
    app.py              # FastAPI app + CORS + public-mode guardrails
    models.py           # pydantic request/response models + _MAX_* limits
    security.py         # sessions, rate limit, SSRF guard, error redaction
    control_plane.py    # project-context mode (PRD §8.7)
    metrics.py          # Prometheus metrics on their own port
    protocol/           # content negotiation, result formats, Service Description
    routes/             # one module per route cluster (connect, sparql, protocol, schema, …)
tests/
  translate/            # parser unit tests + YAML-driven goldens
  cross/                # cross-validation against pyoxigraph
  integration/          # live ArangoDB tests (RUN_INTEGRATION=1)
  w3c/                  # W3C SPARQL 1.1 DAWG runner + COVERAGE_REPORT.md
  ldbc/                 # LDBC SNB correctness and performance harness
  security/, perf/      # threat-model tests; latency and memory budgets
  nl2sparql/eval/       # NL eval harness (slow, gated on RUN_EVAL=1)
  helpers/              # pyoxigraph fixtures, in-memory AQL-subset interpreter
ui/                     # Vite + React + TS frontend
ops/prometheus/         # reference alert rules
references/             # symlinks to sibling repos (gitignored, recreated locally)
docs/architecture/      # PRD.md = single source of truth (spec + ADRs + vision); vision.md & decisions/ are stubs
.cursor/
  rules/                # scoped Cursor rules (000-context, 100-backend, 200-testing, …)
  skills/sparql-to-aql/ # SPARQL→AQL porting recipe (read this first)
```

## Documentation

- **[`docs/architecture/PRD.md`](docs/architecture/PRD.md)** — the
  **single source of truth**: HTTP surface, supported physical schema
  shapes (document, hybrid multi-class, edge traversal, named graphs),
  NL pipeline, conformance targets, release milestones, plus the folded-in
  decision records (Appendix B) and the inception narrative (Appendix C).
- **[`docs/architecture/implementation_plan.md`](docs/architecture/implementation_plan.md)**
  — the living work-tracking plan (WP status), including the chat-first
  UI shell migration (WP-UI-SHELL). The PRD is the spec; this is status.
- **[`docs/architecture/vision.md`](docs/architecture/vision.md)** and
  **[`docs/architecture/decisions/`](docs/architecture/decisions/)** —
  redirect stubs that point into the PRD appendices (kept so old links
  resolve); do not add content there.
- **[`docs/SPARQL_SUPPORT_SCORECARD.md`](docs/SPARQL_SUPPORT_SCORECARD.md)**
  — SPARQL 1.1 support, feature by feature.
- **[`docs/howto/`](docs/howto/index.md)** — connecting SPARQLWrapper,
  Protégé, Jena, YASGUI and the Ontology Playground.
- **[`docs/BYOC_DEPLOYMENT.md`](docs/BYOC_DEPLOYMENT.md)** — deploying to the
  ArangoDB Platform's Container Manager.
- **Feature plans** —
  [search extensions](docs/architecture/search_extensions_plan.md) (text, geo
  and vector) and the [LDBC benchmark](docs/architecture/ldbc_benchmark_plan.md).
- **[`CONTRIBUTING.md`](CONTRIBUTING.md)** — dev setup, test gates,
  porting recipe pointer.
- **[`RELEASE.md`](RELEASE.md)** — published versions and how to cut a release.
- **[`SECURITY.md`](SECURITY.md)** — vulnerability reporting flow.
- **[`AGENTS.md`](AGENTS.md)** — shared contract for AI coding agents
  working on this repo (Cursor, Claude Code, Codex CLI, Copilot
  Workspace).

## License

[MIT](LICENSE). Copyright (c) 2026 Arthur Keen.
