import type { MobileDataSource } from "../source";
import type { CardCustomization, MarketRecommendationCard, SpendingLimits, Thesis } from "../types";

const titles = [
  "Will Bitcoin reach $120,000 this year?", "Will the Fed cut rates at its next meeting?",
  "Will Ethereum outperform Bitcoin this quarter?", "Will inflation fall below 3%?",
  "Will the next climate summit reach an agreement?", "Will the home team win the championship?",
  "Will a major economy enter recession?", "Will an election go to a runoff?",
  "Will oil trade above $90 this quarter?", "Will a new ETF be approved?",
  "Will global temperatures set a new record?", "Will the central bank hold rates steady?",
];
const categories = ["Crypto", "Economics", "Crypto", "Economics", "World", "Sports", "Economics", "Politics", "World", "Crypto", "World", "Economics"];
const started = Date.now();
let feed: MarketRecommendationCard[] = titles.map((title, index) => {
  const yesPrice = 0.35 + (index % 6) * 0.06;
  return {
    kind: "market", id: `card-${index}`, conditionId: `market-${index}`, title,
    category: categories[index], platform: "Polymarket", yesPrice, noPrice: 1 - yesPrice,
    volume24h: 120000 + index * 30000, liquidity: 450000 + index * 10000,
    resolvesAt: started + (30 + index) * 86400000,
    priceHistory: Array.from({ length: 16 }, (_, point) => [started - (15 - point) * 3600000, Math.max(0.01, Math.min(0.99, yesPrice - 0.07 + point * 0.004 + Math.sin(point + index) * 0.025))]),
    smartMoney: { netFlowUsd: 12000 + index * 1500, smartWallets: 8 + index, side: "YES" },
    recommended: { side: "YES", entryPrice: yesPrice, stakeUsd: 25, estimatedProbability: Math.min(0.9, yesPrice + 0.12) },
    risk: { exitPlan: [{ type: "stop_loss", threshold: yesPrice - 0.1, description: "Limit downside" }] },
    holdingPeriodEndsAt: started + 7 * 86400000, agentId: "agent-1", triggerId: `trigger-${index % 2}`,
    eventId: `event-${index % 3}`, decisionId: `decision-${index}`, thesisVersion: 1, quotedAt: started,
  };
});
const limits: SpendingLimits = { dailyCapUsd: 500, perPositionCapUsd: 100, perEventBudgetUsd: 200, spentTodayUsd: 0 };
const allMarkets = feed.slice();
let thesis: Thesis | null = null;
let saved: MarketRecommendationCard[] = [];
let positions: { card: MarketRecommendationCard; customization: CardCustomization; status: "open" | "pending" | "closed" }[] = [];
/** Order notifications are stored in memory for the mock session. */
export type MockOrderNotification = { id: string; user: string; market: string; side: "YES" | "NO"; stakeUsd: number; isLimit: boolean; read: boolean };
let orderNotifications: MockOrderNotification[] = [];
const listeners = new Set<() => void>();
let revision = 0;
const changed = () => { revision += 1; listeners.forEach((listener) => listener()); };
const delay = () => new Promise<void>((resolve) => setTimeout(resolve, 200));

/** Subscribe to mock mutations across mounted screens. */
export function subscribe(listener: () => void) { listeners.add(listener); return () => { listeners.delete(listener); }; }
export function getSnapshot() { return revision; }
export function getServerSnapshot() { return 0; }

export const mockSource: MobileDataSource = {
  async getFeed() { await delay(); return feed.map((card) => ({ ...card, quotedAt: Date.now() })); },
  async swipe(cardId, action, customization?: CardCustomization) {
    await delay();
    const card = feed.find((item) => item.id === cardId) || saved.find((item) => item.id === cardId);
    if (action === "buy" && customization && card) {
      limits.spentTodayUsd += customization.stakeUsd;
      const marketPrice = customization.side === "YES" ? card.yesPrice : card.noPrice;
      const isLimit = customization.entryPrice < marketPrice;
      positions = [...positions, { card, customization, status: isLimit ? "pending" : "open" }];
      orderNotifications = [{ id: card.id, user: currentUser, market: card.title, side: customization.side, stakeUsd: customization.stakeUsd, isLimit, read: false }, ...orderNotifications];
      saved = saved.filter((item) => item.id !== cardId);
    }
    if (action === "save" && card && !saved.some((item) => item.id === card.id)) saved = [...saved, card];
    feed = feed.filter((card) => card.id !== cardId);
    changed();
  },
  async getThesis() { await delay(); return thesis; },
  async getLimits() { await delay(); return { ...limits }; },
};

/** Store a thesis for the current mock session. */
export function saveMockThesis(value: Thesis) { thesis = value; changed(); }
export function getMockThesis() { return thesis; }
export function getMarkets() { return allMarkets; }
export function skipEvent(id: string) { feed = feed.filter((card) => card.eventId !== id); changed(); }
export function getSaved() { return saved; }
export function getPositions() { return positions; }
export function getMockLimits() { return { ...limits }; }
export function removeSaved(id: string) { saved = saved.filter((card) => card.id !== id); changed(); }
export function closePosition(id: string) { positions = positions.map((item) => item.card.id === id ? { ...item, status: "closed" } : item); changed(); }

/** Basket data is local to this mock and has no backend yet. */
export type MockBasket = { id: string; title: string; creator: string; termDays: number; feePct: number; tvl: number; creatorStake: number; deposits: { user: string; amount: number }[]; status: "collecting" | "trading" | "settled"; createdAt: number; realizedPnl: number; visibility: "public" | "private" };
export type MockVaultTrade = { basketId: string; card: MarketRecommendationCard; stake: number };
let vaultTrades: MockVaultTrade[] = [];
let baskets: MockBasket[] = [
  { id: "basket-1", title: "The changing macro cycle", creator: "mira", termDays: 30, feePct: 10, tvl: 2400, creatorStake: 400, deposits: [{ user: "mira", amount: 400 }, { user: "kai", amount: 2000 }], status: "collecting", createdAt: started, realizedPnl: 0, visibility: "public" },
  { id: "basket-2", title: "Digital assets in focus", creator: "kai", termDays: 14, feePct: 8, tvl: 5200, creatorStake: 700, deposits: [{ user: "kai", amount: 700 }, { user: "mira", amount: 4500 }], status: "trading", createdAt: started, realizedPnl: 0, visibility: "public" },
  { id: "basket-3", title: "A new energy era", creator: "ava", termDays: 7, feePct: 12, tvl: 1600, creatorStake: 300, deposits: [{ user: "ava", amount: 300 }, { user: "sam", amount: 1300 }], status: "settled", createdAt: started - 8 * 86400000, realizedPnl: 200, visibility: "public" },
];
let currentUser = "you";
let following: string[] = [];
let agentPaused = false;
let readNotifications = false;
export function getBaskets() { return baskets; }
export function getVaultTrades(id: string) { return vaultTrades.filter((trade) => trade.basketId === id); }
export function placeVaultTrade(basketId: string, card: MarketRecommendationCard, percent: number) {
  const basket = baskets.find((item) => item.id === basketId);
  const deployed = getVaultTrades(basketId).reduce((sum, trade) => sum + trade.stake, 0);
  const stake = basket ? basket.tvl * percent / 100 : 0;
  if (!basket || basket.creator !== currentUser || basket.status !== "trading" || percent <= 0 || percent > 10 || stake > basket.tvl - deployed || vaultTrades.some((trade) => trade.basketId === basketId && trade.card.id === card.id)) return false;
  vaultTrades = [...vaultTrades, { basketId, card, stake }]; changed(); return true;
}
export function getCurrentUser() { return currentUser; }
export function switchMockUser() { currentUser = currentUser === "you" ? "alex" : "you"; changed(); }
export function createBasket(title: string, termDays: number, feePct: number, deposit: number) {
  const basket: MockBasket = { id: `basket-${Date.now()}`, title, creator: currentUser, termDays, feePct, tvl: deposit, creatorStake: deposit, deposits: [{ user: currentUser, amount: deposit }], status: "collecting", createdAt: Date.now(), realizedPnl: 0, visibility: "private" };
  baskets = [...baskets, basket]; changed(); return basket;
}
export function depositBasket(id: string, amount: number) { baskets = baskets.map((basket) => basket.id === id && basket.status === "collecting" ? { ...basket, tvl: basket.tvl + amount, deposits: [...basket.deposits, { user: currentUser, amount }] } : basket); changed(); }
export function changeBasketStatus(id: string, status: MockBasket["status"]) { baskets = baskets.map((basket) => basket.id === id ? { ...basket, status } : basket); changed(); }
export function isFollowing(handle: string) { return following.includes(handle); }
export function toggleFollow(handle: string) { following = isFollowing(handle) ? following.filter((item) => item !== handle) : [...following, handle]; changed(); }
export function getAgentPaused() { return agentPaused; }
export function toggleAgentPaused() { agentPaused = !agentPaused; changed(); }
export function notificationsRead() { return readNotifications; }
export function getOrderNotifications() { return orderNotifications.filter((notification) => notification.user === currentUser); }
export function getUnreadNotificationCount() { return getOrderNotifications().filter((notification) => !notification.read).length; }
export function markNotificationsRead() { readNotifications = true; orderNotifications = orderNotifications.map((notification) => notification.user === currentUser ? { ...notification, read: true } : notification); changed(); }
