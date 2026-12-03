"use client";

import { fetchAgentRun } from "@/lib/api";
import { pruneIndexedDb } from "@/lib/cache/pruneIndexedDb";
import type { OrchestratorRun } from "@/lib/types";

/**
 * IndexedDB + memory cache of complete orchestrator runs, by run id.
 *
 * A finished run never changes, so its full trace is fetched once and painted
 * from here on every later visit: a position's entry run, the run that closed
 * it, and a skipped event's trail. A run still in progress is not stored.
 *
 * Its own database, because full traces are large: in the agents cache they
 * would push the catalogs and agent states out of its small row budget.
 */

const DB_NAME = "conduence-runs-cache";
const DB_VERSION = 1;
const STORE = "entries";
const TTL_MS = 7 * 24 * 60 * 60 * 1000;
const MAX_ENTRIES = 60;
const FINISHED_STATUSES = new Set(["completed", "failed", "error", "cancelled"]);

type CacheEntry = {
  key: string;
  data: OrchestratorRun;
  fetchedAt: number;
};

let cacheScope = "anon";
const memory = new Map<string, CacheEntry>();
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

async function readRun(agentId: string, runId: string): Promise<OrchestratorRun | null> {
  const key = runKey(agentId, runId);
  const mem = memory.get(key);
  if (isFresh(mem)) return mem.data;
  try {
    const db = await openDb();
    const row = await new Promise<CacheEntry | undefined>((resolve, reject) => {
      const req = db.transaction(STORE, "readonly").objectStore(STORE).get(key);
      req.onsuccess = () => resolve(req.result as CacheEntry | undefined);
      req.onerror = () => reject(req.error);
    });
    if (!isFresh(row)) return null;
    memory.set(key, row);
    return row.data;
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

/** One complete run: from this browser when stored, otherwise fetched and stored. */
export async function loadAgentRun(agentId: string, runId: string): Promise<OrchestratorRun> {
  const cached = await readRun(agentId, runId);
  if (cached) return cached;
  const run = await fetchAgentRun(agentId, runId);
  if (isFinished(run)) void writeRun(agentId, runId, run);
  return run;
}
