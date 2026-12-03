"use client";

import { apiJson } from "@/lib/api";

/**
 * Remembered agents-section approval for the signed-in account.
 *
 * Approval is one-way server side (only a pending request can be decided), so
 * once the server says "approved" the agents page opens from this cache with
 * no round trip, and re-checks quietly once the entry is a day old. This is a
 * UI hint only: every agent API still enforces access server side.
 *
 * Only "approved" is stored — pending/none/rejected can change, so they are
 * always asked for. One entry per browser, tagged with its user id, so another
 * account on a shared browser never inherits it.
 */

export type AgentAccessStatus = "unknown" | "none" | "pending" | "approved" | "rejected";

const STORAGE_KEY = "conduence_agent_access_v1";
/** How long a remembered approval is trusted before one background re-check. */
const RECHECK_AFTER_MS = 24 * 60 * 60 * 1000;

type Remembered = { userId: string; checkedAt: number };

let memory: Remembered | null = null;
const inflight = new Map<string, Promise<AgentAccessStatus>>();

function readRemembered(userId: string): Remembered | null {
  if (memory?.userId === userId) return memory;
  if (typeof window === "undefined") return null;
  try {
    const parsed = JSON.parse(window.localStorage.getItem(STORAGE_KEY) || "null") as
      | Partial<Remembered>
      | null;
    if (parsed?.userId !== userId || typeof parsed.checkedAt !== "number") return null;
    memory = { userId, checkedAt: parsed.checkedAt };
    return memory;
  } catch {
    return null;
  }
}

function writeRemembered(entry: Remembered | null) {
  memory = entry;
  if (typeof window === "undefined") return;
  try {
    if (entry) window.localStorage.setItem(STORAGE_KEY, JSON.stringify(entry));
    else window.localStorage.removeItem(STORAGE_KEY);
  } catch {
    /* storage blocked — the in-memory copy still covers this tab */
  }
}

/** "approved" when this account's approval is remembered, otherwise "unknown". */
export function peekAgentAccess(userId: string | null | undefined): AgentAccessStatus {
  return userId && readRemembered(userId) ? "approved" : "unknown";
}

/** Keep the cache in step with a status the server just returned. */
export function recordAgentAccess(userId: string, status: AgentAccessStatus) {
  if (status === "approved") writeRemembered({ userId, checkedAt: Date.now() });
  else if (status !== "unknown" && readRemembered(userId)) writeRemembered(null);
}

/**
 * This account's access. A remembered approval answers without a request
 * until it is a day old; `force` always asks. Concurrent callers (page and
 * sidebar) share one request. A failed request resolves "unknown" and leaves
 * the remembered value alone.
 */
export function loadAgentAccess(
  userId: string,
  { force = false }: { force?: boolean } = {},
): Promise<AgentAccessStatus> {
  const remembered = readRemembered(userId);
  if (!force && remembered && Date.now() - remembered.checkedAt < RECHECK_AFTER_MS) {
    return Promise.resolve("approved");
  }
  const pending = inflight.get(userId);
  if (pending) return pending;
  const request = (async (): Promise<AgentAccessStatus> => {
    try {
      const { res, data } = await apiJson<{ status?: AgentAccessStatus }>("/api/agent-access");
      const status = res.ok && data?.status ? data.status : "unknown";
      recordAgentAccess(userId, status);
      return status;
    } catch {
      return "unknown";
    } finally {
      inflight.delete(userId);
    }
  })();
  inflight.set(userId, request);
  return request;
}
