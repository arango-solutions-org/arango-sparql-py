import { useEffect, useRef, useCallback } from "react";
import { EditorState, StateEffect, StateField, type Extension } from "@codemirror/state";
import {
  EditorView,
  Decoration,
  keymap,
  lineNumbers,
  highlightActiveLine,
  highlightActiveLineGutter,
  hoverTooltip,
} from "@codemirror/view";
import { defaultKeymap, history, historyKeymap } from "@codemirror/commands";
import { bracketMatching, foldGutter, foldKeymap } from "@codemirror/language";
import {
  autocompletion,
  completionKeymap,
  closeBrackets,
  closeBracketsKeymap,
} from "@codemirror/autocomplete";
import { linter } from "@codemirror/lint";
import { searchKeymap, highlightSelectionMatches } from "@codemirror/search";
import { editorTheme } from "./theme";
import { sparql } from "../lang/sparql";
import {
  sparqlCompletionSource,
  sparqlDiagnostics,
  sparqlHoverInfo,
  type EditorVocab,
} from "../lang/sparqlComplete";

// Mirror of `references/arango-cypher-py/ui/src/components/CypherEditor.tsx`,
// re-pointed at the legacy SPARQL CodeMirror mode (see `lang/sparql.ts`).
// WP-UI-EDITOR: schema/prefix-aware completion, CURIE hover tooltips, and
// explain/profile/format keymaps ride on top of the syntax highlighting + the
// SPARQL ↔ AQL line-correspondence highlighter. Completion and formatting are
// the shared editor core's rules (issue #68, `lang/sparqlEditorCore.ts`);
// CodeMirror keeps the shell: highlighting, bracket handling, the menu.

// Hover tooltip that expands the CURIE under the cursor to its full IRI, and
// explains a search extension.
const sparqlCurieHover = hoverTooltip((view, pos) => {
  const info = sparqlHoverInfo(view.state.doc.toString(), pos);
  if (!info) return null;
  return {
    pos: info.from,
    end: info.to,
    above: true,
    create() {
      const dom = document.createElement("div");
      dom.className = "cm-curie-tooltip";
      for (const [part, text] of [
        ["signature", info.signature],
        ["doc", info.doc],
        ["iri", info.iri],
      ]) {
        if (!text) continue;
        const line = dom.appendChild(document.createElement("div"));
        line.className = `cm-curie-${part}`;
        line.textContent = text;
      }
      return { dom };
    },
  };
});

// Mistakes in searches, checked shortly after an edit or a new schema.
const schemaChanged = StateEffect.define<null>();
const searchLinter = linter((view) => sparqlDiagnostics(view.state.doc.toString()), {
  needsRefresh: (update) =>
    update.transactions.some((tr) => tr.effects.some((e) => e.is(schemaChanged))),
});

const setHighlightEffect = StateEffect.define<number[]>();

const highlightLineMark = Decoration.line({
  class: "cm-correspondence-highlight",
});

const highlightField: Extension = StateField.define({
  create() {
    return Decoration.none;
  },
  update(decos, tr) {
    for (const e of tr.effects) {
      if (e.is(setHighlightEffect)) {
        const lines = e.value;
        const builder: ReturnType<typeof Decoration.set> = Decoration.set(
          lines
            .filter((l) => l >= 1 && l <= tr.state.doc.lines)
            .sort((a, b) => a - b)
            .map((l) => highlightLineMark.range(tr.state.doc.line(l).from)),
        );
        return builder;
      }
    }
    return decos;
  },
  provide: (f) => EditorView.decorations.from(f),
});

interface Props {
  value: string;
  onChange: (value: string) => void;
  onTranslate: () => void;
  onExecute: () => void;
  onExplain?: () => void;
  onProfile?: () => void;
  /** Pretty-print the query (`Shift-Alt-f`); see `formatSparql`. */
  onFormat?: () => void;
  viewRef?: React.MutableRefObject<EditorView | null>;
  highlightLines?: number[];
  onHoverLine?: (line: number | null) => void;
  /** What `setSparqlSchemaContext` was given; a change checks the query again. */
  vocab?: EditorVocab | null;
}

export default function SparqlEditor({
  value,
  onChange,
  onTranslate,
  onExecute,
  onExplain,
  onProfile,
  onFormat,
  viewRef: externalViewRef,
  highlightLines,
  onHoverLine,
  vocab,
}: Props) {
  const containerRef = useRef<HTMLDivElement>(null);
  const viewRef = useRef<EditorView | null>(null);
  const callbacksRef = useRef({ onChange, onTranslate, onExecute, onExplain, onProfile, onFormat });
  callbacksRef.current = { onChange, onTranslate, onExecute, onExplain, onProfile, onFormat };

  const onHoverLineRef = useRef(onHoverLine);
  onHoverLineRef.current = onHoverLine;

  const handleMouseMove = useCallback((e: MouseEvent) => {
    const view = viewRef.current;
    if (!view || !onHoverLineRef.current) return;
    const pos = view.posAtCoords({ x: e.clientX, y: e.clientY });
    if (pos != null) {
      const line = view.state.doc.lineAt(pos).number;
      onHoverLineRef.current(line);
    }
  }, []);

  const handleMouseLeave = useCallback(() => {
    onHoverLineRef.current?.(null);
  }, []);

  useEffect(() => {
    if (!containerRef.current) return;

    const workbenchKeymap = keymap.of([
      {
        key: "Mod-Enter",
        run: () => { callbacksRef.current.onTranslate(); return true; },
      },
      {
        key: "Shift-Enter",
        run: () => { callbacksRef.current.onExecute(); return true; },
      },
      {
        key: "Mod-Shift-e",
        run: () => { callbacksRef.current.onExplain?.(); return true; },
      },
      {
        key: "Mod-Shift-p",
        run: () => { callbacksRef.current.onProfile?.(); return true; },
      },
      {
        key: "Shift-Alt-f",
        run: () => {
          if (!callbacksRef.current.onFormat) return false;
          callbacksRef.current.onFormat();
          return true;
        },
      },
    ]);

    const state = EditorState.create({
      doc: value,
      extensions: [
        workbenchKeymap,
        lineNumbers(),
        highlightActiveLineGutter(),
        highlightActiveLine(),
        history(),
        foldGutter(),
        bracketMatching(),
        closeBrackets(),
        highlightSelectionMatches({ highlightWordAroundCursor: true, minSelectionLength: 1 }),
        sparql(),
        autocompletion({ override: [sparqlCompletionSource] }),
        sparqlCurieHover,
        searchLinter,
        editorTheme,
        keymap.of([
          ...closeBracketsKeymap,
          ...completionKeymap,
          ...defaultKeymap,
          ...searchKeymap,
          ...historyKeymap,
          ...foldKeymap,
        ]),
        EditorView.updateListener.of((update) => {
          if (update.docChanged) {
            callbacksRef.current.onChange(update.state.doc.toString());
          }
        }),
        highlightField,
        EditorView.theme({
          "&": { height: "100%" },
          ".cm-scroller": { overflow: "auto" },
          ".cm-correspondence-highlight": {
            backgroundColor: "rgba(59, 130, 246, 0.1)",
          },
          ".cm-curie-tooltip": {
            padding: "2px 8px",
            fontFamily: "monospace",
            fontSize: "11px",
            color: "var(--cm-function)",
            backgroundColor: "var(--cm-panel-bg)",
            border: "1px solid var(--cm-border)",
            borderRadius: "4px",
            maxWidth: "480px",
          },
          ".cm-curie-iri": { wordBreak: "break-all" },
          ".cm-curie-doc": {
            color: "var(--cm-fg)",
            fontFamily: "Inter, sans-serif",
            margin: "2px 0",
          },
          ".cm-completionInfo": { whiteSpace: "pre-line", maxWidth: "360px" },
        }),
      ],
    });

    const view = new EditorView({ state, parent: containerRef.current });
    viewRef.current = view;
    if (externalViewRef) externalViewRef.current = view;

    view.dom.addEventListener("mousemove", handleMouseMove);
    view.dom.addEventListener("mouseleave", handleMouseLeave);

    return () => {
      view.dom.removeEventListener("mousemove", handleMouseMove);
      view.dom.removeEventListener("mouseleave", handleMouseLeave);
      view.destroy();
      viewRef.current = null;
      if (externalViewRef) externalViewRef.current = null;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Sync external value changes (e.g. loading from history)
  useEffect(() => {
    const view = viewRef.current;
    if (!view) return;
    const current = view.state.doc.toString();
    if (current !== value) {
      view.dispatch({
        changes: { from: 0, to: current.length, insert: value },
      });
    }
  }, [value]);

  useEffect(() => {
    const view = viewRef.current;
    if (!view) return;
    view.dispatch({ effects: setHighlightEffect.of(highlightLines ?? []) });
  }, [highlightLines]);

  useEffect(() => {
    viewRef.current?.dispatch({ effects: schemaChanged.of(null) });
  }, [vocab]);

  return <div ref={containerRef} className="h-full overflow-hidden" />;
}
