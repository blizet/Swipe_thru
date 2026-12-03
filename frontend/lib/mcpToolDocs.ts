/** Typed Library docs catalog for unified MCP tools. */

export type McpParamType =
  | "string"
  | "integer"
  | "boolean"
  | "string[]"
  | "object";

export type McpToolParam = {
  name: string;
  type: McpParamType;
  required?: boolean;
  description: string;
  /** Short library-panel line; falls back to param hints / first sentence. */
  hint?: string;
  default?: string | number | boolean;
  example?: string | number | boolean | string[];
  placeholder?: string;
};

export type McpToolDoc = {
  id: string;
  tool: string;
  mode?: string;
  title: string;
  capability: string;
  method: "POST";
  /** Display path shown in the endpoint bar */
  path: string;
  /** Base CP cost per call (Rate Card v5). 0 for a free tool. */
  cp: number;
  /** Short tail for variable-priced calls, e.g. "+0.5 CP per 1K chars". */
  cpHint?: string;
  /** Never billed; the Library shows "Free" instead of a price. */
  free: boolean;
  summary: string;
  /**
   * Plain-language “when to use this” — shown in the Library right panel.
   * Written for traders attaching tools to agents, not API engineers.
   */
  agentHelp: string;
  overview: string;
  parameters: McpToolParam[];
  resultShape: string;
  /** Short return blurb for the library panel; falls back to resultShape. */
  resultHelp?: string;
  exampleData: unknown;
  behavior: Array<{ title: string; body: string }>;
  errors: Array<{ reason: string; detail: string }>;
};

const ENVELOPE_NOTE =
  "Each result has a status (complete, empty, partial, timeout or error) and the data below. Anything other than complete also carries a short code and reason; for empty and error results the reason says what to change in the arguments.";

const MARKET_CARD = {
  question: "Will the Fed cut rates in July?",
  slug: "fed-cut-july",
  conditionId: "0xabc…",
  endDate: "2026-07-29T18:00:00Z",
  status: "open",
  closed: false,
  outcomePrices: [0.62, 0.38],
  yes_ask: 0.63,
  no_ask: 0.39,
  spread: 0.01,
  volume_1d: 125000,
  liquidity_usd: 80000,
  open_interest_usd: 1500000,
  qualityFlags: [],
};

const NEWS_ARTICLE = {
  title: "Fed signals possible rate cut",
  source: "bloomberg",
  url: "https://example.com/article",
  score: 80,
  signal: "long",
  summary: "Markets price in a July cut…",
  coins: ["BTC"],
  ts: 1710000000,
};

/** Shared trader-facing “what you get back” copy for news articles. */
const NEWS_ARTICLE_HELP =
  "Headlines with publisher, short summary, impact score (0–100), bullish / bearish / neutral tag, related coins, time, and a link. Large on-chain trades may show up too.";

const NEWS_ARTICLE_RESULT = NEWS_ARTICLE_HELP;

/** Shared trader-facing “what you get back” copy for tweets. */
const TWEET_HELP =
  "Recent posts with the full text, author, likes and reposts, and time. Enough to see what people are saying and who is amplifying it.";

const TWEET = {
  id: "1234567890",
  text: "Markets are pricing in a rate cut.",
  user: "WatcherGuru",
  user_followers: 1000000,
  created_at: "2026-07-01T12:00:00Z",
  likes: 42,
  retweets: 5,
};

const TWEET_RESULT = TWEET_HELP;

function marketToolDoc(
  tool: string,
  title: string,
  summary: string,
  agentHelp: string,
  overview: string,
  parameters: McpToolParam[],
  resultHelp: string,
  exampleData: unknown,
  behavior: McpToolDoc["behavior"],
  errors: McpToolDoc["errors"],
): Omit<McpToolDoc, "cp" | "cpHint" | "free"> {
  return {
    id: tool,
    tool,
    title,
    capability: "predexon.markets",
    method: "POST",
    path: tool,
    summary,
    agentHelp,
    overview: `${overview}\n\n${ENVELOPE_NOTE}`,
    parameters,
    resultShape: resultHelp,
    resultHelp,
    exampleData,
    behavior,
    errors,
  };
}

/** Tools the backend never bills (`UNBILLED_TOOLS` in app/billing/rates.py). */
const FREE_TOOLS: ReadonlySet<string> = new Set([
  "find_markets",
  "get_market_snapshot",
  "get_event_bundle",
]);

/** Per-call CP cost by tool (Rate Card v5). `cpHint` marks variable-priced calls. */
const TOOL_CP: Record<string, number> = {
  get_smart_money_context: 0.25,
  scan_smart_activity: 0.25,
  get_wallet_overview: 0.25,
  list_news_types: 0.5,
  search_news_advanced: 0.5,
  get_news_by_signal: 0.5,
  search_companies: 1.5,
  get_company_info: 4,
  get_company_report_text: 40,
  get_crypto_holdings: 4,
  get_crypto_holding_changes: 12,
  get_twitter_user: 0.5,
  get_twitter_tweet_by_id: 0.5,
  twitter_websearch: 4,
  websearch: 2,
};

const TOOL_CP_HINT: Record<string, string> = {
  get_company_info: "+0.5 CP per 1K chars",
  get_company_report_text: "+8 CP per 1K chars",
  get_crypto_holdings: "+2 CP per item",
  get_crypto_holding_changes: "+2 CP per item",
};

const RAW_TOOL_DOCS: Array<Omit<McpToolDoc, "cp" | "cpHint" | "free">> = [
  // ── Market data ────────────────────────────────────────────────
  marketToolDoc(
    "find_markets",
    "Find markets",
    "Finds open Polymarket markets by topic keywords so the agent works with real odds, not a guess.",
    "Use this to discover matching markets. Use the 1–4 word phrase a market title would contain; never pass a news headline, URL, agent name, or trigger name.",
    "Searches Polymarket market titles and returns compact rows, busiest first. Long descriptions are left out; use Market price check for one market's resolution criteria.",
    [
      {
        name: "query",
        type: "string",
        required: true,
        description:
          "1–4 market-topic words (at least 3 characters) in the order a market title would use them, e.g. Iran ceasefire, Fed rate cut, or Eli Lilly. Never use a headline, URL, agent name, or trigger name.",
        example: "fed rate cut",
        placeholder: "enter query",
      },
      {
        name: "limit",
        type: "integer",
        required: false,
        description: "How many markets to return (default 25, max 50).",
        default: 25,
        example: 25,
      },
    ],
    "Matching markets: question, end date, yes/no prices and asks, spread, 24h volume, liquidity, open interest, and quality flags.",
    [MARKET_CARD],
    [
      {
        title: "Clean market cards",
        body: "Each result is a simple market card with prices, volume, and a quality score so your agent can compare options.",
      },
      {
        title: "Busiest first",
        body: "Results are ordered by 24-hour trading volume: 25 by default, up to 50 per call.",
      },
    ],
    [
      { reason: "short query", detail: "status error, code invalid_input: query must be at least 3 characters" },
      { reason: "no match", detail: "status empty, code no_data: no market matched; try the 1–4 word phrase a market title would contain" },
      { reason: "upstream error", detail: "status error, code upstream: market data service failed. Try again shortly" },
    ],
  ),
  marketToolDoc(
    "get_market_snapshot",
    "Market price check",
    "Full market expansion: live price, liquidity, open interest, and compact 24-hour movement.",
    "Use this after Find markets when the agent needs the full picture for one market. Send the condition ID returned by Find markets.",
    "Looks up one market by ID and enriches price/OI. Use Smart money & top holders separately when the agent needs trader positioning.",
    [
      {
        name: "condition_id",
        type: "string",
        required: false,
        description:
          "Market ID from Find markets: the full 0x… condition id (66 characters). The most reliable way to pick one market.",
        example: "0xfdc73f10edf0266756686f35b5712cffa828b0940fc015e0426c76c934c2105d",
        placeholder: "0x… market id",
      },
      {
        name: "slug",
        type: "string",
        required: false,
        description: "Short market name from the URL if you don’t have the ID yet.",
        placeholder: "enter slug",
      },
      {
        name: "title",
        type: "string",
        required: false,
        description: "Market question/title if you don’t have the ID or short name.",
        placeholder: "enter title",
      },
    ],
    "One expanded market: live card, resolution criteria in full, 24-hour price/OI movement, and any partial upstream errors.",
    {
      condition_id: "0xabc…",
      market: {
        ...MARKET_CARD,
        resolution_criteria: "Resolves Yes if the Fed lowers the target range at the July meeting…",
        priceChange1d: 0.03,
        openInterestChange1d: 125000,
      },
    },
    [
      {
        title: "Fills gaps",
        body: "If price or open interest is missing, the tool refreshes it from live chart data.",
      },
    ],
    [
      { reason: "missing id", detail: "status error, code invalid_input: condition_id, slug, or title is required" },
      { reason: "not found", detail: "status empty, code not_found: no such market; change the arguments" },
    ],
  ),
  marketToolDoc(
    "get_smart_money_context",
    "Smart money & top holders",
    "See how profitable wallets and top holders lean on one market before you follow or fade the crowd.",
    "Use this when you want your agent to check smart-money buying/selling and who holds the most, not just the price. Needs a market ID from Find markets.",
    "Loads smart-money flow and top holders for one market. Either side may be empty if that data source is down.",
    [
      {
        name: "condition_id",
        type: "string",
        required: true,
        description:
          "Market ID (starts with 0x…) for the market you want positioning on.",
        example: "0xfdc73f10edf0266756686f35b5712cffa828b0940fc015e0426c76c934c2105d",
        placeholder: "0x… market id",
      },
      {
        name: "window",
        type: "string",
        required: false,
        description:
          "How far back to look: 1d, 7d, 30d, or all_time (default).",
        default: "all_time",
        example: "all_time",
      },
    ],
    "Who is buying vs selling among profitable wallets, plus the biggest holders (one side may be empty if it couldn’t load).",
    { positioning: { window: "all_time" }, top_holders: { holders: [] } },
    [
      {
        title: "Partial results OK",
        body: "If smart money or top holders fails to load, the other can still come back successfully.",
      },
    ],
    [{ reason: "missing id", detail: "status error, code invalid_input: condition_id is required" }],
  ),
  marketToolDoc(
    "scan_smart_activity",
    "Smart-money market radar",
    "Ranks open Polymarket markets where strongly profitable wallets are active, so an agent can inspect a small, timely shortlist.",
    "Use once per wake when your agent needs to discover where profitable-wallet flow is concentrated. It is a radar, not a trade recommendation.",
    "Filters to open markets, applies a strong realized-PnL threshold to define smart wallets, then ranks their activity.",
    [
      {
        name: "window",
        type: "string",
        required: false,
        default: "7d",
        example: "7d",
        description: "Flow window: 1d, 7d (default), 30d, or all_time.",
      },
      {
        name: "min_realized_pnl",
        type: "integer",
        required: false,
        default: 10000,
        example: 10000,
        description: "Minimum realized wallet P&L in USD. Default $10,000; minimum $5,000.",
      },
      {
        name: "sort_by",
        type: "string",
        required: false,
        default: "smart_volume",
        example: "smart_volume",
        description: "Rank by smart volume, wallet count, realized P&L, total P&L, or average ROI.",
      },
      {
        name: "limit",
        type: "integer",
        required: false,
        default: 25,
        example: 25,
        description: "How many markets to return (1–50).",
      },
    ],
    "Ranked market cards with smart-wallet count, volume, net-buyer percentage, and full market IDs for follow-up.",
    {
      window: "7d",
      smart_wallet_criteria: { min_realized_pnl: 10000 },
      markets: [
        {
          condition_id: "0xabc…",
          title: "Will the Fed cut rates in July?",
          smart_wallet_count: 18,
          smart_volume: 125000,
          net_buyers_pct: 0.72,
        },
      ],
    },
    [
      {
        title: "Bounded radar",
        body: "Use it once to identify candidates, then inspect only the relevant markets. It does not expand every result.",
      },
      {
        title: "Window served",
        body: "The result echoes the window that was actually served, so a fallback window is visible.",
      },
    ],
    [
      { reason: "weak threshold", detail: "status error, code invalid_input: min_realized_pnl must be at least 5000" },
      { reason: "upstream failure", detail: "status error, code upstream: every page failed to load" },
    ],
  ),
  marketToolDoc(
    "get_event_bundle",
    "Event market ladder",
    "Finds an open event and its related child markets, such as a set of Fed outcomes or date thresholds.",
    "Use this before choosing one market from a multi-market event. It keeps mutually related outcomes and their IDs together.",
    "Searches an open event by topic, exact event slug, or Predexon tag and returns a capped list of liquid child markets.",
    [
      {
        name: "query",
        type: "string",
        required: false,
        example: "Fed decision",
        description: "One of query, event slug, or tag is required. Use concise topic keywords (at least 3 characters).",
      },
      {
        name: "event_slug",
        type: "string",
        required: false,
        placeholder: "fed-decision-july",
        description: "Exact Predexon event slug when known.",
      },
      {
        name: "tag",
        type: "string",
        required: false,
        example: "fed",
        description: "Exact Predexon tag slug when browsing an event topic.",
      },
      {
        name: "limit",
        type: "integer",
        required: false,
        default: 3,
        description: "How many events to return (default 3, max 20).",
      },
      {
        name: "markets_per_event",
        type: "integer",
        required: false,
        default: 8,
        description: "How many liquid child markets to keep for each event (default 8, max 50).",
      },
    ],
    "Open event records with category, tags, and normalized child-market cards ready for a market detail call.",
    {
      events: [
        {
          event_slug: "fed-decision-july",
          title: "Federal Reserve decision in July",
          markets: [MARKET_CARD],
        },
      ],
    },
    [
      {
        title: "Ladder-aware research",
        body: "The result keeps related outcomes together so an agent can compare the full event before focusing on one child market.",
      },
    ],
    [{ reason: "missing selector", detail: "status error, code invalid_input: query, event_slug, or tag is required" }],
  ),
  marketToolDoc(
    "get_wallet_overview",
    "Wallet profile",
    "Full look at a Polymarket wallet: identity, profit/loss, positions, recent activity, insights, and similar wallets.",
    "Use this when your agent should judge one specific trader by their 0x address. Skip it for market lookups or global leaderboards.",
    "Loads the same wallet-detail pack used by Explore: identity, performance windows, positions, activity, and similar traders.",
    [
      {
        name: "address",
        type: "string",
        required: true,
        description: "Polymarket wallet address (starts with 0x…).",
        example: "0x1234…",
        placeholder: "enter address",
      },
      {
        name: "include_cluster",
        type: "boolean",
        required: false,
        default: false,
        description: "Include connected-wallet evidence for copy-trade risk review. Leave off for ordinary wallet research.",
      },
    ],
    "Wallet identity, performance windows, positions, recent activity, trading summary, and similar wallets.",
    {
      identity: { address: "0x…" },
      open_positions: [],
      recent_activity: [],
      similar_wallets: [],
    },
    [
      {
        title: "Loads together",
        body: "Profile, positions, and activity are fetched at once. If one part fails the result is partial and the reason names it; wallet_cluster is null unless requested.",
      },
    ],
    [{ reason: "missing address", detail: "status error, code invalid_input: address is required" }],
  ),

  // ── News & filings ────────────────────────────────────────────
  {
    id: "list_news_types",
    tool: "list_news_types",
    title: "News filter codes",
    capability: "opennews",
    method: "POST",
    path: "list_news_types",
    summary:
      "Exact category:publisher codes for news filters (e.g. news:bloomberg) so searches hit the right feeds.",
    agentHelp:
      "Use this only when you need exact source codes for tight filters (Bloomberg-only, listings-only, etc.). Otherwise News search alone is enough.",
    overview: `Returns the category:publisher codes used as source filters in News search.\n\n${ENVELOPE_NOTE}`,
    parameters: [],
    resultShape:
      "Compact list of category:publisher codes ready to use as news filters (e.g. news:bloomberg).",
    resultHelp:
      "Compact list of category:publisher codes ready to use as news filters (e.g. news:bloomberg).",
    exampleData: ["news:bloomberg", "listing:binance"],
    behavior: [
      {
        title: "No duplicates",
        body: "Each category:publisher code appears once.",
      },
    ],
    errors: [
      {
        reason: "upstream failure",
        detail: "Fails if the news source list cannot load",
      },
    ],
  },
  {
    id: "search_news_advanced",
    tool: "search_news_advanced",
    title: "News search",
    capability: "opennews",
    method: "POST",
    path: "search_news_advanced",
    summary:
      "Main news search across 85+ sources for latest headlines by topic, coin, publisher, or impact.",
    agentHelp:
      "Use this for supplemental coverage beyond the supplied wake: another source, coin, engine, or impact threshold. Do not re-query a wake with its own headline or URL.",
    overview: `Use short topic keywords, coins, sources, or minimum impact for additional coverage. A supplied wake is already evidence: never re-fetch it by headline or URL. News IDs and URLs are not Polymarket market IDs.\n\n${ENVELOPE_NOTE}`,
    parameters: [
      {
        name: "query",
        type: "string",
        required: false,
        description:
          "Short topic keywords (e.g. \"fed rate cut\", \"SEC regulation\"). Never use a supplied wake headline or URL.",
        example: "fed rate cut",
        placeholder: "enter query",
      },
      {
        name: "coins",
        type: "string",
        required: false,
        description:
          'Only articles tagged with these coins, e.g. ["BTC","ETH"]. Max 8.',
        placeholder: '["BTC","ETH"]',
      },
      {
        name: "engine_types",
        type: "string",
        required: false,
        description:
          'Which feeds to search by category and publisher. Use News filter codes for valid names. Example: news wires like Bloomberg, or exchange listings.',
        placeholder: "enter sources",
      },
      {
        name: "has_coin",
        type: "boolean",
        required: false,
        description:
          "When on, only return articles that mention at least one coin. Useful for crypto-related news only.",
        default: false,
      },
      {
        name: "min_score",
        type: "integer",
        required: false,
        description:
          "Minimum impact score (0–100). Higher = more market-moving. Typical “important news” cut: 70–80+.",
        default: 0,
        example: 70,
      },
      {
        name: "limit",
        type: "integer",
        required: false,
        description: "How many headlines to return (default 10, max 20 when testing).",
        default: 10,
        example: 10,
      },
    ],
    resultShape: NEWS_ARTICLE_RESULT,
    resultHelp: NEWS_ARTICLE_HELP,
    exampleData: [NEWS_ARTICLE],
    behavior: [
      {
        title: "Missing links",
        body: "If a publisher link is empty, the tool may fill it from a second lookup.",
      },
      {
        title: "Impact sorting",
        body: "When min impact is set above 0, results are sorted highest impact first.",
      },
    ],
    errors: [
      {
        reason: "missing server token",
        detail: "News service is not configured on the server",
      },
    ],
  },
  {
    id: "get_news_by_signal",
    tool: "get_news_by_signal",
    title: "News by signal",
    capability: "opennews",
    method: "POST",
    path: "get_news_by_signal",
    summary:
      "Only headlines already tagged bullish, bearish, or neutral. Skip the noise.",
    agentHelp:
      "Add this when you care about directional news pressure (bullish vs bearish). Use News search instead if you want a broader headline scan without that filter.",
    overview: `Fetches recent headlines, then keeps only those tagged bullish (long), bearish (short), or neutral.\n\n${ENVELOPE_NOTE}`,
    parameters: [
      {
        name: "signal",
        type: "string",
        required: true,
        description:
          "Direction filter: long (bullish), short (bearish), or neutral.",
        example: "long",
        placeholder: "enter signal",
      },
      {
        name: "limit",
        type: "integer",
        required: false,
        description: "How many matching headlines to keep (default 10, max 20).",
        default: 10,
        example: 10,
      },
    ],
    resultShape: NEWS_ARTICLE_HELP,
    resultHelp: NEWS_ARTICLE_HELP,
    exampleData: [{ ...NEWS_ARTICLE, signal: "long" }],
    behavior: [
      {
        title: "Filtered after fetch",
        body: "Loads a broader set of recent news, then keeps only matching direction tags.",
      },
    ],
    errors: [
      {
        reason: "bad signal",
        detail: "signal must be long, short, or neutral",
      },
    ],
  },
  {
    id: "search_companies",
    tool: "search_companies",
    title: "Find a company",
    capability: "opennews",
    method: "POST",
    path: "search_companies",
    summary:
      "Find the right public company by name or ticker. First step before reading filings.",
    agentHelp:
      "Add this first if your agent will read SEC filings. It locks onto the right company (e.g. Apple Inc., not a lookalike) before the filing tools run.",
    overview: `Looks up public companies by name or ticker. Use this first, then Company filings list or Read a filing.\n\n${ENVELOPE_NOTE}`,
    parameters: [
      {
        name: "keyword",
        type: "string",
        required: true,
        description:
          "Company lookup: ticker (AAPL), name (Apple), or SEC company id.",
        example: "AAPL",
        placeholder: "enter keyword",
      },
      {
        name: "limit",
        type: "integer",
        required: false,
        description: "How many matching companies to return (default 20).",
        default: 20,
        example: 20,
      },
      {
        name: "auto_collect",
        type: "boolean",
        required: false,
        description:
          "If on, refresh the company list when it’s missing or out of date.",
        default: true,
      },
    ],
    resultShape:
      "Matching companies with name and ticker. Pick one before you open filings.",
    resultHelp:
      "Matching companies with name and ticker. Pick one before you open filings.",
    exampleData: [
      {
        name: "Apple Inc.",
        company_name: "Apple Inc.",
        ticker: "AAPL",
        cik: "0000320193",
      },
    ],
    behavior: [
      {
        title: "Find, then read",
        body: "Use Find a company first, then Company filings list or Read a filing.",
      },
    ],
    errors: [{ reason: "missing keyword", detail: "status error, code invalid_input: keyword is required" }],
  },
  {
    id: "get_company_info",
    tool: "get_company_info",
    title: "Company filings list",
    capability: "opennews",
    method: "POST",
    path: "get_company_info",
    summary:
      "See what’s on file for a company: SEC filings, research, and earnings transcripts, before opening any text.",
    agentHelp:
      "Add this so your agent knows which 10-Ks, 10-Qs, research notes, and earnings transcripts exist before reading one. Pair with Find a company and Read a filing.",
    overview: `Lists available filings and reports for a company: the menu of documents you can open with Read a filing.\n\n${ENVELOPE_NOTE}`,
    parameters: [
      {
        name: "company",
        type: "string",
        required: true,
        description:
          "Company name or ticker (from Find a company).",
        example: "IBM",
        placeholder: "enter company",
      },
      {
        name: "auto_collect",
        type: "boolean",
        required: false,
        default: true,
        description:
          "Refresh the filings list if it’s missing or out of date.",
      },
      {
        name: "filing_limit",
        type: "integer",
        required: false,
        default: 30,
        description:
          "How many of the latest SEC filings to include (default 30; testing caps at 100).",
      },
      {
        name: "fact_limit",
        type: "integer",
        required: false,
        default: 0,
        description:
          "How many financial data fields to include (default 0: none; testing caps at 100).",
      },
      {
        name: "include_all_filings",
        type: "boolean",
        required: false,
        default: false,
        description:
          "When on, return the full filing list instead of a shorter preview.",
      },
    ],
    resultShape:
      "List of available SEC filings, research reports, and earnings transcripts. Pick one, then open its text.",
    resultHelp:
      "List of available SEC filings, research reports, and earnings transcripts. Pick one, then open its text.",
    exampleData: [
      {
        company: "IBM",
        ticker: "IBM",
        available_filings: [
          { form: "10-K", accession: "0000051143-25-000012", filing_date: "2025-02-25" },
          { form: "10-Q", accession: "0000051143-25-000045", filing_date: "2025-04-24" },
        ],
      },
    ],
    behavior: [
      {
        title: "Latest filings first",
        body: "Returns the latest 30 filings by default; raise filing_limit for more. Very large lists are shortened when you test in the Library.",
      },
    ],
    errors: [
      { reason: "missing company", detail: "status error, code invalid_input: company is required" },
      { reason: "unknown company", detail: "status empty, code not_found: no such company; change the arguments" },
    ],
  },
  {
    id: "get_company_report_text",
    tool: "get_company_report_text",
    title: "Read a filing",
    capability: "opennews",
    method: "POST",
    path: "get_company_report_text",
    summary:
      "Read the actual text of an SEC filing, research report, or earnings call so you can quote real disclosures.",
    agentHelp:
      "Add this when your agent needs to quote real filings (risk factors, 8-Ks, earnings calls) instead of guessing from headlines. Use Find a company + Company filings list first.",
    overview: `Returns the text of a filing or report. Prefer Company filings list first to see available document names. Very long sections may be shortened.\n\n${ENVELOPE_NOTE}`,
    parameters: [
      {
        name: "company",
        type: "string",
        required: true,
        description: "Company name or ticker (same as Company filings list).",
        example: "AAPL",
        placeholder: "enter company",
      },
      {
        name: "report_name",
        type: "string",
        required: true,
        description:
          'Document to open: SEC form ("10-K", "10-Q", "8-K"), filing id, or transcript name from the filings list.',
        example: "10-K",
        placeholder: "enter report name",
      },
      {
        name: "form_type",
        type: "string",
        required: false,
        description:
          "Optional form type when several filings look similar (e.g. 10-K vs 10-Q).",
        placeholder: "enter form type",
      },
      {
        name: "text_search",
        type: "string",
        required: false,
        description:
          "Jump to sections that mention this phrase (e.g. \"risk factors\", \"revenue\", \"guidance\").",
        placeholder: "enter text search",
      },
      {
        name: "auto_collect",
        type: "boolean",
        required: false,
        default: true,
        description: "Fetch the filing if it isn’t already saved.",
      },
    ],
    resultShape:
      "Text of the filing, report, or earnings call. Very long sections may be shortened for readability.",
    resultHelp:
      "Text of the filing, report, or earnings call. Very long sections may be shortened for readability.",
    exampleData: [{ report_name: "10-K", section_key: "item1a", text: "…" }],
    behavior: [
      {
        title: "Long text shortened",
        body: "Very long sections are trimmed so they stay readable for you and the agent.",
      },
    ],
    errors: [
      {
        reason: "missing fields",
        detail: "status error, code invalid_input: company and report_name are required",
      },
      {
        reason: "section not found",
        detail: "status empty, code not_found: no such section or report; change the arguments",
      },
    ],
  },
  {
    id: "get_crypto_holdings",
    tool: "get_crypto_holdings",
    title: "Wallet holdings",
    capability: "opennews",
    method: "POST",
    path: "get_crypto_holdings",
    summary:
      "See on-chain token balances for a wallet or institution: what they hold, not legal ownership.",
    agentHelp:
      "Add this when your agent should check crypto exposure for a wallet or named institution. This shows balances visible on-chain, not proof of legal ownership.",
    overview: `Shows crypto balances for an institution name or wallet address (one required). Optional network/token filters narrow the result.\n\n${ENVELOPE_NOTE}`,
    parameters: [
      {
        name: "institution",
        type: "string",
        required: false,
        description:
          "Named institution on the watchlist. Required if you don’t have a wallet address.",
        placeholder: "enter institution",
      },
      {
        name: "address",
        type: "string",
        required: false,
        description:
          "Wallet address (starts with 0x…). Required if institution is blank. Shows balances visible on that wallet only.",
        example: "0xd8dA6BF26964aF9D7eEd9e03E53415D37aA96045",
        placeholder: "0x wallet to look up",
      },
      {
        name: "chain",
        type: "string",
        required: false,
        description: 'Limit to one network (e.g. "ethereum"). An unsupported network is an error.',
        example: "ethereum",
      },
      {
        name: "token_symbol",
        type: "string",
        required: false,
        description: 'Optional token filter (e.g. "ETH", "USDC", "WBTC").',
        placeholder: "ETH",
      },
      {
        name: "auto_collect",
        type: "boolean",
        required: false,
        default: true,
        description: "Refresh balances when a fresh snapshot is needed.",
      },
      {
        name: "limit",
        type: "integer",
        required: false,
        default: 25,
        description: "How many balance rows to return (default 25; testing caps at 20).",
      },
    ],
    resultShape:
      "Token balances visible for that wallet or institution on-chain: exposure evidence, not legal ownership.",
    resultHelp:
      "Token balances visible for that wallet or institution on-chain: exposure evidence, not legal ownership.",
    exampleData: [
      {
        address: "0xd8dA6BF26964aF9D7eEd9e03E53415D37aA96045",
        chain: "ethereum",
        token_symbol: "ETH",
        balance: "…",
      },
    ],
    behavior: [
      {
        title: "Balances, not ownership",
        body: "Shows what is visible on the wallet, not a claim of legal ownership.",
      },
    ],
    errors: [
      {
        reason: "missing target",
        detail: "status error, code invalid_input: address or institution is required",
      },
      {
        reason: "no holdings",
        detail: "status empty, code no_data: nothing held; or code unsupported when the institution has no known addresses",
      },
    ],
  },
  {
    id: "get_crypto_holding_changes",
    tool: "get_crypto_holding_changes",
    title: "Holding changes",
    capability: "opennews",
    method: "POST",
    path: "get_crypto_holding_changes",
    summary:
      "See what increased or decreased between wallet checks: buying and selling, not just a static balance.",
    agentHelp:
      "Add this to spot what a wallet bought or sold over time. Use Wallet holdings first if you need the current holdings snapshot.",
    overview: `Compares recent balance checks for an institution or wallet. Prefer Wallet holdings first when you need a fresh baseline.\n\n${ENVELOPE_NOTE}`,
    parameters: [
      {
        name: "institution",
        type: "string",
        required: false,
        description:
          "Named institution when you don’t have a wallet address. Required if address is blank.",
        placeholder: "enter institution",
      },
      {
        name: "address",
        type: "string",
        required: false,
        description:
          "Wallet address (starts with 0x…). Required if institution is blank.",
        example: "0xd8dA6BF26964aF9D7eEd9e03E53415D37aA96045",
        placeholder: "0x wallet to look up",
      },
      {
        name: "change_types",
        type: "string",
        required: false,
        description:
          'Show increases, decreases, or both (comma-separated). Leave blank for every change.',
        example: "increase,decrease",
      },
      {
        name: "chain",
        type: "string",
        required: false,
        description:
          'Limit changes to one network (e.g. "ethereum"). An unsupported network is an error.',
        example: "ethereum",
      },
      {
        name: "limit",
        type: "integer",
        required: false,
        default: 25,
        description:
          "How many change rows to return (default 25; testing caps at 20).",
        example: 20,
      },
    ],
    resultShape:
      "Token moves between recent checks: direction (up/down) and size of each change.",
    resultHelp:
      "Token moves between recent checks: direction (up/down) and size of each change.",
    exampleData: [{ token_symbol: "ETH", change_type: "increase", delta: "…" }],
    behavior: [
      {
        title: "Compares checks",
        body: "Compares one balance check to the previous one to show what changed.",
      },
    ],
    errors: [
      {
        reason: "missing target",
        detail: "status error, code invalid_input: address or institution is required",
      },
      {
        reason: "no changes",
        detail: "status empty, code no_data: no balance changes found",
      },
    ],
  },

  // ── X / Twitter ────────────────────────────────────────────────
  {
    id: "get_twitter_user:profile",
    tool: "get_twitter_user",
    mode: "profile",
    title: "X profile",
    capability: "opentwitter",
    method: "POST",
    path: "get_twitter_user · profile",
    summary:
      "Check an X account before you trust their posts: bio, reach, and verification.",
    agentHelp:
      "Add this when your agent should check who is posting before treating their take as important: bio, follower count, and verification. Skip it if you only need a keyword search of posts.",
    overview: `One tool with several views: profile, influential followers, search, and advanced search.\n\n${ENVELOPE_NOTE}`,
    parameters: [
      {
        name: "mode",
        type: "string",
        required: false,
        default: "profile",
        example: "profile",
        description:
          "Use profile for this view. Other views: influential followers, search, advanced search.",
      },
      {
        name: "username",
        type: "string",
        required: true,
        description:
          "X handle without @ (e.g. elonmusk). A leading @ is removed if you include it.",
        example: "elonmusk",
        placeholder: "enter username",
      },
    ],
    resultShape:
      "Profile card: bio, follower count, and verification. Enough to decide if the account is worth following.",
    resultHelp:
      "Profile card: bio, follower count, and verification. Enough to decide if the account is worth following.",
    exampleData: {
      screenName: "elonmusk",
      name: "Elon Musk",
      followersCount: 0,
      description: "…",
    },
    behavior: [
      {
        title: "Several views in one tool",
        body: "Switch views for profile, influential followers, or post search.",
      },
    ],
    errors: [
      { reason: "missing username", detail: "username is required for mode=profile" },
    ],
  },
  {
    id: "get_twitter_user:kol_followers",
    tool: "get_twitter_user",
    mode: "kol_followers",
    title: "Influential followers",
    capability: "opentwitter",
    method: "POST",
    path: "get_twitter_user · kol_followers",
    summary:
      "See which well-known accounts follow someone. A quick read on credibility.",
    agentHelp:
      "Add this when you want to know which influential accounts follow a user. Useful for judging whether they sit in a network that matters. Skip it for simple keyword searches.",
    overview: `${ENVELOPE_NOTE}`,
    parameters: [
      {
        name: "mode",
        type: "string",
        required: false,
        default: "kol_followers",
        example: "kol_followers",
        description: "Use this view for influential followers.",
      },
      {
        name: "username",
        type: "string",
        required: true,
        description:
          "Handle without @. Returns which tracked influential accounts follow them.",
        example: "vitalikbuterin",
        placeholder: "enter username",
      },
    ],
    resultShape:
      "Influential followers of this user: handles, names, and audience size.",
    resultHelp:
      "Influential followers of this user: handles, names, and audience size.",
    exampleData: { followers: [] },
    behavior: [],
    errors: [
      {
        reason: "missing username",
        detail: "username is required for mode=kol_followers",
      },
    ],
  },
  {
    id: "get_twitter_user:search",
    tool: "get_twitter_user",
    mode: "search",
    title: "Search X posts",
    capability: "opentwitter",
    method: "POST",
    path: "get_twitter_user · search",
    summary:
      "Search what X is saying about a keyword, author, or hashtag. Top or Latest, with optional like filters.",
    agentHelp:
      "Add this when your agent should check recent social chatter by keyword, author, or hashtag. This is the main X search for most agents.",
    overview: `Needs at least one of: keywords, from user, or hashtag. For someone's recent posts, use from user + Latest.\n\n${ENVELOPE_NOTE}`,
    parameters: [
      {
        name: "mode",
        type: "string",
        required: false,
        default: "search",
        example: "search",
        description: "Use search for basic post search.",
      },
      {
        name: "keywords",
        type: "string",
        required: false,
        description:
          "Words to search (e.g. bitcoin, ETF approval). One of keywords / from user / hashtag is required.",
        example: "bitcoin",
        placeholder: "enter keywords",
      },
      {
        name: "from_user",
        type: "string",
        required: false,
        description:
          "Only posts from this handle (no @). Pair with Latest for a recent timeline.",
        example: "WatcherGuru",
        placeholder: "enter from user",
      },
      {
        name: "hashtag",
        type: "string",
        required: false,
        description: "Hashtag without # (e.g. crypto, bitcoin).",
        placeholder: "enter hashtag",
      },
      {
        name: "product",
        type: "string",
        required: false,
        default: "Top",
        description:
          'Order by "Top" (most engaged) or "Latest" (newest first).',
        example: "Latest",
      },
      {
        name: "min_likes",
        type: "integer",
        required: false,
        description:
          "Only keep posts with at least this many likes. Filters out low-engagement noise.",
        example: 100,
      },
      {
        name: "limit",
        type: "integer",
        required: false,
        default: 20,
        description: "How many posts to return (max 20 when testing).",
      },
    ],
    resultShape: TWEET_RESULT,
    resultHelp: TWEET_HELP,
    exampleData: [TWEET],
    behavior: [
      {
        title: "Simple post cards",
        body: "Each result is a clear post card with text, engagement, and time.",
      },
    ],
    errors: [
      {
        reason: "missing filter",
        detail: "one of keywords, from_user, or hashtag is required",
      },
    ],
  },
  {
    id: "get_twitter_user:search_advanced",
    tool: "get_twitter_user",
    mode: "search_advanced",
    title: "Advanced X search",
    capability: "opentwitter",
    method: "POST",
    path: "get_twitter_user · search_advanced",
    summary:
      "Finer post search: mentions, replies, date range, language, and like filters.",
    agentHelp:
      "Add this when basic Search X posts is too broad. Use it for mentions, date ranges, language, or to hide replies/reposts. Most agents only need the basic search.",
    overview: `Needs at least one of: keywords, from user, reply-to, mention, or hashtag.\n\n${ENVELOPE_NOTE}`,
    parameters: [
      {
        name: "mode",
        type: "string",
        required: false,
        default: "search_advanced",
        example: "search_advanced",
        description: "Use advanced search for this view.",
      },
      {
        name: "keywords",
        type: "string",
        required: false,
        description: "Words to match in the post text.",
        example: "ETF",
      },
      {
        name: "from_user",
        type: "string",
        required: false,
        description: "Author handle without @: only posts from this user.",
      },
      {
        name: "to_user",
        type: "string",
        required: false,
        description:
          "Reply-to handle without @: posts that reply to this user.",
      },
      {
        name: "mention_user",
        type: "string",
        required: false,
        description:
          "Mentioned handle without @: posts that @-mention this user (e.g. SECGov).",
        example: "SECGov",
      },
      {
        name: "hashtag",
        type: "string",
        required: false,
        description: "Hashtag without #.",
      },
      {
        name: "since_date",
        type: "string",
        required: false,
        description: "Start date as YYYY-MM-DD.",
        example: "2026-01-01",
      },
      {
        name: "until_date",
        type: "string",
        required: false,
        description: "End date as YYYY-MM-DD.",
        example: "2026-07-01",
      },
      {
        name: "lang",
        type: "string",
        required: false,
        description: 'Language filter (e.g. "en", "zh", "ja").',
        example: "en",
      },
      {
        name: "exclude_replies",
        type: "boolean",
        required: false,
        description: "When on, hide reply posts from results.",
      },
      {
        name: "exclude_retweets",
        type: "boolean",
        required: false,
        description: "When on, hide reposts from results.",
      },
      {
        name: "min_likes",
        type: "integer",
        required: false,
        description: "Minimum likes required for a post to be returned.",
      },
      {
        name: "product",
        type: "string",
        required: false,
        default: "Top",
        description: 'Order by "Top" or "Latest".',
      },
      {
        name: "limit",
        type: "integer",
        required: false,
        default: 20,
        description: "Max posts to return.",
      },
    ],
    resultShape: TWEET_HELP,
    resultHelp: TWEET_HELP,
    exampleData: [TWEET],
    behavior: [],
    errors: [
      {
        reason: "missing filter",
        detail:
          "one of keywords, from_user, to_user, mention_user, or hashtag is required",
      },
    ],
  },
  {
    id: "get_twitter_tweet_by_id:detail",
    tool: "get_twitter_tweet_by_id",
    mode: "detail",
    title: "Open a tweet",
    capability: "opentwitter",
    method: "POST",
    path: "get_twitter_tweet_by_id · detail",
    summary:
      "Open one tweet by ID with replies/quotes context and full engagement.",
    agentHelp:
      "Add this when your agent needs to dig into one specific post, not just a search snippet. Get the tweet ID from Search X posts or a tweet URL.",
    overview: `One tool with several views: open a tweet, quote posts, or who reposted it.\n\n${ENVELOPE_NOTE}`,
    parameters: [
      {
        name: "mode",
        type: "string",
        required: false,
        default: "detail",
        example: "detail",
        description:
          "View: detail = full tweet; quotes = quote posts; retweeters = who reposted it.",
      },
      {
        name: "tweet_id",
        type: "string",
        required: true,
        description:
          "Numeric X post ID. Get IDs from search results or tweet URLs.",
        example: "1234567890",
        placeholder: "enter tweet id",
      },
    ],
    resultShape:
      "The full post: text, engagement, and any reply or quote context around it.",
    resultHelp:
      "The full post: text, engagement, and any reply or quote context around it.",
    exampleData: { id: "1234567890", text: "…", userScreenName: "…" },
    behavior: [],
    errors: [{ reason: "missing id", detail: "tweet_id is required" }],
  },
  {
    id: "get_twitter_tweet_by_id:quotes",
    tool: "get_twitter_tweet_by_id",
    mode: "quotes",
    title: "Quote posts",
    capability: "opentwitter",
    method: "POST",
    path: "get_twitter_tweet_by_id · quotes",
    summary: "List posts that quote a specific tweet: who is amplifying or pushing back.",
    agentHelp:
      "Add this when you want to see who is quoting a post and what they're saying. Useful for tracking how a story spreads. Needs a tweet ID.",
    overview: `${ENVELOPE_NOTE}`,
    parameters: [
      {
        name: "mode",
        type: "string",
        required: false,
        default: "quotes",
        example: "quotes",
        description: "Use quotes for this view.",
      },
      {
        name: "tweet_id",
        type: "string",
        required: true,
        description: "Source tweet ID whose quote posts you want.",
        example: "1234567890",
        placeholder: "enter tweet id",
      },
      {
        name: "limit",
        type: "integer",
        required: false,
        default: 20,
        description: "Max quote posts to return.",
      },
    ],
    resultShape: TWEET_RESULT,
    resultHelp: TWEET_HELP,
    exampleData: [TWEET],
    behavior: [],
    errors: [{ reason: "missing id", detail: "tweet_id is required" }],
  },
  {
    id: "get_twitter_tweet_by_id:retweeters",
    tool: "get_twitter_tweet_by_id",
    mode: "retweeters",
    title: "Who reposted",
    capability: "opentwitter",
    method: "POST",
    path: "get_twitter_tweet_by_id · retweeters",
    summary: "List users who reposted a given tweet.",
    agentHelp:
      "Add this when you want to see who is pushing a post out. A quick read on distribution. Needs a tweet ID.",
    overview: `${ENVELOPE_NOTE}`,
    parameters: [
      {
        name: "mode",
        type: "string",
        required: false,
        default: "retweeters",
        example: "retweeters",
        description: "Use retweeters for this view.",
      },
      {
        name: "tweet_id",
        type: "string",
        required: true,
        description: "Tweet ID to list reposters for.",
        placeholder: "enter tweet id",
      },
      {
        name: "cursor",
        type: "string",
        required: false,
        description:
          "Page token from a previous result. Pass it through to load the next page.",
      },
    ],
    resultShape:
      "Who reposted it, with a way to load the next page if there are more.",
    resultHelp:
      "Who reposted it, with a way to load the next page if there are more.",
    exampleData: { users: [], cursor: "" },
    behavior: [],
    errors: [{ reason: "missing id", detail: "tweet_id is required" }],
  },
  {
    id: "twitter_websearch",
    tool: "twitter_websearch",
    title: "X topic search",
    capability: "opentwitter",
    method: "POST",
    path: "twitter_websearch",
    summary:
      "6551/X topic discovery when no handle or tweet ID is known. Falls back to Twitter keyword search.",
    agentHelp:
      "Use for broad X/topic discovery. Prefer get_twitter_user for posts and websearch for independent web corroboration.",
    overview: `${ENVELOPE_NOTE}`,
    parameters: [
      {
        name: "query",
        type: "string",
        required: true,
        description: "Topic or keywords to search.",
        placeholder: "strait of hormuz shipping",
      },
      {
        name: "limit",
        type: "integer",
        required: false,
        default: 10,
        description: "Max results (1–100).",
      },
    ],
    resultShape: "Topic hits with titles/sources (often tweet-shaped).",
    resultHelp: "Topic hits with titles/sources (often tweet-shaped).",
    exampleData: {
      items: [
        {
          title: "Example topic hit",
          source: "example_user",
          url: "",
          id: "123",
        },
      ],
    },
    behavior: [],
    errors: [{ reason: "missing query", detail: "query is required" }],
  },
  {
    id: "websearch",
    tool: "websearch",
    title: "Web search",
    capability: "web_research",
    method: "POST",
    path: "websearch",
    summary:
      "Independent web search via Exa Auto with query-relevant excerpts when sources are unknown.",
    agentHelp:
      "Use for independent web corroboration. Prefer News search for curated articles and X tools for posts. Reason over the excerpts; this tool does not synthesize findings.",
    overview: `${ENVELOPE_NOTE}`,
    parameters: [
      {
        name: "queries",
        type: "string[]",
        required: false,
        description:
          "Preferred. Distinct research questions. Each question is one Exa search; shared URLs are de-duplicated. At most 5 questions run.",
        example: ["Strait of Hormuz shipping advisory", "Brent crude OPEC quota"],
      },
      {
        name: "query",
        type: "string",
        required: false,
        description: "Single-question alternative to queries. One of queries or query is required.",
        placeholder: "Strait of Hormuz shipping advisory July 2026",
      },
      {
        name: "limit",
        type: "integer",
        required: false,
        default: 5,
        description: "Sources per question (1–20). Total sources across a queries list are capped at 20.",
      },
    ],
    resultShape:
      "Source excerpts: title, URL, domain, highlight text, and publication date when available.",
    resultHelp:
      "Source excerpts: title, URL, domain, highlight text, and publication date when available.",
    exampleData: {
      items: [
        {
          title: "Example article",
          url: "https://example.com/article",
          content: "Official advisories reported a shipping disruption.",
          source: "example.com",
          published_date: "2026-07-01",
        },
      ],
    },
    behavior: [],
    errors: [{ reason: "missing query", detail: "query is required" }],
  },
];

export const MCP_TOOL_DOCS: McpToolDoc[] = RAW_TOOL_DOCS.map((doc) => ({
  ...doc,
  cp: TOOL_CP[doc.tool] ?? 0,
  cpHint: TOOL_CP_HINT[doc.tool],
  free: FREE_TOOLS.has(doc.tool),
}));

export function docsForTool(toolName: string): McpToolDoc[] {
  return MCP_TOOL_DOCS.filter((d) => d.tool === toolName);
}

export function defaultDocForTool(toolName: string): McpToolDoc | undefined {
  const rows = docsForTool(toolName);
  return rows[0];
}

export function findDocById(id: string): McpToolDoc | undefined {
  return MCP_TOOL_DOCS.find((d) => d.id === id);
}
