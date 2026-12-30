# SPARQL 1.1 Support Scorecard — `arango-sparql-py`

**What this is:** a feature-by-feature accounting of how much of SPARQL 1.1 the
`arango-sparql-py` transpiler covers when translating to ArangoDB AQL, backed by
the W3C DAWG conformance harness and the deterministic golden suites.

**As of:** 2026-12-26 (`main` @ `da7efbb`, after 0.16.0) · **Measured by:**
`tests/w3c/analyze_coverage.py` + `tests/translate/*` goldens · **Legend:**
✅ Full · 🟡 Partial (works, with documented restrictions) · ⛔ Unsupported (raises
`UnsupportedSparqlError`, never wrong AQL) · ⚪ Out of scope by design

> **Refuse rather than guess.** A construct the transpiler does not support raises
> a typed `UnsupportedSparqlError` with a stable code
> (`visitor.py::visit_unknown` for a whole algebra node, `errors.py`), instead of
> AQL that would return plausible-but-wrong rows. Where a supported construct is
> known to answer differently from SPARQL, there is an
> [open issue](https://github.com/arango-solutions-org/arango-sparql-py/issues);
> the main ones are under [Known limitations](#known-limitations--roadmap).

File references name the function, in `arango_sparql/translate/` unless a path
is given.

---

## Headline

| Dimension | Score | Basis |
| --- | --- | --- |
| **W3C DAWG query-evaluation** | **100%** of in-scope (239/239, 0 fail, 0 xfail) | `tests/w3c/COVERAGE_REPORT.md` |
| **W3C DAWG syntax (positive)** | **100%** (63/63) | " |
| **Query language breadth** | ✅ SELECT/ASK/CONSTRUCT/DESCRIBE, all path operators, all aggregates, 45+ built-ins | §Feature tables below |
| **Storage-model breadth** | ✅ 4 entity models + 3 edge models + hybrids in one query | PRD §6.1 |
| **Live execution (document_edge)** | 71.7% (137/191). The other 54: 25 translator or harness bugs, 18 that need RDFS/OWL entailment (out of scope), 11 that need RDF terms the storage does not keep | `tests/w3c/LIVE_FAILURES.md` |
| **Federation (SERVICE)** | ⛔ Not supported | — |
| **SPARQL Update** | ⚪ Read-only by design (HTTP 405) | — |

The single hard number to cite is **100% W3C DAWG query-evaluation coverage of
every in-scope case** (239/239) — **zero** in-scope translation gaps and **zero**
hard failures. The only excluded cases are, honestly, not translation tests:
federation (`SERVICE`, 7) dispatches to a remote endpoint with no AQL analog, and
TSV/JSON result-serialization tests (7) check output documents the transpiler
does not emit — both counted out-of-scope alongside the Protocol / Service-Description
/ CSV suites the harness already excluded.

---

## 1. Query forms

| Feature | Status | Notes / evidence |
| --- | --- | --- |
| `SELECT` | ✅ | `visitor.py::visit_SelectQuery` |
| `ASK` | ✅ | `visitor.py::visit_AskQuery` — emits `RETURN LENGTH(...) > 0` |
| `CONSTRUCT` | ✅ | `visitor.py::visit_ConstructQuery`; incl. `CONSTRUCT WHERE {}` short-form. Empty WHERE rejected |
| `DESCRIBE` | 🟡 | `visitor.py::visit_DescribeQuery`; bare `DESCRIBE <iri>` and `DESCRIBE ?v WHERE`. Needs a resource list. **Restrictions** (issue #166): edges are not described, attribute keys come back as relative predicate IRIs, and `LIMIT` or a `GRAPH` pattern fails |

## 2. Graph patterns

| Feature | Status | Notes / evidence |
| --- | --- | --- |
| Basic Graph Pattern (BGP) | ✅ | `visitor.py::visit_BGP`, incl. empty-BGP identity semantics |
| Join | ✅ | `visitor.py::visit_Join`. A join compares RDF terms, not AQL values: one the stored data cannot decide is refused (`term_joins.py`, `term_boxes.py`, PRD §6.6) |
| `UNION` | ✅ | `visitor.py::visit_Union` → `union_paths.py` |
| `MINUS` | ✅ | `visitor.py::visit_Minus` → `minus_exists.py`. A subject shared with the outer row is joined to it even when the probe types it again (`?s a :C`; until 2026-10-20 that probe ignored the outer row, issue #51). An `OPTIONAL` inside it that re-binds an edge variable is compatible when *some* edge matches (or none exists); it compared the first edge only (issue #52) |
| `FILTER` | ✅ | `visitor.py::visit_Filter`; `=`, `!=`, `IN`, `NOT IN` and `sameTerm` compare terms (`term_filters.py`) |
| `FILTER EXISTS` / `NOT EXISTS` | ✅ | `minus_exists.py::emit_exists_filter` |
| `GRAPH` (named graphs, IRI + var) | ✅ | `visitor.py::visit_Graph` (storage model per ADR-0001) |
| `BIND` | ✅ | `visitor.py::visit_Extend` |
| `VALUES` (incl. empty) | ✅ | `subselect.py::_emit_values`. A type pattern on a VALUES (or BIND) variable joins to its value (it crossed every document of the class until issue #51) |
| Sub-`SELECT` | ✅ | `visitor.py::visit_ToMultiSet` → `subselect.py::_emit_subselect` |
| `OPTIONAL` (LeftJoin) | 🟡 | `visitor.py::visit_LeftJoin`. A plain body is inlined; any other body (`UNION`, `BIND`, `EXISTS`, a sub-`SELECT`, a nested `OPTIONAL`, a subject the required side does not bind) is a correlated subquery (`optional_subquery.py`). An object-property (edge) OPTIONAL yields one solution per matching edge, or one unbound when none matches (until 2026-10-20 it kept the first edge only, issue #48). Under the resolver's `fan_out_list_values`, or for an attribute the mapping declares multi-valued (`phys:multiValued` / CSI 1.2 `multiValued`, CDF #220), an attribute OPTIONAL likewise yields one solution per list element, as a required triple does (issue #53). **Restriction:** a variable predicate in a plain one-triple body (`OPTIONAL { ?s ?p ?o }`) is refused. On a triples table, a cross-subject OPTIONAL is a native left join (`optional_crosssubject.py`) |

## 3. Property paths

All five rdflib path classes are handled (`paths.py`).

| Operator | Status | Notes / evidence |
| --- | --- | --- |
| Sequence `/` | ✅ | `paths.py::_emit_sequence_path` |
| Inverse `^` | ✅ | `paths.py::_emit_inverse_path` |
| Alternative `\|` | ✅ | `paths.py::emit_path_triple` → `union_paths.py::emit_alternative_path` |
| Zero/one-or-more `*` `+`, zero-or-one `?` | ✅ | `paths.py` (`_emit_mul_path`). A union of fixed-length arms up to `SchemaResolver.property_path_max_depth` (default 10). A `*` / `+` path that reaches a node past that limit is refused at run time, never truncated: the AQL walks one repetition more and stops with `FAIL` (ArangoDB ERR 1569, message `E_SPARQL_PATH_DEPTH: …`) when that walk finds a pair the arms did not (issue #183; until then the answer was silently short). Cycles are not refused. With a free subject and a fixed object (`?s :p+ :b`) the check covers every subject the arms scan, so a long chain elsewhere refuses it too. **Complete, no limit:** `:p*` / `:p+` (and `^:p+`, and `(^:p)+` / `(^:p)*` to a bound object or between free ends) over an object property in an edge collection of its own, with no edge type test, is one breadth-first traversal per start (`uniqueVertices: "global"`), answered in full at any length with no depth check (`paths.py::_emit_edge_closure_arm`); tenant, named-graph, domain and bound/constant-end handling are those of the arms. **Still limited and refused past the limit:** a property stored as a document attribute, a shared edge collection with a type field, a sequence or alternative inside the repetition (`(:p/:q)+`), a reified relationship, a triple store, a path whose end is a document the query already holds while its start is free (`?o a :C . ?s :p+ ?o`), and `:x (^:p)+ ?y` / `(^:p)*` from a bound subject, which the arms walk backwards from `:x` (write `?y :p+ :x` or `:x ^:p+ ?y` for the complete walk). Evidence: `tests/cross/test_path_depth_cross.py`, `tests/cross/test_edge_closure_cross.py`, `tests/integration/test_path_depth_live.py`, `tests/integration/test_edge_closure_live.py` |
| Negated property set `!` | 🟡 | `paths.py::_emit_negated_path`. Forward arms only: an inverse arm (`!(^:p)`, `!(:p\|^:q)`) is refused. It scans the attributes of the subject's document, so relationships kept in edge collections are not returned (W3C `pp10`) |

**Caveats:** over **RPT-mapped** subjects, paths other than `!` are supported in a
pure triple store and refused in a mapping that also has documents
(`paths.py::_rpt_path_unsupported`); `!` is always refused there. A few
deeply-nested combinations inside `*`/`+`/`?` or `!(...)` are rejected rather than
mis-translated.

## 4. Solution modifiers

| Feature | Status | Notes / evidence |
| --- | --- | --- |
| `ORDER BY` | ✅ | `visitor.py::visit_OrderBy`. Strings sort by ArangoDB's collation, not by code point (issue #83) |
| `DISTINCT` | ✅ | `visitor.py::visit_Distinct`. With `LIMIT`/`OFFSET`, the rows are de-duplicated *before* the slice, as SPARQL's `Slice(Distinct(…))` requires (until 2026-10-16 the slice ran first, issue #39) |
| `LIMIT` | ✅ | `visitor.py::visit_Slice` |
| `OFFSET` | 🟡 | Supported **with** `LIMIT`; `OFFSET` without `LIMIT` is rejected (`visitor.py::_apply_slice`) |
| `GROUP BY` | ✅ | `visitor.py::visit_AggregateJoin` |
| `HAVING` | ✅ | `visitor.py::visit_Filter` (Filter after aggregation) |
| Projection / SELECT expressions | ✅ | `visit_Project` / `visit_Extend` |
| `REDUCED` | ⛔ | No handler — falls through to `UnsupportedSparqlError` |

## 5. Aggregates

| Aggregate | Status | Notes / evidence |
| --- | --- | --- |
| `COUNT` (incl. `DISTINCT`, `COUNT(*)`) | ✅ | `visitor.py::visit_AggregateJoin`. Counts only the solutions where the argument has a value: an unbound variable is null on the AQL side and AQL's counts include null, so `COUNT(expr)` is `SUM(expr != null ? 1 : 0)` and `COUNT(DISTINCT expr)` is `UNIQUE` with the null removed. `WITH COUNT INTO` is kept for `COUNT(*)` and for a scanned document's identity, which every row binds (until 2026-10-19 every lone `COUNT` counted rows, issue #46) |
| `SUM` / `MIN` / `MAX` / `AVG` | ✅ | Over a GROUP BY variable too: aggregate arguments read the pre-COLLECT value (`aggregates.py::_aggregate_arg_expr`), because the COLLECT key alias is not visible inside `AGGREGATE` (it was ArangoDB ERR 1512 until 2026-10-20). Ungrouped over no rows, `SUM`/`AVG` read as 0, as SPARQL's Sum and Avg of an empty group are (issue #49). An unbound value inside the group (an OPTIONAL / UNION / VALUES `UNDEF` binding) makes the result unbound, as in SPARQL; a required triple's stored null is still skipped (issue #59) |
| `SAMPLE` | ✅ | A Sample of a GROUP BY variable is a COLLECT key; an explicit `SAMPLE(?x)` of anything else picks one value per group (`MAX`); until 2026-10-20 it was grouped on, one row per distinct value (issue #58) |
| `GROUP_CONCAT` (+ `DISTINCT`, `SEPARATOR`) | ✅ | An unbound value in the group makes the result unbound, as for SUM / AVG / MIN / MAX (issue #59) |

**Caveat:** `DISTINCT` is supported on `COUNT` and `GROUP_CONCAT` only;
`DISTINCT SUM/AVG/MIN/MAX` is rejected, and so is `COUNT(DISTINCT *)`, which used to count 1 whatever the data.

## 6. Expressions & built-in functions

**Operators — ✅ complete:** relational `= != < <= > >=`, `IN` / `NOT IN`,
logical `&& || !`, arithmetic `+ - * /` (`expressions.py::translate_expr`), and `xsd:dateTime ± xsd:duration`
(`date_arithmetic.py`).

**Built-in functions — 45+ supported** (`filter_builtins.py`):

- **Strings:** `STR` `LCASE` `UCASE` `STRLEN` `CONTAINS` `STRSTARTS` `STRENDS`
  `CONCAT` `SUBSTR` `STRBEFORE` `STRAFTER` `REPLACE` `ENCODE_FOR_URI` `REGEX`
- **Lang/type:** `LANG` `LANGMATCHES` `DATATYPE` `STRDT` `STRLANG`
- **Logic/conditional:** `BOUND` `IF` `COALESCE` `EXISTS` `NOT EXISTS`
- **Term tests:** `sameTerm` `isLiteral` `isURI`/`isIRI` `isBLANK` `isNUMERIC`
- **Constructors:** `IRI`/`URI` `BNODE` `UUID` `STRUUID`
- **Numeric:** `ABS` `CEIL` `FLOOR` `ROUND` `RAND`
- **Date/time:** `NOW` `YEAR` `MONTH` `DAY` `HOURS` `MINUTES` `SECONDS` `TZ`
  `TIMEZONE`
- **Hash:** `MD5` `SHA1` `SHA256` `SHA512`
- **Casts:** typed-literal constructor casts via the `Function` node path

**Gaps:** AQL has only the case-insensitive flag, so `REGEX`/`REPLACE` flags other
than `i` are **ignored, with a `W_REGEX_FLAGS_DROPPED` warning** on the response:
such a query runs and can match differently. Some builtins return a value where
SPARQL raises a type error (issues #82, #255).

**Dataset clauses:** `FROM` and `FROM NAMED` are **ignored, with a
`W_DATASET_CLAUSE_IGNORED` warning**: the query reads the whole dataset. So are
the protocol's `default-graph-uri` and `named-graph-uri` parameters on `/sparql`.
Use a `GRAPH` pattern to read one named graph.

**Search extensions** (not part of SPARQL 1.1; contract in PRD §6.9):

- **Geospatial:** four GeoSPARQL functions, `geof:distance`, `geof:sfWithin`,
  `geof:sfIntersects` and `geof:sfContains`, each taking a stored geometry and a
  WKT constant (`translate/geo_functions.py`). Any other `geof:` name is refused
  (`E_GEO`). A geometry in the results is a `geo:geoJSONLiteral`, or a
  `geo:wktLiteral` where the mapping says it is stored as WKT.
- **Text:** `fn:matchesText` on every route of the service, over the ArangoSearch
  views its schema analysis finds (`service/search.py`). A property with no such view
  is refused (`E_SEARCH_INDEX_MISSING`);
  [`howto/search-indexes.md`](howto/search-indexes.md) shows how to add one. A
  library caller registers the handler itself.
- **Vector:** `fn:nearText` on every route of the service, over the vector indexes
  its schema analysis finds, once an operator enables an embedding provider
  (`service/embeddings.py`). It is off by default and then refused
  (`E_EMBEDDING_UNAVAILABLE`). The answer is approximate and says so. A library
  caller registers the handler (`translate/near_text.py`) with an embedding
  function of its own. Status and order of work:
  [`search_extensions_plan.md`](architecture/search_extensions_plan.md).

## 7. Term types / RDF

| Feature | Status | Notes / evidence |
| --- | --- | --- |
| IRIs | ✅ | bound with a `uri` hint |
| Blank nodes (BGP-scoped, `_:` skolem) | ✅ | `visitor.py::_substitute_bnode_existentials`; RPT `_:` convention |
| Literals (typed + language-tagged) | 🟡 | Parsed and usable in FILTER; PG/LPG **storage flattens language tags** and does not carry a plain-vs-`xsd:string` distinction, so some live-execution cases diverge (`tests/w3c/LIVE_FAILURES.md`) |
| Datatypes | 🟡 | `DATATYPE`/`STRDT`/casts supported; no literal-typing carrier in PG/LPG storage |

## 8. Federation — `SERVICE`

⛔ **Unsupported (explicit).** `ServiceGraphPattern` has no visitor and hits the
`UnsupportedSparqlError` boundary. Federation dispatches to a *remote* SPARQL
endpoint at run time — no AQL analog — and is explicitly out of scope in
`docs/architecture/proposals/federation-entry-point.md`. The W3C `service/`
suite (7 cases) is therefore counted out-of-scope, like the Protocol /
Service-Description suites, not as a translation gap.

## 9. SPARQL Update

⚪ **Read-only by design.** `INSERT` / `DELETE` / `LOAD` / `CLEAR` / `CREATE` /
`DROP` / `COPY` / `MOVE` / `ADD` are detected and rejected with **HTTP 405** at
the protocol layer (`arango_sparql/service/protocol/update_detect.py`). No update
algebra exists. The W3C Update suites (93 evaluation + 55 syntax) are counted as
out-of-scope, not failures.

---

## 10. Physical / storage-model coverage (the differentiator)

Unlike a fixed triple-store, the transpiler emits AQL against **whatever ArangoDB
layout the data already uses** — and can mix layouts in a single query
(PRD §6.1).

| Model | Status | Notes |
| --- | --- | --- |
| **PG** — `COLLECTION` (one collection per class) | ✅ | `bgp_select.yml` |
| **LPG** — `LABEL` (shared collection + `typeField`) | ✅ | `edge_traversal.yml`, cross tests |
| **RPT** — `_triples` (subject/predicate/object rows) | ✅ reads · 🟡 property paths only in a pure triple store, no `!` | `rpt.yml` |
| **DOCUMENT** — plain, no discriminator | ✅ | derived from collection name |
| **Hybrid** — ≥2 models joined in one BGP | ✅ | `hybrid.yml` — a capability the legacy Foxx service could not do |
| **Edge styles** — DEDICATED / GENERIC_WITH_TYPE / RPT_EDGE | ✅ | `edge_traversal.yml` |
| **Sharding / multitenancy** | ✅ | `sharding.yml`, `multitenancy.yml` (cross-tenant joins rejected) |

---

## Known limitations & roadmap

The W3C harness buckets every remaining gap by what it would take to close it.

**In-scope algebra gaps: none.** Every W3C query-evaluation case that is a
translation test now translates (239/239). The former 9 "algebra xfails"
resolved to 7 federation (`SERVICE`) cases + 2 TSV/JSON result-format cases —
none of which are translation tests — now correctly counted out-of-scope.

**Wrong answers we know about.** These translate and can differ from SPARQL:
string order and comparison use ArangoDB's collation (#83); builtins and
comparisons accept wrong-typed arguments (#82, #255); constants in a triple
pattern match by value, not by term (#277); an IRI stored as several documents is
read from one of them in some shapes (#105); in a mapping that mixes documents and
triples, a typed subject reads only its own store (#202). The
[issue list](https://github.com/arango-solutions-org/arango-sparql-py/issues) is
the full record.

**Also unsupported (deliberate refusals):** `REDUCED`, `OFFSET` without `LIMIT`,
`DISTINCT` on aggregates other than `COUNT` and `GROUP_CONCAT`, inverse arms in a
negated property set, and property paths on RPT subjects outside a pure triple
store.

**Not the transpiler's job (`rdflib` = 14 xfails, live entailment gaps):** the 14
negative-syntax xfails are rdflib parser disagreements. The live-execution
remainder includes 18 cases that need **RDFS/OWL entailment** (subClassOf,
subPropertyOf, domain/range reasoning), a reasoning layer outside v1 scope, and 11
that need language tags or term kinds the storage does not keep. The other 25 are
bugs in the translator or the live harness, listed one by one in
`tests/w3c/LIVE_FAILURES.md`.

**Out of scope by design:** SPARQL 1.1 Update, Protocol conformance beyond the
query endpoint, Service Description, federation (`SERVICE`), and result-format
serialization tests (CSV / TSV / JSON output). Result serialization is a
service-layer concern (content negotiation, PRD §3.2), not a translation one.

---

## Methodology & reproduction

```bash
# Translation-only W3C coverage (no DB needed) — regenerates COVERAGE_REPORT.md
python tests/w3c/analyze_coverage.py --write

# Full W3C pytest run
pytest -q tests/w3c -m w3c

# Deterministic feature goldens (one YAML per feature area)
pytest -q tests/translate

# Live execution against a real ArangoDB (canonical baseline)
RUN_INTEGRATION=1 python tests/w3c/analyze_coverage.py --live --profile document_edge --write
```

A feature counts as **supported** when the visitor produces non-empty AQL without
raising `UnsupportedSparqlError` **and** a golden or W3C case pins the emitted
AQL / binding result. `pyoxigraph` is the W3C ground truth for cross-validation:
the same SPARQL runs against pyoxigraph and against the transpiled AQL, and the
bindings are compared. Sources of truth: `tests/w3c/COVERAGE_REPORT.md`,
`tests/translate/*.yml`, PRD §3.1 / §6.1.
