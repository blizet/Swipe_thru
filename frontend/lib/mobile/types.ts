export type {
  Agent, AgentTrigger, TriggerState, OpenMarket, OpenMarketLive, ClosedTrade,
  PositionStatistics, AgentBankroll, OrchestratorDecision, OrchestratorRun,
  OrchestratorState, EvidenceItem, GraphNode, GraphEdge, TreasuryPortfolio,
} from "@/lib/types";

/** Mobile recommendations have no backend yet. Prices are fractions from 0 to 1. */
export type MarketRecommendationCard = {
  kind: "market";
  id: string; conditionId: string; title: string; category: string;
  platform: "Polymarket"; image?: string; yesPrice: number; noPrice: number;
  volume24h: number; liquidity: number; resolvesAt: number;
  priceHistory: [number, number][];
  smartMoney: { netFlowUsd: number; smartWallets: number; topWalletLabel?: string; side: "YES" | "NO" };
  recommended: { side: "YES" | "NO"; entryPrice: number; stakeUsd: number; estimatedProbability: number };
  risk: { exitPlan: ExitRule[] }; holdingPeriodEndsAt: number;
  agentId: string; triggerId: string; eventId: string; decisionId: string;
  thesisVersion: number; quotedAt: number; basketId?: string;
};

/** Mobile recommendation exit rules have no backend yet. Thresholds are held-side prices. */
export type ExitRule = { type: "take_profit" | "stop_loss"; threshold: number; description: string };
/** Mobile card customization has no backend yet. */
export type CardCustomization = { stakeUsd: number; entryPrice: number; side: "YES" | "NO"; estimatedProbability: number; stopLoss: number; takeProfit: number | null };
/** Mobile swipe actions have no backend yet. */
export type SwipeAction = { cardId: string; action: "buy" | "reject" | "save"; customization?: CardCustomization; at: number };
/** Thesis assumptions have no backend yet. */
export type Assumption = { id: string; text: string; direction: "supports" | "opposes"; linkedEventId?: string; evidenceFor: number; evidenceAgainst: number; weight: number };
/** Thesis versions have no backend yet. */
export type ThesisVersion = { version: number; text: string; assumptions: Assumption[]; createdAt: number; changeSummary: string };
/** Mobile thesis versioning has no backend yet. */
export type Thesis = { id: string; versions: ThesisVersion[] };
/** Deviation cards have no backend yet. */
export type DeviationCard = { kind: "deviation"; thesisId: string; assumptionId: string; deviationPct: number; evidenceCount: number; suggestedText: string };
/** Event prompt cards have no backend yet. */
export type EventPromptCard = { kind: "event"; eventId: string; headline: string; marketCount: number };
/** The mobile feed has no backend yet. */
export type FeedCard = MarketRecommendationCard | DeviationCard | EventPromptCard;
/** Mobile event recommendations have no backend yet. */
export type AgentEvent = { id: string; headline: string; source: string; receivedAt: number; triggerId: string; markets: MarketRecommendationCard[] };
/** Mobile spending limits have no backend yet. */
export type SpendingLimits = { dailyCapUsd: number; perPositionCapUsd: number; perEventBudgetUsd: number; spentTodayUsd: number };
/** Mobile portfolio validation inputs have no backend yet. */
export type OrderPortfolio = { freeCashUsd: number; heldConditionIds: string[]; eventSpentUsd: number; currentYesPrice: number };
