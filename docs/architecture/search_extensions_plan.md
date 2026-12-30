# Search extensions — text, geospatial and vector search in SPARQL

**Status:** Accepted 2026-12-25 (decisions in §9); in progress
**Date:** 2026-12-25
**Implements:** [`PRD.md`](./PRD.md) §6.9, the contract, and ADR-0004 (Appendix B.4). Where this plan and §6.9 differ, §6.9 wins
**Work packages:** `WP-EXT-*` (tracked in [`implementation_plan.md`](./implementation_plan.md))
**Follows:** contextual-data-fabric (CDF) ADR-0013, accepted 2026-10-30, which
fixes the vocabulary and says which repository owns which part

---

## 1. Goal

A user of the workbench, `/sparql`, the Python API or the NL pipeline can ask:

- **text**: "tickets that mention a late delivery"
- **geo**: "sites within 5 km of the depot"
- **vector**: "tickets that sound like the customer is frustrated"

Each question runs on the matching ArangoDB index, or is refused with a reason.
It never returns a silently wrong answer.

### Where we start

| | Python API | Service, UI, CLI | Editor | NL | Live tests |
| --- | --- | --- | --- | --- | --- |
| Text | ✅ `text_match_handler` | ❌ | ❌ | ❌ | ✅ |
| Geo | ✅ four `geof:` functions | ✅ the queries run, and a geometry in the results is a `geo:geoJSONLiteral` | ❌ | ❌ | ✅ |
| Vector | ⚠️ example handler in a test; failed live until WP-EXT-VECFIX (§2, F1) | ❌ | ❌ | ❌ | ❌ |

CDF's Arango adapter already uses `text_match_handler`, so its behaviour and
signature must stay compatible.

---

## 2. What was measured

Probes ran on throwaway `arangodb:3.12.12` containers (5,000 documents, 16-dimension
random vectors), through python-arango. These findings shape the design; each
becomes a live regression test.

| # | Finding | Consequence |
| --- | --- | --- |
| F1 | **The seam's vector query fails when the score is selected.** It writes `APPROX_NEAR_COSINE(…)` in both `SORT` and `RETURN`; ArangoDB answers ERR 1554. `LET s = … SORT s DESC LIMIT k RETURN s` works. The golden test pins the failing text | Bind the score with `LET` before `SORT` |
| F2 | **Two `FILTER`s before the vector `SORT` fail** (ERR 1554); one `FILTER a AND b` works. A class discriminator, a graph scope and a tenant scope each add a `FILTER` | Merge every pre-search filter into one |
| F3 | **`GEO_DISTANCE(p, null) <= r` is true.** Without a geo index, a site with no location is "within 5 km". With the index it is left out, so the answer depends on the plan | Always emit `x != null AND x <= r`. It still uses the index |
| F4 | A ternary null guard (`d.loc == null ? null : …`), and arithmetic on the distance (`/ 1000`), both lose the geo index **and** bring back F3 | Do not reuse `_strict_call`'s guard; convert units on the constant, not on the distance |
| F5 | `SORT GEO_DISTANCE(…)` without an index puts documents with no location **first** | Nearest-first queries need the same null guard |
| F6 | `GEO_CONTAINS(polygon, point)` on a square's boundary is true on the west and north edges and false on the east one; OGC `sfWithin` is false on all. Squares that share only an edge do not intersect; in OGC they do | Document it; pin with a test (decision 4) |
| F7 | A WKT string stored in a document gives distance `null` and a warning, not an error | Refuse a property declared as WKT |
| F8 | Vector indexes need the server flag `--vector-index`. Without it, `APPROX_NEAR_COSINE` is an *unknown function* | Detect it and refuse by name; CI needs a flagged server |
| F9 | With default `nProbe` = 1, recall@10 was 0.2; 0.8 at 5 and 1.0 at 20 (20 lists; random vectors are a hard case) | `nProbe` is configurable, and recall is tested |
| F10 | A non-sparse vector index rejects a document without an embedding | Fixtures and docs must say so |
| F11 | **An unregistered extension IRI is translated as an ordinary predicate**: seven loops over a `Document` collection instead of an error | Refuse reserved namespaces (WP-EXT-SAFE) |
| F12 | `pyoxigraph` 0.5.13, our pinned oracle, evaluates `geof:distance` and `geof:sfWithin` | Geo gets a real ground truth |
| F13 | **`GEO_DISTANCE` measures between centroids.** A point inside a polygon was 33 km from it, and a point on a line 34 km. `pyoxigraph` gives no value for either | Distance between points only: `loc.type == "Point"` as a conjunct keeps the index, as a ternary it does not |
| F14 | **A clockwise ring means everything outside it.** `sfWithin` with a clockwise polygon returned the far site and dropped the near one. `pyoxigraph` ignores direction, as WKT does | Write outer rings counter-clockwise |
| F15 | ArangoDB answers null for a ring that is open or crosses itself, so the query comes back empty; it accepts latitude 91. An edge from 179° to -179° is 2° wide to ArangoDB and 358° to `pyoxigraph` | Check constants when translating, and refuse all three |
| F16 | `GEO_INTERSECTS` between points and lines is false for a point on the line, and with an index the whole query fails (HTTP 501) | `sfIntersects` takes only polygon constants, which worked against every stored type |
| F17 | `NOT GEO_CONTAINS(p, null)` is true. A geo index serves `GEO_CONTAINS(const, d.loc)` and `GEO_INTERSECTS(const, d.loc)` as `FILTER` conjuncts, but not `GEO_CONTAINS(d.loc, const)`, nor a containment test read through a `LET` | Null-test the result under negation, but only as F23 says; constant first; `sfContains` has no index |
| F18 | **Some bad polygons get a wrong answer, not null.** A point in both of two nested polygons of a `MULTIPOLYGON` is reported outside, and a hole inside a hole is reported inside | Refuse polygons that overlap and holes inside holes |
| F19 | A thin ring with long edges can be counter-clockwise on a flat map and clockwise on the sphere. The usual shoelace test then turns it inside out | Judge the direction on the sphere |
| F20 | ArangoDB takes a pole written with two longitudes for two points, and answers null for rings that meet there | Write one longitude per pole |
| F21 | **In `arango-cypher-py`, vector and text search fail at run time.** `arango.approx_near_cosine` with `ORDER BY … LIMIT` gave ERR 1554 in the three forms tried; `arango.phrase` and `arango.bm25` gave HTTP 501, because nothing emits `SEARCH`. Its tests check only the AQL text | §7.1 |
| F22 | Its `arango.geo_*` functions guard null in comparisons (F3 does not apply), but it writes `NOT` as `== false`, so with a geo index "not inside" returned nothing (F23). A clockwise polygon parameter returned the opposite sites, a self-crossing one returned none, and distances to polygons are centroid distances (F13–F15) | §7.1 |
| F23 | **With a geo index, a comparison on a geo test is ignored.** `GEO_CONTAINS(…) == false`, `!= true`, `== null` and `!= null AND NOT GEO_CONTAINS(…)` are all planned as `GEO_CONTAINS(…)`, so a "not inside" query returns nothing. `GEO_INTERSECTS` and `(GEO_DISTANCE(…) <= r) == false` do the same. It happens through a `LET` too, and on 3.11.14 as well as 3.12.12 | Negate as `IS_BOOL(x) AND NOT x`, and test a positive match as `IS_BOOL(x) AND x`. Both give the right rows with and without an index, and the positive form still uses it. Never compare a geo test with `==` or `!=` |
| F24 | **A geo index scan inside an outer loop loses rows.** In `FOR o … LET p = (FOR d IN c FILTER d.n == o.n FILTER GEO_DISTANCE(…) <= r …)` only the first `o` gets an answer, with or without `LIMIT`; a join with `LIMIT` does the same. It happens on 3.11.14 and 3.12.12. On 3.11.14, `GEO_CONTAINS` and `GEO_INTERSECTS` there never return, and `maxRuntime` does not stop them; on 3.12.12 they are right. Where the scanned document's loop comes first, every plan ArangoDB considers keeps it outermost | Write the form the index serves only for the document of the query's first loop. Everywhere else hide the call in a ternary, which no index serves |
| F25 | **A geo index made without `geoJson: true`, the default, breaks GeoJSON queries.** ArangoDB uses it for `GEO_DISTANCE(c, d.loc)`, `GEO_CONTAINS` and `GEO_INTERSECTS` on a GeoJSON attribute, and finds no documents. For a `[lon, lat]` array it swaps the axes: it returned the wrong document and missed the right one. No index hint prevents it. 3.11.14 and 3.12.12 | The analyzer reads the flag and leaves it out of the mapping, so the service adds it to its own analysis (§7). Where it is false, use the form no index serves, and say so. Write an array as `[d.loc[0], d.loc[1]]`, which only an index with the flag serves |
| F26 | An index on two fields, latitude first, serves `[d.lon, d.lat]`, nested fields included, and nearest-first order. One with the longitude first is not used. An array of three numbers is a point to the functions but is not in the index | Answer pairs from the index; take only arrays of two |
| F27 | **Even a sparse vector index refuses an explicit `null`.** Creating one on a collection where a document has `e: null` fails (ERR 17); the attribute has to be missing | Documents without an embedding must leave the attribute out |
| F28 | Against a zero vector, cosine and inner product score every document 0. The wrong sort direction, or the function of another metric than the index's, fails the query (ERR 1554); a vector of the wrong length does too (ERR 1542). `nProbe` above the number of lists is fine | Refuse a zero vector and a wrong length when translating; take the function and direction from the index's metric |

F13–F17 were measured in WP-EXT-SPEC, F18–F22 in WP-EXT-GEO-WKT, F23 in WP-CY-DATA and
F24 in WP-EXT-GEO-FN, F25–F26 in WP-EXT-GEO-MAP and F27–F28 in WP-EXT-VEC, on the same version. F21 and F22 used `arango-cypher` at 9633045.

---

## 3. Language design

rdflib 7.6 already parses every form below, so there is no grammar work.

### 3.1 Geo: standard GeoSPARQL functions

```sparql
PREFIX geo:  <http://www.opengis.net/ont/geosparql#>
PREFIX geof: <http://www.opengis.net/def/function/geosparql/>
PREFIX uom:  <http://www.opengis.net/def/uom/OGC/1.0/>

SELECT ?site ?d WHERE {
  ?site a :Site ; :location ?loc .
  BIND(geof:distance(?loc, "POINT(13.40 52.50)"^^geo:wktLiteral, uom:metre) AS ?d)
  FILTER(?d <= 5000)
} ORDER BY ?d LIMIT 10
```

| Function | AQL | Version 1 |
| --- | --- | --- |
| `geof:distance(?g, literal, uom:metre)` | `GEO_DISTANCE` | ✅ between points (F13), wherever a number may stand; the index serves `<`, `<=` and nearest-first |
| `geof:sfWithin(?g, literal)` | `GEO_CONTAINS(literal, ?g)` (arguments swap) | ✅ polygon literals |
| `geof:sfContains(?g, literal)` | `GEO_CONTAINS(?g, literal)` | ✅ for stored polygons, without an index (F17) |
| `geof:sfIntersects(?g, literal)` | `GEO_INTERSECTS(literal, ?g)` | ✅ polygon literals (F16) |
| `sfTouches`, `sfCrosses`, `sfOverlaps`, `buffer`, … | no AQL equivalent found | ❌ refused by name |
| Two variables (a spatial join) | possible, but can be quadratic | ❌ refused in version 1, as in ADR-0013 |

WKT constants become GeoJSON bind values at translation time. Longitude comes
first (CRS84). Any other CRS prefix or unit is refused, because EPSG:4326 swaps
the axes and would be silently wrong.

### 3.2 Text and vector: magic properties

```sparql
PREFIX fn: <urn:arango-sparql:fn#>

(?ticket ?score) fn:matchesText (:body "late delivery" 10) .            # limit optional
(?ticket ?score) fn:nearText    (:body "the customer is frustrated" 20) . # k required
```

The shapes and local names match CDF's `cdf:matchesText` and `cdf:nearText`. The
library core keeps knowing no namespace. The **service** registers handlers under
`fn:` (decision 1); CDF keeps registering its own.

The argument names the *text* property. The mapping says which embedding attribute
and which model stand behind it.

### 3.3 Semantics to state in the spec

- **Top-k runs before the rest of the pattern.** "10 nearest tickets, open only" can
  return fewer than 10. The spec and the editor hover both say so.
- **Vector results are approximate**, and the response says so.
- **A geometry in the results** is a `geo:geoJSONLiteral`, not an untyped object.
- **Errors** keep `E_PREDICATE` for seam refusals and add `E_GEO`,
  `E_SEARCH_INDEX_MISSING` and `E_EMBEDDING_UNAVAILABLE`.

---

## 4. Work packages

Each row is one small pull request that ships with its spec text and tests.

### Phase 0 — Foundation

| WP | Change | Done when |
| --- | --- | --- |
| **WP-EXT-SPEC** ✅ | PRD §6.9 and ADR-0004 (vocabulary and ownership); §5 says which other sections wait for their feature | ADR-0004 records the decisions in §9 |
| **WP-EXT-VECFIX** ✅ | Fix F1 and F2 in the seam: `LoopPlan` scores become a `LET`; pre-search filters merge into one; correct the golden | The seam's vector query runs on a flagged server, with and without the score, on `COLLECTION` and `LABEL` classes |
| **WP-EXT-SAFE** ✅ | Refuse unregistered IRIs in `fn:` and `geof:` (F11), and a registered predicate inside a property path, which had the same fault | "Did you mean `fn:matchesText`?" instead of a nonsense query; other unknown IRIs behave as before |
| **WP-EXT-CI** ✅ (with WP-EXT-VECFIX) | A second ArangoDB started with `--vector-index`: compose profile `vector`, also used by CI, because GitHub `services:` cannot pass server arguments | Vector tests run on every PR, never silently skipped |
| **WP-EXT-DATA** ✅ | The "field service" fixture, its loader and the scale-set generator (§8.1) | Loads in both layouts and in pyoxigraph with equal counts |

### Phase 1 — Geo

| WP | Change | Done when |
| --- | --- | --- |
| **WP-EXT-GEO-WKT** ✅ | `arango_query_core.geometry`, released in 0.3.2: WKT or GeoJSON → checked GeoJSON (POINT, LINESTRING, POLYGON and their MULTI forms). It lives there because `arango-cypher-py` needs it too (§7.1). No new dependency. Here: raise the `arango-query-core` floor to the release that has it, and map its `GeometryError` to `E_GEO` | Bad WKT, other CRS, out-of-range coordinates and the rings of F15, F18 and F20 are refused or repaired; either ring direction gives one answer (F14, F19); on random shapes, ArangoDB answers null for none that is accepted |
| **WP-EXT-GEO-FN** ✅ | `translate/geo_functions.py`, called from `translate_function`, with the null-safe shapes from F3–F5, F13, F17, F23 and F24; the advisory `W_SCHEMA_GEO_INDEX_MISSING` | Goldens; answers equal pyoxigraph's, with and without the index; the plan contains an `IndexNode` where §6.9.2 says so |
| **WP-EXT-GEO-MAP** ✅ | Read `geometry` from the mapping: `encoding`, `fields`, `model`, `srid`. GeoJSON, `[lon, lat]` and separate latitude/longitude fields run; WKT and planar are refused. `translate/stored_geometry.py` turns bare numbers into GeoJSON where they are read. Also avoids the index of F25 | Reader accepts the key **before** the analyzer writes it (§7); each encoding answers as pyoxigraph does, with and without its index, and beside a misleading one |
| **WP-EXT-GEO-OUT** ✅ | Return geometries as `geo:geoJSONLiteral` in JSON, XML, CSV and TSV, and in `CONSTRUCT` and `DESCRIBE`; `geo:wktLiteral` and `rdf:JSON` where the mapping says so (`geometry_terms.py`). Refuse a GeoJSON constant compared with stored data, which would match nothing | Round-trip tests per format, read by pyoxigraph and rdflib; stored as WKT, the terms are pyoxigraph's |

### Phase 2 — Text for everyone

| WP | Change | Done when |
| --- | --- | --- |
| **WP-EXT-CATALOG** ✅ | `arango_query_core.search_catalog`, released in 0.3.3: which `Class.property` supports text, geo or vector, through which index, and the reading of views, analyzers and index details from the database. Here: `schema/search_catalog.py`, the analysis records what it reads, the live fingerprint notices a changed view, and `text_match_handler` takes several views per collection | What it records is what a search on the server finds, for each way a view can index a field; an analysed field service database answers the text questions from the catalog. Its users are WP-EXT-SERVICE, WP-ED-VOCAB and WP-EXT-NL-PROMPT |
| **WP-EXT-SERVICE** ✅ | `fn:matchesText` registered from the catalog in **both** resolver paths, `service/mapping.py` (RPC) and `routes/protocol.py` (`/sparql`), by `service/search.py`; `E_SEARCH_INDEX_MISSING`; the advisory `W_SEARCH_LIMIT_FIRST` (`translate/search_limits.py`); `sd:extensionFunction` and `sd:propertyFeature` in the Service Description | The same query gives the same AQL on every route that translates (PRD §6.9.4, which also lists the known limits). Live, from `/connect`: the field service text questions in both layouts, and a limit that counts only the tenant's own matches |
| **WP-EXT-CLI** ✅ | `translate --mapping-file`: a saved answer of `/schema/introspect` names the views and indexes, so no format of its own is needed. Refusals and advisories go to standard error, and `--tenant` scopes the rows | A text query translates offline, to the AQL `/translate` gives for the same schema, also from an analysed database (PRD §6.9.4) |
| **WP-EXT-TEXT-PLUS** | *Optional:* `fn:matchesPhrase`, `fn:matchesAny` | Live tests with stemming |

### Phase 3 — Editor (§6)

WP-EXT-ED-VOCAB ✅, WP-EXT-ED-CORE ✅, WP-EXT-ED-UI ✅.

### Phase 4 — Vector

| WP | Change | Done when |
| --- | --- | --- |
| **WP-EXT-VEC** ✅ | `near_text_handler(indexes, embed)` in `translate/near_text.py`: cosine, L2 and inner product with the right sort direction, and `nProbe` (20 unless the caller says otherwise). The caller supplies `embed`, so the translator never calls a model provider itself. A mapping's `embedding` key says which text the vectors are of (`of`) and which model made them (`space`); `arango_query_core.search_catalog` reads it, and `vector_indexes(catalog)` gives the handler its indexes | Exact top-k on the fixture for each metric, in both layouts, also through an analysed database; recall@10 of 1.0 on the scale set at the default `nProbe`, 0.63 at ArangoDB's |
| **WP-EXT-EMBED** ✅ | `service/embeddings.py`: any server with OpenAI's `POST /embeddings`, a model per embedding space, timeout, cache, dimension check. The operator links a text to its embeddings in `EMBEDDING_SPACES`, per database, because neither an analysis nor a request can state it. `fn:nearText` on every route; `W_SEARCH_APPROXIMATE`. `/sparql` runs in a worker thread, so that a slow provider does not hold up other requests (#80) | A wrong model or dimension is refused; provider failure is a typed error, not a 500 |
| **WP-EXT-PRIVACY** ✅ (with WP-EXT-EMBED) | PRD §17: query text now goes to an embedding provider. Off by default, opt-in per deployment, with an address and key of its own; threats T22 and T23 | Privacy tests extended; vectors and query text stay out of logs |

### Phase 5 — Natural language

| WP | Change | Done when |
| --- | --- | --- |
| **WP-EXT-NL-PROMPT** | Use arango-query-core's existing `HostExtensions` / `HostPredicate`, filled from the catalog. Reword the "no vendor extensions" rule so it permits listed predicates only | With no search index, the prompt is byte-identical to today's |
| **WP-EXT-NL-EVAL** | A separate search corpus with its own gate; few-shot examples kept disjoint from it | No regression on the existing baseline; false use of search predicates is measured |

### Later, on demand

- Hybrid text + vector ranking. Reciprocal rank fusion worked in one AQL query in
  the probe, but it needs a new `LoopPlan` form.
- Spatial joins, "near this entity", more than one search per query, and search
  over sharded classes or triples tables.

**Order.** Phase 0 comes first. Phases 1 and 2 are independent. Phase 3 needs
WP-EXT-CATALOG. Phase 4 needs Phase 0 and the catalog. Phase 5 follows whichever
predicates have shipped. This matches ADR-0013's order: text, then geo, then vector.

**Size limits.** `resolver.py` and `builder.py` are close to the 1,500-line cap, so new logic
goes in new modules and the visitor only gains dispatch calls.

---

## 5. Spec changes

§6.9 states the whole contract, with a status on each row. The other sections
describe what exists, so each changes in the pull request that ships the feature.

| PRD section | Change | With |
| --- | --- | --- |
| **§6.9 (new)**, App. B | The contract: vocabulary, argument shapes, null handling, top-k order, refusals; ADR-0004 | WP-EXT-SPEC ✅ |
| §2 Non-goals | Search extensions are in scope while `SERVICE` stays out | WP-EXT-SPEC ✅ |
| §12.1, §13.1, §16.7 | Upstream keys; the vector test tier; the ArangoDB version and flag vector search needs | WP-EXT-SPEC ✅ |
| §17.4 | The rules an embedding provider must meet | WP-EXT-SPEC ✅; its settings with WP-EXT-PRIVACY ✅ |
| §5.1, §5.2 | New error codes; Service Description entries; the approximate and limit-first advisories | WP-EXT-SERVICE ✅; the approximate one with WP-EXT-EMBED ✅ |
| §6.2, §6.7 | `phys:` annotations and CSI keys for geometry and embeddings; the missing-index advisory | WP-EXT-GEO-MAP, WP-EXT-GEO-FN, WP-EXT-VEC |
| §7.2, §7.4 | NL prompt section and search corpus | WP-EXT-NL-* |
| §8.6 | Threat model rows: embedding provider; a search match discloses data | WP-EXT-PRIVACY ✅ |
| §10.2, §10.2.1 | Editor vocabulary v2 and completion rules | WP-EXT-ED-* ✅ |
| App. A | New settings | the work package that reads each one |

As features ship, also update `docs/SPARQL_SUPPORT_SCORECARD.md`, the page on creating the indexes
([`docs/howto/search-indexes.md`](../howto/search-indexes.md)), and `README.md`.

---

## 6. Syntax-directed editor

**Status:** ✅ built. The contract and the rules as built are in PRD §10.2.1; this
section is the plan they came from.

The rules live in the shared core (`arango_sparql/editor/sparql_editor_core.js`), which
CDF's editor also runs.

### 6.1 Vocabulary v2 (WP-EXT-ED-VOCAB)

`EditorVocabV1` forbids extra keys, so this is a new contract,
`editor-vocabulary/v2`: version 1 plus

```json
"extensions": [{
  "name": "matchesText", "prefix": "fn", "namespace": "urn:arango-sparql:fn#",
  "kind": "predicate", "properties": ["Ticket.body"],
  "arguments": [{"name": "property"}, {"name": "words"}, {"name": "limit", "optional": true}],
  "signature": "(?entity ?score) fn:matchesText (:property \"words\" limit)",
  "template": "<urn:arango-sparql:fn#matchesText> ({property} \"{caret}\")",
  "doc": "Finds the entities whose text has every one of the words. …"
}]
```

The core accepts both versions. The service sends v2 in a **new** response field, so
an older UI keeps working. CDF adopts it through its pin and its M9 spec §3.1.

### 6.2 Behaviour

| Where the caret is | What the editor does | WP |
| --- | --- | --- |
| After `?t` where `?t` is a `:Ticket` | Offers `fn:matchesText`, only if `Ticket` has an indexed property | ED-CORE |
| After `fn:` or `geof:` | Offers predicates or functions, each with its signature | ED-CORE |
| First item in `fn:matchesText (` | Offers only searchable properties of that class | ED-CORE |
| Accepting a completion | Inserts the template, places the caret, and adds a missing `PREFIX` | ED-CORE, ED-UI |
| Third argument of `geof:distance` | Offers `uom:metre` | ED-CORE |
| Hovering | Shows signature, meaning and limits (top-k order, approximate) | ED-UI |
| Mistakes | Underlines: property not indexed, missing `k`, missing class pattern, unknown `fn:` name | ED-CORE (`diagnose`), ED-UI |

Tests: `tests/editor/` runs the core under node, vitest covers the CodeMirror glue,
and a parity test checks that every template the editor inserts also translates.

---

## 7. Upstream work

Per *fix upstream, don't fork*, detection belongs to the analyzer.

| Repository | Need | State |
| --- | --- | --- |
| `arango-schema-analyzer` | `geometry` and `embedding` keys on a property mapping, detected from indexes; `geoJson` on each geo index entry (F25), and in the shape fingerprint, which today misses an index replaced by one with another flag | Issue #45, **open**; `arango_query_core.search_catalog` fills in the flag, and a vector index's metric and dimension, until then |
| `arango-schema-analyzer` | ArangoSearch views: view, analyzer, indexed fields; views in the shape fingerprint | **Not covered by #45**. `arango_query_core.search_catalog` reads them for both services, whose heuristic paths do not run the analyzer. An issue is needed only for other users of the analyzer |
| `arango-query-core` | `search_catalog`: the catalog and its reading of the database | Shipped in 0.3.3 (2026-12-27, arango-query-core #53) |
| `arango-query-core` | The catalog lists a text by the embedding linked to it (`embedding.of`) | Shipped in 0.3.4 (2026-12-28, arango-query-core #59), the floor here |
| `arango-schema-analyzer` | `of` in the `embedding` key | Proposed on #45 (2026-12-28), no answer yet. The reader takes it in a CSI document of version 1.3, with the rest of the key |
| `arango-query-core` | `HostExtensions` for the prompt | Shipped, in 0.3.1 |
| `arango-query-core` | `geometry`: checked WKT and GeoJSON constants | Shipped in 0.3.2 (2026-12-26, arango-query-core #48) |
| CDF | Adopt vocabulary v2; register `cdf:nearText` | After our release; CDF's vector work also waits on its ADR-0012 |

CSI property mappings are strict: our reader refuses unknown keys. So **our reader
ships first**, then the analyzer starts writing them. Until then, hand-written
`phys:` annotations and a config file let every phase proceed.

### 7.1 The same searches in Cypher

`arango-cypher-py` must answer the same three kinds of question. It has the function
names already, but they pass their arguments straight to AQL (F21, F22). The work ships
there, with its own spec text and tests; this table keeps the two projects in step.

| WP | Change in `arango-cypher-py` | Done when |
| --- | --- | --- |
| **WP-CY-DATA** ✅ | The field service fixture and its questions, asked in Cypher. A server with `--vector-index` in its CI | Every question runs live; those that fail today are marked as expected failures, not left out |
| **WP-CY-GEO** | Constants and parameters of `arango.geo_*` go through `normalize_geojson`; `arango.geo_wkt('…')` reads WKT; distance only between points; negation as in F23; no index form inside another loop (F24), nor where an index lacks `geoJson: true` (F25) | G1–G8 answer as in SPARQL; a clockwise polygon parameter gives the same answer; the plan uses the geo index |
| **WP-CY-TEXT** | `CALL arango.search_text('Ticket', 'body', 'late delivery', 10) YIELD node, score` | T1–T6 answer as in SPARQL; label and tenant restrict the search before the limit |
| **WP-CY-VEC** | `CALL arango.search_vector('Ticket', 'body', $vector, 20) YIELD node, score` | V1–V4 answer as in SPARQL; the score is bound once (F1) and filters are merged (F2) |
| **WP-CY-RETIRE** | `arango.phrase`, `bm25`, `approx_near_*` and the others that cannot run where they are written are refused, naming the procedure to use | No `arango.*` name gives AQL that cannot run |
| **WP-CY-NL** | The prompt lists the procedures through `HostExtensions`, only where an index exists | As WP-EXT-NL-PROMPT |

**Why procedures.** Text and vector search choose the rows, so they belong where rows
come from. A function in `WHERE` cannot do that, which is why today's fail. The
project's own design says the same (`docs/python_prd.md` §7A.3). They name a label and a
property, not a view or index, so that the label and tenant scope can be applied.

**What is shared, and where.** Geometry constants and the catalog of searchable
properties (WP-EXT-CATALOG): `arango-query-core`, because both translators and both
prompts read the same facts. Each translator keeps its own AQL
emission, because the surrounding query differs.

**Order.** WP-CY-DATA is merged (arango-cypher #150). WP-CY-GEO can start: `geometry` is released. WP-CY-TEXT and
WP-CY-VEC follow WP-EXT-CATALOG.

---

## 8. Test data and questions

### 8.1 Data (WP-EXT-DATA, built with Phase 0)

**Fixture: "field service"** in `tests/fixtures/field_service/`, 65 documents,
small enough to check answers by hand. One file holds each record once;
`tests/helpers/field_service.py` derives the `COLLECTION` and `LABEL` layouts and the
Turtle for pyoxigraph from it. Its README lists every trap.

| Class | Count | Search property | Deliberate traps |
| --- | --- | --- | --- |
| `Site` | 12 | `location` (GeoJSON) | No location; one site stored as a polygon and one as a line (F13); on a polygon's boundary; just inside and outside 5 km; either side of the antimeridian; latitude and longitude swapped |
| `Ticket` | 40 | `body` (text), `bodyEmbedding` | No body; stem variants (*deliver*, *delivery*, *delivered*); empty string; accents; a synonym with no shared word |
| `Customer` | 8 | none | A search here must be refused |
| `Note` | 5 | `body` and `bodyEmbedding`, in the same view as `Ticket` and, in the `LABEL` layout, the same collection | Matches the ticket questions better than any ticket; must never appear in a ticket search |

Relations: `Ticket –atSite→ Site`, `Ticket –raisedBy→ Customer`.

**Embeddings** are 8-dimension vectors committed to the repo, built on topic axes
(delay, price, praise, …). Neighbours are known in advance and tests need no model or
network. Tests inject a fake `embed` that maps each query to a fixed vector.

**Scale set:** a seeded generator for 20,000 documents, to check index use and
recall. Generated at run time, not committed. With 100 lists, recall@10 was 0.61 at
`nProbe` 1, 0.97 at 5 and 1.0 at 20, so it can tell a poor setting from a good one.

### 8.2 Questions

Each question is reused as a golden, a live test, an NL eval case and, for the starred
ones, a workbench sample. `questions.yml` in the fixture holds their SPARQL and answers.
V3 and V4 have no entry: they are V1 in the `LABEL` layout and on a server without the
flag.

| # | Question | Exercises |
| --- | --- | --- |
| T1★ | Which tickets mention a late delivery? | All words, stemming |
| T2 | The two best matches for "renewal price", with scores | Score, limit |
| T3★ | Which customers raised tickets about late delivery? | Search, then a join |
| T4 | Tickets matching "?" | No usable words → no rows |
| T5 | How many tickets per site mention "refund"? | Search with aggregation |
| T6 | Customers matching "acme" by text | Refused: no index |
| G1★ | Which sites are within 5 km of the depot? | Distance filter; the site with no location is absent |
| G2★ | The three sites nearest the depot | Distance order |
| G3 | Which sites are inside this district? | `sfWithin`, boundary; the district written in both directions (F14) |
| G4 | Sites within 5 km, with the distance in results | `BIND` reused in `FILTER` |
| G5 | Sites near a point beside the antimeridian | Spherical distance |
| G6 | Sites *not* within 5 km | Negation: no location is an error, so still absent |
| G7 | Sites touching the district | Refused: `sfTouches` |
| G8 | Sites *not* inside the district | Negation of `sfWithin`, which lets in a site with no location unless guarded (F17) |
| V1★ | Tickets that sound like the customer is frustrated | Nearest neighbours; finds the no-shared-word ticket |
| V2 | Same, but only open tickets | Top-k before the filter; may return fewer |
| V3 | Same, for one labelled class | One merged `FILTER` (F2) |
| V4 | Same, on a server without the flag | Refused by name (F8) |
| X1★ | Tickets mentioning "late delivery" at sites within 5 km of the depot | Text and geo together |
| X2 | Tickets similar to a phrase, at sites in the district | Vector and geo together |
| N1 | Which tickets are closed? | NL must **not** use a search predicate |

### 8.3 How answers are checked

| Feature | Ground truth |
| --- | --- |
| Geo | pyoxigraph on the same data, with a small distance tolerance. Boundary cases are stated by hand (F6) |
| Text | Answers stated by hand, as in `test_predicates_live.py` |
| Vector | Exact order from `COSINE_SIMILARITY` over the same vectors; recall on the scale set |
| Index use | `EXPLAIN` must show `IndexNode`, `EnumerateViewNode` or `EnumerateNearVectorNode` |
| Null handling | Every geo test runs **with and without** the index and must agree (F3) |

`tests/helpers/aql_interp.py` does not learn these functions: a hand-written
imitation of a search engine would prove nothing.

---

## 9. Decisions

Accepted by Arthur Keen, 2026-12-25, as recommended:

1. **Namespace** for the service's text and vector predicates: `urn:arango-sparql:fn#`,
   matching our existing `urn:arango-sparql:` IRIs.
2. **Vector search in version 1** takes query text only, as ADR-0013 decided. A raw
   vector is not accepted.
3. **A geo filter with no index behind it** runs, with an advisory, since the answer is
   still right. (CDF refuses it.)
4. **`sfWithin` on the boundary (F6):** ArangoDB's answer is accepted and documented.
5. **The service's embedding provider** is off by default and enabled per deployment,
   because query text leaves the service.
6. **Cypher syntax (§7.1):** text and vector search are procedures,
   `CALL arango.search_text(…)` and `CALL arango.search_vector(…)`, each with
   `YIELD node, score`. The `arango.*` search functions that cannot run where they are
   written are refused, naming the procedure.

---

## 10. Risks

| Risk | Mitigation |
| --- | --- |
| The analyzer work arrives late | Annotations and a config file cover every phase |
| ArangoDB draws polygon edges as geodesics; pyoxigraph draws straight lines | Small test polygons; stated in §6.9.2 |
| The `arangodb:3.12` image tag moves, and vector rules changed within 3.12 | Pin the patch version for vector tests; record the tested minimum in §16.7 |
| NL starts using search where `=` was right | N1-style negative cases are part of the gate |
| Users read top-k followed by a filter as wrong | Stated in the spec, the hover text and an advisory |
| A mapping change alters existing translations | Goldens for queries without extensions must not change |
