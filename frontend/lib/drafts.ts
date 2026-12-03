/**
 * Small localStorage drafts that survive a reload.
 *
 * Desk keeps the guest brainstorm composer and chat here. Keys are not
 * scoped to a user: the draft belongs to whoever is at this browser.
 */

const PREFIX = "conduence:draft:";
const TTL_MS = 7 * 24 * 60 * 60 * 1000;

type Stored<T> = { savedAt: number; data: T };

export function loadDraft<T>(name: string): T | null {
  if (typeof window === "undefined") return null;
  try {
    const raw = window.localStorage.getItem(PREFIX + name);
    if (!raw) return null;
    const stored = JSON.parse(raw) as Stored<T> | null;
    if (
      !stored ||
      typeof stored !== "object" ||
      Date.now() - Number(stored.savedAt || 0) > TTL_MS
    ) {
      window.localStorage.removeItem(PREFIX + name);
      return null;
    }
    return stored.data ?? null;
  } catch {
    return null;
  }
}

export function saveDraft<T>(name: string, data: T): void {
  if (typeof window === "undefined") return;
  try {
    const stored: Stored<T> = { savedAt: Date.now(), data };
    window.localStorage.setItem(PREFIX + name, JSON.stringify(stored));
  } catch {
    // Storage full or blocked: the form still works, it just won't survive a reload.
  }
}

export function clearDraft(name: string): void {
  if (typeof window === "undefined") return;
  try {
    window.localStorage.removeItem(PREFIX + name);
  } catch {
    // ignore
  }
}
