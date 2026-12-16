import { useEffect, useMemo, useState } from "react";
import wasmUrl from "@cgv/core/cgv_core.wasm?url";
import { GraphCanvas, GraphLegend, loadCore, useConceptualGraph, useCoreReady } from "@cgv/react";
import type { OwlSchemaView } from "../api/owlFromTurtle";
import { t } from "../i18n";
import { useTheme } from "../theme/theme";
import { conceptualOntology, conceptualView, classSummaryView, drilledView, derivedSpec } from "../utils/conceptualGraph";
import type { ShapedGraph } from "../utils/graphShape";
import type { CyNode } from "./CytoscapeGraph";

// ConceptualGraph — the result graph drawn by the conceptual canvas (`@cgv/react`).
//
// Where CytoscapeGraph colours a node by its namespace or class name, this view resolves the
// whole look from the ontology: every class gets a colour and a shape from its place in the
// class tree, a subclass looks related to its parent, an entity of several classes is drawn
// as its most specific one, and an entity whose class the ontology lacks is drawn grey and
// counted in the legend. The same ontology gives the same picture for every query.
//
// It needs the graph run (`shape`): the rows alone do not say which values are entities or
// what class they have.

// The core is a WebAssembly module, fetched once, the first time this view is shown.
let coreLoading: Promise<void> | null = null;
const ensureCore = (): Promise<void> => (coreLoading ??= loadCore(fetch(wasmUrl)));

interface Props {
  shape: ShapedGraph;
  /** The ontology in force. Null or empty: every entity is drawn as an unknown class. */
  schema: OwlSchemaView | null;
  /** Draw one node per class instead of one node per entity. */
  summary?: boolean;
  /** Classes to draw as their entities while the rest stay one node each. */
  opened?: readonly string[];
  onNodeClick?: (node: CyNode) => void;
  onBackgroundClick?: () => void;
}

const NO_SCHEMA: OwlSchemaView = { classes: [], properties: [] };

export default function ConceptualGraph({ shape, schema, summary = false, opened = [], onNodeClick, onBackgroundClick }: Props) {
  const [theme] = useTheme();
  const [loadError, setLoadError] = useState<string | null>(null);
  useEffect(() => {
    ensureCore().catch((err: unknown) => setLoadError(err instanceof Error ? err.message : String(err)));
  }, []);

  const ontology = useMemo(() => conceptualOntology(schema ?? NO_SCHEMA), [schema]);
  // Minting asks the core for the id, so it waits until the module has loaded. Before that the
  // view keeps store ids, and nothing is drawn yet: the hook below waits on the same load.
  const coreReady = useCoreReady();
  const view = useMemo(() => {
    if (summary) {
      if (!coreReady) return { nodes: [], edges: [], meta: undefined };
      return opened.length > 0 ? drilledView(shape, ontology, new Set(opened)) : classSummaryView(shape, ontology);
    }
    return conceptualView(shape, coreReady ? ontology : undefined);
  }, [summary, opened, shape, ontology, coreReady]);
  const spec = useMemo(() => derivedSpec(ontology), [ontology]);
  const { graph, loading, error } = useConceptualGraph({ view, ontology, spec, theme });
  // The selection is kept with the graph it was made in, so a new result starts with none.
  const [picked, setPicked] = useState<{ in: typeof view; id: string } | null>(null);
  const selected = picked?.in === view ? picked.id : null;

  const select = (id: string) => {
    setPicked({ in: view, id });
    if (!onNodeClick || !graph) return;
    const node = view.nodes.find((n) => n.id === id);
    if (!node) return;
    // The node's resolved colour, for the inspector's swatch: column position -> string table.
    const at = graph.order.nodeOrder.findIndex((inputIndex) => view.nodes[inputIndex]?.id === id);
    const color = at >= 0 ? graph.columns.strings[graph.columns.nodes.color[at]] : undefined;
    onNodeClick({
      id,
      label: node.label,
      color,
      data: {
        classes: node.classes ?? [],
        ...(node.identityKind ? { identity: node.identityKind } : {}),
        ...node.attributes,
      },
    });
  };

  const failure = loadError ?? error?.message ?? null;
  if (failure) {
    return (
      <div className="flex items-center justify-center h-full p-4" role="alert">
        <p className="text-red-400 text-sm">{t("conceptual.failed", { message: failure })}</p>
      </div>
    );
  }
  return (
    <div className="relative w-full h-full">
      <GraphCanvas
        graph={graph}
        selected={selected}
        onSelect={select}
        onClearSelection={() => {
          setPicked(null);
          onBackgroundClick?.();
        }}
      />
      {loading && (
        <p className="absolute inset-0 flex items-center justify-center text-gray-500 text-sm">
          {t("conceptual.loading")}
        </p>
      )}
      <div className="absolute top-2 left-2 max-h-[calc(100%-1rem)] max-w-64 overflow-auto rounded border border-gray-800 bg-gray-900/80 px-3 py-2 text-xs">
        {ontology.classes.length === 0 && <p className="text-gray-400 mb-1">{t("conceptual.noOntology")}</p>}
        <GraphLegend graph={graph} ontology={ontology} />
      </div>
      {view.meta?.truncated && (
        <p className="absolute bottom-2 left-1/2 -translate-x-1/2 rounded border border-gray-800 bg-gray-900/80 px-3 py-1 text-[10px] text-gray-300">
          {view.meta.truncated.reason}
        </p>
      )}
    </div>
  );
}
