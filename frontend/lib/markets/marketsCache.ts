"use client";

import type { MarketCard } from "@/components/chat/ChatMessage";
import { pruneIndexedDb } from "@/lib/cache/pruneIndexedDb";

/**
 * IndexedDB + memory cache for Polymarket desk data:
 * - market detail / charts (detail popup)
 *
 * Stale-while-revalidate: paint cached data immediately, refresh from network.
 */

const DB_NAME = "conduence-markets-cache";
const DB_VERSION = 1;
const STORE = "entries";
/** Detail popup payloads stay paint-able for 30 minutes. */
const DETAIL_TTL_MS = 30 * 60 * 1000;
const MAX_ENTRIES = 24;
const PERSIST_REFRESH_MS = 5 * 60 * 1000;

type CacheEntry<T> = {
  key: string;
  data: T;
  fetchedAt: number;
};

let cacheScope = "anon";
const memory = new Map<string, CacheEntry<unknown>>();
let dbPromise: Promise<IDBDatabase> | null = null;

export function setMarketsCacheScope(scope: string | null | undefined, prune = false) {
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

function scopedKey(part: string): string {
  return `${cacheScope}::${part}`;
}

function isFresh<T>(
  entry: CacheEntry<T> | null | undefined,
  ttlMs: number,
): entry is CacheEntry<T> {
  const age = Date.now() - Number(entry?.fetchedAt || 0);
  return Boolean(entry?.data != null && age >= 0 && age < ttlMs);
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

function idbRequest<T>(req: IDBRequest<T>): Promise<T> {
  return new Promise((resolve, reject) => {
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });
}

async function readEntry<T>(
  part: string,
  ttlMs: number,
): Promise<CacheEntry<T> | null> {
  const key = scopedKey(part);
  const mem = memory.get(key) as CacheEntry<T> | undefined;
  if (isFresh(mem, ttlMs)) return mem;

  try {
    const db = await openDb();
    const tx = db.transaction(STORE, "readonly");
    const row = (await idbRequest(
      tx.objectStore(STORE).get(key),
    )) as CacheEntry<T> | undefined;
    if (!isFresh(row, ttlMs)) return null;
    memory.set(key, row);
    return row;
  } catch {
    return null;
  }
}

function pruneIfNeeded(db: IDBDatabase, scope = cacheScope) {
  return pruneIndexedDb(db, STORE, scope, MAX_ENTRIES, (key) =>
    key.includes("::lookup:") ? 0 : DETAIL_TTL_MS,
  );
}

function stableJson(value: unknown): string {
  try {
    return JSON.stringify(value);
  } catch {
    return "";
  }
}

async function writeEntry<T>(part: string, data: T): Promise<boolean> {
  const key = scopedKey(part);
  const existing = memory.get(key) as CacheEntry<T> | undefined;
  const unchanged =
    existing != null &&
    existing.data != null &&
    stableJson(existing.data) === stableJson(data);
  if (unchanged && Date.now() - existing.fetchedAt < PERSIST_REFRESH_MS) {
    return false;
  }

  const entry: CacheEntry<T> = {
    key,
    data,
    fetchedAt: Date.now(),
  };
  memory.set(key, entry as CacheEntry<unknown>);

  try {
    const db = await openDb();
    const tx = db.transaction(STORE, "readwrite");
    tx.objectStore(STORE).put(entry);
    await new Promise<void>((resolve, reject) => {
      tx.oncomplete = () => resolve();
      tx.onerror = () => reject(tx.error);
    });
    void pruneIfNeeded(db).catch(() => {});
  } catch {
    /* memory still works if IndexedDB is blocked */
  }

  return !unchanged;
}

function peekEntry<T>(part: string, ttlMs: number): T | null {
  const key = scopedKey(part);
  const mem = memory.get(key) as CacheEntry<T> | undefined;
  return isFresh(mem, ttlMs) ? mem.data : null;
}

function conditionKey(conditionId: string): string {
  return String(conditionId || "")
    .trim()
    .toLowerCase();
}

/* -------------------------------------------------------------------------- */
/* Detail popup                                                                */
/* -------------------------------------------------------------------------- */

export type MarketDetailCache = MarketCard & {
  endDate?: string | null;
  volume?: number | null;
  liquidity?: number | null;
  eventSlug?: string;
  event_slug?: string;
  url?: string;
};

export type MarketChartsCache = {
  pricePoints: Array<{ x: number; y: number }>;
  oiPoints: Array<{ x: number; y: number }>;
};

function detailPart(cid: string) {
  return `detail:${conditionKey(cid)}`;
}
function chartsPart(cid: string) {
  return `charts:${conditionKey(cid)}:1440:week`;
}

export function peekMarketDetail(cid: string): MarketDetailCache | null {
  const id = conditionKey(cid);
  if (!id) return null;
  return peekEntry<MarketDetailCache>(detailPart(id), DETAIL_TTL_MS);
}

export async function readMarketDetail(
  cid: string,
): Promise<MarketDetailCache | null> {
  const id = conditionKey(cid);
  if (!id) return null;
  const row = await readEntry<MarketDetailCache>(detailPart(id), DETAIL_TTL_MS);
  return row?.data ?? null;
}

export function writeMarketDetail(cid: string, data: MarketDetailCache) {
  const id = conditionKey(cid);
  if (!id || !data) return Promise.resolve(false);
  return writeEntry(detailPart(id), data);
}

export function peekMarketCharts(cid: string): MarketChartsCache | null {
  const id = conditionKey(cid);
  if (!id) return null;
  return peekEntry<MarketChartsCache>(chartsPart(id), DETAIL_TTL_MS);
}

export async function readMarketCharts(
  cid: string,
): Promise<MarketChartsCache | null> {
  const id = conditionKey(cid);
  if (!id) return null;
  const row = await readEntry<MarketChartsCache>(chartsPart(id), DETAIL_TTL_MS);
  return row?.data ?? null;
}

export function writeMarketCharts(cid: string, data: MarketChartsCache) {
  const id = conditionKey(cid);
  if (!id || !data) return Promise.resolve(false);
  return writeEntry(chartsPart(id), data);
}
