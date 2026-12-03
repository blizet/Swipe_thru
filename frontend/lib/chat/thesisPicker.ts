"use client";

/**
 * Same-tab pub-sub so the Brainstorm thesis sidebar (right panel) can seed
 * ChatApp's composer without prop-drilling. ChatApp lives in page children;
 * the sidebar is mounted alongside it in ChatWorkspace.
 */

export type ThesisSelection = {
  id: string;
  prompt: string;
};

type Listener = (selection: ThesisSelection | null) => void;

const listeners = new Set<Listener>();
let current: ThesisSelection | null = null;

export function getSelectedThesis(): ThesisSelection | null {
  return current;
}

export function selectThesis(selection: ThesisSelection) {
  current = selection;
  for (const listener of listeners) listener(selection);
}

export function clearThesisSelection() {
  if (current == null) return;
  current = null;
  for (const listener of listeners) listener(null);
}

export function subscribeThesisSelection(listener: Listener): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}
