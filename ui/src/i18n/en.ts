// English message catalogue (WP-UI-A11Y, PRD §10.10 i18n row).
//
// No translations ship in v1.0 — this file + the `t()` indirection exist
// so that when translations DO land, component code needs no refactor.
// New user-visible strings should be added here and referenced via
// `t("some.key")` rather than hardcoded in JSX. Migration of existing
// strings is incremental; `scripts/check-i18n.mjs` reports remaining
// hardcoded JSX text as an advisory.
//
// Interpolation uses `{name}` placeholders resolved by `t(key, vars)`.

export const messages = {
  "app.title": "Arango SPARQL",

  "action.translate": "Translate",
  "action.run": "Run",
  "action.explain": "Explain",
  "action.profile": "Profile",
  "action.runAql": "Run AQL",
  "action.close": "Close",
  "action.clearAll": "Clear All",
  "action.reset": "Reset",
  "action.format": "Format",
  "editor.formatTitle": "Pretty-print the query; only whitespace moves (Shift-Alt-F)",
  "editor.formatNothing":
    "Nothing to format: the query is already formatted, or it has a # comment or an unfinished string or IRI, which joining its lines could change",

  "aria.close": "Close",
  "aria.settings": "Settings",
  "aria.send": "Send",
  "aria.commandPalette": "Command palette",
  "aria.status": "Status",

  "theme.toNight": "Switch to night mode",
  "theme.toDay": "Switch to day mode",

  "samples.notConnected": "Connect to a database to see queries for its data.",
  "samples.loading": "Reading the database\u2019s schema\u2026",
  "samples.none": "No sample query could be written from this database\u2019s schema.",
  "samples.failed": "The sample queries could not be loaded: {error}",
  "samples.noMatch": "No queries found",

  "composer.placeholder": "Ask a question about your data\u2026",
  "schema.loading": "Loading schema\u2026",
  "schema.analyzing": "Analyzing schema\u2026 (the first analysis of a large database can take several minutes)",
  "schema.stillAnalyzing": "The schema is still being analyzed in the background \u2014 it will load on the next schema refresh.",
  "schema.pendingGraph": "This database's schema is being analyzed in the background\u2026",
  "status.notConnected": "Not connected \u2014 Send generates & transpiles only",

  "status.idle": "Ready",
  "status.translating": "Translating…",
  "status.executing": "Running…",
  "status.explaining": "Explaining…",
  "status.profiling": "Profiling…",
  "status.thinking": "Thinking…",
  "status.rows": "{count} rows",
  "status.error": "Error: {message}",

  "panel.sparql": "SPARQL",
  "panel.aql": "AQL",
  "panel.results": "Results",
  "panel.history": "Query History",
  "panel.samples": "Sample SPARQL Queries",

  "empty.noSchema": "No schema loaded",

  // Under a governance control plane (api/controlPlane.ts).
  "controlPlane.loading": "Loading\u2026",
  "controlPlane.noContext.title": "Open the query tool from a project",
  "controlPlane.noContext.text":
    "This tool runs in a project's context. Open it from your project, so it knows who you are and which database to query.",
  "controlPlane.ended.title": "Your session ended",
  "controlPlane.ended.text":
    "Your project pass for this tool is no longer valid: you signed out, or it expired while this tab was idle. Open the tool again from your project to continue.",
  "controlPlane.home": "Go to your projects",
  "controlPlane.project": "Project",
  "controlPlane.signedInAs": "Signed in as",
  "controlPlane.noDatabase": "This project has no database this tool can query: {problem}",
  "controlPlane.composerPlaceholder":
    "Ask a question about your data\u2026 (sent to this deployment's language model)",

  "graph.renderer": "Graph renderer",
  "graph.renderer.cytoscape": "Cytoscape",
  "graph.renderer.conceptual": "Conceptual",
  "graph.renderer.conceptualTitle":
    "Colour and shape every entity from its place in the ontology's class tree",
  "graph.renderer.conceptualUnavailable":
    "The conceptual view needs the entities behind the rows, which this result does not give",
  "graph.level": "What the conceptual graph draws",
  "graph.level.entities": "Entities",
  "graph.level.classes": "Classes",
  "graph.level.classesTitle": "One node per class, with how many entities it has",
  "graph.drill": "Show entities",
  "graph.drillTitle": "Replace this class with its entities",
  "graph.collapseTitle": "Draw {name} as one class again",
  "conceptual.loading": "Resolving the graph\u2026",
  "conceptual.failed": "The conceptual view could not be drawn: {message}",
  "conceptual.noOntology":
    "No ontology is loaded, so every entity is drawn as an unknown class.",
} as const;

export type MessageKey = keyof typeof messages;
