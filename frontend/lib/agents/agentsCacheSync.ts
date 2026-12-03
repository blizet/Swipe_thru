"use client";

/**
 * Periodic revalidation of shared IndexedDB catalogs (schema / triggers /
 * graphs / agents list). Keeps SWR paint fast while staying fresh vs the API.
 */

import {
  fetchAgentSchema,
  fetchAgents,
  fetchGraphs,
  fetchTriggers,
} from "@/lib/api";
import {
  setAgentsCacheScope,
  writeAgentsList,
  writeCatalogGraphs,
  writeCatalogSchema,
  writeCatalogTriggers,
} from "@/lib/agents/agentsCache";

const POLL_MS = 15_000;
export type CatalogSurface = "agents" | "graphs" | "schema" | "triggers";

let pollTimer: ReturnType<typeof setInterval> | null = null;
let visibilityBound = false;
const inFlight = new Map<string, Promise<void>>();
let startedForScope: string | null = null;
let activeScope: string | null = null;
let activeSurface: CatalogSurface | null = null;
/** React Strict Mode / effect re-runs share one poller — only stop when last consumer leaves. */
let consumerCount = 0;

function refreshOnce(scope: string, surface: CatalogSurface): Promise<void> {
  const key = `${scope}:${surface}`;
  const pending = inFlight.get(key);
  if (pending) return pending;
  const request = (async () => {
    // Only persist successful fetches for the current route and account.
    if (surface === "schema") {
      const schema = await fetchAgentSchema().catch(() => null);
      if (schema && startedForScope === key) await writeCatalogSchema(schema);
    } else if (surface === "triggers") {
      const triggers = await fetchTriggers().catch(() => null);
      if (triggers && startedForScope === key) await writeCatalogTriggers(triggers);
    } else if (surface === "graphs") {
      const graphs = await fetchGraphs().catch(() => null);
      if (graphs && startedForScope === key) {
        await writeCatalogGraphs({
          graphs: graphs.graphs,
          activeGraphId: graphs.activeGraphId,
        });
      }
    } else {
      const agents = await fetchAgents().catch(() => null);
      if (agents && startedForScope === key) await writeAgentsList(agents);
    }
  })();
  inFlight.set(key, request);
  void request.then(
    () => inFlight.delete(key),
    () => inFlight.delete(key),
  );
  return request;
}

function onVisibility() {
  if (typeof document === "undefined") return;
  if (document.visibilityState === "visible" && activeScope && activeSurface) {
    void refreshOnce(activeScope, activeSurface);
  }
}

function ensurePolling(scope: string, surface: CatalogSurface) {
  setAgentsCacheScope(scope);
  const key = `${scope}:${surface}`;

  if (startedForScope === key && pollTimer) {
    return;
  }

  if (pollTimer) {
    clearInterval(pollTimer);
    pollTimer = null;
  }
  startedForScope = key;
  activeScope = scope;
  activeSurface = surface;
  // The page fetches its own initial data; polling only revalidates later.
  pollTimer = setInterval(() => {
    if (
      typeof document !== "undefined" &&
      document.visibilityState === "hidden"
    ) {
      return;
    }
    void refreshOnce(scope, surface);
  }, POLL_MS);

  if (typeof document !== "undefined" && !visibilityBound) {
    document.addEventListener("visibilitychange", onVisibility);
    visibilityBound = true;
  }
}

/**
 * Start (or attach to) background polling for the current user scope.
 * Returns a stop function for React effect cleanup.
 */
export function startAgentsCachePolling(
  scope: string | null | undefined,
  surface: CatalogSurface,
): () => void {
  const next = String(scope || "").trim() || "anon";
  consumerCount += 1;
  ensurePolling(next, surface);

  let released = false;
  return () => {
    if (released) return;
    released = true;
    consumerCount = Math.max(0, consumerCount - 1);
    if (consumerCount === 0) {
      stopAgentsCachePolling();
    }
  };
}

export function stopAgentsCachePolling() {
  if (pollTimer) {
    clearInterval(pollTimer);
    pollTimer = null;
  }
  startedForScope = null;
  activeScope = null;
  activeSurface = null;
  consumerCount = 0;
}
