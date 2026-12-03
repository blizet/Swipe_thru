import type { CardCustomization, MarketRecommendationCard, OrderPortfolio, SpendingLimits } from "./types";

export type OrderError = { field: "stakeUsd" | "entryPrice" | "stopLoss" | "takeProfit" | "market"; message: string };
export type OrderValidation = { errors: OrderError[]; stale: boolean };

/** Validates a proposed order; the caller must refresh a stale quote before submission. */
export function validateOrder(
  order: CardCustomization,
  card: MarketRecommendationCard,
  limits: SpendingLimits,
  portfolio: OrderPortfolio,
  now = Date.now(),
): OrderValidation {
  const errors: OrderError[] = [];
  if (!Number.isFinite(order.stakeUsd) || order.stakeUsd < 1) errors.push({ field: "stakeUsd", message: "Minimum stake is $1." });
  if (order.stakeUsd > limits.perPositionCapUsd) errors.push({ field: "stakeUsd", message: "Stake exceeds the per-position limit." });
  if (order.stakeUsd > limits.dailyCapUsd - limits.spentTodayUsd) errors.push({ field: "stakeUsd", message: "Stake exceeds the remaining daily limit." });
  if (order.stakeUsd > limits.perEventBudgetUsd - portfolio.eventSpentUsd) errors.push({ field: "stakeUsd", message: "Stake exceeds the remaining event budget." });
  if (order.stakeUsd > portfolio.freeCashUsd) errors.push({ field: "stakeUsd", message: "Stake exceeds free cash." });
  if (!Number.isFinite(order.entryPrice) || order.entryPrice <= 0 || order.entryPrice >= 1) errors.push({ field: "entryPrice", message: "Entry must be between 0¢ and 100¢." });
  if (!Number.isFinite(order.stopLoss) || order.stopLoss < 0 || order.stopLoss >= order.entryPrice) errors.push({ field: "stopLoss", message: "Stop loss must be below entry." });
  if (order.takeProfit !== null && (!Number.isFinite(order.takeProfit) || order.takeProfit <= order.entryPrice || order.takeProfit > 1)) errors.push({ field: "takeProfit", message: "Take profit must be above entry and at most 100¢." });
  if (card.resolvesAt <= now) errors.push({ field: "market", message: "This market has resolved." });
  if (portfolio.heldConditionIds.includes(card.conditionId)) errors.push({ field: "market", message: "You already hold this market." });
  return { errors, stale: now - card.quotedAt > 60_000 || Math.abs(portfolio.currentYesPrice - card.yesPrice) > 0.02 };
}
