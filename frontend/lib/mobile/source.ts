import type { CardCustomization, MarketRecommendationCard, SpendingLimits, Thesis } from "./types";

/** A boundary for the future mobile API. */
export interface MobileDataSource {
  /** Mobile feed has no backend yet. */
  getFeed(): Promise<MarketRecommendationCard[]>;
  /** Mobile swipe actions have no backend yet. */
  swipe(cardId: string, action: "buy" | "reject" | "save", customization?: CardCustomization): Promise<void>;
  /** Mobile thesis versions have no backend yet. */
  getThesis(): Promise<Thesis | null>;
  /** Mobile spending limits have no backend yet. */
  getLimits(): Promise<SpendingLimits>;
}
