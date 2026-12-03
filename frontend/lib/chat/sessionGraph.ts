import { apiJson } from "@/lib/api";
import {
  peekGraphCache,
  readGraphCache,
  writeGraphCache,
} from "@/lib/graph/graphCache";
import type { GraphEdge, GraphNode } from "@/lib/types";

export const SESSION_GRAPH_STORAGE_KEY = "conduence_session_graph";
/** Browser poll interval for /api/graph (defaults to 5 min; override in .env.local). */
export const SESSION_GRAPH_REFRESH_MS = (() => {
  const raw = process.env.NEXT_PUBLIC_SESSION_GRAPH_REFRESH_MS;
  if (!raw) return 300_000;
  const parsed = Number.parseInt(raw, 10);
  return Number.isFinite(parsed) && parsed >= 30_000 ? parsed : 300_000;
})();

function graphApiPath(graphId?: string | null): string {
  const id = String(graphId || "").trim();
  return id
    ? `/api/graph?graph_id=${encodeURIComponent(id)}`
    : "/api/graph";
}

function asSessionGraph(
  data: SessionGraph,
  graphId?: string | null,
): SessionGraph {
  const id = String(graphId || data.graph_id || "").trim();
  return {
    ...data,
    graph_id: id || data.graph_id,
    fetched_at: data.fetched_at || Date.now(),
  };
}

export type SessionGraph = {
  nodes: GraphNode[];
  edges?: GraphEdge[];
  has_graph?: boolean;
  node_count?: number;
  edge_count?: number;
  fetched_at?: number;
  graph_id?: string;
  graph_name?: string;
};

export type SessionGraphPayload = {
  has_graph: boolean;
  node_count: number;
  edge_count: number;
  nodes: GraphNode[];
  edges: GraphEdge[];
  fetched_at: number;
  graph_id?: string;
};

function isBrowser(): boolean {
  return typeof window !== "undefined";
}

function storageKeyForGraph(graphId?: string | null): string {
  const id = String(graphId || "").trim();
  return id ? `${SESSION_GRAPH_STORAGE_KEY}:${id}` : SESSION_GRAPH_STORAGE_KEY;
}

export function loadSessionGraphFromStorage(
  graphId?: string | null,
): SessionGraph | null {
  if (!isBrowser()) return null;
  try {
    const raw = window.sessionStorage.getItem(storageKeyForGraph(graphId));
    if (!raw) return null;
    const parsed = JSON.parse(raw) as SessionGraph | null;
    if (!parsed || !Array.isArray(parsed.nodes)) return null;
    return parsed;
  } catch {
    return null;
  }
}

export function persistSessionGraph(
  graph: SessionGraph,
  graphId?: string | null,
): SessionGraph {
  const enriched: SessionGraph = {
    ...graph,
    fetched_at: Date.now(),
    graph_id: graph.graph_id || String(graphId || "").trim() || undefined,
  };
  if (isBrowser()) {
    try {
      window.sessionStorage.setItem(
        storageKeyForGraph(enriched.graph_id || graphId),
        JSON.stringify(enriched),
      );
    } catch {
      // sessionStorage may be unavailable or full — keep the in-memory copy only.
    }
  }
  return enriched;
}

export function toSessionGraphPayload(
  graph: SessionGraph | null,
): SessionGraphPayload | null {
  if (!graph || !Array.isArray(graph.nodes)) return null;
  const edges = graph.edges || [];
  return {
    has_graph: Boolean(graph.has_graph ?? graph.nodes.length),
    node_count: graph.node_count ?? graph.nodes.length,
    edge_count: graph.edge_count ?? edges.length,
    nodes: graph.nodes,
    edges,
    fetched_at: graph.fetched_at || 0,
    graph_id: graph.graph_id,
  };
}

/**
 * Instant hydrate from shared `conduence-graph-cache`.
 * sessionStorage stays a sync hot snapshot for chat requests only.
 */
export async function hydrateSessionGraphFromCache(
  graphId?: string | null,
): Promise<SessionGraph | null> {
  const id = String(graphId || "").trim();
  const path = graphApiPath(id);

  const warm = peekGraphCache(path) as SessionGraph | null;
  if (warm && Array.isArray(warm.nodes)) {
    return persistSessionGraph(asSessionGraph(warm, id || warm.graph_id), id);
  }

  try {
    const cached = (await readGraphCache(path)) as SessionGraph | null;
    if (cached && Array.isArray(cached.nodes)) {
      return persistSessionGraph(
        asSessionGraph(cached, id || cached.graph_id),
        id,
      );
    }
  } catch {
    // IndexedDB may be blocked.
  }
  return null;
}

/**
 * Write a freshly-fetched (or freshly-mutated) payload through to every
 * durable store — IndexedDB, sessionStorage (chat
 * request context) — and notify subscribers. Shared tail for
 * `fetchSessionGraph` and `applyMutatedSessionGraph` so a save/delete from
 * the Overview directory is indistinguishable from a poll to every other
 * consumer.
 */
function commitSessionGraph(
  data: SessionGraph,
  graphId?: string | null,
): SessionGraph {
  const id = String(graphId || "").trim();
  const path = graphApiPath(id);
  const next = asSessionGraph(data, id || data.graph_id);
  void writeGraphCache(path, next);
  const persisted = persistSessionGraph(next, id || next.graph_id);
  notifySessionGraphRefreshed(persisted.graph_id || id);
  return persisted;
}

/**
 * Network refresh for chat context. Writes through to IndexedDB so the desk
 * memory panel and left-panel chat share one durable payload store.
 */
export async function fetchSessionGraph(
  graphId?: string | null,
): Promise<SessionGraph | null> {
  const id = String(graphId || "").trim();

  try {
    const { res, data } = await apiJson<SessionGraph>(graphApiPath(id));
    if (!res.ok || !data || !Array.isArray(data.nodes)) {
      return hydrateSessionGraphFromCache(id);
    }
    return commitSessionGraph(data, id);
  } catch {
    return hydrateSessionGraphFromCache(id);
  }
}

/**
 * Apply a graph payload returned by a node/edge/triple mutation (Overview
 * directory edits) the same way a network poll would — instant local state
 * for the caller, plus write-through so the memory panel and chat context see it
 * without waiting for their own next refresh.
 */
export function applyMutatedSessionGraph(
  payload: SessionGraph,
  graphId?: string | null,
): SessionGraph {
  return commitSessionGraph(payload, graphId);
}

/**
 * Pub-sub: fires whenever ChatApp's periodic/post-turn refresh lands new
 * graph data. The Desk memory panel hydrates its own copy of the session
 * graph (so ChatWorkspace stays decoupled from ChatApp's internals) but
 * subscribes here to refresh from the now-warm cache immediately instead of
 * waiting for its own poll interval.
 */
export const SESSION_GRAPH_REFRESHED_EVENT = "conduence:session-graph-refreshed";

export function notifySessionGraphRefreshed(graphId?: string | null): void {
  if (!isBrowser()) return;
  window.dispatchEvent(
    new CustomEvent(SESSION_GRAPH_REFRESHED_EVENT, {
      detail: { graphId: String(graphId || "").trim() || null },
    }),
  );
}

export function subscribeSessionGraphRefreshed(
  listener: (graphId: string | null) => void,
): () => void {
  if (!isBrowser()) return () => {};
  const handler = (event: Event) => {
    const detail = (event as CustomEvent<{ graphId: string | null }>).detail;
    listener(detail?.graphId ?? null);
  };
  window.addEventListener(SESSION_GRAPH_REFRESHED_EVENT, handler);
  return () => window.removeEventListener(SESSION_GRAPH_REFRESHED_EVENT, handler);
}
