"use client";

import type {
  CpLedgerEntry,
  CpPayment,
  CpUsageSummary,
  CpWalletStatus,
} from "@/lib/api";
import { pruneIndexedDb } from "@/lib/cache/pruneIndexedDb";

/**
 * IndexedDB + memory cache for the settings surfaces (billing status,
 * payments, usage). Stale-while-revalidate: paint cached
 * data immediately, refresh from network.
 *
 * Wallet/sandbox numbers are money-critical, so the paint window is shorter
 * than the agents catalog's.
 */

const DB_NAME = "conduence-settings-cache";
const DB_VERSION = 1;
const STORE = "entries";
/** Short SWR window: balance numbers change under active agents. */
const TTL_MS = 10 * 60 * 1000;
const MAX_ENTRIES = 4;

const WALLET_KEY = "billing-status";
const PAYMENTS_KEY = "payments";
const USAGE_KEY = "usage";
const USAGE_SUMMARY_KEY = "usage-summary";

type CacheEntry<T> = {
  key: string;
  data: T;
  fetchedAt: number;
};

let cacheScope = "anon";
const memory = new Map<string, CacheEntry<unknown>>();
let dbPromise: Promise<IDBDatabase> | null = null;

export function setSettingsCacheScope(scope: string | null | undefined, prune = false) {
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
): entry is CacheEntry<T> {
  const age = Date.now() - Number(entry?.fetchedAt || 0);
  return Boolean(entry?.data != null && age >= 0 && age < TTL_MS);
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

async function readEntry<T>(part: string): Promise<CacheEntry<T> | null> {
  const key = scopedKey(part);
  const mem = memory.get(key) as CacheEntry<T> | undefined;
  if (isFresh(mem)) return mem;

  try {
    const db = await openDb();
    const tx = db.transaction(STORE, "readonly");
    const row = (await idbRequest(
      tx.objectStore(STORE).get(key),
    )) as CacheEntry<T> | undefined;
    if (!isFresh(row)) return null;
    memory.set(key, row);
    return row;
  } catch {
    return null;
  }
}

function pruneIfNeeded(db: IDBDatabase, scope = cacheScope) {
  return pruneIndexedDb(db, STORE, scope, MAX_ENTRIES, () => TTL_MS);
}

async function writeEntry<T>(part: string, data: T): Promise<void> {
  const key = scopedKey(part);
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
    // Memory cache still works if IndexedDB is blocked.
  }
}

/* ------------------------------------------------------------ wallet -- */

export function peekWallet(): CpWalletStatus | null {
  const mem = memory.get(scopedKey(WALLET_KEY)) as
    | CacheEntry<CpWalletStatus>
    | undefined;
  return isFresh(mem) ? mem.data : null;
}

export async function readWallet(): Promise<CpWalletStatus | null> {
  const entry = await readEntry<CpWalletStatus>(WALLET_KEY);
  return entry?.data ?? null;
}

export async function writeWallet(status: CpWalletStatus): Promise<void> {
  if (!status) return;
  await writeEntry(WALLET_KEY, status);
}

/* ---------------------------------------------------------- payments -- */

export function peekPayments(): CpPayment[] | null {
  const mem = memory.get(scopedKey(PAYMENTS_KEY)) as
    | CacheEntry<CpPayment[]>
    | undefined;
  return isFresh(mem) ? mem.data : null;
}

export async function readPayments(): Promise<CpPayment[] | null> {
  const entry = await readEntry<CpPayment[]>(PAYMENTS_KEY);
  return entry?.data ?? null;
}

export async function writePayments(payments: CpPayment[]): Promise<void> {
  if (!Array.isArray(payments)) return;
  // Cache only the columns rendered by the billing table.
  await writeEntry(PAYMENTS_KEY, payments.slice(0, 50).map((row) => ({
    payment_id: row.payment_id,
    reference: row.reference,
    status: row.status,
    created_at: row.created_at,
    amount_cents: row.amount_cents,
    currency: row.currency,
    cp: row.cp,
    receipt_url: row.receipt_url,
    label: row.label,
    millicp: row.millicp,
  })));
}

/* ------------------------------------------------------------- usage -- */

export function peekUsage(): CpLedgerEntry[] | null {
  const mem = memory.get(scopedKey(USAGE_KEY)) as
    | CacheEntry<CpLedgerEntry[]>
    | undefined;
  return isFresh(mem) ? mem.data : null;
}

export async function readUsage(): Promise<CpLedgerEntry[] | null> {
  const entry = await readEntry<CpLedgerEntry[]>(USAGE_KEY);
  return entry?.data ?? null;
}

export async function writeUsage(entries: CpLedgerEntry[]): Promise<void> {
  if (!Array.isArray(entries)) return;
  const unitFields = [
    "seconds", "memory_mb", "gb_seconds", "capacity_slots", "input_tokens",
    "output_tokens", "cache_read_tokens", "wakes", "events", "calls",
    "billable_units", "unit_type", "tool", "cp",
  ];
  await writeEntry(USAGE_KEY, entries.slice(0, 25).map((entry) => ({
    entry_id: entry.entry_id,
    created_at: entry.created_at,
    surface: entry.surface,
    meter_key: entry.meter_key,
    cp: entry.cp,
    millicp: entry.millicp,
    balance_after_cp: entry.balance_after_cp,
    units: entry.units
      ? Object.fromEntries(unitFields.filter((field) => field in entry.units!).map((field) => [field, entry.units![field]]))
      : undefined,
    breakdown: entry.breakdown ? {
      provider: entry.breakdown.provider,
      stage: entry.breakdown.stage,
      pricing_status: entry.breakdown.pricing_status,
      raw_cp: entry.breakdown.raw_cp,
    } : undefined,
  })));
}

export function peekUsageSummary(): CpUsageSummary | null {
  const mem = memory.get(scopedKey(USAGE_SUMMARY_KEY)) as
    | CacheEntry<CpUsageSummary>
    | undefined;
  return isFresh(mem) ? mem.data : null;
}

export async function readUsageSummary(): Promise<CpUsageSummary | null> {
  const entry = await readEntry<CpUsageSummary>(USAGE_SUMMARY_KEY);
  return entry?.data ?? null;
}

export async function writeUsageSummary(
  summary: CpUsageSummary,
): Promise<void> {
  if (!summary) return;
  await writeEntry(USAGE_SUMMARY_KEY, summary);
}
