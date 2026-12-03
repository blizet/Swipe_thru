/**
 * Traders never see raw MCP tool/capability identifiers (e.g. "get_defi_context",
 * "opentwitter"). These maps turn backend plumbing into plain-English labels for
 * the Agents UI.
 */

const TOOL_LABELS: Record<string, string> = {
  find_markets: "Find markets",
  get_market_snapshot: "Market price check",
  get_smart_money_context: "Smart money & top holders",
  scan_smart_activity: "Smart-money market radar",
  get_event_bundle: "Event market ladder",
  get_wallet_overview: "Wallet profile",
  list_news_types: "News filter codes",
  search_news_advanced: "News search",
  get_news_by_signal: "News by signal",
  search_companies: "Find a company",
  get_company_info: "Company filings list",
  get_company_report_text: "Read a filing",
  get_crypto_holdings: "Wallet holdings",
  get_crypto_holding_changes: "Holding changes",
  get_twitter_user: "X / Twitter lookup",
  get_twitter_tweet_by_id: "Look up a tweet",
  twitter_websearch: "X topic search",
  websearch: "Web research",
  load_memory_graph: "Load memory graph",
  search_memory_graph: "Search memory graph",
};

const TOOL_BLURBS: Record<string, string> = {
  find_markets:
    "Finds markets that match a topic on Polymarket. Add this when your agent needs to discover which market to track. Skip it if you already know the exact market.",
  get_market_snapshot:
    "Pulls the latest yes/no price, volume, and liquidity for one market. Add this when your agent needs a live price before recommending a side.",
  get_smart_money_context:
    "Shows how profitable wallets are buying or selling on one market, plus who holds the most. Add this when you want flow context, not just the price.",
  scan_smart_activity:
    "Ranks open markets by activity from strongly profitable wallets. Add this to a specialist agent as a bounded discovery radar, not as a trade signal.",
  get_event_bundle:
    "Finds an event and its related child-market ladder. Add this when an agent must compare date, threshold, or mutually exclusive outcomes before choosing one.",
  get_wallet_overview:
    "Profiles a Polymarket wallet: profit/loss, open positions, and recent trades. Add this when your agent should follow a specific trader.",
  list_news_types:
    "Gives the exact codes used to filter news by publisher. Only needed for tight source filters; otherwise News search is enough.",
  search_news_advanced:
    "Searches live headlines by topic, coin, publisher, or impact. This is the main news tool. Add it when your agent should stay current on the news.",
  get_news_by_signal:
    "Returns only headlines already tagged bullish, bearish, or neutral. Add this for directional news; use News search for a broader scan.",
  search_companies:
    "Finds the right public company by name or ticker before pulling filings. Add this first if your agent will read SEC documents.",
  get_company_info:
    "Lists SEC filings, research, and earnings transcripts available for a company. Add this so your agent knows which documents exist.",
  get_company_report_text:
    "Reads the actual text of a filing or earnings call so your agent can quote real disclosures, not just headlines.",
  get_crypto_holdings:
    "Shows on-chain token balances for a wallet or institution. Add this to check crypto exposure (visible balances only).",
  get_crypto_holding_changes:
    "Shows what a wallet bought or sold between checks. Add this to spot accumulation or selling over time.",
  get_twitter_user:
    "Looks up X profiles, influential followers, or recent posts. Add this when social chatter should inform the agent.",
  get_twitter_tweet_by_id:
    "Opens one tweet and who quoted or reposted it. Add this when your agent needs to dig into a specific post.",
  twitter_websearch:
    "6551/X topic discovery when you don't have a handle or tweet ID. Prefer X lookup for posts and Web search for independent corroboration.",
  websearch:
    "Independent cited web research for corroboration. Prefer News search for curated articles and X tools for posts.",
};

const CAPABILITY_LABELS: Record<string, string> = {
  "predexon.markets": "Prediction markets",
  opennews: "News & company filings",
  opentwitter: "X / Twitter",
  web_research: "Web research",
};

/** Display order for tool catalogs (create agent, library). Unknowns sort last A–Z. */
const CAPABILITY_ORDER: readonly string[] = [
  "predexon.markets",
  "opennews",
  "opentwitter",
  "web_research",
];

export function compareCapabilities(a: string, b: string): number {
  const left = String(a || "").trim();
  const right = String(b || "").trim();
  const ai = CAPABILITY_ORDER.indexOf(left);
  const bi = CAPABILITY_ORDER.indexOf(right);
  if (ai >= 0 && bi >= 0) return ai - bi;
  if (ai >= 0) return -1;
  if (bi >= 0) return 1;
  return left.localeCompare(right);
}

/** snake_case / dotted id -> "Title Case" fallback for anything not mapped above. */
function titleCaseFallback(id: string): string {
  return id
    .replace(/[._]+/g, " ")
    .trim()
    .split(/\s+/)
    .map((word) => (word ? word[0].toUpperCase() + word.slice(1) : word))
    .join(" ");
}

export function toolLabel(name: string): string {
  const key = String(name || "").trim();
  if (!key) return "—";
  return TOOL_LABELS[key] || titleCaseFallback(key);
}

export function toolBlurb(name: string): string {
  const key = String(name || "").trim();
  if (!key) return "Research tool";
  return TOOL_BLURBS[key] || "Research tool";
}

export function capabilityLabel(capability: string): string {
  const key = String(capability || "").trim();
  if (!key) return "Other";
  return CAPABILITY_LABELS[key] || titleCaseFallback(key);
}
