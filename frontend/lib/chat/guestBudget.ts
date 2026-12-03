/**
 * What a signed-out visitor has left to spend. The server keeps the count and
 * refuses the turn; this is only for showing it.
 */
import { apiUrl } from "@/lib/api";

export type GuestBudget = {
  remaining_cp: number;
  limit_cp: number;
  /** Too little left to start another turn. */
  exhausted: boolean;
};

/** The visitor's balance, or null when it can't be read. */
export async function fetchGuestBudget(): Promise<GuestBudget | null> {
  try {
    const res = await fetch(apiUrl("/api/chat/brainstorm/guest/budget"), {
      cache: "no-store",
      // The guest cookie, also when the API is on another origin (local dev).
      credentials: "include",
    });
    return res.ok ? ((await res.json()) as GuestBudget) : null;
  } catch {
    return null;
  }
}

export function guestBudgetLabel(budget: GuestBudget): string {
  return budget.exhausted
    ? `You've used your ${budget.limit_cp} free CP.`
    : `${budget.remaining_cp.toFixed(1)} of ${budget.limit_cp} free CP left`;
}
