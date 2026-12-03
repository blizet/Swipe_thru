import type { Simulation } from "@/lib/types";

/**
 * A position's lifecycle stage, one level more specific than the raw
 * `status` the backend sends (`watching | open | closed`).
 *
 * "closed" alone conflates two very different outcomes: a market that
 * actually reached its resolution/deadline, and a position the agent (or a
 * mechanical stop/take-profit rule) got out of *before* that happened. Traders
 * care about that distinction — an early exit says something about the
 * agent's judgement that a natural settlement does not.
 */
export type PositionTag = "watching" | "open" | "settled" | "closed";

/**
 * Whether an exit reason means the market itself concluded, as opposed to the
 * position being closed early by a rule or the agent's own judgement.
 *
 * Mirrors the backend's mechanical exit reasons (`runtime/simulation.py`
 * `evaluate_exit`, reason `"market_closed"`) plus the couple of aliases older
 * rows or manual settlement runs may carry.
 */
export function isSettledExit(reason: unknown): boolean {
  const key = String(reason || "").trim().toLowerCase();
  return (
    key === "market_closed" ||
    key === "resolution" ||
    key === "settled" ||
    key === "live_exit"
  );
}

/**
 * A stored price as the held side actually pays it.
 *
 * `entry_price`, `last_price` and `exit_price` are all persisted as the **YES**
 * price whichever side was taken (see `runtime/simulation.py`,
 * `default_exit_plan`). Rendered raw, a NO bought at 96c reads as a 4c long
 * shot. Worse, `exit_plan` thresholds *are* stored side-relative, so mixing the
 * two put a NO position's entry at 4c on the same chart as its 95c take-profit.
 *
 * Everything user-facing should go through this so price, P&L and exit
 * thresholds all read one direction: up is good for the holder.
 */
export function sidePrice(price: unknown, side: unknown): number | null {
  const value = Number(price);
  if (!Number.isFinite(value)) return null;
  const isNo = String(side ?? "yes").trim().toLowerCase() === "no";
  return isNo ? 1 - value : value;
}

/**
 * What an open position pays if its side wins: $1 a share, as Polymarket's
 * "To win" shows it, plus the profit over the stake.
 *
 * A live position uses the share count the venue confirmed. A paper position
 * (or a live order with nothing confirmed yet) has none, so its shares are the
 * stake over the side's entry price. Anything not open (closed, watching, a
 * failed live order) has nothing to win.
 */
export function positionPayout(
  sim: Simulation | null | undefined,
): { payoutUsd: number; profitUsd: number | null } | null {
  if (!sim || String(sim.status || "").trim().toLowerCase() !== "open") {
    return null;
  }
  const order = String(sim.live_order_status || "").trim().toLowerCase();
  if (order === "failed" || order === "closed") return null;
  const stake = Number(sim.stake_usd);
  const confirmed = Number(sim.shares);
  let shares = Number.isFinite(confirmed) && confirmed > 0 ? confirmed : NaN;
  if (!Number.isFinite(shares)) {
    const entry = sidePrice(sim.entry_price, sim.side);
    if (entry == null || entry <= 0 || !(stake > 0)) return null;
    shares = stake / entry;
  }
  return {
    payoutUsd: shares,
    profitUsd: Number.isFinite(stake) && stake > 0 ? shares - stake : null,
  };
}

/** Classify a position from its simulation payload alone. */
export function positionTag(
  sim: Simulation | null | undefined,
): PositionTag {
  if (!sim) return "watching";
  if (String(sim.status || "").trim().toLowerCase() !== "closed") return "open";
  return isSettledExit(sim.exit_reason) ? "settled" : "closed";
}

export function positionTagLabel(tag: PositionTag): string {
  switch (tag) {
    case "watching":
      return "Watching";
    case "open":
      return "Open";
    case "settled":
      return "Settled";
    case "closed":
      return "Closed early";
  }
}

/** Tailwind classes for a small pill — background wash + matching text. */
export function positionTagClasses(tag: PositionTag): string {
  switch (tag) {
    case "open":
      return "bg-[var(--yellow-wash)] text-[var(--amber)]";
    case "settled":
      return "bg-[var(--green-wash)] text-[var(--green)]";
    case "closed":
      return "bg-[var(--blue-wash)] text-[var(--blue)]";
    case "watching":
      return "bg-black/[0.06] text-muted-foreground";
  }
}
