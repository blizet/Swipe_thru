/**
 * Browser cache for graph payloads (IndexedDB + in-memory).
 * Stale-while-revalidate: paint cached data immediately, refresh from network.
 */
import { pruneIndexedDb } from "@/lib/cache/pruneIndexedDb";

const DB_NAME = "conduence-graph-cache";
const DB_VERSION = 1;
const STORE = "graphs";
const TTL_MS = 24 * 60 * 60 * 1000;
const MAX_ENTRIES = 6;

/** @type {string} */
let cacheScope = "anon";

/** @type {Map<string, { data: object, fetchedAt: number }>} */
const memory = new Map();

/** @type {Promise<IDBDatabase> | null} */
let dbPromise = null;

/**
 * Scope cache entries per signed-in user so shared machines don't leak graphs.
 * @param {string | null | undefined} scope
 */
export function setGraphCacheScope(scope, prune = false) {
  const next = String(scope || "").trim() || "anon";
  if (next === cacheScope && !prune) return;
  if (next !== cacheScope) {
    cacheScope = next;
    memory.clear();
  }
  void openDb()
    .then((db) => pruneIfNeeded(db, next))
    .catch(() => {});
}

function entryKey(url) {
  return `${cacheScope}::${String(url || "").trim() || "/api/graph"}`;
}

function isFresh(entry) {
  const age = Date.now() - Number(entry?.fetchedAt || 0);
  return Boolean(entry?.data && Array.isArray(entry.data.nodes) && age >= 0 && age < TTL_MS);
}

function openDb() {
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

function idbRequest(req) {
  return new Promise((resolve, reject) => {
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });
}

/**
 * Sync peek of the in-memory layer (same-session remounts).
 * @param {string} url
 * @returns {object | null}
 */
export function peekGraphCache(url) {
  const key = entryKey(url);
  const mem = memory.get(key);
  return isFresh(mem) ? mem.data : null;
}

/**
 * @param {string} url
 * @returns {Promise<object | null>}
 */
export async function readGraphCache(url) {
  const key = entryKey(url);
  const mem = memory.get(key);
  if (isFresh(mem)) return mem.data;

  try {
    const db = await openDb();
    const tx = db.transaction(STORE, "readonly");
    const row = await idbRequest(tx.objectStore(STORE).get(key));
    if (!isFresh(row)) return null;
    const entry = { data: row.data, fetchedAt: row.fetchedAt };
    memory.set(key, entry);
    return entry.data;
  } catch {
    return null;
  }
}

function pruneIfNeeded(db, scope = cacheScope) {
  return pruneIndexedDb(db, STORE, scope, MAX_ENTRIES, () => TTL_MS);
}

/**
 * @param {string} url
 * @param {object} data
 */
export async function writeGraphCache(url, data) {
  if (!data || !Array.isArray(data.nodes)) return;
  const key = entryKey(url);
  const entry = { data, fetchedAt: Date.now() };
  memory.set(key, entry);

  try {
    const db = await openDb();
    const tx = db.transaction(STORE, "readwrite");
    tx.objectStore(STORE).put({ key, data, fetchedAt: entry.fetchedAt });
    await new Promise((resolve, reject) => {
      tx.oncomplete = () => resolve();
      tx.onerror = () => reject(tx.error);
    });
    void pruneIfNeeded(db).catch(() => {});
  } catch {
    // Memory cache still works if IndexedDB is blocked.
  }
}

/**
 * Drop one URL (e.g. after a hard mutation failure) or clear scope.
 * @param {string} [url]
 */
export async function invalidateGraphCache(url) {
  if (url) {
    const key = entryKey(url);
    memory.delete(key);
    try {
      const db = await openDb();
      const tx = db.transaction(STORE, "readwrite");
      tx.objectStore(STORE).delete(key);
      await new Promise((resolve, reject) => {
        tx.oncomplete = () => resolve();
        tx.onerror = () => reject(tx.error);
      });
    } catch {
      // ignore
    }
    return;
  }

  memory.clear();
  try {
    const scope = cacheScope;
    const db = await openDb();
    const tx = db.transaction(STORE, "readwrite");
    const store = tx.objectStore(STORE);
    const req = store.openKeyCursor();
    req.onsuccess = () => {
      const cursor = req.result;
      if (!cursor) return;
      if (String(cursor.primaryKey).startsWith(`${scope}::`)) {
        cursor.delete();
      }
      cursor.continue();
    };
    await new Promise((resolve, reject) => {
      tx.oncomplete = () => resolve();
      tx.onerror = () => reject(tx.error);
    });
  } catch {
    // ignore
  }
}
