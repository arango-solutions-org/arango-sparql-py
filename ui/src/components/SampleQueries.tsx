import { useCallback, useMemo, useState } from "react";
import { t } from "../i18n";
import { MINED_CATEGORY, type MinedExample } from "../utils/minedExamples";
import type { SampleQuery } from "../utils/schemaSamples";

interface Props {
  onSelect: (sparql: string) => void;
  onClose: () => void;
  // Verified examples mined from the connected database (PRD §7.7); listed first.
  minedExamples?: MinedExample[];
  // Written from the connected database's schema (PRD §10.7).
  samples?: SampleQuery[];
  /** Why there is nothing to list, when there is nothing. */
  emptyReason: string;
}

export default function SampleQueries({
  onSelect,
  onClose,
  minedExamples = [],
  samples = [],
  emptyReason,
}: Props) {
  const [filter, setFilter] = useState("");

  const allItems = useMemo(() => {
    const items: { name: string; sparql: string; category: string; detail?: string }[] = [];
    for (const e of minedExamples) {
      items.push({ name: e.question, sparql: e.sparql, category: MINED_CATEGORY, detail: e.source.name });
    }
    for (const s of samples) {
      items.push({ name: s.description, sparql: s.sparql, category: s.category });
    }
    return items;
  }, [samples, minedExamples]);

  const filtered = useMemo(() => {
    const term = filter.toLowerCase();
    return allItems.filter(
      (q) =>
        q.name.toLowerCase().includes(term) ||
        q.sparql.toLowerCase().includes(term) ||
        q.category.toLowerCase().includes(term),
    );
  }, [allItems, filter]);

  const grouped = useMemo(() => {
    const map = new Map<string, typeof filtered>();
    for (const q of filtered) {
      const list = map.get(q.category) ?? [];
      list.push(q);
      map.set(q.category, list);
    }
    return Array.from(map.entries()).sort(([a], [b]) =>
      a === MINED_CATEGORY ? -1 : b === MINED_CATEGORY ? 1 : 0,
    );
  }, [filtered]);

  const handleSelect = useCallback(
    (sparql: string) => {
      onSelect(sparql);
      onClose();
    },
    [onSelect, onClose],
  );

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/60">
      <div className="bg-gray-900 border border-gray-700 rounded-lg shadow-2xl w-[640px] max-h-[80vh] flex flex-col">
        <div className="flex items-center justify-between px-4 py-3 border-b border-gray-800">
          <h2 className="text-sm font-semibold text-gray-100">Sample SPARQL Queries</h2>
          <button
            onClick={onClose}
            aria-label="Close"
            className="text-gray-400 hover:text-gray-200 text-lg leading-none"
          >
            &times;
          </button>
        </div>

        <div className="flex items-center gap-2 px-4 py-2 border-b border-gray-800">
          <input
            type="text"
            placeholder="Search queries..."
            value={filter}
            onChange={(e) => setFilter(e.target.value)}
            className="flex-1 bg-gray-800 text-gray-200 text-xs rounded px-3 py-1.5 border border-gray-700 focus:border-indigo-500 focus:outline-none"
          />
        </div>

        <div className="flex-1 overflow-y-auto min-h-0">
          {grouped.length === 0 ? (
            <div className="px-4 py-8 text-center text-gray-500 text-xs" role="status">
              {allItems.length === 0 ? emptyReason : t("samples.noMatch")}
            </div>
          ) : (
            grouped.map(([category, items]) => (
              <div key={category}>
                <div className="px-4 py-1.5 bg-gray-800/40 border-y border-gray-800/50 sticky top-0">
                  <span className="text-[10px] font-semibold text-gray-500 uppercase tracking-wider">
                    {category}
                  </span>
                  <span className="text-[10px] text-gray-600 ml-2">
                    ({items.length})
                  </span>
                </div>
                <ul>
                  {items.map((q, i) => (
                    <li
                      key={`${category}-${i}`}
                      className="px-4 py-2.5 hover:bg-gray-800/60 cursor-pointer transition-colors group"
                      onClick={() => handleSelect(q.sparql)}
                    >
                      <div className="flex items-center gap-2 mb-1">
                        <span className="text-xs font-medium text-gray-300 group-hover:text-gray-100">
                          {q.name}
                        </span>
                      </div>
                      {q.detail && (
                        <div className="text-[10px] text-gray-500 mb-1 truncate">from saved query: {q.detail}</div>
                      )}
                      <code className="text-[11px] text-indigo-400/80 block truncate">
                        {q.sparql.replace(/^PREFIX[^\n]*\s*/gm, "")}
                      </code>
                    </li>
                  ))}
                </ul>
              </div>
            ))
          )}
        </div>

        <div className="px-4 py-2 border-t border-gray-800 text-right">
          <span className="text-[10px] text-gray-600">
            {filtered.length} of {allItems.length} queries
          </span>
        </div>
      </div>
    </div>
  );
}
