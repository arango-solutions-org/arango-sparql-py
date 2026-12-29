// SPARQL editor core: the rules the two syntax-directed SPARQL editors share
// (arango-solutions-org/arango-sparql-py#68).
//
//   - the workbench's CodeMirror editor (ui/src/lang/sparqlComplete.ts)
//   - the contextual-data-fabric demo's textarea editor (deploy/demo/editor.js
//     in that repo), which embeds this file from the installed package via
//     arango_sparql.editor.editor_core_js()
//
// Everything here is a pure function of (query text, caret offset, editor
// vocabulary): no DOM, no editor framework, no dependencies. Each editor
// keeps its own shell (painting, menu, bracket pairing, keys) and asks this
// file what to suggest at the caret, what each token is, what is wrong with a
// search, and how to pretty-print. A rule fixed here is fixed in both editors.
//
// Editor vocabulary v1 (arango_sparql.editor.EditorVocabV1 is the definition):
//   {"base": "<concept namespace IRI>",
//    "classes": {"<Class>": {"props": ["<prop>", ...], "source": "...", "kind": "..."}}}
// Version 2 (EditorVocabV2) adds "extensions": the search predicates (fn:) and
// GeoSPARQL functions (geof:) the source answers. Without them, every rule
// about extensions is off and the core behaves as with version 1.
//
// One file, three loaders, so it must stay a plain script with no
// import/export statements:
//   - a classic <script> (CDF inlines it)        -> globalThis.SparqlEditorCore
//   - a side-effect import (the workbench build) -> globalThis.SparqlEditorCore
//   - require() (node tests)                     -> module.exports as well
//
// Provenance: suggestion rules, tokenizer and formatSparql moved from CDF's
// editor.js (its 2026-08-10 version); the prefix / variable / hover helpers
// moved from the workbench's sparqlComplete.ts (WP-UI-EDITOR). Deliberate
// changes on the way in are listed in docs/architecture/implementation_plan.md
// (WP-EDITOR-CORE).
(function (root) {
  'use strict';

  const VOCAB_CONTRACT = 'editor-vocabulary/v1';
  const VOCAB_CONTRACTS = Object.freeze([VOCAB_CONTRACT, 'editor-vocabulary/v2']);

  const SPARQL_KEYWORDS = Object.freeze([
    'SELECT', 'CONSTRUCT', 'ASK', 'DESCRIBE', 'WHERE', 'FROM', 'PREFIX',
    'BASE', 'OPTIONAL', 'FILTER', 'UNION', 'MINUS', 'GRAPH', 'SERVICE',
    'BIND', 'VALUES', 'GROUP BY', 'ORDER BY', 'HAVING', 'LIMIT', 'OFFSET',
    'DISTINCT', 'REDUCED', 'AS', 'ASC', 'DESC', 'NOT EXISTS', 'EXISTS',
    'IN', 'true', 'false', 'a',
  ]);

  const SPARQL_FUNCTIONS = Object.freeze([
    'STR', 'LANG', 'LANGMATCHES', 'DATATYPE', 'BOUND', 'IRI', 'URI',
    'BNODE', 'RAND', 'ABS', 'CEIL', 'FLOOR', 'ROUND', 'CONCAT', 'STRLEN',
    'UCASE', 'LCASE', 'ENCODE_FOR_URI', 'CONTAINS', 'STRSTARTS', 'STRENDS',
    'STRBEFORE', 'STRAFTER', 'YEAR', 'MONTH', 'DAY', 'HOURS', 'MINUTES',
    'SECONDS', 'TIMEZONE', 'TZ', 'NOW', 'UUID', 'STRUUID', 'MD5', 'SHA1',
    'SHA256', 'COALESCE', 'IF', 'STRLANG', 'STRDT', 'sameTerm', 'isIRI',
    'isURI', 'isBLANK', 'isLITERAL', 'isNUMERIC', 'REGEX', 'SUBSTR',
    'REPLACE', 'COUNT', 'SUM', 'MIN', 'MAX', 'AVG', 'SAMPLE', 'GROUP_CONCAT',
  ]);

  // Common namespaces so completion + hover work before the user has typed
  // their own PREFIX lines. Declarations parsed from the document override
  // these on collision.
  const WELL_KNOWN_PREFIXES = Object.freeze({
    rdf: 'http://www.w3.org/1999/02/22-rdf-syntax-ns#',
    rdfs: 'http://www.w3.org/2000/01/rdf-schema#',
    owl: 'http://www.w3.org/2002/07/owl#',
    xsd: 'http://www.w3.org/2001/XMLSchema#',
    foaf: 'http://xmlns.com/foaf/0.1/',
    skos: 'http://www.w3.org/2004/02/skos/core#',
    dc: 'http://purl.org/dc/elements/1.1/',
    dct: 'http://purl.org/dc/terms/',
    sh: 'http://www.w3.org/ns/shacl#',
    geo: 'http://www.opengis.net/ont/geosparql#',
    geof: 'http://www.opengis.net/def/function/geosparql/',
    uom: 'http://www.opengis.net/def/uom/OGC/1.0/',
    ex: 'http://example.org/',
  });

  // Single words the tokenizer marks as keywords (`a` has its own token type).
  const KEYWORD_WORDS = [...new Set(
    SPARQL_KEYWORDS.filter((k) => k !== 'a').flatMap((k) => k.split(' ')),
  )];

  const escRe = (s) => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');

  // A local name as the library's producer writes one
  // (arango_sparql/schema/vocabulary.py): a safe subset of SPARQL's PN_LOCAL.
  const LOCAL = '[A-Za-z_][A-Za-z0-9_-]*';

  // ---- lexing ----------------------------------------------------------------

  // IRIREF's characters (SPARQL 1.1 grammar [139]): no whitespace, controls,
  // or any of <>"{}|^`\
  const IRIREF = /<[^<>"{}|^`\\\u0000- ]*>/y;
  // An IRI still being typed: no closing `>` yet, but a scheme colon. It stops
  // at `)`, `,` and `;` as well, which end the term it is typed into.
  const OPEN_IRI = /<[^<>"{}|^`\\\u0000- ),;]*/y;
  const WORD = /[A-Za-z0-9_]/;
  // Bare words after which a value is still to come (DISTINCT, AS, IN, NOT, a
  // function name…): not operands. true / false are.
  const NOT_OPERAND = new Set(
    [...KEYWORD_WORDS, ...SPARQL_FUNCTIONS].map((w) => w.toUpperCase())
      .filter((w) => w !== 'TRUE' && w !== 'FALSE'),
  );

  let lexCache = { doc: null, spans: [] };

  /**
   * The spans of `doc` that are not SPARQL syntax, in order:
   * [{type: 'comment' | 'iri' | 'open-iri' | 'string' | 'open-string', from, to}].
   * Strings are short or long (triple-quoted), single- or double-quoted,
   * and escape-aware; an unterminated short string runs to the end of its
   * line, a long one to the end of the text. A backslash outside a literal
   * escapes the next character (PN_LOCAL_ESC, e.g. `:O\'Brien`), so it never
   * opens a string.
   *
   * A `<` is read the way the grammar does: as less-than inside an
   * expression's parentheses right after an operand (a variable, number,
   * literal, IRI, name or `)`), as in `FILTER(?a<1)` or `FILTER(?x<ex:max)`;
   * otherwise as the start of an IRI. A `(` opens an expression after a
   * keyword or function name (FILTER, BIND, BY, HAVING, COUNT…), as a
   * function call (`ex:fn(`, no space), in the SELECT clause, or inside
   * another expression. Any other `(` (an RDF collection, a property-path
   * group) and a VALUES row hold terms, where `<` always starts an IRI. One
   * pass; the last result is cached, because every helper below asks for the
   * same text.
   */
  function lex(doc) {
    if (lexCache.doc === doc) return lexCache.spans;
    const spans = [];
    const n = doc.length;
    // Open brackets: '(' an expression, 'row' a VALUES tuple or other term
    // list, '{' a group, 'values' a VALUES block.
    const stack = [];
    let valuesPending = false;
    let operand = false; // the last significant token ended an operand
    let last = '';       // that token's kind: 'keyword', 'name', or '' for any other
    let lastEnd = -1;    // where it ended, to tell `ex:fn(` from `:list (`
    let i = 0;
    while (i < n) {
      const ch = doc[i];
      if (ch === '\\') { i += 2; operand = true; continue; }
      if (ch === ' ' || ch === '\t' || ch === '\r' || ch === '\n') { i += 1; continue; }
      if (ch === '#') {
        const nl = doc.indexOf('\n', i);
        const to = nl < 0 ? n : nl;
        spans.push({ type: 'comment', from: i, to });
        i = to;
        continue;
      }
      if (ch === '<') {
        const expression = stack.length > 0 && stack[stack.length - 1] === '(';
        if (expression && operand) { i += 1; operand = false; continue; } // less-than
        IRIREF.lastIndex = i;
        const m = IRIREF.exec(doc);
        if (m) {
          spans.push({ type: 'iri', from: i, to: i + m[0].length });
          i += m[0].length;
          operand = true;
          last = 'name'; // `<fn>(` is a function call too
          lastEnd = i;
          continue;
        }
        OPEN_IRI.lastIndex = i;
        const open = OPEN_IRI.exec(doc)[0];
        if (open.includes(':')) {
          spans.push({ type: 'open-iri', from: i, to: i + open.length });
          i += open.length;
          operand = true;
        } else {
          i += 1; // less-than
          operand = false;
        }
        continue;
      }
      if (ch === '"' || ch === "'") {
        const q = doc.startsWith(ch + ch + ch, i) ? ch + ch + ch : ch;
        let j = i + q.length;
        let closed = false;
        while (j < n) {
          if (doc[j] === '\\') { j += 2; continue; }
          if (q.length === 1 && doc[j] === '\n') break;
          if (doc.startsWith(q, j)) { j += q.length; closed = true; break; }
          j += 1;
        }
        const to = Math.min(j, n);
        spans.push({ type: closed ? 'string' : 'open-string', from: i, to });
        i = to;
        operand = true;
        last = '';
        continue;
      }
      if (ch === '(') {
        const top = stack[stack.length - 1];
        let kind;
        if (valuesPending || top === 'values' || top === 'row') kind = 'row';
        else if (top === '(' || last === 'keyword' || stack.length === 0) kind = '(';
        else if (last === 'name' && lastEnd === i) kind = '('; // a function call
        else kind = 'row'; // an RDF collection or a property-path group
        stack.push(kind);
        i += 1;
        operand = false;
        last = '';
        continue;
      }
      if (ch === '{') {
        stack.push(valuesPending ? 'values' : '{');
        valuesPending = false;
        i += 1;
        operand = false;
        last = ''; // `WHERE {` / `UNION {` are not a call: `{ (` is a collection
        continue;
      }
      if (ch === ')' || ch === '}') {
        stack.pop();
        i += 1;
        operand = ch === ')';
        last = '';
        continue;
      }
      if (WORD.test(ch) || ch === '?' || ch === '$' || ch === ':') {
        let j = i + 1;
        while (j < n && (WORD.test(doc[j]) || doc[j] === ':' || doc[j] === '-' || doc[j] === '.'
          && j + 1 < n && WORD.test(doc[j + 1]))) j += 1;
        const word = doc.slice(i, j);
        const bare = /^[A-Za-z_]+$/.test(word);
        if (bare && word.toUpperCase() === 'VALUES') valuesPending = true;
        const keyword = bare && NOT_OPERAND.has(word.toUpperCase());
        operand = !keyword;
        last = keyword ? 'keyword' : ch !== '?' && ch !== '$' && /[A-Za-z_:]/.test(ch) ? 'name' : '';
        lastEnd = j;
        i = j;
        continue;
      }
      i += 1; // any other punctuation is an operator or a separator
      operand = false;
      last = '';
    }
    lexCache = { doc, spans };
    return spans;
  }

  const NOISE = ['comment', 'iri', 'open-iri', 'string', 'open-string'];
  const TEXT = ['comment', 'string', 'open-string']; // keeps IRIs

  // `doc` with the spans of the given types blanked to spaces (newlines kept),
  // so every offset still lines up with the original.
  function blank(doc, types) {
    let out = '';
    let last = 0;
    for (const s of lex(doc)) {
      if (!types.includes(s.type)) continue;
      out += doc.slice(last, s.from) + doc.slice(s.from, s.to).replace(/[^\n]/g, ' ');
      last = s.to;
    }
    return out + doc.slice(last);
  }

  // ---- prefixes, variables, CURIEs -----------------------------------------

  /** Parse `PREFIX x: <iri>` and `@prefix x: <iri> .` into { x: iri }. */
  function parsePrefixes(doc) {
    const re = /(?:PREFIX|@prefix)\s+([A-Za-z][\w.-]*)?\s*:\s*<([^>]*)>/gi;
    const text = blank(doc, TEXT); // not inside comments or strings
    const out = {};
    let m;
    while ((m = re.exec(text)) !== null) out[m[1] ?? ''] = m[2];
    return out;
  }

  /** Prefixes referenced as `x:local` in the body (excluding declarations). */
  function usedPrefixes(doc) {
    const body = blank(doc, NOISE).replace(/(?:PREFIX|@prefix)\s+[\w.-]*\s*:\s*/gi, ' ');
    const set = new Set();
    // `^` too: a datatype (`"x"^^xsd:date`) and an inverse path use a prefix.
    const re = /(?:^|[\s(;,.[<^])([A-Za-z][\w.-]*):[A-Za-z0-9_%-]/g;
    let m;
    while ((m = re.exec(body)) !== null) set.add(m[1]);
    return [...set];
  }

  /** Prefixes used but not declared in the document. */
  function missingPrefixes(doc) {
    const declared = parsePrefixes(doc);
    return usedPrefixes(doc).filter((p) => !(p in declared));
  }

  /** Format a single SPARQL PREFIX declaration line. */
  function prefixLine(prefix, iri) {
    return 'PREFIX ' + prefix + ': <' + iri + '>';
  }

  /**
   * PREFIX lines for missing prefixes that can be resolved from the
   * well-known table or the vocabulary's extensions. Unknown prefixes (no canonical IRI) are returned
   * separately so the UI can prompt for their IRI instead of guessing.
   */
  function resolvableMissingDeclarations(doc, vocab) {
    const resolvable = [];
    const unknown = [];
    const usual = usualPrefixes(vocab);
    for (const p of missingPrefixes(doc)) {
      if (usual[p]) resolvable.push({ prefix: p, iri: usual[p] });
      else unknown.push(p);
    }
    return { resolvable, unknown };
  }

  /** Expand a `prefix:local` CURIE to a full IRI, or null if unresolvable. */
  function expandCurie(curie, prefixes) {
    const i = curie.indexOf(':');
    if (i < 0) return null;
    const ns = prefixes[curie.slice(0, i)];
    if (ns === undefined) return null;
    return ns + curie.slice(i + 1);
  }

  /** Distinct `?var` / `$var` names present in the document (no sigil). */
  function extractVars(doc) {
    const set = new Set();
    const re = /[?$]([A-Za-z_]\w*)/g;
    const body = blank(doc, NOISE);
    let m;
    while ((m = re.exec(body)) !== null) set.add(m[1]);
    return [...set];
  }

  /**
   * The CURIE under offset `pos` and its expanded IRI (document prefixes
   * override the well-known ones), or null when the offset isn't on a
   * resolvable CURIE. On a search extension it also has its `signature` and
   * `doc`.
   */
  function hoverInfo(doc, pos, vocab) {
    const isCurieChar = (ch) => /[A-Za-z0-9_.:%-]/.test(ch);
    let from = pos;
    let to = pos;
    while (from > 0 && isCurieChar(doc[from - 1])) from--;
    while (to < doc.length && isCurieChar(doc[to])) to++;
    const token = doc.slice(from, to);
    if (!token || !token.includes(':')) return null;
    if (/^[a-z]+:\/\//i.test(token)) return null; // a URL scheme, not a CURIE
    const iri = expandCurie(token, Object.assign(usualPrefixes(vocab), parsePrefixes(doc)));
    if (iri === null) return null;
    const ext = extensionOf(iri, vocab);
    return Object.assign({ curie: token, iri, from, to },
      ext && { signature: ext.signature, doc: ext.doc });
  }

  // ---- concepts --------------------------------------------------------------

  /**
   * The prefixes that spell a concept in this document: every prefix the
   * document binds to the vocabulary's base, plus each editor's default
   * (CDF: `c`, the workbench: the empty `:` prefix) unless the document
   * binds that prefix to some other namespace.
   */
  function conceptPrefixes(doc, vocab, defaults) {
    const declared = parsePrefixes(doc);
    const out = [];
    const base = vocab && vocab.base;
    if (base) {
      for (const [p, iri] of Object.entries(declared)) if (iri === base) out.push(p);
    }
    for (const p of defaults || []) {
      if (!(p in declared) && !out.includes(p)) out.push(p);
    }
    return out;
  }

  function classesOf(vocab) {
    return (vocab && vocab.classes) || {};
  }

  // property -> owning classes (a shared key like accountId spans classes).
  // Cached per vocabulary object: the tokenizer asks once per token.
  const OWNERS = new WeakMap();
  function propOwners(vocab) {
    const key = classesOf(vocab);
    let owners = OWNERS.get(key);
    if (owners) return owners;
    owners = Object.create(null); // no inherited names: `constructor` is not a property
    for (const [cls, info] of Object.entries(key)) {
      for (const p of info.props) (owners[p] = owners[p] || []).push(cls);
    }
    OWNERS.set(key, owners);
    return owners;
  }

  /**
   * What a concept local name is in the vocabulary:
   * {role: 'class' | 'property' | 'unknown', kind: <source kind> | null}.
   * A property shared by classes of different kinds has kind null.
   */
  function classifyConcept(name, vocab) {
    const classes = classesOf(vocab);
    if (Object.prototype.hasOwnProperty.call(classes, name)) {
      return { role: 'class', kind: classes[name].kind };
    }
    const owners = propOwners(vocab)[name];
    if (owners) {
      const kinds = [...new Set(owners.map((c) => classes[c].kind))];
      return { role: 'property', kind: kinds.length === 1 ? kinds[0] : null };
    }
    return { role: 'unknown', kind: null }; // not in the vocabulary
  }

  // ---- extensions (vocabulary v2) --------------------------------------------

  function extensionsOf(vocab) {
    return (vocab && vocab.extensions) || [];
  }

  function extensionOf(iri, vocab) {
    return extensionsOf(vocab).find((e) => e.namespace + e.name === iri) || null;
  }

  // The prefixes a name may use without a declaration, and what each means:
  // the well-known ones and the extensions' own (`fn:`).
  function usualPrefixes(vocab) {
    const out = Object.assign({}, WELL_KNOWN_PREFIXES);
    for (const e of extensionsOf(vocab)) out[e.prefix] = e.namespace;
    return out;
  }

  const LOCAL_ONLY = new RegExp('^' + LOCAL + '$');

  /**
   * How to write `iri` in a document that declares `declared`: with its own
   * prefix, else with a usual one it does not use for something else, else in
   * full. A usual prefix is added to `needs` ({prefix: iri}), to be declared.
   */
  function spellIri(iri, declared, usual, needs) {
    const split = (ns) => (ns && iri.startsWith(ns) && LOCAL_ONLY.test(iri.slice(ns.length))
      ? iri.slice(ns.length) : null);
    for (const [p, ns] of Object.entries(declared)) {
      if (split(ns)) return p + ':' + split(ns);
    }
    for (const [p, ns] of Object.entries(usual)) {
      if (p in declared || !split(ns)) continue;
      needs[p] = ns;
      return p + ':' + split(ns);
    }
    return '<' + iri + '>';
  }

  /**
   * The call whose parentheses hold the offset `at`: {iri, name, open} with
   * `open` its `(`, or null. `code` is the document with comments, strings and
   * IRIs blanked, so no bracket inside them counts.
   */
  function enclosingCall(doc, code, at, prefixes) {
    let depth = 0;
    for (let i = at - 1; i >= 0; i -= 1) {
      const ch = code[i];
      if (ch === '{' || ch === '}') return null;
      if (ch === ')') depth += 1;
      else if (ch === '(') {
        if (depth > 0) { depth -= 1; continue; }
        const head = doc.slice(0, i).match(
          new RegExp('(?:((?:[A-Za-z][\\w.-]*)?:' + LOCAL + ')|<([^<>\\s]*)>)\\s*$'));
        if (!head) return null;
        const iri = head[2] !== undefined ? head[2] : expandCurie(head[1], prefixes);
        return iri === null ? null : { iri, open: i };
      }
    }
    return null;
  }

  // Which argument of a function call the offset `at` is in, from 0.
  function argumentIndex(code, open, at) {
    let depth = 0;
    let index = 0;
    for (let i = open + 1; i < at; i += 1) {
      if (code[i] === '(') depth += 1;
      else if (code[i] === ')') depth -= 1;
      else if (code[i] === ',' && depth === 0) index += 1;
    }
    return index;
  }

  /**
   * The statement `before` ends in: {subject, rest}. `subject` is the variable
   * a triple or a search is about (`?t …`, or the first of `(?t ?score) …`),
   * and `rest` the text after it. Null when there is none. The rules are
   * currentSubject's; `before` is blanked in the same way.
   */
  function statementAt(before) {
    const seg = openStatement(before);
    const m = seg && seg.match(/^\s*(?:[?$](\w+)|\(\s*[?$](\w+)(?:\s+[?$]\w+)*\s*\))(?=\s)/);
    return m ? { subject: m[1] || m[2], rest: seg.slice(m[0].length) } : null;
  }

  // Is a predicate the next thing to write in the statement `at` ends?
  function expectsPredicate(statement) {
    return !!statement && /^\s*$|;\s*$/.test(statement.rest);
  }

  // The variables the document binds to a geometry the vocabulary knows
  // (`:location ?where`), else [].
  function geometryVars(doc, ext, vocab, prefixes) {
    const props = [...new Set(ext.properties.map((p) => p.slice(p.indexOf('.') + 1)))];
    const alts = [];
    if (!props.length) return [];
    const names = '(?:' + props.map(escRe).join('|') + ')';
    if (prefixes.length) alts.push('(?<![\\w.-])(?:' + prefixes.map(escRe).join('|') + '):' + names);
    if (vocab.base) alts.push('<' + escRe(vocab.base) + names + '>');
    if (!alts.length) return [];
    const re = new RegExp('(?:' + alts.join('|') + ')\\s+([?$]\\w+)', 'g');
    const out = new Set();
    let m;
    while ((m = re.exec(blank(doc, TEXT))) !== null) out.add(m[1]);
    return [...out];
  }

  /**
   * An extension's template as this document would write it: {insert, caret,
   * prefixes}. `caret` is where the caret goes inside `insert`; `prefixes` are
   * the declarations it needs and the document lacks, [{prefix, iri}].
   */
  function fillTemplate(ext, doc, vocab, slots) {
    const needs = {};
    const declared = parsePrefixes(doc);
    const usual = usualPrefixes(vocab);
    let text = ext.template
      .replace(/<([^<>\s]+)>/g, (_, iri) => spellIri(iri, declared, usual, needs))
      .replace('{property}', () => slots.property || '')
      .replace('{geometry}', () => slots.geometry || '?{caret}');
    const spelled = slots.property && slots.property.match(/^([\w.-]*):/);
    if (spelled && !(spelled[1] in declared) && vocab.base) needs[spelled[1]] = vocab.base;
    const caret = text.indexOf('{caret}');
    text = text.split('{caret}').join('');
    return {
      insert: text,
      caret: caret < 0 ? text.length : caret,
      prefixes: Object.entries(needs).map(([prefix, iri]) => ({ prefix, iri })),
    };
  }

  // ---- tokens ----------------------------------------------------------------

  const NEVER = '(?!)';

  /**
   * Highlighting tokens: [{from, to, type, name?, role?, kind?}] in document
   * order, where type is one of comment | concept | iri | string |
   * open-string | variable | keyword | a. Concept tokens (in any concept
   * prefix, or the full `<base…Name>` IRI) carry their local `name` and
   * `classifyConcept` result. Text between tokens is plain.
   */
  function tokenize(doc, vocab, options) {
    const base = vocab && vocab.base;
    const prefixes = conceptPrefixes(doc, vocab, options && options.conceptPrefixes);
    const conceptIri = base ? new RegExp('^<' + escRe(base) + '(' + LOCAL + ')>$') : null;
    const re = new RegExp([
      prefixes.length                                                   // 1 concept, prefixed
        ? '((?<![\\w.-])(?:' + prefixes.map(escRe).join('|') + '):' + LOCAL + ')'
        : '(' + NEVER + ')',
      '([?$][A-Za-z_][A-Za-z0-9_]*)',                                   // 2 variable
      '(\\b(?:' + KEYWORD_WORDS.join('|') + ')\\b)',                    // 3 keyword
      '((?<![\\w:.-])a(?![\\w:-]))',                                    // 4 rdf:type shorthand
    ].join('|'), 'g');
    const out = [];
    const concept = (from, to, name) => {
      const c = classifyConcept(name, vocab);
      return { from, to, type: 'concept', name, role: c.role, kind: c.kind };
    };
    const scan = (from, to) => {
      const text = doc.slice(from, to);
      re.lastIndex = 0;
      let m;
      while ((m = re.exec(text)) !== null) {
        const a = from + m.index;
        const b = a + m[0].length;
        if (m[1]) out.push(concept(a, b, m[0].slice(m[0].indexOf(':') + 1)));
        else out.push({ from: a, to: b, type: m[2] ? 'variable' : m[3] ? 'keyword' : 'a' });
      }
    };
    let last = 0;
    for (const s of lex(doc)) {
      scan(last, s.from);
      const iri = s.type === 'iri' && conceptIri && doc.slice(s.from, s.to).match(conceptIri);
      const type = s.type === 'open-iri' ? 'iri' : s.type;
      out.push(iri ? concept(s.from, s.to, iri[1]) : { from: s.from, to: s.to, type });
      last = s.to;
    }
    scan(last, doc.length);
    return out;
  }

  // ---- suggestions -----------------------------------------------------------

  // The token being typed at the caret. Tokens never span lines, so only the
  // caret's line is scanned.
  const TOKEN_AT_CARET = /(<[^>\s]*|(?:[A-Za-z][\w.-]*)?:[A-Za-z0-9_-]*|[?$][A-Za-z0-9_]*|[A-Za-z][A-Za-z0-9_]*)$/;

  // No token is longer than this, so a huge line costs no more than a short one.
  const TOKEN_SCAN = 1024;

  function tokenBeforeCaret(doc, caret) {
    const upto = doc.slice(0, caret);
    const line = upto.slice(Math.max(upto.lastIndexOf('\n') + 1, upto.length - TOKEN_SCAN));
    const m = line.match(TOKEN_AT_CARET);
    if (!m) return null;
    const start = upto.length - m[0].length;
    return { text: m[0], start, before: upto.slice(0, start) };
  }

  // Is `caret` inside a comment or a string literal (where nothing applies)?
  function inText(doc, caret) {
    for (const s of lex(doc)) {
      if (s.from >= caret) break;
      if (s.type === 'iri' || s.type === 'open-iri') continue;
      if (s.type === 'string' ? caret < s.to : caret <= s.to) return true;
    }
    return false;
  }

  // The subject variable's name (no sigil) of the statement the caret is in:
  // the `?var` that opens the text after the last `{`, `}` or statement-ending
  // `.`, once any FILTER / BIND constraints before it are skipped (they need
  // no `.` after them). `before` has comments, strings and IRIs blanked, so a
  // `.` or `(` inside them never counts, and neither does the `.` of a
  // decimal (`1.5`) or a dotted name.
  function currentSubject(before) {
    const seg = openStatement(before);
    const v = seg && seg.match(/^\s*[?$]([A-Za-z0-9_]+)/);
    return v ? v[1] : null;
  }

  // The text of that statement so far, or null inside a FILTER or BIND.
  function openStatement(before) {
    let seg = before.split(/[{}]|\.(?=\s|$|[?${}])/).pop() || '';
    for (;;) {
      const m = seg.match(/^\s*(?:FILTER|BIND)\s*(?:[A-Za-z_]\w*\s*)?\(/i);
      if (!m) break;
      let depth = 0;
      let i = m[0].length - 1;
      for (; i < seg.length; i += 1) {
        if (seg[i] === '(') depth += 1;
        else if (seg[i] === ')' && --depth === 0) break;
      }
      if (i >= seg.length) return null; // the caret is inside the constraint
      seg = seg.slice(i + 1);
    }
    return seg;
  }

  // The classes the query declares for the subject (`?s a c:Class`, or the
  // full IRI spelling) that the vocabulary knows, in the order declared
  // before the caret. A declaration inside a group that has closed before the
  // caret (a sibling UNION branch, an OPTIONAL) does not count; one in the
  // caret's group or an enclosing group does. `text` is the text before the
  // caret with comments and strings blanked (IRIs kept, and they hold no
  // braces); `?s` and `$s` are the same variable.
  function subjectClasses(text, subj, vocab, prefixes) {
    if (!subj) return [];
    const alts = [];
    if (prefixes.length) alts.push('(?:' + prefixes.map(escRe).join('|') + '):(' + LOCAL + ')');
    if (vocab.base) alts.push('<' + escRe(vocab.base) + '(' + LOCAL + ')>');
    if (!alts.length) return [];
    const re = new RegExp('[?$]' + escRe(subj) + '\\s+a\\s+(?:' + alts.join('|') + ')', 'g');
    const classes = classesOf(vocab);
    const closed = []; // [open, close] of every group closed before the caret
    const open = [];
    for (let i = 0; i < text.length; i += 1) {
      if (text[i] === '{') open.push(i);
      else if (text[i] === '}' && open.length) closed.push([open.pop(), i]);
    }
    const inClosed = (at) => closed.some(([a, b]) => a < at && at < b);
    const found = [];
    let m;
    while ((m = re.exec(text)) !== null) {
      const name = m[1] || m[2];
      if (!Object.prototype.hasOwnProperty.call(classes, name) || inClosed(m.index)) continue;
      if (!found.includes(name)) found.push(name);
    }
    return found;
  }

  function startsWithCI(word, typed) {
    return word.toLowerCase().startsWith(typed.toLowerCase());
  }

  /**
   * What to offer at `caret`: {from, to, items} (items in display order), or
   * null when nothing applies (including inside a comment or a string). Each
   * item is {label, insert, hint, tag, type}: `insert` replaces doc[from, to);
   * `type` is class | property | variable | keyword | function | namespace;
   * `tag` is the owning source kind for concepts, else 'kw' / 'var'.
   *
   *   ?x / $x         -> variables already in the query
   *   after `a`       -> classes only
   *   <concept prefix>:  or  <base…  -> the subject's class properties (all
   *                      classes' when the subject's class is unknown), then
   *                      classes, in the spelling being typed
   *   bare word       -> keywords, functions, prefix names
   *
   * With a version 2 vocabulary, also (see suggestExtensions):
   *
   *   where a predicate goes -> the searches the subject's class can answer
   *   in an expression       -> the geof: functions
   *   in a search's brackets -> only the properties it can search
   *
   * Such an item also has `caret` (where to put the caret inside `insert`),
   * `prefixes` (the declarations to add, [{prefix, iri}]) and `info` (a
   * sentence for a side panel). At a caret with no word before it they are
   * offered too; `from` is then `to`.
   *
   * options.conceptPrefixes: the editor's default concept prefixes (see
   * conceptPrefixes). The items are already filtered and ordered, so an
   * editor should show them as given rather than re-rank them.
   */
  function suggest(doc, caret, vocab, options) {
    if (inText(doc, caret)) return null;
    const v = vocab || { classes: {} };
    const typedTok = tokenBeforeCaret(doc, caret);
    const search = extensionsOf(v).length ? suggestExtensions(doc, caret, typedTok, v, options) : null;
    if (search && search.only) return search.items.length ? search : null;
    if (!typedTok) return search;
    const tok = typedTok;
    const classes = classesOf(v);
    const base = v.base || '';
    const prefixes = conceptPrefixes(doc, v, options && options.conceptPrefixes);
    const result = (items) => (items.length ? { from: tok.start, to: caret, items } : null);

    if (tok.text.startsWith('?') || tok.text.startsWith('$')) {
      const sigil = tok.text[0];
      return result(extractVars(doc).map((n) => sigil + n).sort()
        .filter((n) => n.startsWith(tok.text) && n !== tok.text)
        .map((n) => ({ label: n, insert: n, hint: 'variable', tag: 'var', type: 'variable' })));
    }

    const textBefore = blank(doc, TEXT).slice(0, tok.start);
    const afterA = /(^|[\s;,({])a\s+$/.test(textBefore);
    // Full-IRI spelling engages from the first `<`: any prefix of the concept
    // base means a concept IRI is being typed, no need to finish the base.
    const iriForm = !!base && tok.text.startsWith('<')
      && ('<' + base).startsWith(tok.text.slice(0, base.length + 1));
    const colon = tok.text.startsWith('<') ? -1 : tok.text.indexOf(':');
    const typedPrefix = colon >= 0 ? tok.text.slice(0, colon) : null;
    const prefixedForm = typedPrefix !== null && prefixes.includes(typedPrefix);

    if (afterA || iriForm || prefixedForm) {
      // Spell in the form being typed: prefix:Name, or the full concept IRI.
      const spellPrefix = prefixedForm ? typedPrefix : prefixes[0];
      if (!iriForm && !prefixedForm && spellPrefix === undefined && !base) return null;
      const useIri = iriForm || (!prefixedForm && spellPrefix === undefined);
      const local = iriForm ? (tok.text.length > base.length ? tok.text.slice(1 + base.length) : '')
        : prefixedForm ? tok.text.slice(colon + 1)
        : colon >= 0 ? null : tok.text; // a bare word after `a` filters too
      if (local === null) return null; // `a xsd:` — a non-concept prefix
      const spell = (name) => (useIri ? '<' + base + name + '>' : spellPrefix + ':' + name);
      const short = (name) => (useIri ? '…' + base.slice(-1) + name : spellPrefix + ':' + name);
      const out = [];
      if (iriForm && local === '') {
        // The bare namespace is a completion too — it is what a PREFIX
        // declaration needs, and what you want back after deleting the '#'.
        const ns = { label: '<' + base + '>', insert: '<' + base + '>',
          hint: 'namespace · PREFIX base', tag: 'kw', type: 'namespace' };
        if (/PREFIX\s+(?:[A-Za-z][\w.-]*)?:\s*<?[^\s>]*$/i.test(tok.before + tok.text)) {
          return result([ns]);
        }
        out.push(ns);
      }
      if (!afterA) {
        const owners = propOwners(v);
        const declared = subjectClasses(textBefore,
          currentSubject(blank(doc, NOISE).slice(0, tok.start)), v, prefixes);
        const scoped = declared.length ? declared : Object.keys(classes);
        const seen = new Set();
        for (const cls of scoped) {
          for (const p of classes[cls].props) {
            if (seen.has(p) || !p.startsWith(local)) continue;
            seen.add(p);
            out.push({ label: short(p), insert: spell(p), tag: classes[cls].kind,
              hint: declared.length ? cls : owners[p].join(', '), type: 'property' });
          }
        }
      }
      for (const [cls, info] of Object.entries(classes)) {
        if (!cls.startsWith(local)) continue;
        out.push({ label: short(cls), insert: spell(cls), tag: info.kind,
          hint: 'class · ' + info.source, type: 'class' });
      }
      // after `a` only classes make sense; otherwise properties lead
      return result(afterA ? out.filter((c) => c.type !== 'property') : out);
    }

    if (typedPrefix !== null || tok.text.startsWith('<')) return null;

    const typed = tok.text;
    const out = search ? [...search.items] : [];
    for (const k of SPARQL_KEYWORDS) {
      if (startsWithCI(k, typed) && k !== typed) {
        out.push({ label: k, insert: k, hint: 'SPARQL', tag: 'kw', type: 'keyword' });
      }
    }
    for (const f of SPARQL_FUNCTIONS) {
      if (startsWithCI(f, typed) && f !== typed) {
        out.push({ label: f, insert: f, hint: 'function', tag: 'kw', type: 'function' });
      }
    }
    const known = Object.assign(usualPrefixes(v), parsePrefixes(doc));
    for (const p of prefixes) if (p && !(p in known) && base) known[p] = base;
    for (const [p, iri] of Object.entries(known)) {
      if (p && startsWithCI(p, typed)) {
        out.push({ label: p + ':', insert: p + ':', hint: iri, tag: 'kw', type: 'namespace' });
      }
    }
    return result(out);
  }

  /**
   * The search extensions to offer at the caret: {from, to, items, only}, or
   * null. `only` means that nothing else belongs there.
   */
  function suggestExtensions(doc, caret, tok, vocab, options) {
    const from = tok ? tok.start : caret;
    const typed = tok ? tok.text : '';
    if (/^[?$]/.test(typed)) return null;
    const code = blank(doc, NOISE);
    const declared = parsePrefixes(doc);
    const prefixes = Object.assign(usualPrefixes(vocab), declared);
    const concepts = conceptPrefixes(doc, vocab, options && options.conceptPrefixes);
    const statement = statementAt(code.slice(0, from));
    const answer = (items, only) => (items.length || only ? { from, to: caret, items, only } : null);

    // "Class.property" names of the subject's class, or all when it has none.
    const usable = (ext) => {
      const own = subjectClasses(blank(doc, TEXT).slice(0, from), statement && statement.subject,
        vocab, concepts);
      return ext.properties.map((p) => p.split('.'))
        .filter(([cls]) => !own.length || own.includes(cls));
    };
    const iriForm = !!vocab.base && typed.startsWith('<');
    const colon = iriForm ? -1 : typed.indexOf(':');
    const typedPrefix = colon >= 0 ? typed.slice(0, colon) : null;
    const spell = (name) => {
      if (iriForm || (!concepts.length && vocab.base)) return '<' + vocab.base + name + '>';
      return (concepts.includes(typedPrefix) ? typedPrefix : concepts[0]) + ':' + name;
    };

    const call = enclosingCall(doc, code, from, prefixes);
    const called = call && extensionOf(call.iri, vocab);
    if (called && called.kind === 'predicate') {
      if (doc.slice(call.open + 1, from).trim()) return answer([], true); // words, a limit
      const seen = new Map(); // property -> its classes
      for (const [cls, prop] of usable(called)) seen.set(prop, [...(seen.get(prop) || []), cls]);
      return answer([...seen].map(([prop, classes]) => ({
        label: spell(prop), insert: spell(prop), hint: classes.join(', '), tag: 'kw', type: 'property',
      })).filter((i) => i.insert.startsWith(typed)
        || (typedPrefix === null && !iriForm && startsWithCI(i.insert.slice(i.insert.indexOf(':') + 1), typed))),
      true);
    }

    const fixed = (iris) => iris.map((iri) => {
      const needs = {};
      const text = spellIri(iri, declared, usualPrefixes(vocab), needs);
      return { label: text, insert: text, hint: iri, tag: 'kw', type: 'function', caret: text.length,
        prefixes: Object.entries(needs).map(([prefix, ns]) => ({ prefix, iri: ns })) };
    }).filter((i) => startsWithCI(i.insert, typed));
    if (called) {
      const argument = called.arguments[argumentIndex(code, call.open, from)];
      if (argument && argument.values.length) return answer(fixed(argument.values), true);
      if (!tok) return null;
    }

    const namespace = typedPrefix ? prefixes[typedPrefix] : null;
    const word = typedPrefix === null ? typed : typed.slice(colon + 1);
    const matches = (ext) => (namespace
      ? ext.namespace === namespace && startsWithCI(ext.name, word)
      : typedPrefix === null && !iriForm && (startsWithCI(ext.name, typed) || startsWithCI(ext.prefix, typed)));
    const item = (ext, slots, hint, shown) => Object.assign(fillTemplate(ext, doc, vocab, slots), {
      label: ext.prefix + ':' + ext.name + shown, hint, tag: 'kw', type: 'function',
      info: ext.signature + '\n' + ext.doc,
    });
    const items = [];
    const predicateNext = expectsPredicate(statement);
    for (const ext of extensionsOf(vocab)) {
      if (!matches(ext)) continue;
      if (ext.kind === 'predicate') {
        if (!predicateNext) continue;
        for (const [cls, prop] of usable(ext)) {
          items.push(item(ext, { property: spell(prop) }, cls, ' (:' + prop + ' …)'));
        }
      } else if (!predicateNext && tok) {
        const vars = geometryVars(doc, ext, vocab, concepts);
        for (const geometry of vars.length ? vars : [undefined]) {
          items.push(item(ext, { geometry }, 'function', '(' + (geometry || '?…') + ')'));
        }
      }
    }
    if (namespace) {
      const values = extensionsOf(vocab).flatMap((e) => e.arguments.flatMap((a) => a.values));
      items.push(...fixed([...new Set(values)].filter((iri) => iri.startsWith(namespace))));
      const ours = extensionsOf(vocab).some((e) => e.namespace === namespace);
      return ours || items.length ? answer(items, true) : null;
    }
    return answer(items, !tok);
  }

  // ---- mistakes --------------------------------------------------------------

  // The terms of the argument list that opens at `open`: [{from, to}], or null
  // while its `)` is missing. A literal is one term with its `@en` or `^^type`.
  function argumentList(doc, open) {
    const spans = new Map(lex(doc).map((s) => [s.from, s]));
    const terms = [];
    let i = open + 1;
    while (i < doc.length) {
      if (/\s/.test(doc[i])) { i += 1; continue; }
      if (doc[i] === ')') return terms;
      if (/[{}(]/.test(doc[i])) return null;
      const span = spans.get(i);
      if (span && span.type === 'comment') { i = span.to; continue; }
      if (span && span.type !== 'string' && span.type !== 'iri') return null;
      const from = i;
      if (span) i = span.to;
      while (i < doc.length && !/[\s(){}"'#]/.test(doc[i])) i += 1;
      if (i === from) return null;
      terms.push({ from, to: i });
    }
    return null;
  }

  /**
   * Mistakes in the use of the search extensions: [{from, to, severity,
   * message}] in document order. An `error` is a query the translator refuses;
   * a `warning` says what this vocabulary shows, which is the analysed
   * database: a query may bring an ontology of its own. A search still being
   * typed (no closing bracket yet) is left alone, and so is everything when
   * the vocabulary has no extensions.
   */
  function diagnose(doc, vocab, options) {
    const known = extensionsOf(vocab);
    if (!known.length) return [];
    const code = blank(doc, NOISE);
    const text = blank(doc, TEXT);
    const prefixes = Object.assign(usualPrefixes(vocab), parsePrefixes(doc));
    const concepts = conceptPrefixes(doc, vocab, options && options.conceptPrefixes);
    const namespaces = [...new Set(known.map((e) => e.namespace))];
    const out = [];
    const uses = [];
    const re = new RegExp('(?<![\\w.:?$%@-])([A-Za-z][\\w.-]*):(' + LOCAL + ')', 'g');
    let m;
    while ((m = re.exec(code)) !== null) {
      uses.push({ from: m.index, to: m.index + m[0].length, iri: (prefixes[m[1]] || '') + m[2] });
    }
    for (const s of lex(doc)) {
      if (s.type === 'iri') uses.push({ from: s.from, to: s.to, iri: doc.slice(s.from + 1, s.to - 1) });
    }
    uses.sort((a, b) => a.from - b.from);
    for (const use of uses) {
      const report = (severity, message, at) => out.push(
        { from: (at || use).from, to: (at || use).to, severity, message });
      const namespace = namespaces.find((ns) => use.iri.startsWith(ns) && use.iri !== ns);
      if (!namespace) continue;
      const ext = extensionOf(use.iri, vocab);
      if (!ext) {
        const here = known.filter((e) => e.namespace === namespace);
        report('error', here[0].prefix + ':' + use.iri.slice(namespace.length) + ' does not exist here. '
          + 'There is ' + here.map((e) => e.prefix + ':' + e.name).join(', ') + '.');
        continue;
      }
      const statement = statementAt(code.slice(0, use.from));
      if (ext.kind !== 'predicate' || !expectsPredicate(statement)) continue;
      const name = ext.prefix + ':' + ext.name;
      const after = doc.slice(use.to).match(/^\s*/)[0].length + use.to;
      const terms = doc[after] === '(' ? argumentList(doc, after) : null;
      if (!terms) continue;
      const required = ext.arguments.filter((a) => !a.optional).length;
      if (terms.length < required || terms.length > ext.arguments.length) {
        report('error', terms.length < required
          ? name + ' needs ' + ext.arguments.slice(terms.length, required).map((a) => a.name).join(' and ')
            + ': ' + ext.signature
          : name + ' takes at most ' + ext.arguments.length + ' arguments: ' + ext.signature);
      }
      const subject = '[?$]' + escRe(statement.subject);
      const typed = new RegExp('(?:^|[\\s;])(?:a|[\\w.-]*:type|<[^<>\\s]*#type>)(?=[\\s<:])', 'g');
      let hasClass = false;
      let t;
      while (!hasClass && (t = typed.exec(text)) !== null) {
        const st = statementAt(code.slice(0, t.index + 1));
        hasClass = !!st && new RegExp('^' + subject + '$').test('?' + st.subject);
      }
      if (!hasClass) {
        report('error', name + ' needs the class of ?' + statement.subject + '. Add: ?'
          + statement.subject + ' a ' + (concepts[0] !== undefined ? concepts[0] + ':' : '') + '…');
      }
      if (!terms.length) continue;
      const arg = doc.slice(terms[0].from, terms[0].to);
      const colon = arg.startsWith('<') ? -1 : arg.indexOf(':');
      const iri = colon < 0 ? arg.slice(1, -1) : expandCurie(arg, Object.assign(
        Object.fromEntries(concepts.map((p) => [p, vocab.base])), prefixes));
      if (!iri || !vocab.base || !iri.startsWith(vocab.base)) continue;
      const prop = iri.slice(vocab.base.length);
      const own = subjectClasses(text.slice(0, use.from), statement.subject, vocab, concepts);
      const fits = ext.properties.filter((p) => !own.length || own.includes(p.split('.')[0]));
      if (fits.some((p) => p.split('.')[1] === prop)) continue;
      const others = fits.length ? fits : ext.properties;
      report('warning', name + ' cannot search ' + prop
        + (own.length ? ' of ' + own.join(' or ') : '') + ' here. '
        + (others.length ? 'It can search ' + others.join(', ') + '.' : 'It can search nothing in this database.'),
      terms[0]);
    }
    return out;
  }

  // ---- formatting ------------------------------------------------------------

  /**
   * Pretty-print a SPARQL query: PREFIX lines, one triple statement per
   * line, `;` continuations hanging-indented, braces on structural lines.
   * IRIs and literals (every quoting form, escape-aware) are protected first,
   * so no query content is ever altered — only whitespace moves. Returned
   * unchanged instead when joining lines could change the query:
   *   - it has a `#` comment (the lines joined after it would be commented out)
   *   - it has an unterminated literal (there is no end to protect), or an
   *     unterminated IRI holding a `#` (rdflib reads that `#` as a comment)
   * (`FILTER(?a<1)#c>` is a less-than then a comment, as rdflib reads it — the
   * lexer's rule for `<` — so it counts as a query with a comment.)
   */
  function formatSparql(src) {
    const text = String(src);
    const spans = lex(text);
    const risky = spans.some((sp) => sp.type === 'comment' || sp.type === 'open-string'
      || (sp.type === 'open-iri' && text.slice(sp.from, sp.to).includes('#')));
    if (risky) return text;
    const store = [];
    let s = '';
    let last = 0;
    for (const sp of spans) {
      store.push(text.slice(sp.from, sp.to));
      s += text.slice(last, sp.from) + '\u0000' + (store.length - 1) + '\u0000';
      last = sp.to;
    }
    s += text.slice(last);
    s = s.replace(/\s+/g, ' ')
      .replace(/([{}])/g, ' $1 ')
      .replace(/(^|\s)\.(?=\s|$)/g, ' . ')
      .replace(/\s;\s/g, ' ; ')
      .trim();

    const words = s.split(' ').filter(Boolean);
    const lines = [];
    let depth = 0, cur = [], hang = false;
    const flush = (suffix) => {
      if (!cur.length && !suffix) return;
      const indent = '  '.repeat(depth + (hang && cur[0] !== 'FILTER' && cur[0] !== 'OPTIONAL' && cur[0] !== 'VALUES' ? 1 : 0));
      lines.push((indent + cur.join(' ') + (suffix || '')).replace(/\(\s+/g, '(').replace(/\s+\)/g, ')'));
      cur = [];
    };
    for (const w of words) {
      if (w === 'PREFIX' && depth === 0) { flush(''); hang = false; cur.push(w); }
      else if (w === '{') { cur.push(w); flush(''); depth += 1; hang = false; }
      else if (w === '}') { flush(''); depth = Math.max(0, depth - 1); hang = false; cur.push(w); flush(''); }
      else if (w === '.') { flush(' .'); hang = false; }
      else if (w === ';') { flush(' ;'); hang = true; }
      else if (w === 'SELECT' && depth === 0) { flush(''); hang = false; cur.push(w); }
      else { cur.push(w); }
    }
    flush('');
    return lines.join('\n').replace(/\u0000(\d+)\u0000/g, (_, i) => store[+i]);
  }

  const api = Object.freeze({
    VOCAB_CONTRACT,
    VOCAB_CONTRACTS,
    SPARQL_KEYWORDS,
    SPARQL_FUNCTIONS,
    WELL_KNOWN_PREFIXES,
    parsePrefixes,
    usedPrefixes,
    missingPrefixes,
    prefixLine,
    resolvableMissingDeclarations,
    expandCurie,
    extractVars,
    hoverInfo,
    conceptPrefixes,
    classifyConcept,
    tokenize,
    suggest,
    diagnose,
    formatSparql,
  });

  root.SparqlEditorCore = api;
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
})(globalThis);
