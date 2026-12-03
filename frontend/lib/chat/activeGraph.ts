/** Selected explicitly created memory graph for Session/Brainstorm. */

export const ACTIVE_GRAPH_STORAGE_KEY = "conduence:active-graph-id";
export const ACTIVE_GRAPH_CHANGED_EVENT = "conduence:active-graph-changed";

/** Legacy id used only to clear stale selections. */
export const USER_GRAPH_ID = "user";

export function isUserSessionGraphId(graphId: string | null | undefined): boolean {
  const id = String(graphId || "")
    .trim()
    .toLowerCase();
  return id === USER_GRAPH_ID || id === "__user__" || id === "session";
}

function isBrowser(): boolean {
  return typeof window !== "undefined";
}

export function loadActiveGraphId(): string | null {
  if (!isBrowser()) return null;
  try {
    const raw = window.localStorage.getItem(ACTIVE_GRAPH_STORAGE_KEY);
    const id = String(raw || "").trim();
    return id && !isUserSessionGraphId(id) ? id : null;
  } catch {
    return null;
  }
}

export function persistActiveGraphId(graphId: string | null): void {
  if (!isBrowser()) return;
  try {
    const id = String(graphId || "").trim();
    const value = id && !isUserSessionGraphId(id) ? id : null;
    const prev = loadActiveGraphId();
    if (value === prev) return;
    if (value) {
      window.localStorage.setItem(ACTIVE_GRAPH_STORAGE_KEY, value);
    } else {
      window.localStorage.removeItem(ACTIVE_GRAPH_STORAGE_KEY);
    }
    window.dispatchEvent(
      new CustomEvent(ACTIVE_GRAPH_CHANGED_EVENT, { detail: { graphId: value } }),
    );
  } catch {
    // ignore
  }
}

export function subscribeActiveGraphId(
  listener: (graphId: string | null) => void,
): () => void {
  if (!isBrowser()) return () => {};
  const onCustom = (event: Event) => {
    const detail = (event as CustomEvent<{ graphId?: string | null }>).detail;
    listener(detail?.graphId ?? loadActiveGraphId());
  };
  const onStorage = (event: StorageEvent) => {
    if (event.key === ACTIVE_GRAPH_STORAGE_KEY) {
      listener(loadActiveGraphId());
    }
  };
  window.addEventListener(ACTIVE_GRAPH_CHANGED_EVENT, onCustom);
  window.addEventListener("storage", onStorage);
  return () => {
    window.removeEventListener(ACTIVE_GRAPH_CHANGED_EVENT, onCustom);
    window.removeEventListener("storage", onStorage);
  };
}
