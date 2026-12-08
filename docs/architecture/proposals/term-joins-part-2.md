# Proposal: joins that compare RDF terms (#233, part 2)

Status: **Accepted** (2026-12-07). Arthur accepted all five recommendations;
see [Decisions](#decisions). Phase 1 (joins) is implemented in
`arango_sparql/translate/term_boxes.py` and `term_joins.py` (#280). Phase 2
(exact output terms) is implemented in `term_joins.py::_column_term`,
`TermPlan.column_terms`, `translate(keep_boxes=…)` and the `/sparql`
serialiser (`service/protocol/results.py`). Phase 3 (FILTER comparisons) is
implemented in `arango_sparql/translate/term_filters.py`. Part 1 (#245, merged 060a95d, released in 0.11.0) refused the
joins phase 1 answers. Both are described in PRD §6.6 (the "Joins compare
terms: answered, boxed, or refused" row).

Found while implementing phase 1, and now part of it:
- `DISTINCT` must compare the boxes before unboxing, or a stored `30` and a
  boxed `30.0` merge into one row. The builder de-duplicates in a subquery and
  unboxes after it.
- Aggregates read unboxed values, except `COUNT`, which keeps the boxes so
  `COUNT(DISTINCT)` counts terms. `GROUP_CONCAT(DISTINCT)` over a boxed column
  is refused, since two terms can be one AQL string.
- A copy of a constant under another name (`BIND(?a AS ?b)`, `COALESCE`, a
  renamed sub-select column, `SAMPLE`) is read unboxed, so it cannot be
  boxed: such a join is refused, as before.

## The problem part 1 left

A SPARQL join compares RDF terms. `30` and `30.0` are different terms, `"A"@en`
is not `"A"`, and the string `"http://ex.org/a"` is not the IRI
`<http://ex.org/a>`. The emitted AQL compares JSON values, and those differences
are gone from them. Part 1 works out, before emission, what kind of term each
binder gives each variable, and refuses a join whose equal AQL values could be
different terms. Today, with `:age` declared `xsd:integer` or not declared:

| Query | pyoxigraph | Today |
|---|---|---|
| `?s :age ?a VALUES ?a { 30.0 }` | no rows | refused |
| `?s :name ?n VALUES ?n { "A"@en }` | no rows | refused |
| `?s :name ?n VALUES ?s { "http://ex.org/a" }` | no rows | refused |
| `?s :price ?p VALUES ?p { 9 }` with `:price` declared `xsd:decimal` | no rows | refused |
| `VALUES ?a { 30.0 } OPTIONAL { ?s :age ?a }` | one row, `?s` unbound | refused |

A refusal is safe but unhelpful: every one of these has a definite answer, and
CDF's federation seeds hit them (a float seed into a text attribute is refused
since 0.11.0; CDF test `test_a_float_seed_is_refused_as_data_and_as_its_text`).

Part 2 should answer these correctly and keep refusing only what it cannot decide.

## What the database knows

These facts constrain every design:

1. **No stored literal carries a datatype or a language.** A document attribute
   is a JSON value. The triples table has `object_uri` and `object_value`
   columns and nothing else (`resolver.py:136-139`; the legacy Foxx service's
   `object_lang` column was not carried over). r2g writes no datatype either.
2. **A stored value's term is therefore a function of the mapping and the JSON
   value.** A declared range fixes it (`:age rdfs:range xsd:integer`). With no
   declared range it is what the results serialiser renders, by Arthur's
   decision of 2026-12-01: an IRI-shaped string is an IRI, another string a
   plain literal, an integral number an `xsd:integer`, another number an
   `xsd:double` (`results.py::_classify_value`).
3. **A constant's term is known exactly** at translation time (VALUES cells,
   seeds, BIND constants).
4. **A computed value's term is known in SPARQL, but its AQL value is often
   wrong**: AQL's builtins return values where SPARQL errors, and do arithmetic
   in doubles (#255, #83). That is an emission bug, not a term-tracking one.

So for stored values and constants nothing needs to travel at run time: the term
can be worked out before emission. Part 1 already does this. It records, per
variable, the set of shapes its binders give it (`term_joins._Shape`, with the
AQL JSON types each shape can take). Part 2 reuses that model.

## The design

**Rule: give every constant an AQL encoding whose AQL equality is RDF term
equality with the stored values it can meet.**

Stored values keep their plain JSON encoding, so reads keep their indexes and the
emitted AQL for ordinary queries does not change. A constant keeps its plain
encoding when that is already right: an IRI against stored IRIs, an integer
against a declared or undeclared integer, a string against a declared string. It
gets a **boxed** encoding only when no stored binder of its variable can produce
its term:

```
["\u0000t", <AQL value>, "<datatype IRI>", "<language or empty>"]
```

An AQL array never equals a number, string or boolean, so a boxed `30.0` fails
every join comparison against a stored `30`, in every place the translator
already compares the variable. That covers inner joins, OPTIONAL, MINUS, EXISTS,
sub-select joins and GRAPH variables, with no change to the code that emits those
joins. Two boxed constants are equal exactly when they are the same term, because
the box holds the canonical value (`30.0` and `30.00` box alike, as pyoxigraph
joins them). An array is used rather than an object so that equality does not
depend on attribute order.

### Where the change lands

1. **Decision.** `term_joins` gains a function that returns, for a constant and
   the variable it binds, one of three answers: `plain`, `boxed` or `refuse`.
   It is computed from the same shapes `_safe` uses now: `plain` where part 1
   answers today, `boxed` where no stored binder of the variable can produce the
   constant's term, and `refuse` where the answer depends on something the
   translator does not know.
2. **Emission.** The two places that turn constants into bound values,
   `subselect._emit_values` (VALUES rows and seeds) and `visit_Extend` (a BIND of
   a constant, including a sub-select's constant column), box the cells the
   decision marks. FILTER constants are not boxed: `30 = 30.0` is true in a
   FILTER.
3. **Reading a variable that may hold a box.** Where such a variable feeds an
   expression, ORDER BY, GROUP BY key or aggregate, the read is unboxed to its
   AQL value (`x[1]`). Only variables with a boxed binder get this. A box can
   reach these reads only where its row survives without matching, which means
   inside OPTIONAL, on the left of MINUS, or in a UNION arm.
4. **Results.** At the result boundary a box is decoded:
   - `/sparql` renders it as its exact term (`"30.0"^^xsd:decimal`,
     `"A"@en`).
   - `/execute` rows and `translate()` rows show its plain AQL value, as today,
     so CDF and other callers see no change in the rows they get.

### What changes for users

Every row of the first table becomes an answer that matches pyoxigraph. Also:

- A float seed (CDF) or a decimal VALUES cell against an undeclared number joins
  by the rendered term. A non-integral seed never matches an undeclared integral
  value. Declaring a range on the property makes this exact. This follows from the
  2026-12-01 decision, which part 1 could not act on.
- DISTINCT and GROUP BY keep `30` and `30.0` apart when both come from VALUES.
  Today they collapse into one row.
- CDF's float-seed refusal test flips to an answered join. It changes at the pin
  bump that takes this.

### What stays refused, and why

- A language-tagged constant against a property declared `rdf:langString`. The
  store keeps no tag, so the constant may or may not equal the stored term.
- A zoned date or dateTime against the same declared datatype. AQL compares the
  stored lexical form, and one instant has several (`Z` and `+00:00`).
- A property whose range is several datatypes, `rdfs:Literal`, or a union.
- A computed value of unknown term, until its AQL is exact (#255, #83).
- `?c` in `?s a ?c` on documents, until #206.

## Phases

1. **Joins: the decision, boxing, unboxed reads.** This phase lifts the
   refusals above. Every existing golden must be byte-identical: no box appears
   in a query that part 1 answers today. That is the main regression check.
2. **Exact output terms in `/sparql`.** This uses the same shapes:
   - a projected variable bound only by declared-range properties renders that
     datatype (today a declared `xsd:decimal` 30 renders as `xsd:integer`, and a
     declared `xsd:date` as a plain literal);
   - boxes decode exactly;
   - variables bound in several ways keep today's rendering.

   `translate()` and `/execute` gain an optional `terms` map (variable →
   datatype or language) and leave their rows alone. **This changes service
   output; see decision 2.**

   As implemented: a column's term is the canonical datatype pyoxigraph
   returns (`xsd:int` comes back as `xsd:integer`, `30.0` as
   `"30"^^xsd:decimal`), constants and `COUNT` count as binders of one
   datatype, and `/translate` and `translate_partition` return the map too.
   Left out, as follow-ups: `CONSTRUCT` / `DESCRIBE` results (a term per
   template position, not per column), `/nl-translate` and `/nl-execute`
   (their translation comes through the shared NL pipeline), and columns of
   several terms, which keep today's rendering.
3. **FILTER term semantics.** `sameTerm`, and `=` / `IN` with a language-tagged
   constant, an IRI or a string compared with a date, are decided from the same
   shapes. Pairs that can never be equal fold to `false`. Today these compare
   AQL values (PRD §6.6, "Not checked").

   As implemented: the walk records every `=`, `!=`, `IN`, `NOT IN` and
   `sameTerm` with the shapes of its operands (`PendingComparison`), and
   `term_filters.decide_comparisons` decides each after the boxes are
   chosen. pyoxigraph and rdflib answer `=` between literals of different
   kinds, or an IRI and a literal, with false (not an error), and `!=` with
   true, so the fold is false / true, and `null` where an operand is unbound.
   Only comparisons where *every* pair of operand kinds is decided are folded;
   a column of several kinds keeps the AQL comparison. A boxed column is read
   with its boxes where every box is unequal to the constant. `sameTerm`
   (refused before) uses the join rules (`_safe`, `_never_same_term`), binds a
   constant as its box where its variable holds that term boxed, and is
   refused where the rules cannot tell. Comparisons inside aggregates are
   decided too. `DATATYPE` and `LANG` return the term the walk knows
   (`decide_term_functions`), and a box its own; of an IRI each is an error.
   Left out: `STR`, and a term the walk does not know (a value of no declared
   range, a stored `rdf:langString`, a column of several datatypes), which
   still read the AQL value.

Upstream and outside these phases:
- **arango-schema-analyzer#86**, an explicit CSI `datatype`, makes declared
  ranges common. The local branch `feat/233-declared-datatype` (b16f0b5) reads
  it once #86 ships.
- **Lifting the language-tag refusal** needs the store to keep tags, for example
  optional `objectLangColumn` / `objectDatatypeColumn` keys on a triples table.
  That is an analyzer change; see decision 5.

## Alternatives considered

- **Tag every row with its terms** (PR #247, closed unmerged). Every emitter
  carried a `$terms` sidecar: 1,034 new lines in `terms.py` and changes across
  17 source files. Most of what the tags carried is known before emission
  (facts 2 and 3), and the wide blast radius is what made it hard to review. The
  boxed encoding is the small part of that design that actually needs runtime
  data, and it is confined to constants.
- **Drop non-matching VALUES rows before emission.** This is correct for an
  inner join, but wrong under OPTIONAL, MINUS and UNION: there the row must
  survive unmatched. A box gives the right answer in every context without
  special cases.
- **Re-encode stored values as terms when they are read.** Exact, but every
  join on a stored value would then compare computed arrays, and lose its index.

## Tests

Each piece needs its own check:
- **Answers:** `tests/helpers/term_join_cases.py` already holds the refused
  cases with pyoxigraph's answers. Each case moves from "refused" to "answered,
  equal to pyoxigraph", on PG, LPG and RPT in `tests/cross/test_term_joins_cross.py`
  and live in `tests/integration/test_term_joins_live.py`.
- **New cases:** boxes under OPTIONAL, MINUS, UNION and EXISTS; DISTINCT and
  GROUP BY over mixed constants; ORDER BY and FILTER over an unboxed read.
- **Regression:** goldens unchanged byte for byte, plus the W3C gate.
- **Verify on ArangoDB before building on it:** an index lookup with an array
  operand returns nothing and still uses the index.

## Decisions

Arthur decided all five on 2026-12-07, each as recommended.

1. **Approach: box constants.** Row tagging, #247's design, is not used.
2. **Output fidelity: yes, in phase 2.** `/sparql` renders declared ranges and
   constants as their exact terms. Clients that read `datatype` see the change;
   for example, a declared decimal no longer comes back as `xsd:integer`.
   `/execute` and `translate()` rows stay as they are and gain an optional
   `terms` map.
3. **Two places stay compared by value for now.**
   - A constant in a triple pattern: `?s :age 30.0` matches a stored 30, while
     `VALUES ?a { 30.0 }` will not. This is how lookups are written. Tracked in
     #277.
   - Two stored binders of different terms: a string attribute whose text is an
     IRI joins that IRI's subject. Changing it could empty existing PG queries
     that join on string keys. Tracked in #278.
4. **FILTER: in scope, as phase 3.**
5. **Stored language tags: wait for a dataset that needs them.** An analyzer
   issue for optional triples-table language and datatype columns is filed only
   when a real dataset needs tagged literals. Until then, a language-tagged
   constant against `rdf:langString` stays refused.
