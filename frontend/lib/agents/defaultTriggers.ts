/** Shared starter catalog. A copy is created for a user only when they resume it. */
export type DefaultTrigger = {
  id: string;
  name: string;
  sourceType: "news" | "market";
  description: string;
  form: Record<string, unknown>;
};

function newsGroup(id: string, score: number, keywords: string[]) {
  return {
    id,
    logic: "and",
    items: [
      { type: "metric", metric: "news_score", operator: ">=", value: score },
      { type: "keyword", operator: "hit", matchType: "contains", keywords },
    ],
  };
}

function marketGroup(id: string, priceMetric: string) {
  return {
    id,
    logic: "and",
    items: [
      { type: "metric", metric: priceMetric, window: 900, operator: ">=", value: 3 },
      { type: "metric", metric: "volume_rise_pct", window: 900, operator: ">=", value: 50 },
    ],
  };
}

export const DEFAULT_TRIGGERS: DefaultTrigger[] = [
  {
    id: "geopolitics-conflict-diplomacy",
    name: "Geopolitics – Conflict & Diplomacy Watch",
    sourceType: "news",
    description: "Watch for conflict and diplomatic developments. Verify the original report and the resolution rules of any related Polymarket market before acting.",
    form: {
      news_types: ["Reuters", "Bloomberg", "BBC", "CNN", "FT", "Interfax", "TASS", "USTR", "Treasury", "Twitter", "Telegram", "Truth Social"],
      intervalSeconds: 60,
      condition_groups: [
        newsGroup("conflict", 70, ["Iran", "Israel", "Gaza", "Ukraine", "Russia", "ceasefire", "sanctions package", "NATO", "Taiwan", "invasion", "missile strike", "hostage deal", "nuclear talks", "troop deployment", "airstrike"]),
        newsGroup("urgent", 80, ["breaking", "confirmed strike", "martial law", "evacuation order", "emergency session"]),
      ],
    },
  },
  {
    id: "us-politics-elections",
    name: "US Politics & Elections Pulse",
    sourceType: "news",
    description: "Watch for US election, legislative, executive, and court developments that may affect political prediction markets.",
    form: {
      news_types: ["Politico", "CNN", "CNBC", "FT", "Washington Examiner", "LBC", "Google", "Breitbart", "Dailywire", "Truth Social", "Twitter"],
      intervalSeconds: 60,
      condition_groups: [
        newsGroup("politics", 65, ["election", "primary results", "swing state", "indictment", "impeachment", "Congress vote", "Senate confirmation", "SCOTUS ruling", "executive order", "cabinet nomination", "poll lead"]),
        newsGroup("campaign", 78, ["campaign rally", "endorsement", "resign", "VP pick", "ballot recount"]),
      ],
    },
  },
  {
    id: "trade-sanctions-tech-policy",
    name: "Trade, Sanctions & Tech-Policy Shock",
    sourceType: "news",
    description: "Watch for trade, sanctions, rate, and technology policy decisions that may move economy, tech, or geopolitical markets.",
    form: {
      news_types: ["Reuters", "Bloomberg", "FT", "USTR", "Treasury", "ECB", "CNBC", "Techcrunch", "Handelsblatt", "Welt"],
      intervalSeconds: 60,
      condition_groups: [
        newsGroup("policy", 70, ["tariff", "export ban", "chip ban", "semiconductor restrictions", "trade deal", "sanctions on", "interest rate decision", "rate hike", "antitrust ruling", "subsidy package", "OPEC cut", "oil embargo"]),
      ],
    },
  },
  {
    id: "btc-eth-risk-off",
    name: "BTC/ETH Risk-Off Shock",
    sourceType: "market",
    description: "Investigate whether a sharp, high-volume BTC or ETH selloff reflects a confirmed macro, policy, or geopolitical catalyst. Price action alone does not establish the cause.",
    form: {
      symbols: ["BTC", "ETH"],
      exchanges: ["binance", "okx", "bybit"],
      intervalSeconds: 300,
      condition_groups: [marketGroup("risk-off", "price_drop_pct")],
    },
  },
  {
    id: "btc-eth-risk-on",
    name: "BTC/ETH Risk-On Breakout",
    sourceType: "market",
    description: "Investigate whether a sharp, high-volume BTC or ETH rally reflects a confirmed catalyst. Check the related market's odds and resolution rules before acting.",
    form: {
      symbols: ["BTC", "ETH"],
      exchanges: ["binance", "okx", "bybit"],
      intervalSeconds: 300,
      condition_groups: [marketGroup("risk-on", "price_rise_pct")],
    },
  },
];

export function defaultTriggerId(rawConfig: Record<string, unknown> | undefined): string {
  const form = rawConfig?.form;
  if (!form || typeof form !== "object") return "";
  return String((form as Record<string, unknown>).default_trigger_id || "");
}
