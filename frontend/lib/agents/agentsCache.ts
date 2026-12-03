"use client";

import type {
  Agent,
  AgentDeploySchema,
  AgentGraph,
  AgentTrigger,
  OpenMarketsByAgent,
  OrchestratorRun,
  OrchestratorState,
  TriggerRawEvent,
} from "@/lib/types";
import { pruneIndexedDb } from "@/lib/cache/pruneIndexedDb";
import { normalizeMemoryTemperature } from "@/lib/agentMemory";

/**
 * IndexedDB + memory cache for agents + shared library catalogs.
 * Stale-while-revalidate: paint cached data immediately, refresh from network.
 *
 * Catalog keys are shared across Desk (memory picker), Agents create/list, and
 * Library so schema/triggers/graphs/trigger-runs/trigger-events are stored once — not per-page
 * duplicates. Graph *payloads* (nodes/edges) live in conduence-graph-cache;
 * this store only keeps the lightweight graphs catalog metadata.
 */

const DB_NAME = "conduence-agents-cache";
const DB_VERSION = 1;
const STORE = "entries";
/** How long cached payloads may still be painted (SWR). */
const TTL_MS = 24 * 60 * 60 * 1000;
/** Trigger event lists turn over faster — keep a shorter paint window. */
const TRIGGER_RUNS_TTL_MS = 30 * 60 * 1000;
const MAX_ENTRIES = 48;
const AGENT_ACTIVITY_TTL_MS = 10 * 60 * 1000;
const PERSIST_REFRESH_MS = 5 * 60 * 1000;

type CacheListener = () => void;
const listeners = new Set<CacheListener>();

/** Subscribe to catalog/list cache writes (for live UI refresh). */
export function subscribeAgentsCache(listener: CacheListener): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

function notifyAgentsCache() {
  for (const listener of listeners) {
    try {
      listener();
    } catch {
      /* ignore subscriber errors */
    }
  }
}
const LIST_KEY = "list";
const CREATE_DRAFT_KEY = "create-draft";
/** Shared catalogs — one entry each for the whole app. */
const SCHEMA_KEY = "catalog-schema";
const TRIGGERS_KEY = "catalog-triggers";
const GRAPHS_KEY = "catalog-graphs";
/** Legacy keys from create-panel-only caching; migrated on read. */
const LEGACY_SCHEMA_KEY = "create-schema";
const LEGACY_TRIGGERS_KEY = "create-triggers";
/** Pre-rename product term ("strategies"). */
const LEGACY_STRATEGIES_KEY = "catalog-strategies";
const LEGACY_CREATE_STRATEGIES_KEY = "create-strategies";
const LEGACY_GRAPHS_KEY = "create-graphs";

export type CatalogGraphsCache = {
  graphs: AgentGraph[];
  activeGraphId: string | null;
};

export type AgentCreateDraft = {
  name: string;
  userPrompt: string;
  tradingMode: string;
  /** Kept as the raw string the user typed, so a half-typed value survives. */
  startingCapital: string;
  /** Same, for the per-agent concurrency input. */
  maxSlots: string;
  model: string;
  /** Reasoning guardrail switch; off unless the user turned it on. */
  reasoningGuard?: boolean;
  /** Memory temperature; low unless the user chose medium or high. */
  memoryTemperature?: "low" | "medium" | "high";
  /** Reasoning effort level; "default" unless the user picked one. */
  reasoningEffort?: string;
  tools: string[];
  enabledTriggers: string[];
  /** Ordered graph ids — index 0 = priority 1 (highest). */
  selectedGraphIds: string[];
  /** @deprecated Prefer selectedGraphIds */
  selectedGraphId?: string | null;
  userGraphPriority?: number | null;
  catalogTab?: "tools" | "triggers" | "graphs";
};

type CacheEntry<T> = {
  key: string;
  data: T;
  fetchedAt: number;
};

let cacheScope = "anon";
const memory = new Map<string, CacheEntry<unknown>>();
const clearedLegacyKeys = new Set<string>();
let dbPromise: Promise<IDBDatabase> | null = null;

export function setAgentsCacheScope(scope: string | null | undefined, prune = false) {
  const next = String(scope || "").trim() || "anon";
  if (next === cacheScope && !prune) return;
  if (next !== cacheScope) {
    cacheScope = next;
    memory.clear();
    clearedLegacyKeys.clear();
  }
  // Keep only the active account's rows on shared browsers.
  void openDb()
    .then((db) => pruneIfNeeded(db, next))
    .catch(() => {});
}

function scopedKey(part: string): string {
  return `${cacheScope}::${part}`;
}

function ttlForKey(key: string): number {
  if (key.includes("::trigger-runs:") || key.includes("::trigger-events:")) {
    return TRIGGER_RUNS_TTL_MS;
  }
  if (key.includes("::agent-state:") || key.includes("::agent-open-markets:")) {
    return AGENT_ACTIVITY_TTL_MS;
  }
  return TTL_MS;
}

function isFresh<T>(entry: CacheEntry<T> | null | undefined): entry is CacheEntry<T> {
  const age = Date.now() - Number(entry?.fetchedAt || 0);
  return Boolean(entry?.data != null && age >= 0 && age < ttlForKey(entry.key));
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
  return pruneIndexedDb(db, STORE, scope, MAX_ENTRIES, ttlForKey);
}

function stableJson(value: unknown): string {
  try {
    return JSON.stringify(value);
  } catch {
    return "";
  }
}

/**
 * Write cache entry. Touches fetchedAt even when payload is unchanged so
 * successful revalidations are recorded. Returns whether data changed.
 */
async function writeEntry<T>(part: string, data: T): Promise<boolean> {
  const key = scopedKey(part);
  const existing = memory.get(key) as CacheEntry<T> | undefined;
  const unchanged =
    existing != null &&
    existing.data != null &&
    stableJson(existing.data) === stableJson(data);
  if (
    unchanged &&
    !part.startsWith("agent:") &&
    Date.now() - existing.fetchedAt < PERSIST_REFRESH_MS
  ) {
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
    // Memory cache still works if IndexedDB is blocked.
  }

  if (!unchanged) notifyAgentsCache();
  return !unchanged;
}

/** Read canonical key; if missing, promote a legacy key once then delete it. */
async function readMigratingEntry<T>(
  part: string,
  legacyPart: string,
): Promise<CacheEntry<T> | null> {
  const current = await readEntry<T>(part);
  if (current) return current;

  const legacy = await readEntry<T>(legacyPart);
  if (!legacy) return null;

  await writeEntry(part, legacy.data);
  await deleteEntry(legacyPart);
  return readEntry<T>(part);
}

async function deleteEntry(part: string) {
  const key = scopedKey(part);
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
    // ignore
  }
}

async function deleteLegacyOnce(part: string) {
  if (clearedLegacyKeys.has(part)) return;
  clearedLegacyKeys.add(part);
  await deleteEntry(part);
}

function agentPart(agentId: string): string {
  return `agent:${String(agentId || "").trim()}`;
}

function agentStatePart(agentId: string): string {
  return `agent-state:${String(agentId || "").trim()}`;
}

function agentOpenMarketsPart(agentId: string): string {
  return `agent-open-markets:${String(agentId || "").trim()}`;
}

/** Sync peek — use for initial UI state when memory is warm. */
export function peekAgentsList(): Agent[] | null {
  const key = scopedKey(LIST_KEY);
  const mem = memory.get(key) as CacheEntry<Agent[]> | undefined;
  if (!isFresh(mem) || !Array.isArray(mem.data)) return null;
  return mem.data;
}

export function peekAgent(agentId: string): Agent | null {
  const id = String(agentId || "").trim();
  if (!id) return null;
  const key = scopedKey(agentPart(id));
  const mem = memory.get(key) as CacheEntry<Agent> | undefined;
  if (!isFresh(mem) || !mem.data?.agent_id) return null;
  return mem.data;
}

export async function readAgentsList(): Promise<Agent[] | null> {
  const entry = await readEntry<Agent[]>(LIST_KEY);
  return entry && Array.isArray(entry.data) ? entry.data : null;
}

export async function readAgent(agentId: string): Promise<Agent | null> {
  const id = String(agentId || "").trim();
  if (!id) return null;
  const entry = await readEntry<Agent>(agentPart(id));
  if (entry?.data?.agent_id) return entry.data;
  const list = await readAgentsList();
  return list?.find((agent) => agent.agent_id === id) || null;
}

export async function writeAgentsList(agents: Agent[]) {
  if (!Array.isArray(agents)) return;
  await writeEntry(LIST_KEY, agents);
  // Keep individual agent entries warm for detail navigations.
  for (const agent of agents) {
    if (agent?.agent_id) {
      memory.set(scopedKey(agentPart(agent.agent_id)), {
        key: scopedKey(agentPart(agent.agent_id)),
        data: agent,
        fetchedAt: Date.now(),
      });
    }
  }
}

/** Force-drop catalog keys so the next read must revalidate from network. */
export async function invalidateCatalogs() {
  clearedLegacyKeys.clear();
  await deleteEntry(SCHEMA_KEY);
  await deleteEntry(TRIGGERS_KEY);
  await deleteEntry(GRAPHS_KEY);
  await deleteEntry(LEGACY_SCHEMA_KEY);
  await deleteEntry(LEGACY_TRIGGERS_KEY);
  await deleteEntry(LEGACY_GRAPHS_KEY);
  await deleteEntry(LEGACY_STRATEGIES_KEY);
  await deleteEntry(LEGACY_CREATE_STRATEGIES_KEY);
  notifyAgentsCache();
}

export async function writeAgent(agent: Agent) {
  if (!agent?.agent_id) return;
  const list = peekAgentsList();
  if (list) {
    const next = list.some((a) => a.agent_id === agent.agent_id)
      ? list.map((a) => (a.agent_id === agent.agent_id ? { ...a, ...agent } : a))
      : [agent, ...list];
    await writeEntry(LIST_KEY, next);
    // The list already carries this detail; keep its fast memory peek only.
    await deleteEntry(agentPart(agent.agent_id));
    const key = scopedKey(agentPart(agent.agent_id));
    memory.set(key, { key, data: agent, fetchedAt: Date.now() });
  } else {
    await writeEntry(agentPart(agent.agent_id), agent);
  }
}

export async function invalidateAgent(agentId: string) {
  const id = String(agentId || "").trim();
  if (!id) return;
  await deleteEntry(agentPart(id));
  await deleteEntry(agentStatePart(id));
  await deleteEntry(agentOpenMarketsPart(id));
  const list = peekAgentsList();
  if (list) {
    await writeEntry(
      LIST_KEY,
      list.filter((a) => a.agent_id !== id),
    );
  }
}

export async function invalidateAgentsList() {
  await deleteEntry(LIST_KEY);
}

/** Sync peek — warm memory for agent orchestrator state (runs/decisions). */
export function peekAgentState(agentId: string): OrchestratorState | null {
  const id = String(agentId || "").trim();
  if (!id) return null;
  const key = scopedKey(agentStatePart(id));
  const mem = memory.get(key) as CacheEntry<OrchestratorState> | undefined;
  if (!isFresh(mem) || !mem.data || typeof mem.data !== "object") return null;
  return mem.data;
}

export async function readAgentState(
  agentId: string,
): Promise<OrchestratorState | null> {
  const id = String(agentId || "").trim();
  if (!id) return null;
  const entry = await readEntry<OrchestratorState>(agentStatePart(id));
  return entry?.data && typeof entry.data === "object" ? entry.data : null;
}

export async function writeAgentState(
  agentId: string,
  state: OrchestratorState,
) {
  const id = String(agentId || "").trim();
  if (!id || !state || typeof state !== "object") return;
  // Trading is the only reader. Keep its warm-paint inputs, not the full
  // orchestrator response (which can include evidence and rule histories).
  const compact: OrchestratorState = {
    agent: state.agent
      ? {
          agent_id: state.agent.agent_id,
          trading_mode: state.agent.trading_mode,
          scoring_policy: state.agent.scoring_policy,
        }
      : undefined,
    positions: state.positions,
    statistics: state.statistics,
    bankroll: state.bankroll,
    runs: state.runs,
  };
  await writeEntry(agentStatePart(id), compact);
}

/** Sync peek — warm memory for Trading tab open/rejected markets. */
export function peekAgentOpenMarkets(
  agentId: string,
): OpenMarketsByAgent | null {
  const id = String(agentId || "").trim();
  if (!id) return null;
  const key = scopedKey(agentOpenMarketsPart(id));
  const mem = memory.get(key) as CacheEntry<OpenMarketsByAgent> | undefined;
  if (!isFresh(mem) || !mem.data || typeof mem.data !== "object") return null;
  return mem.data;
}

export async function readAgentOpenMarkets(
  agentId: string,
): Promise<OpenMarketsByAgent | null> {
  const id = String(agentId || "").trim();
  if (!id) return null;
  const entry = await readEntry<OpenMarketsByAgent>(agentOpenMarketsPart(id));
  return entry?.data && typeof entry.data === "object" ? entry.data : null;
}

export async function writeAgentOpenMarkets(
  agentId: string,
  payload: OpenMarketsByAgent,
  opts?: { merge?: boolean },
) {
  const id = String(agentId || "").trim();
  if (!id || !payload || typeof payload !== "object") return;
  const prev = await readAgentOpenMarkets(id);
  const closedTrades = _mergeClosedTrades(
    prev?.closed_trades,
    payload.closed_trades,
  );
  const closedKeys = _closedPositionKeys(closedTrades, [
    ...(Array.isArray(prev?.markets) ? prev.markets : []),
    ...(Array.isArray(payload.markets) ? payload.markets : []),
  ]);
  const incomingMarkets = Array.isArray(payload.markets)
    ? payload.markets
    : opts?.merge && Array.isArray(prev?.markets)
      ? prev.markets
      : [];
  await writeEntry(agentOpenMarketsPart(id), {
    agent: payload.agent || prev?.agent || { agent_id: id },
    markets: incomingMarkets.filter((row) => !_isClosedCacheRow(row, closedKeys)),
    closed_trades: closedTrades as OpenMarketsByAgent["closed_trades"],
    rejected_markets: Array.isArray(payload.rejected_markets)
      ? payload.rejected_markets
      : opts?.merge && Array.isArray(prev?.rejected_markets)
        ? prev.rejected_markets
        : [],
  });
}

function _rowCacheKey(row: {
  condition_id?: string;
  position_id?: string;
  simulation?: { position_id?: string; status?: string } | null;
}): string {
  const pid = String(
    row?.simulation?.position_id || row?.position_id || "",
  ).trim();
  if (pid) return `p:${pid}`;
  return `c:${String(row?.condition_id || "").trim().toLowerCase()}`;
}

function _isClosedSim(row: {
  simulation?: { status?: string } | null;
  status?: string;
}): boolean {
  return (
    String(row?.simulation?.status || row?.status || "")
      .trim()
      .toLowerCase() === "closed"
  );
}

function _closedPositionKeys(
  closedTrades: unknown[],
  markets: unknown[],
): Set<string> {
  const keys = new Set<string>();
  for (const row of closedTrades) {
    if (row && typeof row === "object") {
      const key = _rowCacheKey(row as { condition_id?: string });
      if (key !== "c:" && key !== "p:") keys.add(key);
    }
  }
  for (const row of markets) {
    if (row && typeof row === "object" && _isClosedSim(row as { status?: string })) {
      const key = _rowCacheKey(row as { condition_id?: string });
      if (key !== "c:" && key !== "p:") keys.add(key);
    }
  }
  return keys;
}

function _isClosedCacheRow(
  row: { condition_id?: string; simulation?: { status?: string } | null },
  closedKeys: Set<string>,
): boolean {
  if (_isClosedSim(row)) return true;
  const key = _rowCacheKey(row);
  return closedKeys.has(key);
}

function _mergeClosedTrades(
  prev: unknown[] | undefined,
  incoming: unknown[] | undefined,
): unknown[] {
  const byKey = new Map<string, unknown>();
  for (const row of [...(prev || []), ...(incoming || [])]) {
    if (!row || typeof row !== "object") continue;
    const key = _rowCacheKey(row as { condition_id?: string });
    if (key === "c:" || key === "p:") continue;
    byKey.set(key, row);
  }
  if (Array.isArray(incoming) && incoming.length === 0 && byKey.size === 0) {
    return [];
  }
  return [...byKey.values()];
}

function normalizeCreateDraft(
  raw: Partial<AgentCreateDraft> | null | undefined,
): AgentCreateDraft | null {
  if (!raw || typeof raw !== "object") return null;
  const rawTab = String(
    (raw as { catalogTab?: string }).catalogTab || "",
  ).trim();
  const catalogTab =
    rawTab === "tools" || rawTab === "triggers" || rawTab === "graphs"
      ? (rawTab as "tools" | "triggers" | "graphs")
      : rawTab === "strategies"
        ? "triggers"
        : undefined;
  const selectedGraphIds = Array.isArray(raw.selectedGraphIds)
    ? raw.selectedGraphIds.map(String).filter(Boolean)
    : raw.selectedGraphId
      ? [String(raw.selectedGraphId)]
      : [];
  let userGraphPriority: number | null = null;
  if (raw.userGraphPriority != null && raw.userGraphPriority !== ("" as never)) {
    const n = Number(raw.userGraphPriority);
    userGraphPriority = Number.isFinite(n) ? n : null;
  }
  return {
    name: String(raw.name || ""),
    userPrompt: String(raw.userPrompt || ""),
    tradingMode: String(raw.tradingMode || "paper"),
    startingCapital: String(raw.startingCapital ?? "") || "10000",
    maxSlots: String(raw.maxSlots ?? "") || "5",
    model: String(raw.model || "gpt-6-sol"),
    reasoningGuard: raw.reasoningGuard === true,
    memoryTemperature: normalizeMemoryTemperature(raw.memoryTemperature),
    reasoningEffort: String(raw.reasoningEffort || "default"),
    tools: Array.isArray(raw.tools) ? raw.tools.map(String) : [],
    enabledTriggers: Array.isArray(raw.enabledTriggers)
      ? raw.enabledTriggers.map(String)
      : Array.isArray((raw as { enabledStrategies?: string[] }).enabledStrategies)
        ? (raw as { enabledStrategies?: string[] }).enabledStrategies!.map(String)
        : [],
    selectedGraphIds,
    selectedGraphId: selectedGraphIds[0] || null,
    userGraphPriority,
    catalogTab,
  };
}

/** Sync peek of in-progress agent create form (excludes API keys). */
export function peekAgentCreateDraft(): AgentCreateDraft | null {
  const key = scopedKey(CREATE_DRAFT_KEY);
  const mem = memory.get(key) as CacheEntry<AgentCreateDraft> | undefined;
  if (!isFresh(mem)) return null;
  return normalizeCreateDraft(mem.data);
}

export async function readAgentCreateDraft(): Promise<AgentCreateDraft | null> {
  const entry = await readEntry<AgentCreateDraft>(CREATE_DRAFT_KEY);
  return normalizeCreateDraft(entry?.data);
}

export async function writeAgentCreateDraft(draft: AgentCreateDraft) {
  const normalized = normalizeCreateDraft(draft);
  if (!normalized) return;
  await writeEntry(CREATE_DRAFT_KEY, normalized);
}

export async function clearAgentCreateDraft() {
  await deleteEntry(CREATE_DRAFT_KEY);
}

function peekCatalogPart<T>(
  part: string,
  legacyPart: string,
  ok: (data: unknown) => data is T,
): T | null {
  const key = scopedKey(part);
  const mem = memory.get(key) as CacheEntry<T> | undefined;
  if (isFresh(mem) && ok(mem.data)) return mem.data;

  const legacyKey = scopedKey(legacyPart);
  const legacy = memory.get(legacyKey) as CacheEntry<T> | undefined;
  if (isFresh(legacy) && ok(legacy.data)) {
    // Promote into canonical key in memory (IDB migrate happens on read).
    memory.set(key, {
      key,
      data: legacy.data,
      fetchedAt: legacy.fetchedAt,
    });
    memory.delete(legacyKey);
    return legacy.data;
  }
  return null;
}

function isSchema(data: unknown): data is AgentDeploySchema {
  return Boolean(data && typeof data === "object");
}

function isTriggers(data: unknown): data is AgentTrigger[] {
  return Array.isArray(data);
}

function isGraphs(data: unknown): data is CatalogGraphsCache {
  return Boolean(
    data &&
      typeof data === "object" &&
      Array.isArray((data as CatalogGraphsCache).graphs),
  );
}

/** Shared deploy/tool schema — used by Library + agent create. */
export function peekCatalogSchema(): AgentDeploySchema | null {
  return peekCatalogPart(SCHEMA_KEY, LEGACY_SCHEMA_KEY, isSchema);
}

export async function readCatalogSchema(): Promise<AgentDeploySchema | null> {
  const entry = await readMigratingEntry<AgentDeploySchema>(
    SCHEMA_KEY,
    LEGACY_SCHEMA_KEY,
  );
  return entry?.data && isSchema(entry.data) ? entry.data : null;
}

export async function writeCatalogSchema(schema: AgentDeploySchema) {
  if (!isSchema(schema)) return;
  await writeEntry(SCHEMA_KEY, schema);
  // Drop legacy duplicate if still present.
  await deleteLegacyOnce(LEGACY_SCHEMA_KEY);
}

/** Shared triggers list — Library + agent create. */
export function peekCatalogTriggers(): AgentTrigger[] | null {
  return (
    peekCatalogPart(TRIGGERS_KEY, LEGACY_TRIGGERS_KEY, isTriggers) ||
    peekCatalogPart(TRIGGERS_KEY, LEGACY_STRATEGIES_KEY, isTriggers) ||
    peekCatalogPart(TRIGGERS_KEY, LEGACY_CREATE_STRATEGIES_KEY, isTriggers)
  );
}

export async function readCatalogTriggers(): Promise<AgentTrigger[] | null> {
  const entry =
    (await readMigratingEntry<AgentTrigger[]>(
      TRIGGERS_KEY,
      LEGACY_TRIGGERS_KEY,
    )) ||
    (await readMigratingEntry<AgentTrigger[]>(
      TRIGGERS_KEY,
      LEGACY_STRATEGIES_KEY,
    )) ||
    (await readMigratingEntry<AgentTrigger[]>(
      TRIGGERS_KEY,
      LEGACY_CREATE_STRATEGIES_KEY,
    ));
  return entry && isTriggers(entry.data) ? entry.data : null;
}

export async function writeCatalogTriggers(rows: AgentTrigger[]) {
  if (!Array.isArray(rows)) return;
  await writeEntry(TRIGGERS_KEY, rows);
  await deleteLegacyOnce(LEGACY_TRIGGERS_KEY);
  await deleteLegacyOnce(LEGACY_STRATEGIES_KEY);
  await deleteLegacyOnce(LEGACY_CREATE_STRATEGIES_KEY);
}

function triggerRunsPart(triggerId: string): string {
  return `trigger-runs:${String(triggerId || "").trim()}`;
}

function isTriggerRuns(value: unknown): value is OrchestratorRun[] {
  return Array.isArray(value);
}

function isFreshTriggerRuns(
  entry: CacheEntry<OrchestratorRun[]> | null | undefined,
): entry is CacheEntry<OrchestratorRun[]> {
  const age = Date.now() - Number(entry?.fetchedAt || 0);
  return Boolean(
    entry &&
      isTriggerRuns(entry.data) &&
      age >= 0 && age < TRIGGER_RUNS_TTL_MS,
  );
}

/** Library trigger detail — recent runs / events for one trigger. */
export function peekTriggerRuns(triggerId: string): OrchestratorRun[] | null {
  const id = String(triggerId || "").trim();
  if (!id) return null;
  const key = scopedKey(triggerRunsPart(id));
  const mem = memory.get(key) as CacheEntry<OrchestratorRun[]> | undefined;
  if (!isFreshTriggerRuns(mem)) return null;
  return mem.data;
}

export async function readTriggerRuns(
  triggerId: string,
): Promise<OrchestratorRun[] | null> {
  const id = String(triggerId || "").trim();
  if (!id) return null;
  const key = scopedKey(triggerRunsPart(id));
  const mem = memory.get(key) as CacheEntry<OrchestratorRun[]> | undefined;
  if (isFreshTriggerRuns(mem)) return mem.data;

  try {
    const db = await openDb();
    const tx = db.transaction(STORE, "readonly");
    const row = (await idbRequest(
      tx.objectStore(STORE).get(key),
    )) as CacheEntry<OrchestratorRun[]> | undefined;
    if (!isFreshTriggerRuns(row)) return null;
    memory.set(key, row);
    return row.data;
  } catch {
    return null;
  }
}

export async function writeTriggerRuns(
  triggerId: string,
  runs: OrchestratorRun[],
) {
  const id = String(triggerId || "").trim();
  if (!id || !Array.isArray(runs)) return;
  await writeEntry(triggerRunsPart(id), runs);
}

export type TriggerEventSeriesCache = {
  window: "15m" | "1h" | "7d";
  total: number;
  buckets: { start: string; count: number }[];
};

/** First event page plus chart windows for one trigger. */
export type TriggerEventsCache = {
  events: TriggerRawEvent[];
  total: number;
  formatting: boolean;
  series: Partial<Record<TriggerEventSeriesCache["window"], TriggerEventSeriesCache>>;
};

/** Skip a repeat network read when this trigger was stored recently. */
export const TRIGGER_EVENTS_FRESH_MS = 60 * 1000;

function triggerEventsPart(triggerId: string): string {
  return `trigger-events:${String(triggerId || "").trim()}`;
}

function isTriggerEventsCache(value: unknown): value is TriggerEventsCache {
  if (!value || typeof value !== "object") return false;
  const row = value as TriggerEventsCache;
  return (
    Array.isArray(row.events) &&
    typeof row.total === "number" &&
    typeof row.formatting === "boolean" &&
    !!row.series &&
    typeof row.series === "object"
  );
}

function blankTriggerEvents(): TriggerEventsCache {
  return { events: [], total: 0, formatting: false, series: {} };
}

function triggerEventsMemory(
  triggerId: string,
): CacheEntry<TriggerEventsCache> | null {
  const id = String(triggerId || "").trim();
  if (!id) return null;
  const mem = memory.get(scopedKey(triggerEventsPart(id))) as
    | CacheEntry<TriggerEventsCache>
    | undefined;
  if (!mem || !isTriggerEventsCache(mem.data)) return null;
  const age = Date.now() - Number(mem.fetchedAt || 0);
  if (!(age >= 0 && age < TRIGGER_RUNS_TTL_MS)) return null;
  return mem;
}

/** Sync peek — first paint when this trigger's events are already in memory. */
export function peekTriggerEvents(triggerId: string): TriggerEventsCache | null {
  return triggerEventsMemory(triggerId)?.data ?? null;
}

/** Age of the in-memory event cache, or null when there is nothing fresh. */
export function triggerEventsAgeMs(triggerId: string): number | null {
  const entry = triggerEventsMemory(triggerId);
  if (!entry) return null;
  return Date.now() - entry.fetchedAt;
}

export async function readTriggerEvents(
  triggerId: string,
): Promise<TriggerEventsCache | null> {
  const id = String(triggerId || "").trim();
  if (!id) return null;
  const warm = peekTriggerEvents(id);
  if (warm) return warm;
  const entry = await readEntry<TriggerEventsCache>(triggerEventsPart(id));
  if (!entry || !isTriggerEventsCache(entry.data)) return null;
  return entry.data;
}

const triggerEventWrites = new Map<string, Promise<void>>();

async function storedTriggerEvents(triggerId: string): Promise<TriggerEventsCache> {
  const key = scopedKey(triggerEventsPart(triggerId));
  const mem = memory.get(key) as CacheEntry<TriggerEventsCache> | undefined;
  if (mem && isTriggerEventsCache(mem.data)) return mem.data;
  try {
    const db = await openDb();
    const tx = db.transaction(STORE, "readonly");
    const row = (await idbRequest(tx.objectStore(STORE).get(key))) as
      | CacheEntry<TriggerEventsCache>
      | undefined;
    if (row && isTriggerEventsCache(row.data)) {
      memory.set(key, row);
      return row.data;
    }
  } catch {
    // Fall through to an empty record; the next write still lands in memory.
  }
  return blankTriggerEvents();
}

async function updateTriggerEvents(
  triggerId: string,
  mutate: (current: TriggerEventsCache) => TriggerEventsCache,
) {
  const id = String(triggerId || "").trim();
  if (!id) return;
  const previous = triggerEventWrites.get(id) ?? Promise.resolve();
  const run = previous
    .catch(() => undefined)
    .then(async () => {
      const current = await storedTriggerEvents(id);
      await writeEntry(triggerEventsPart(id), mutate(current));
    });
  triggerEventWrites.set(id, run);
  try {
    await run;
  } finally {
    if (triggerEventWrites.get(id) === run) triggerEventWrites.delete(id);
  }
}

export function writeTriggerEventsPage(
  triggerId: string,
  page: { events: TriggerRawEvent[]; total: number; formatting: boolean },
) {
  if (!Array.isArray(page.events)) return Promise.resolve();
  return updateTriggerEvents(triggerId, (current) => ({
    ...current,
    events: page.events,
    total: page.total,
    formatting: page.formatting,
  }));
}

export function writeTriggerEventSeries(
  triggerId: string,
  series: TriggerEventSeriesCache,
) {
  if (!series?.window) return Promise.resolve();
  return updateTriggerEvents(triggerId, (current) => ({
    ...current,
    series: { ...current.series, [series.window]: series },
  }));
}

/** Shared graphs list — Desk memory picker, agent create, Library. */
export function peekCatalogGraphs(): CatalogGraphsCache | null {
  return peekCatalogPart(GRAPHS_KEY, LEGACY_GRAPHS_KEY, isGraphs);
}

export async function readCatalogGraphs(): Promise<CatalogGraphsCache | null> {
  const entry = await readMigratingEntry<CatalogGraphsCache>(
    GRAPHS_KEY,
    LEGACY_GRAPHS_KEY,
  );
  return entry?.data && isGraphs(entry.data) ? entry.data : null;
}

export async function writeCatalogGraphs(payload: CatalogGraphsCache) {
  if (!payload || !Array.isArray(payload.graphs)) return;
  await writeEntry(GRAPHS_KEY, {
    graphs: payload.graphs,
    activeGraphId: payload.activeGraphId
      ? String(payload.activeGraphId)
      : null,
  });
  await deleteLegacyOnce(LEGACY_GRAPHS_KEY);
}
