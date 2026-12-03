"use client";

/**
 * Product-tour "seen" flag. There is one flag for the whole tour — replaying
 * it is a manual action (sidebar account menu → "Take the tour"), so there is
 * no per-step state to persist, only whether it has run once in this browser.
 */

export const TOUR_SEEN_KEY = "conduence_tour_v1_seen";

export function hasSeenTour(): boolean {
  if (typeof window === "undefined") return true;
  try {
    return window.localStorage.getItem(TOUR_SEEN_KEY) === "1";
  } catch {
    return true;
  }
}

export function markTourSeen() {
  if (typeof window === "undefined") return;
  try {
    window.localStorage.setItem(TOUR_SEEN_KEY, "1");
  } catch {
    /* ignore */
  }
}
