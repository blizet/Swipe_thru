"use client";

/**
 * Desk composer mode (Brainstorm vs Shape). Shared between ChatApp and the
 * global left nav so Shape can hide Brainstorm session history.
 */

export type DeskChatMode = "brainstorm" | "shape";

export const DESK_CHAT_MODE_KEY = "conduence:composer-mode";

const EVENT = "conduence:desk-chat-mode";

export function normalizeDeskChatMode(
  raw: string | null | undefined,
): DeskChatMode {
  const mode = String(raw || "").trim().toLowerCase();
  if (mode === "shape" || mode === "training") {
    return "shape";
  }
  return "brainstorm";
}

export function loadDeskChatMode(): DeskChatMode {
  if (typeof window === "undefined") return "brainstorm";
  try {
    const saved = window.localStorage.getItem(DESK_CHAT_MODE_KEY);
    if (!saved) return "brainstorm";
    return normalizeDeskChatMode(saved);
  } catch {
    /* ignore */
  }
  return "brainstorm";
}

export function persistDeskChatMode(mode: DeskChatMode) {
  if (typeof window === "undefined") return;
  try {
    window.localStorage.setItem(DESK_CHAT_MODE_KEY, mode);
  } catch {
    /* ignore */
  }
  window.dispatchEvent(new CustomEvent(EVENT, { detail: mode }));
}

export function subscribeDeskChatMode(
  listener: (mode: DeskChatMode) => void,
): () => void {
  const onCustom = (event: Event) => {
    listener(normalizeDeskChatMode((event as CustomEvent<string>).detail));
  };
  const onStorage = (event: StorageEvent) => {
    if (event.key !== DESK_CHAT_MODE_KEY) return;
    listener(loadDeskChatMode());
  };
  window.addEventListener(EVENT, onCustom);
  window.addEventListener("storage", onStorage);
  return () => {
    window.removeEventListener(EVENT, onCustom);
    window.removeEventListener("storage", onStorage);
  };
}

/* -------------------------------------------------------------------------- */
/* Last Brainstorm chat per memory                                             */
/* -------------------------------------------------------------------------- */

// Shape → Brainstorm must return to the chat the user left, including a
// brand-new empty one, not jump to whichever old chat has history. Kept per
// memory because each memory graph owns its own chats.
const LAST_BRAINSTORM_SESSION_KEY = "conduence:last-brainstorm-session";

function lastBrainstormSessionKey(graphId: string): string {
  return `${LAST_BRAINSTORM_SESSION_KEY}:${graphId}`;
}

export function loadLastBrainstormSessionId(
  graphId: string | null | undefined,
): string | null {
  const id = String(graphId || "").trim();
  if (!id || typeof window === "undefined") return null;
  try {
    return window.localStorage.getItem(lastBrainstormSessionKey(id)) || null;
  } catch {
    return null;
  }
}

export function persistLastBrainstormSessionId(
  graphId: string | null | undefined,
  sessionId: string | null | undefined,
) {
  const id = String(graphId || "").trim();
  if (!id || typeof window === "undefined") return;
  try {
    const value = String(sessionId || "").trim();
    if (value) {
      window.localStorage.setItem(lastBrainstormSessionKey(id), value);
    } else {
      window.localStorage.removeItem(lastBrainstormSessionKey(id));
    }
  } catch {
    /* ignore */
  }
}
