import { getBaskets, getCurrentUser, getMarkets, getMockThesis, getVaultTrades } from "./source";

/** Public social snapshots and memory analysis have no backend yet. */
export type SocialPosition = {
  kind: "position"; id: string; owner: string; conditionId: string; title: string;
  side: "YES" | "NO"; entryPrice: number; currentPrice: number; pnlUsd: number | null;
  visibility: "public" | "private"; snapshotAt: number;
};
/** Public basket snapshots and memory analysis have no backend yet. */
export type SocialBasket = {
  kind: "basket"; id: string; owner: string; title: string; thesis: string | null;
  positions: { title: string; side: "YES" | "NO" }[]; snapshotAt: number;
};
export type SocialItem = SocialPosition | SocialBasket;
/** A mock analysis links its source to a selected viewer memory; no thesis is rewritten. */
export type SocialAnalysis = {
  id: string; user: string; source: SocialItem; memoryId: string; thesisVersion: number;
  thesisText: string; verdict: "potential-fit" | "needs-review"; reason: string;
  risks: string[]; recommendation: "no-trade"; reviewedAt: number;
};

const started = Date.now();
const positions: SocialPosition[] = [
  { kind: "position", id: "social-pos-1", owner: "mira", conditionId: "market-0", title: "Will Bitcoin reach $120,000 this year?", side: "YES", entryPrice: .27, currentPrice: .35, pnlUsd: 74, visibility: "public", snapshotAt: started },
  { kind: "position", id: "social-pos-2", owner: "kai", conditionId: "market-1", title: "Will the Fed cut rates at its next meeting?", side: "NO", entryPrice: .52, currentPrice: .59, pnlUsd: 42, visibility: "public", snapshotAt: started },
  { kind: "position", id: "social-pos-3", owner: "ava", conditionId: "market-2", title: "Will Ethereum outperform Bitcoin this quarter?", side: "YES", entryPrice: .53, currentPrice: .47, pnlUsd: -18, visibility: "public", snapshotAt: started },
  { kind: "position", id: "social-pos-4", owner: "sam", conditionId: "market-3", title: "Will inflation fall below 3%?", side: "YES", entryPrice: .49, currentPrice: .53, pnlUsd: null, visibility: "public", snapshotAt: started },
  { kind: "position", id: "social-private", owner: "private", conditionId: "market-4", title: "Private position", side: "YES", entryPrice: .5, currentPrice: .6, pnlUsd: 90, visibility: "private", snapshotAt: started },
];
let analyses: SocialAnalysis[] = [];
let revision = 0;
const listeners = new Set<() => void>();
export function subscribeSocial(listener: () => void) { listeners.add(listener); return () => { listeners.delete(listener); }; }
export function getSocialSnapshot() { return revision; }
export function getSocialServerSnapshot() { return 0; }

/** Mock discovery excludes private snapshots and ranks profitable positions first. */
export function getSocialDiscovery(): SocialItem[] {
  const visible = positions.filter((position) => position.visibility === "public").slice().sort((a, b) => Number((b.pnlUsd ?? 0) > 0) - Number((a.pnlUsd ?? 0) > 0));
  const publicBaskets: SocialBasket[] = getBaskets().filter((basket) => basket.visibility === "public").map((basket) => ({
    kind: "basket", id: basket.id, owner: basket.creator, title: basket.title, thesis: basket.title,
    positions: getVaultTrades(basket.id).map((trade) => ({ title: trade.card.title, side: trade.card.recommended.side })),
    snapshotAt: basket.createdAt,
  }));
  return visible.flatMap((position, index) => publicBaskets[index] ? [position, publicBaskets[index]] : [position]);
}

/** The current committed thesis is the mock agent's single attached memory. */
export function getAttachedSocialMemories() {
  const thesis = getMockThesis();
  const current = thesis?.versions.at(-1);
  return thesis && current ? [{ id: thesis.id, label: "Active thesis memory", text: current.text, version: current.version }] : [];
}

/** Run a deliberately limited, local mock comparison; it never submits an order. */
export function analyzeSocialItem(source: SocialItem, memoryId: string): SocialAnalysis | null {
  const memory = getAttachedSocialMemories().find((item) => item.id === memoryId);
  if (!memory) return null;
  const stopWords = new Set(["that", "this", "with", "will", "from", "their", "about", "have", "into", "than", "should", "market", "markets"]);
  const words = Array.from(new Set(memory.text.toLowerCase().match(/[a-z]{4,}/g) ?? [])).filter((word) => !stopWords.has(word));
  const sourceText = (source.kind === "basket" ? [source.thesis ?? "", ...source.positions.map((position) => position.title)].join(" ") : source.title).toLowerCase();
  const matches = words.filter((word) => sourceText.includes(word)).slice(0, 3);
  const risk = ["This is a simple mock comparison, not a live agent assessment.", "Prices can move and a profitable snapshot does not guarantee future returns."];
  if (source.kind === "basket" && !source.positions.length) risk.push("The basket's constituent positions are unavailable in this mock snapshot.");
  if (Date.now() - source.snapshotAt > 60 * 60 * 1000) risk.push("The shared snapshot is more than one hour old.");
  if (source.kind === "position") {
    const market = getMarkets().find((item) => item.conditionId === source.conditionId);
    if (!market) risk.push("A current mock market quote is unavailable.");
    else {
      const current = source.side === "YES" ? market.yesPrice : market.noPrice;
      risk.push("Current mock " + source.side + " price: " + Math.round(current * 100) + "¢; shared snapshot: " + Math.round(source.currentPrice * 100) + "¢.");
    }
  }
  return { id: "analysis-" + Date.now(), user: getCurrentUser(), source, memoryId, thesisVersion: memory.version, thesisText: memory.text, verdict: matches.length ? "potential-fit" : "needs-review", reason: matches.length ? "The mock comparison found shared terms: " + matches.join(", ") + ". This does not establish agreement with the thesis." : "The mock comparison could not establish whether this idea fits or conflicts with your thesis.", risks: risk, recommendation: "no-trade", reviewedAt: Date.now() };
}

/** Save linked evidence only after the user reviews the mock result. */
export function saveReviewedSocialAnalysis(analysis: SocialAnalysis) {
  analyses = [analysis, ...analyses]; revision++; listeners.forEach((listener) => listener());
}
export function getSavedSocialAnalyses() { return analyses.filter((item) => item.user === getCurrentUser()); }
