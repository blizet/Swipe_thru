"use client";

/**
 * Brainstorm chats for a signed-out browser. Nothing here is sent to the
 * account: the list and each transcript live in IndexedDB until the user
 * signs in and the open chat is filed as a real session.
 */

import type { SessionSummary } from "@/components/chat/SessionSwitcher";
import { clearDraft, loadDraft } from "@/lib/drafts";
import {
  invalidateSessionMessages,
  type SessionMessageRow,
} from "@/lib/chat/sessionMessagesCache";

/** Same key ChatApp uses for the pre-IndexedDB guest transcript. */
const LEGACY_GUEST_DRAFT = "guest-brainstorm";

const DB_NAME = "conduence-guest-chats";
const DB_VERSION = 2;
const STORE = "chats";
const SUMMARIES_STORE = "summaries";
const SCOPE = "anon";
const MAX_CHATS = 24;
const MAX_WARM_TRANSCRIPTS = 3;

export const GUEST_SESSION_PREFIX = "guest-";

export function isGuestSessionId(sessionId: string | null | undefined): boolean {
  return String(sessionId || "").startsWith(GUEST_SESSION_PREFIX);
}

type GuestChatRow = {
  key: string;
  messages: SessionMessageRow[];
};

type GuestChatSummaryRow = {
  key: string;
  session: SessionSummary;
  fetchedAt: number;
};

let memory = new Map<string, GuestChatSummaryRow>();
const messageMemory = new Map<string, SessionMessageRow[]>();
let listMemory: SessionSummary[] | null = null;
let loaded = false;
let loadingPromise: Promise<void> | null = null;
let dbPromise: Promise<IDBDatabase> | null = null;
const listeners = new Set<() => void>();

export function subscribeGuestChats(listener: () => void): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

function notify() {
  listMemory = [...memory.values()]
    .map((row) => row.session)
    .sort((a, b) => Date.parse(b.updated_at) - Date.parse(a.updated_at));
  for (const listener of listeners) listener();
}

function rememberMessages(sessionId: string, messages: SessionMessageRow[]) {
  messageMemory.delete(sessionId);
  messageMemory.set(sessionId, messages);
  while (messageMemory.size > MAX_WARM_TRANSCRIPTS) {
    const oldest = messageMemory.keys().next().value;
    if (!oldest) break;
    messageMemory.delete(oldest);
  }
}

function keyOf(sessionId: string): string {
  return `${SCOPE}::${sessionId}`;
}

function openDb(): Promise<IDBDatabase> {
  if (typeof indexedDB === "undefined") {
    return Promise.reject(new Error("indexedDB unavailable"));
  }
  if (dbPromise) return dbPromise;
  dbPromise = new Promise((resolve, reject) => {
    const req = indexedDB.open(DB_NAME, DB_VERSION);
    req.onupgradeneeded = (event) => {
      const db = req.result;
      if (!db.objectStoreNames.contains(STORE)) {
        db.createObjectStore(STORE, { keyPath: "key" });
      }
      if (!db.objectStoreNames.contains(SUMMARIES_STORE)) {
        const summaries = db.createObjectStore(SUMMARIES_STORE, { keyPath: "key" });
        summaries.createIndex("fetchedAt", "fetchedAt", { unique: false });
      }
      if (event.oldVersion < 2 && event.oldVersion > 0) {
        const chats = req.transaction!.objectStore(STORE);
        const summaries = req.transaction!.objectStore(SUMMARIES_STORE);
        if (chats.indexNames.contains("fetchedAt")) chats.deleteIndex("fetchedAt");
        const cursorRequest = chats.openCursor();
        cursorRequest.onsuccess = () => {
          const cursor = cursorRequest.result;
          if (!cursor) return;
          const old = cursor.value as GuestChatRow & GuestChatSummaryRow;
          if (old.session && isGuestSessionId(old.session.session_id)) {
            const updatedAt = Date.parse(old.session.updated_at || "");
            summaries.put({
              key: old.key,
              session: old.session,
              fetchedAt: Number.isFinite(old.fetchedAt)
                ? old.fetchedAt
                : Number.isFinite(updatedAt)
                  ? updatedAt
                  : Date.now(),
            } satisfies GuestChatSummaryRow);
            cursor.update({ key: old.key, messages: old.messages || [] } satisfies GuestChatRow);
          } else {
            cursor.delete();
          }
          cursor.continue();
        };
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

function pruneGuestChats(db: IDBDatabase): Promise<void> {
  return new Promise((resolve, reject) => {
    const tx = db.transaction([STORE, SUMMARIES_STORE], "readwrite");
    const chats = tx.objectStore(STORE);
    const summaries = tx.objectStore(SUMMARIES_STORE);
    const cursorRequest = summaries.index("fetchedAt").openKeyCursor();
    const retained: IDBValidKey[] = [];
    cursorRequest.onsuccess = () => {
      const cursor = cursorRequest.result;
      if (!cursor) {
        for (const key of retained.slice(0, Math.max(0, retained.length - MAX_CHATS))) {
          summaries.delete(key);
          chats.delete(key);
        }
        return;
      }
      const key = String(cursor.primaryKey);
      if (!key.startsWith(`${SCOPE}::${GUEST_SESSION_PREFIX}`)) {
        summaries.delete(cursor.primaryKey);
        chats.delete(cursor.primaryKey);
      } else {
        retained.push(cursor.primaryKey);
      }
      cursor.continue();
    };
    cursorRequest.onerror = () => reject(cursorRequest.error);
    tx.oncomplete = () => resolve();
    tx.onerror = () => reject(tx.error);
    tx.onabort = () => reject(tx.error);
  });
}

async function loadAll(): Promise<void> {
  if (loaded) return;
  if (loadingPromise) return loadingPromise;
  loadingPromise = (async () => {
    try {
      const db = await openDb();
      await pruneGuestChats(db).catch(() => {});
      const tx = db.transaction(SUMMARIES_STORE, "readonly");
      const rows = (await idbRequest(tx.objectStore(SUMMARIES_STORE).getAll())) as GuestChatSummaryRow[];
      memory = new Map();
      for (const row of rows || []) {
        const id = String(row?.session?.session_id || "");
        if (id && isGuestSessionId(id)) memory.set(id, row);
      }
    } catch {
      memory = new Map();
    }
    loaded = true;
    notify();
  })();
  try {
    await loadingPromise;
  } finally {
    loadingPromise = null;
  }
}

function sameTurns(a: SessionMessageRow[], b: SessionMessageRow[]): boolean {
  return (
    a.length === b.length &&
    a.every(
      (row, i) => row.role === b[i]?.role && row.content === b[i]?.content,
    )
  );
}

function clipTitle(text: string | undefined): string {
  const value = String(text || "").replace(/\s+/g, " ").trim();
  if (!value) return "New chat";
  return value.length > 48 ? `${value.slice(0, 48).trim()}…` : value;
}

async function writeRow(
  session: SessionSummary,
  messages: SessionMessageRow[],
): Promise<void> {
  const row: GuestChatSummaryRow = {
    key: keyOf(session.session_id),
    session,
    fetchedAt: Date.now(),
  };
  const nextMemory = new Map(memory);
  nextMemory.set(session.session_id, row);
  const overflow = [...nextMemory.values()]
    .sort((a, b) => a.fetchedAt - b.fetchedAt)
    .slice(0, Math.max(0, nextMemory.size - MAX_CHATS));
  for (const old of overflow) {
    nextMemory.delete(old.session.session_id);
  }
  const db = await openDb();
  const tx = db.transaction([STORE, SUMMARIES_STORE], "readwrite");
  const chats = tx.objectStore(STORE);
  const summaries = tx.objectStore(SUMMARIES_STORE);
  for (const old of overflow) {
    chats.delete(old.key);
    summaries.delete(old.key);
  }
  chats.put({ key: row.key, messages } satisfies GuestChatRow);
  summaries.put(row);
  await new Promise<void>((resolve, reject) => {
    tx.oncomplete = () => resolve();
    tx.onerror = () => reject(tx.error);
    tx.onabort = () => reject(tx.error);
  });
  memory = nextMemory;
  rememberMessages(session.session_id, messages);
  for (const old of overflow) messageMemory.delete(old.session.session_id);
  notify();
}

/** Last list read into memory. Null until IndexedDB has been opened. */
export function peekGuestChats(): SessionSummary[] | null {
  return listMemory;
}

export async function listGuestChats(): Promise<SessionSummary[]> {
  await loadAll();
  if (memory.size === 0) {
    const kept = loadDraft<SessionMessageRow[]>(LEGACY_GUEST_DRAFT);
    if (
      Array.isArray(kept) &&
      kept.some((row) => String(row?.content || "").trim())
    ) {
      try {
        const session = await createGuestChat();
        const saved = await saveGuestChatMessages(session.session_id, kept);
        if (saved) clearDraft(LEGACY_GUEST_DRAFT);
      } catch {
        /* An empty list is honest if the browser refused the write. */
      }
    }
  }
  return listMemory || [];
}

export async function getGuestChat(
  sessionId: string,
): Promise<SessionSummary | null> {
  await loadAll();
  return memory.get(sessionId)?.session || null;
}

export async function readGuestChatMessages(
  sessionId: string,
): Promise<SessionMessageRow[]> {
  if (!isGuestSessionId(sessionId)) return [];
  await loadAll();
  if (!memory.has(sessionId)) return [];
  const cached = messageMemory.get(sessionId);
  if (cached) return cached;
  try {
    const db = await openDb();
    const tx = db.transaction(STORE, "readonly");
    const row = (await idbRequest(tx.objectStore(STORE).get(keyOf(sessionId)))) as GuestChatRow | undefined;
    const messages = Array.isArray(row?.messages) ? row.messages : [];
    rememberMessages(sessionId, messages);
    return messages;
  } catch {
    return [];
  }
}

export async function createGuestChat(): Promise<SessionSummary> {
  await loadAll();
  const now = new Date().toISOString();
  const id =
    typeof crypto !== "undefined" && typeof crypto.randomUUID === "function"
      ? crypto.randomUUID()
      : `${Date.now().toString(36)}${Math.random().toString(36).slice(2, 8)}`;
  const session: SessionSummary = {
    session_id: `${GUEST_SESSION_PREFIX}${id}`,
    title: "New chat",
    message_count: 0,
    status: "active",
    is_active: false,
    created_at: now,
    updated_at: now,
  };
  try {
    await writeRow(session, []);
  } catch {
    memory.delete(session.session_id);
    messageMemory.delete(session.session_id);
    throw new Error("guest chat was not saved");
  }
  return session;
}

/** Keep a finished guest transcript locally. A custom title is left alone. */
export async function saveGuestChatMessages(
  sessionId: string,
  messages: SessionMessageRow[],
): Promise<boolean> {
  if (!isGuestSessionId(sessionId) || !messages.length) return false;
  await loadAll();
  const existing = memory.get(sessionId);
  if (!existing) return false;
  // Opening a chat repaints the same turns; that isn't activity, so it must
  // not move the chat to the top of the list.
  if (sameTurns(await readGuestChatMessages(sessionId), messages)) return true;
  const firstUser = messages.find(
    (row) => row.role === "user" && String(row.content || "").trim(),
  );
  const title =
    existing.session.title && existing.session.title !== "New chat"
      ? existing.session.title
      : clipTitle(firstUser?.content);
  try {
    await writeRow(
      {
        ...existing.session,
        title,
        message_count: messages.length,
        updated_at: new Date().toISOString(),
      },
      messages,
    );
    return true;
  } catch {
    /* Keep the transcript on screen; the next settled turn tries again. */
    return false;
  }
}

export async function renameGuestChat(
  sessionId: string,
  title: string,
): Promise<SessionSummary | null> {
  const next = title.trim();
  if (!isGuestSessionId(sessionId) || !next) return null;
  await loadAll();
  const existing = memory.get(sessionId);
  if (!existing) return null;
  const messages = await readGuestChatMessages(sessionId);
  const session = {
    ...existing.session,
    title: next,
    updated_at: new Date().toISOString(),
  };
  try {
    await writeRow(session, messages);
  } catch {
    return null;
  }
  return session;
}

export async function deleteGuestChat(sessionId: string): Promise<boolean> {
  if (!isGuestSessionId(sessionId)) return false;
  await loadAll();
  const existing = memory.get(sessionId);
  if (!existing) return false;
  const messages = await readGuestChatMessages(sessionId);
  memory.delete(sessionId);
  messageMemory.delete(sessionId);
  invalidateSessionMessages("brainstorm", sessionId);
  // Signing in files the browser draft as a saved chat; a deleted chat must
  // not come back that way.
  const kept = loadDraft<SessionMessageRow[]>(LEGACY_GUEST_DRAFT);
  if (Array.isArray(kept) && sameTurns(kept, messages)) {
    clearDraft(LEGACY_GUEST_DRAFT);
  }
  notify();
  try {
    const db = await openDb();
    const tx = db.transaction([STORE, SUMMARIES_STORE], "readwrite");
    tx.objectStore(STORE).delete(keyOf(sessionId));
    tx.objectStore(SUMMARIES_STORE).delete(keyOf(sessionId));
    await new Promise<void>((resolve, reject) => {
      tx.oncomplete = () => resolve();
      tx.onerror = () => reject(tx.error);
      tx.onabort = () => reject(tx.error);
    });
  } catch {
    /* Already gone from the list on screen. */
  }
  return true;
}
