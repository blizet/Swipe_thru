"use client";

export type NewChatTransition = {
  phase: "creating" | "opening";
  sessionId?: string;
} | null;

let current: NewChatTransition = null;
const listeners = new Set<() => void>();

export function subscribeNewChatTransition(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

export function readNewChatTransition(): NewChatTransition {
  return current;
}

export function readServerNewChatTransition(): NewChatTransition {
  return null;
}

export function setNewChatTransition(next: NewChatTransition): void {
  current = next;
  for (const listener of listeners) listener();
}

/** Only the destination chat may finish its own opening transition. */
export function finishNewChatTransition(sessionId: string): void {
  if (current?.sessionId !== sessionId) return;
  setNewChatTransition(null);
}
