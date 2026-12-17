import { useEffect, useMemo, useRef, useState } from "react";

interface Props {
  sparql: string;
  params: Record<string, unknown>;
  onChange: (params: Record<string, unknown>) => void;
}

// Detect SPARQL pre-bound variable references — same surface area as
// the Cypher UI's `$param` extractor, but matches `?name` / `$name`
// per SPARQL 1.1 (both forms refer to the same variable). The
// translator binds these to AQL `@var` bind variables.
function extractParams(sparql: string): string[] {
  const seen = new Set<string>();
  const result: string[] = [];
  for (const m of sparql.matchAll(/[?$]([a-zA-Z_]\w*)/g)) {
    if (!seen.has(m[1])) {
      seen.add(m[1]);
      result.push(m[1]);
    }
  }
  return result;
}

function parseJsonValue(raw: string): unknown {
  const trimmed = raw.trim();
  if (!trimmed) return undefined;
  try {
    return JSON.parse(trimmed);
  } catch {
    return trimmed;
  }
}

function serializeValue(val: unknown): string {
  if (val === undefined || val === null) return "";
  if (typeof val === "string") {
    try {
      JSON.parse(val);
      return val;
    } catch {
      return val;
    }
  }
  return JSON.stringify(val);
}

export default function ParameterPanel({ sparql, params, onChange }: Props) {
  const detectedNames = useMemo(() => extractParams(sparql), [sparql]);
  const [drafts, setDrafts] = useState<Record<string, string>>({});
  const [open, setOpen] = useState(false);
  const revealedValues = useRef(false);
  const onChangeRef = useRef(onChange);
  onChangeRef.current = onChange;

  useEffect(() => {
    setDrafts((prev) => {
      const next: Record<string, string> = {};
      for (const name of detectedNames) {
        next[name] = prev[name] ?? serializeValue(params[name]);
      }
      return next;
    });
  }, [detectedNames, params]);

  // A query's own variables fill this list. Keep it folded so the editor
  // stays visible, and open it once when a value is already bound.
  useEffect(() => {
    if (revealedValues.current) return;
    const filled = detectedNames.some((name) => (drafts[name] ?? "").trim() !== "");
    if (!filled) return;
    revealedValues.current = true;
    setOpen(true);
  }, [detectedNames, drafts]);

  useEffect(() => {
    const next: Record<string, unknown> = {};
    let hasValues = false;
    for (const name of detectedNames) {
      const raw = drafts[name];
      if (raw !== undefined && raw.trim() !== "") {
        next[name] = parseJsonValue(raw);
        hasValues = true;
      }
    }
    if (hasValues || Object.keys(params).length > 0) {
      const serialized = JSON.stringify(next);
      const currentSerialized = JSON.stringify(
        Object.fromEntries(
          Object.entries(params).filter(([k]) => detectedNames.includes(k)),
        ),
      );
      if (serialized !== currentSerialized) {
        onChangeRef.current(next);
      }
    }
  }, [drafts, detectedNames, params]);

  if (detectedNames.length === 0) return null;

  function handleChange(name: string, value: string) {
    setDrafts((prev) => ({ ...prev, [name]: value }));
  }

  return (
    <div className="border-t border-gray-800 shrink-0 bg-gray-950">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
        className="w-full px-3 py-1.5 bg-gray-950 border-b border-gray-800 flex items-center gap-2 text-left"
      >
        <span className="text-[10px] leading-none text-gray-500" aria-hidden="true">
          {open ? "\u25BE" : "\u25B8"}
        </span>
        <span className="text-xs font-medium text-gray-400 uppercase tracking-wide">
          Parameters
        </span>
        <span className="text-xs text-gray-600">
          {detectedNames.length}
        </span>
      </button>
      {open && (
        <div className="px-3 py-2 space-y-2 max-h-32 overflow-y-auto bg-gray-950">
          {detectedNames.map((name) => {
            const raw = drafts[name] ?? "";
            let isValidJson = false;
            if (raw.trim()) {
              try {
                JSON.parse(raw);
                isValidJson = true;
              } catch {
                /* treat as string */
              }
            }
            return (
              <div key={name} className="flex items-center gap-2">
                <label className="text-xs text-indigo-400 font-mono w-28 flex-shrink-0 truncate">
                  ?{name}
                </label>
                <input
                  type="text"
                  value={raw}
                  onChange={(e) => handleChange(name, e.target.value)}
                  placeholder="JSON value or string"
                  className="flex-1 px-2 py-1 bg-gray-800 border border-gray-700 rounded text-sm text-gray-200 font-mono focus:border-indigo-500 focus:outline-none"
                />
                {raw.trim() && (
                  <span
                    className={`text-xs flex-shrink-0 ${isValidJson ? "text-emerald-500" : "text-gray-500"}`}
                  >
                    {isValidJson ? "json" : "str"}
                  </span>
                )}
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}
