"use client";

import { fetchAgentRun } from "@/lib/api";
import { pruneIndexedDb } from "@/lib/cache/pruneIndexedDb";
import type { OrchestratorRun } from "@/lib/types";

/**
 * IndexedDB + memory cache of complete orchestrator runs, by run id.
 *
 * A finished run's trace is stored and painted from here on later visits: a
 * position's entry run, the run that closed it, and a skipped event's trail. A
 * run still in progress is not stored. One field can still change after the run
 * finishes: live execution writes execution_outcome later, so a copy that may
 * be out of date is painted first and then fetched again.
 *
 * Its own database, because full traces are large: in the agents cache they
 * would push the catalogs and agent states out of its small row budget.
 */

const DB_NAME = "conduence-runs-cache";
const DB_VERSION = 1;
const STORE = "entries";
const TTL_MS = 7 * 24 * 60 * 60 * 1000;
const MAX_ENTRIES = 60;
/** How long after completion execution may still report. The server's longest entry age limit. */
const SETTLE_MS = 24 * 60 * 60 * 1000;
const FINISHED_STATUSES = new Set(["completed", "failed", "error", "cancelled"]);

type CacheEntry = {
  key: string;
  data: OrchestratorRun;
  fetchedAt: number;
};

let cacheScope = "anon";
const memory = new Map<string, CacheEntry>();
/** How many times each run was invalidated, so older requests can be told apart. */
const generations = new Map<string, number>();
let dbPromise: Promise<IDBDatabase> | null = null;

export function setRunsCacheScope(scope: string | null | undefined, prune = false) {
  const next = String(scope || "").trim() || "anon";
  if (next === cacheScope && !prune) return;
  if (next !== cacheScope) {
    cacheScope = next;
    memory.clear();
  }
  void openDb()
    .then((db) => pruneIndexedDb(db, STORE, next, MAX_ENTRIES, () => TTL_MS))
    .catch(() => {});
}

function runKey(agentId: string, runId: string): string {
  return `${cacheScope}::run:${agentId.trim()}:${runId.trim()}`;
}

function isFresh(entry: CacheEntry | null | undefined): entry is CacheEntry {
  const age = Date.now() - Number(entry?.fetchedAt || 0);
  return Boolean(entry?.data && age >= 0 && age < TTL_MS);
}

function generationOf(key: string): number {
  return generations.get(key) ?? 0;
}

function openDb(): Promise<IDBDatabase> {
  if (typeof indexedDB === "undefined") {
    return Promise.reject(new Error("indexedDB unavailable"));
  }
  if (dbPromise) return dbPromise;
  dbPromise = new Promise((resolve, reject) => {
    const req = indexedDB.open(DB_NAME, DB_VERSION);
    req.onupgradeneeded = () => {
      const db = req.result;
      if (!db.objectStoreNames.contains(STORE)) {
        const store = db.createObjectStore(STORE, { keyPath: "key" });
        store.createIndex("fetchedAt", "fetchedAt", { unique: false });
      }
    };
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => {
      dbPromise = null;
      reject(req.error || new Error("indexedDB open failed"));
    };
  });
  return dbPromise;
}

async function readRun(agentId: string, runId: string): Promise<CacheEntry | null> {
  const key = runKey(agentId, runId);
  const mem = memory.get(key);
  if (isFresh(mem)) return mem;
  const generation = generationOf(key);
  try {
    const db = await openDb();
    const row = await new Promise<CacheEntry | undefined>((resolve, reject) => {
      const req = db.transaction(STORE, "readonly").objectStore(STORE).get(key);
      req.onsuccess = () => resolve(req.result as CacheEntry | undefined);
      req.onerror = () => reject(req.error);
    });
    if (!isFresh(row) || generationOf(key) !== generation) return null;
    memory.set(key, row);
    return row;
  } catch {
    return null;
  }
}

function isFinished(run: OrchestratorRun): boolean {
  const status = String(run.status || "").trim().toLowerCase();
  return Boolean(run.completed_at) || FINISHED_STATUSES.has(status);
}

async function writeRun(agentId: string, runId: string, run: OrchestratorRun) {
  const entry: CacheEntry = { key: runKey(agentId, runId), data: run, fetchedAt: Date.now() };
  memory.set(entry.key, entry);
  try {
    const db = await openDb();
    const tx = db.transaction(STORE, "readwrite");
    tx.objectStore(STORE).put(entry);
    await new Promise<void>((resolve, reject) => {
      tx.oncomplete = () => resolve();
      tx.onerror = () => reject(tx.error);
    });
    void pruneIndexedDb(db, STORE, cacheScope, MAX_ENTRIES, () => TTL_MS).catch(() => {});
  } catch {
    /* memory still works if IndexedDB is blocked */
  }
}

/**
 * Whether a stored copy can no longer change: it was read after the longest
 * time execution may still report. Whether it has an outcome does not matter:
 * only a run that placed live orders ever gets one, so requiring it would
 * refetch every paper, skipped and no-trade trace on each visit, the very
 * downloads this cache exists to avoid. A copy read sooner is painted and
 * fetched again, and a push that execution finished drops it outright.
 */
function isSettled(entry: CacheEntry): boolean {
  const finishedAt = Date.parse(entry.data.completed_at || entry.data.created_at || "");
  return Number.isFinite(finishedAt) && entry.fetchedAt - finishedAt >= SETTLE_MS;
}

/** Drop a stored run the server says has changed. */
export async function invalidateAgentRun(agentId: string, runId: string): Promise<void> {
  const key = runKey(agentId, runId);
  generations.set(key, generationOf(key) + 1);
  memory.delete(key);
  try {
    const db = await openDb();
    const tx = db.transaction(STORE, "readwrite");
    tx.objectStore(STORE).delete(key);
    await new Promise<void>((resolve, reject) => {
      tx.oncomplete = () => resolve();
      tx.onerror = () => reject(tx.error);
    });
  } catch {
    /* the memory copy is already gone */
  }
}

type LoadRunOptions = {
  /** Receives a stored copy that is about to be fetched again, to paint at once. */
  onCached?: (run: OrchestratorRun) => void;
  /** Never trust a stored copy by age: exits retry with no age limit. */
  mayStillChange?: boolean;
};

/**
 * One complete run: from this browser when the stored copy is settled, otherwise
 * fetched and stored. An unsettled copy still serves when the fetch fails. A
 * request the run was invalidated under is discarded and made again, so a late
 * response never overwrites newer state or the cache.
 */
export async function loadAgentRun(
  agentId: string,
  runId: string,
  options: LoadRunOptions = {},
): Promise<OrchestratorRun> {
  const key = runKey(agentId, runId);
  const generation = generationOf(key);
  const superseded = () => generationOf(key) !== generation;
  const cached = await readRun(agentId, runId);
  if (superseded()) return loadAgentRun(agentId, runId, options);
  if (cached) {
    if (!options.mayStillChange && isSettled(cached)) return cached.data;
    options.onCached?.(cached.data);
  }
  try {
    const run = await fetchAgentRun(agentId, runId);
    if (superseded()) return loadAgentRun(agentId, runId, options);
    if (isFinished(run)) void writeRun(agentId, runId, run);
    return run;
  } catch (error) {
    if (superseded()) return loadAgentRun(agentId, runId, options);
    if (cached) return cached.data;
    throw error;
  }
}
