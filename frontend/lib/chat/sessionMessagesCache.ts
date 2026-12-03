"use client";

/**
 * Brainstorm/Shape transcripts as the server last returned them, shared by
 * ChatApp (which paints them) and the left-nav chat list (which prefetches on
 * hover). Reopening a chat paints from here at once and revalidates behind
 * it, and any number of callers asking for the same transcript share one
 * request.
 *
 * Memory only: a transcript can carry large rendered payloads, and a refresh
 * should always read the durable copy.
 */
import { apiJson } from "@/lib/api";
import type { DeskChatMode } from "@/lib/chat/deskSessionMode";

export type SessionMessageRow = {
  role?: string;
  content?: string;
  ui_payload?: unknown;
};

export type SessionMessagesResponse = {
  messages?: SessionMessageRow[];
  considered_node_names?: string[];
  considered_edge_ids?: string[];
  /** Brainstorm only: the signed copy to send with the chat's next turn. */
  session_state?: BrainstormSessionState | null;
};

/**
 * A Brainstorm chat's context as the server signed it after the last turn.
 * Opaque here: the page only stores it and sends it back, and the server
 * rejects any copy it did not sign.
 */
export type BrainstormSessionState = Record<string, unknown>;

export type SessionMessagesResult =
  | { status: "ok"; data: SessionMessagesResponse }
  | { status: "missing" }
  | { status: "error" };

export type CachedSessionMessages = {
  data: SessionMessagesResponse;
  fetchedAt: number;
};

/** A transcript fetched this recently is served without revalidating. */
export const SESSION_MESSAGES_FRESH_MS = 15_000;
const MAX_ENTRIES = 24;

let scope = "anon";
const entries = new Map<string, CachedSessionMessages>();
const inflight = new Map<string, Promise<SessionMessagesResult>>();
/** Bumped by invalidate so a request already in flight can't write back. */
const generations = new Map<string, number>();
/** Signed Brainstorm session copies, by session id. Memory only. */
const brainstormStates = new Map<string, BrainstormSessionState>();

/** Only Brainstorm stores turns; a Shape session never has an id to read. */
export function sessionMessagesEndpoint(sessionId: string): string {
  return `/api/brainstorm/sessions/${encodeURIComponent(sessionId)}/messages`;
}

function keyOf(mode: DeskChatMode, sessionId: string): string {
  return `${scope}::${mode}:${sessionId}`;
}

/** Signing in as someone else must never paint the previous user's chats. */
export function setSessionMessagesCacheScope(next: string | null | undefined) {
  const value = String(next || "anon");
  if (value === scope) return;
  scope = value;
  entries.clear();
  inflight.clear();
  generations.clear();
  brainstormStates.clear();
}

/**
 * Keep (or, for `null`, drop) the signed copy the server returned for a
 * Brainstorm chat. `undefined` means the response said nothing about it.
 */
export function rememberBrainstormState(
  sessionId: string | null | undefined,
  state: BrainstormSessionState | null | undefined,
) {
  const id = String(sessionId || "").trim();
  if (!id || state === undefined) return;
  if (state && typeof state === "object") brainstormStates.set(id, state);
  else brainstormStates.delete(id);
}

/** The copy to send with this chat's next turn, if the server issued one. */
export function brainstormStateFor(
  sessionId: string | null | undefined,
): BrainstormSessionState | undefined {
  const id = String(sessionId || "").trim();
  return id ? brainstormStates.get(id) : undefined;
}

export function peekSessionMessages(
  mode: DeskChatMode,
  sessionId: string,
): CachedSessionMessages | null {
  return entries.get(keyOf(mode, sessionId)) || null;
}

export function isSessionMessagesFresh(
  entry: CachedSessionMessages | null,
): boolean {
  return Boolean(
    entry && Date.now() - entry.fetchedAt < SESSION_MESSAGES_FRESH_MS,
  );
}

function remember(key: string, data: SessionMessagesResponse) {
  // Re-inserting keeps Map order = least recently fetched first.
  entries.delete(key);
  entries.set(key, { data, fetchedAt: Date.now() });
  while (entries.size > MAX_ENTRIES) {
    const oldest = entries.keys().next().value;
    if (oldest === undefined) break;
    entries.delete(oldest);
  }
}

export function fetchSessionMessages(
  mode: DeskChatMode,
  sessionId: string,
): Promise<SessionMessagesResult> {
  const key = keyOf(mode, sessionId);
  const pending = inflight.get(key);
  if (pending) return pending;
  const generation = generations.get(key) || 0;
  const request = (async (): Promise<SessionMessagesResult> => {
    try {
      const { res, data } = await apiJson<SessionMessagesResponse>(
        sessionMessagesEndpoint(sessionId),
      );
      const current = (generations.get(key) || 0) === generation;
      if (res.status === 404) {
        if (current) entries.delete(key);
        return { status: "missing" };
      }
      if (!res.ok || !data) return { status: "error" };
      if (current) {
        remember(key, data);
        if (mode === "brainstorm") rememberBrainstormState(sessionId, data.session_state);
      }
      return { status: "ok", data };
    } catch {
      return { status: "error" };
    }
  })();
  inflight.set(key, request);
  void request.then(() => {
    if (inflight.get(key) === request) inflight.delete(key);
  });
  return request;
}

/** Record a transcript known without asking, e.g. a chat just created empty. */
export function primeSessionMessages(
  mode: DeskChatMode,
  sessionId: string,
  data: SessionMessagesResponse,
) {
  const id = String(sessionId || "").trim();
  if (!id) return;
  remember(keyOf(mode, id), data);
}

/** Warm a transcript the user is likely to open next. */
export function prefetchSessionMessages(
  mode: DeskChatMode,
  sessionId: string | null | undefined,
) {
  const id = String(sessionId || "").trim();
  if (!id) return;
  if (isSessionMessagesFresh(peekSessionMessages(mode, id))) return;
  void fetchSessionMessages(mode, id);
}

/** Drop a transcript that just changed (a turn landed, the chat was deleted). */
export function invalidateSessionMessages(
  mode: DeskChatMode,
  sessionId: string | null | undefined,
) {
  const id = String(sessionId || "").trim();
  if (!id) return;
  const key = keyOf(mode, id);
  entries.delete(key);
  inflight.delete(key);
  generations.set(key, (generations.get(key) || 0) + 1);
}
