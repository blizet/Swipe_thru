"use client";

/**
 * Thin client for /api/brainstorm/sessions, used by the global left-nav
 * sidebar so it can list/create/rename/delete Brainstorm session history
 * without needing ChatApp mounted (e.g. while on /agents or /library).
 *
 * ChatApp keeps its own internal session state for loading messages of the
 * active session — this module is only for the sidebar's list UI, plus the
 * one list request both of them share.
 */
import { apiJson } from "@/lib/api";
import { loadActiveGraphId } from "@/lib/chat/activeGraph";
import {
  invalidateSessionMessages,
  rememberBrainstormState,
  type BrainstormSessionState,
  type SessionMessageRow,
} from "@/lib/chat/sessionMessagesCache";
import type { SessionSummary } from "@/components/chat/SessionSwitcher";

const ENDPOINT = "/api/brainstorm/sessions";
const LIST_STORAGE_PREFIX = "conduence:brainstorm-sessions";

/** Chats one page lists; "Show more" asks for this many more. */
export const BRAINSTORM_SESSIONS_PAGE = 4;

function libraryGraphId(graphId?: string | null): string {
  return String(graphId || loadActiveGraphId() || "").trim();
}

function scopedEndpoint(graphId: string | null | undefined, limit: number): string | null {
  const id = libraryGraphId(graphId);
  return id
    ? `${ENDPOINT}?graph_id=${encodeURIComponent(id)}&limit=${Math.max(1, Math.floor(limit))}`
    : null;
}

export type BrainstormSessionsList = {
  /** The newest chats, at most the limit asked for. */
  sessions: SessionSummary[];
  activeSessionId: string | null;
  /** More chats exist past these. */
  hasMore: boolean;
  /** False when the request failed; callers should keep what they show. */
  ok: boolean;
};

/* -------------------------------------------------------------------------- */
/* Last-seen list, so a refresh paints the chat list before the network does. */
/* -------------------------------------------------------------------------- */

let listScope = "anon";

export function setBrainstormSessionsScope(next: string | null | undefined) {
  listScope = String(next || "anon");
}

function listStorageKey(graphId: string): string {
  return `${LIST_STORAGE_PREFIX}:${listScope}:${graphId}`;
}

export function peekBrainstormSessions(
  graphId?: string | null,
): SessionSummary[] | null {
  const id = libraryGraphId(graphId);
  if (!id || typeof window === "undefined") return null;
  try {
    const raw = window.sessionStorage.getItem(listStorageKey(id));
    if (!raw) return null;
    const parsed = JSON.parse(raw) as unknown;
    return Array.isArray(parsed) ? (parsed as SessionSummary[]) : null;
  } catch {
    return null;
  }
}

function rememberSessions(graphId: string, sessions: SessionSummary[]) {
  // A reload shows one page again, so only the first page is worth painting.
  if (sessions.length > BRAINSTORM_SESSIONS_PAGE) {
    sessions = sessions.slice(0, BRAINSTORM_SESSIONS_PAGE);
  }
  if (typeof window === "undefined") return;
  try {
    window.sessionStorage.setItem(
      listStorageKey(graphId),
      JSON.stringify(sessions),
    );
  } catch {
    // Storage full or blocked: the next refresh just waits for the network.
  }
}

/* -------------------------------------------------------------------------- */
/* Requests                                                                    */
/* -------------------------------------------------------------------------- */

// The sidebar and ChatApp both list on load and after every change; callers
// asking at the same moment share one request.
const inflightLists = new Map<string, Promise<BrainstormSessionsList>>();

/** A mutation just landed: the next list must not join a request from before it. */
function forgetInflightLists() {
  inflightLists.clear();
}

/**
 * The newest `limit` chats in a memory, newest first. The first page is what
 * the sidebar and ChatApp both ask for, so the two share one request.
 */
export function listBrainstormSessions(
  graphId?: string | null,
  { limit = BRAINSTORM_SESSIONS_PAGE }: { limit?: number } = {},
): Promise<BrainstormSessionsList> {
  const id = libraryGraphId(graphId);
  const url = scopedEndpoint(id, limit);
  if (!url) {
    return Promise.resolve({ sessions: [], activeSessionId: null, hasMore: false, ok: true });
  }
  const pending = inflightLists.get(url);
  if (pending) return pending;
  const request = (async (): Promise<BrainstormSessionsList> => {
    // A chat opened a moment ago is only listed once it is stored; a list
    // read before that would drop it and look like it was deleted.
    await Promise.all(opening.values());
    try {
      const { res, data } = await apiJson<{
        sessions?: SessionSummary[];
        active_session_id?: string | null;
        has_more?: boolean;
      }>(url);
      if (!res.ok) return { sessions: [], activeSessionId: null, hasMore: false, ok: false };
      const sessions = Array.isArray(data?.sessions) ? data!.sessions! : [];
      rememberSessions(id, sessions);
      return {
        sessions,
        activeSessionId: data?.active_session_id || null,
        hasMore: Boolean(data?.has_more),
        ok: true,
      };
    } catch {
      return { sessions: [], activeSessionId: null, hasMore: false, ok: false };
    }
  })();
  inflightLists.set(url, request);
  void request.then(() => {
    if (inflightLists.get(url) === request) inflightLists.delete(url);
  });
  return request;
}

/**
 * Whether a chat belongs to this memory, for one that may sit past the page
 * a caller has. Null when the server could not say.
 */
export async function brainstormSessionInGraph(
  sessionId: string,
  graphId?: string | null,
): Promise<boolean | null> {
  const id = libraryGraphId(graphId);
  if (!id || !sessionId) return false;
  try {
    const { res, data } = await apiJson<{ sessions?: SessionSummary[] }>(
      `${ENDPOINT}?graph_id=${encodeURIComponent(id)}&session_id=${encodeURIComponent(sessionId)}`,
    );
    if (!res.ok) return null;
    return Boolean(data?.sessions?.some((s) => s.session_id === sessionId));
  } catch {
    return null;
  }
}

export async function createBrainstormSession(
  title?: string,
  options: {
    /** Memory to file it under; the active one when omitted. */
    graphId?: string | null;
    /** Turns to seed it with: a guest's chat carried in at sign-in. */
    messages?: SessionMessageRow[];
    /** The id the page already opened it under (see openBrainstormSession). */
    sessionId?: string;
  } = {},
): Promise<SessionSummary | null> {
  const graphId = libraryGraphId(options.graphId);
  if (!graphId) return null;
  try {
    const { res, data } = await apiJson<
      SessionSummary & { session_state?: BrainstormSessionState | null }
    >(ENDPOINT, {
      method: "POST",
      body: JSON.stringify({
        ...(title ? { title } : {}),
        graph_id: graphId,
        ...(options.messages?.length ? { messages: options.messages } : {}),
        ...(options.sessionId ? { session_id: options.sessionId } : {}),
      }),
    });
    if (!res.ok || !data?.session_id) return null;
    // The new chat's first turn can then skip the server's session read.
    rememberBrainstormState(data.session_id, data.session_state);
    return data;
  } catch {
    return null;
  } finally {
    forgetInflightLists();
  }
}

/* -------------------------------------------------------------------------- */
/* New chat without the wait                                                   */
/* -------------------------------------------------------------------------- */

/**
 * Chats opened before the server stored them, by id. A stored one leaves;
 * a refused one stays, resolved to null, so a send can't go to it.
 */
const opening = new Map<string, Promise<SessionSummary | null>>();
const openingRows = new Map<string, SessionSummary>();

function newSessionId(): string {
  if (typeof crypto.randomUUID === "function") return crypto.randomUUID();
  // randomUUID needs a secure context; getRandomValues does not.
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

/**
 * Open a new chat now and store it behind the click. Storing one is several
 * database round trips; the page names the chat itself so it can navigate to
 * it at once. Null when there is no memory to file it under.
 */
export function openBrainstormSession(): {
  session: SessionSummary;
  stored: Promise<SessionSummary | null>;
} | null {
  const graphId = libraryGraphId();
  if (!graphId) return null;
  const now = new Date().toISOString();
  const session: SessionSummary = {
    session_id: newSessionId(),
    title: "New brainstorm",
    message_count: 0,
    status: "active",
    is_active: true,
    created_at: now,
    updated_at: now,
  };
  const id = session.session_id;
  // A list already in flight predates this chat; don't let anyone join it.
  forgetInflightLists();
  const stored = createBrainstormSession(undefined, { graphId, sessionId: id });
  opening.set(id, stored);
  openingRows.set(id, session);
  void stored.then((created) => {
    openingRows.delete(id);
    if (created) opening.delete(id);
  });
  return { session, stored };
}

/** Opened chats the server hasn't answered for yet, for a list to keep. */
export function peekOpeningBrainstormSessions(): SessionSummary[] {
  return [...openingRows.values()];
}

/** The chat was opened here and is still being stored, or was refused. */
export function isBrainstormSessionOpening(
  sessionId: string | null | undefined,
): boolean {
  return Boolean(sessionId && opening.has(sessionId));
}

/** Waits for an opened chat to be stored. False when the server refused it. */
export async function brainstormSessionStored(
  sessionId: string | null | undefined,
): Promise<boolean> {
  const pending = sessionId ? opening.get(sessionId) : undefined;
  return pending ? Boolean(await pending) : true;
}

export async function renameBrainstormSession(
  sessionId: string,
  title: string,
): Promise<SessionSummary | null> {
  // Renamed or deleted straight after New chat: the row must exist first.
  if (!(await brainstormSessionStored(sessionId))) return null;
  try {
    const { res, data } = await apiJson<SessionSummary>(
      `${ENDPOINT}/${sessionId}`,
      { method: "PATCH", body: JSON.stringify({ title }) },
    );
    return res.ok && data?.session_id ? data : null;
  } catch {
    return null;
  } finally {
    forgetInflightLists();
  }
}

export async function deleteBrainstormSession(
  sessionId: string,
): Promise<boolean> {
  if (!(await brainstormSessionStored(sessionId))) return false;
  try {
    const { res } = await apiJson<{ deleted?: boolean }>(
      `${ENDPOINT}/${sessionId}`,
      { method: "DELETE" },
    );
    if (res.ok) invalidateSessionMessages("brainstorm", sessionId);
    return res.ok;
  } catch {
    return false;
  } finally {
    forgetInflightLists();
  }
}

/**
 * Lightweight same-tab pub-sub so the global sidebar (list UI) and ChatApp
 * (message/session state) can stay in sync without prop-drilling — ChatApp
 * lives inside page `children`, the sidebar lives alongside it in the shell.
 */
type Listener = () => void;
const listeners = new Set<Listener>();

export function notifyBrainstormSessionsChanged() {
  // Whatever changed happened server-side before this call; don't let a
  // listener reuse a list request that started earlier.
  forgetInflightLists();
  for (const listener of listeners) listener();
}

export function subscribeBrainstormSessionsChanged(
  listener: Listener,
): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}
