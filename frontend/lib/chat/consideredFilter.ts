/**
 * Pub-sub bridge for the Brainstorm graph "Full / Considered only" toggle,
 * and for the Desk Overview panel's "Considered in this answer" card.
 *
 * ChatApp.tsx publishes the active session's cumulative considered set
 * (nodes + edges surfaced as evidence across the whole session) whenever the
 * user switches sessions or a new Brainstorm answer arrives. MemoryDirectory
 * subscribes without prop-drilling through ChatWorkspace.tsx — the same
 * pattern as lib/chat/activeGraph.ts.
 *
 * `consideredNodes`/`consideredEdges` additionally carry the *latest turn's*
 * rich evidence (name/summary, fact text) so the Overview panel can render
 * readable cards without re-deriving anything from the graph canvas.
 */

export type ConsideredFilterMode = "brainstorm" | "shape" | null;

export type ConsideredNodeLite = {
  name: string;
  labels?: string[];
  summary?: string;
};

export type ConsideredEdgeLite = {
  id: string;
  source?: string;
  target?: string;
  name?: string;
  fact?: string;
};

export type ConsideredFilterState = {
  /** Which chat mode is currently active; the toggle only applies to Brainstorm. */
  mode: ConsideredFilterMode;
  sessionId: string | null;
  nodeNames: string[];
  edgeIds: string[];
  /** Latest Brainstorm reply's exact evidence (rich objects, not just ids). */
  consideredNodes: ConsideredNodeLite[];
  consideredEdges: ConsideredEdgeLite[];
};

export const CONSIDERED_FILTER_STORAGE_KEY = "conduence:considered-filter";
export const CONSIDERED_FILTER_CHANGED_EVENT = "conduence:considered-filter-changed";

const EMPTY_STATE: ConsideredFilterState = {
  mode: null,
  sessionId: null,
  nodeNames: [],
  edgeIds: [],
  consideredNodes: [],
  consideredEdges: [],
};

function isBrowser(): boolean {
  return typeof window !== "undefined";
}

function normalizeConsideredNodes(raw: unknown): ConsideredNodeLite[] {
  if (!Array.isArray(raw)) return [];
  const out: ConsideredNodeLite[] = [];
  for (const entry of raw) {
    if (!entry || typeof entry !== "object") continue;
    const name = String((entry as Record<string, unknown>).name || "").trim();
    if (!name) continue;
    const labelsRaw = (entry as Record<string, unknown>).labels;
    const labels = Array.isArray(labelsRaw)
      ? labelsRaw.filter((l): l is string => typeof l === "string" && l.length > 0)
      : undefined;
    const summary = String((entry as Record<string, unknown>).summary || "").trim();
    out.push({ name, ...(labels?.length ? { labels } : {}), ...(summary ? { summary } : {}) });
  }
  return out;
}

function normalizeConsideredEdges(raw: unknown): ConsideredEdgeLite[] {
  if (!Array.isArray(raw)) return [];
  const out: ConsideredEdgeLite[] = [];
  for (const entry of raw) {
    if (!entry || typeof entry !== "object") continue;
    const value = entry as Record<string, unknown>;
    const id = String(value.id || "").trim();
    if (!id) continue;
    const source = typeof value.source === "string" ? value.source : undefined;
    const target = typeof value.target === "string" ? value.target : undefined;
    const name = typeof value.name === "string" ? value.name : undefined;
    const fact = typeof value.fact === "string" ? value.fact : undefined;
    out.push({ id, ...(source ? { source } : {}), ...(target ? { target } : {}), ...(name ? { name } : {}), ...(fact ? { fact } : {}) });
  }
  return out;
}

function normalize(raw: unknown): ConsideredFilterState {
  if (!raw || typeof raw !== "object") return EMPTY_STATE;
  const value = raw as Record<string, unknown>;
  const mode =
    value.mode === "brainstorm" || value.mode === "discussion"
      ? "brainstorm"
      : value.mode === "shape" || value.mode === "training"
        ? "shape"
        : null;
  const sessionId = typeof value.sessionId === "string" && value.sessionId ? value.sessionId : null;
  const nodeNames = Array.isArray(value.nodeNames)
    ? value.nodeNames.filter((n): n is string => typeof n === "string" && n.length > 0)
    : [];
  const edgeIds = Array.isArray(value.edgeIds)
    ? value.edgeIds.filter((n): n is string => typeof n === "string" && n.length > 0)
    : [];
  return {
    mode,
    sessionId,
    nodeNames,
    edgeIds,
    consideredNodes: normalizeConsideredNodes(value.consideredNodes),
    consideredEdges: normalizeConsideredEdges(value.consideredEdges),
  };
}

export function loadConsideredFilter(): ConsideredFilterState {
  if (!isBrowser()) return EMPTY_STATE;
  try {
    const raw = window.localStorage.getItem(CONSIDERED_FILTER_STORAGE_KEY);
    if (!raw) return EMPTY_STATE;
    return normalize(JSON.parse(raw));
  } catch {
    return EMPTY_STATE;
  }
}

export function publishConsideredFilter(state: ConsideredFilterState): void {
  if (!isBrowser()) return;
  const value = normalize(state);
  try {
    window.localStorage.setItem(CONSIDERED_FILTER_STORAGE_KEY, JSON.stringify(value));
  } catch {
    // ignore (private mode / quota)
  }
  window.dispatchEvent(
    new CustomEvent(CONSIDERED_FILTER_CHANGED_EVENT, { detail: value }),
  );
}

export function subscribeConsideredFilter(
  listener: (state: ConsideredFilterState) => void,
): () => void {
  if (!isBrowser()) return () => {};
  const onCustom = (event: Event) => {
    const detail = (event as CustomEvent<unknown>).detail;
    listener(detail ? normalize(detail) : loadConsideredFilter());
  };
  const onStorage = (event: StorageEvent) => {
    if (event.key === CONSIDERED_FILTER_STORAGE_KEY) {
      listener(loadConsideredFilter());
    }
  };
  window.addEventListener(CONSIDERED_FILTER_CHANGED_EVENT, onCustom);
  window.addEventListener("storage", onStorage);
  return () => {
    window.removeEventListener(CONSIDERED_FILTER_CHANGED_EVENT, onCustom);
    window.removeEventListener("storage", onStorage);
  };
}
