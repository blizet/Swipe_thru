/**
 * What an agent may have at work: its starting capital, less net losses.
 *
 * Banked profit never raises it. Mirrors `capital_limit_usd` in
 * `contracts/agent/scoring_policy.py`.
 */
export function capitalLimitUsd(
  startingCapitalUsd: number,
  realizedPnlUsd: number,
): number {
  return Math.max(0, startingCapitalUsd + Math.min(0, realizedPnlUsd));
}
