"""Pure tool manifest (schema only; no provider implementations).

Importable by the control-plane deploy form and the hosted MCP server
without pulling capability clients or secrets.
"""
from __future__ import annotations

from typing import Any

# Prepended to every agent-facing catalog. Parameter names are exact-match: every
# call is checked against contracts.tool_params before the provider runs, and a
# plausible-but-wrong key is rejected as invalid_input, not ignored. The five
# search tools disagree about what that key is called, which is not something
# any individual description can warn about usefully.
CATALOG_PREAMBLE = """\
Calling convention — read once, applies to every tool below.
- Parameter names are exact. An unlisted or misspelled name fails the whole call
  (status error, code invalid_input, with the valid names listed); it is not
  ignored. Copy the names verbatim. Numbers and enums are checked: out-of-range
  numbers are clamped, enum values are matched in any case.
- The name for a search term is NOT the same across tools. find_markets and the
  two websearch tools take `query`; search_companies takes `keyword`;
  get_twitter_user takes `keywords`. Check the tool's own parameter list.
- "required" below means the call errors without it. Where a tool needs one of
  several, that is stated as "one of ... is required".
- A tool can succeed and return nothing. That is real evidence — usually that
  your arguments were too narrow — not a transport failure, and not a reason to
  re-issue the same call.
- Every result carries a `status`: complete, empty, partial, timeout or error.
  Anything other than complete also carries a `code` (invalid_input, not_found,
  unsupported, no_data, upstream, ...) and a short `reason` or `note`; read it
  and change the arguments. success is true only for complete, empty and
  partial. invalid_input and error mean the call did not run or failed;
  not_found and unsupported are answers about your arguments (an unknown
  section key, an institution that is not covered), so repeating the same call
  returns the same answer.
- Every row you request is paid for out of your context window. Ask for what
  you will read: find_markets 10-25 rows, get_event_bundle at its defaults,
  on-chain limits of 10-25, get_company_info with a small filing_limit."""

TOOL_MANIFEST: list[dict[str, Any]] = [
    {
        "name": 'find_markets',
        "timeout_band": "heavy",
        "soft_timeout_empty": True,
        "capability": 'predexon.markets',
        "description": 'Discover open Polymarket market cards from a concise topic query. Returns a LIST of market rows ordered by 24-hour volume, highest first; each carries conditionId, slug, question, current YES/NO prices (yes_ask / no_ask are what a buy pays), liquidity_usd, volume_1d, open_interest_usd, status, endDate and explicit qualityFlags. Rank candidates on liquidity_usd and volume_1d. conditionId is the market id: pass it VERBATIM as condition_id to the detail tools. The resolution wording is not in these rows; get_market_snapshot returns it. Never pass a full headline, URL, agent name, or trigger name as the query.',
        "parameters": {'query': "required — topic keywords, >=3 chars, matched LITERALLY against market titles: the words must appear together and in this order. Stop words are dropped and ONLY THE FIRST 4 REMAINING WORDS ARE USED; when that phrase matches nothing the tool retries shorter leading phrases, then the last word, and keeps the most specific one that matches. Write the phrase a title would contain, distinguishing noun first: 'iran ceasefire' matches 'US x Iran ceasefire…' but 'us iran ceasefire' does not; likewise 'fed rate cut', 'elon musk', 'hormuz'. A query made entirely of stop words returns empty", 'limit': 'optional int — default 25, max 50. Every row is paid for out of your context window, so use 10–25 and go to 50 only for a deliberately wide opening sweep'},
    },
    {
        "name": 'get_market_snapshot',
        "timeout_band": "standard",
        "soft_timeout_empty": True,
        "capability": 'predexon.markets',
        "description": 'Live detail for ONE market: prices (yes_ask / no_ask are what a buy pays), liquidity_usd, volume_1d, open_interest_usd, endDate, status, and resolution_criteria — the literal wording the market settles on, which is the reason to spend this call. Returns {"condition_id": ..., "market": {...}}; the card is nested under "market". Market data only — for who is positioned use get_smart_money_context. AT LEAST ONE of condition_id, slug or title is required.',
        "parameters": {'condition_id': 'preferred — the FULL id from find_markets, verbatim: 0x followed by 64 hex chars (66 chars). A truncated or ellipsised id is not accepted and the call fails', 'slug': 'fallback — exact market slug when condition_id is unavailable', 'title': 'last-resort — exact market title, never a news headline'},
    },
    {
        "name": 'get_market_snapshots',
        "timeout_band": "standard",
        "capability": 'predexon.markets',
        "description": "Server-only bulk market snapshots for settlement. Not available to any agent's own tool catalog — use get_market_snapshot for one market at a time instead.",
        "parameters": {'condition_ids': 'required — list of full 0x market ids'},
        "server_only": True,
    },
    {
        "name": 'get_smart_money_context',
        "timeout_band": "standard",
        "capability": 'predexon.markets',
        "description": "Who is positioned in ONE market, and how they are leaning: smart_wallet_count, net_buyers_pct, avg_smart_buy_price, total_smart_volume, top holders and the market leaderboard. Not a wallet address lookup. Requires a condition_id from find_markets. This is the only tool that answers who is on the other side of your trade — get_market_snapshot returns the market's own numbers and nothing about traders — so pair it with the snapshot on the three to five markets you are seriously considering. Flow that contradicts your thesis is the more informative case: be able to say why those wallets are wrong before you take the other side. It is positioning evidence, never a price target or a trade instruction. Partial success is normal: any of positioning, top_holders or market_leaderboard can come back null while the others populate, and error stays empty when that happens. When the smart-money feed is unavailable the read comes from Polymarket's own data instead: smart money is then a top holder who is among this month's most profitable wallets, summarised as smart_yes_shares / smart_no_shares and smart_lean.",
        "parameters": {'condition_id': 'required — the FULL 0x market id from find_markets or scan_smart_activity; a truncated id is rejected outright', 'window': 'optional — 1d | 7d | 30d | all_time (default), in any case; any other value is rejected'},
    },
    {
        "name": 'scan_smart_activity',
        "timeout_band": "heavy",
        "capability": 'predexon.markets',
        "description": "Rank open Polymarket markets by activity from strongly profitable wallets — discovery by money rather than by keyword. Run it once per wake alongside find_markets, not instead of it: it surfaces liquid markets whose connection to the wake no keyword query would have matched, which is exactly the second-order market the doctrine tells you to look for. Take only the few names that overlap your thesis through to get_smart_money_context; do not expand every row. Smart-wallet flow is evidence, not a trade instruction. When the smart-money feed is unavailable the ranking is built from Polymarket's own data: the open positions of this month's 30 most profitable wallets, counted by smart_yes_wallets / smart_no_wallets and smart_value_usd, and the window actually served is stated in the result.",
        "parameters": {'window': 'optional — 1d | 7d (default) | 30d | all_time', 'min_realized_pnl': 'optional USD threshold, default 10000 and minimum 5000', 'sort_by': 'optional — smart_volume (default) | smart_wallet_count | smart_realized_pnl | smart_total_pnl | avg_smart_roi', 'limit': 'optional int — default 25, max 50'},
    },
    {
        "name": 'get_event_bundle',
        "timeout_band": "fast",
        "capability": 'predexon.markets',
        "description": 'Resolve an open Polymarket event and its liquid child-market ladder. Use this for related date, threshold, or mutually exclusive markets instead of treating a single child market as the whole event. Returned child condition IDs are safe to pass to market-detail tools. Each market row costs context: the defaults (3 events, 8 markets each) are usually enough.',
        "parameters": {'query': 'one of query, event_slug, or tag is required — concise topic keywords, >=3 chars', 'event_slug': 'one of query, event_slug, or tag is required — exact Predexon event slug', 'tag': 'one of query, event_slug, or tag is required — exact Predexon tag slug', 'limit': 'optional int — events to return, default 3, max 20', 'markets_per_event': 'optional int — nested markets per event, default 8, max 50'},
    },
    {
        "name": 'get_wallet_overview',
        "timeout_band": "fast",
        "capability": 'predexon.markets',
        "description": 'Full Explore-style profile for one specific Polymarket wallet (EVM 0x address only): identity, PnL windows, open positions, recent activity, trading summary, and similar wallets. Set include_cluster only for copy-trade risk review; wallet_cluster is null when the cluster could not be fetched. Do not use for Bitcoin/bc1 addresses, leaderboards, or market queries. When a sub-fetch failed the result has status partial and its reason names the part that is missing; read a missing part as unknown, not as none.',
        "parameters": {'address': 'required — Polymarket/EVM 0x wallet address, exactly 0x + 40 hex chars', 'include_cluster': 'optional bool, default false — connected-wallet evidence for copy-trade risk review'},
    },
    {
        "name": 'cp_market_detail',
        "timeout_band": "standard",
        "capability": 'predexon.markets',
        "description": "Server-only market card + chart enrichment for the control-plane desk.",
        "parameters": {'condition_id': 'required — full 0x market id', 'slug': 'optional — exact market slug fallback', 'title': 'optional — exact market title fallback'},
        "server_only": True,
    },
    {
        "name": 'cp_markets_keyset',
        "timeout_band": "standard",
        "capability": 'predexon.markets',
        "description": "Server-only open, tradeable markets by 24-hour volume, by tag and/or title search, for Brainstorm's market lookup.",
        "parameters": {'tags': 'optional list — market tags, e.g. ["Geopolitics"]', 'search': 'optional — literal title search', 'limit': 'optional int, default 50, max 100', 'trending': 'optional bool — only actively traded markets priced 3-97%'},
        "server_only": True,
    },
    {
        "name": 'cp_market_charts',
        "timeout_band": "standard",
        "capability": 'predexon.markets',
        "description": "Server-only candlesticks and open-interest series for one market.",
        "parameters": {'condition_id': 'required — full 0x market id', 'interval': 'optional int candlestick interval, default 1440', 'granularity': 'optional open-interest granularity, default week'},
        "server_only": True,
    },
    {
        "name": 'cp_market_context',
        "timeout_band": "heavy",
        "capability": 'predexon.markets',
        "description": "Server-only holders, smart-money, and leaderboard for one market.",
        "parameters": {'condition_id': 'required — full 0x market id', 'holders_limit': 'optional int, default 20', 'leaderboard_limit': 'optional int, default 20', 'window': 'optional — 1d | 7d | 30d | all_time'},
        "server_only": True,
    },
    {
        "name": 'cp_smart_money_feed',
        "timeout_band": "standard",
        "capability": 'predexon.markets',
        "description": "Server-only global smart-wallet activity feed.",
        "parameters": {'status': 'optional — open (default) or closed', 'sort_by': 'optional — smart_volume (default)', 'window': 'optional — 1d | 7d | 30d | all_time', 'limit': 'optional int, default 20', 'pagination_key': 'optional pagination cursor'},
        "server_only": True,
    },
    {
        "name": 'cp_wallet_leaderboard',
        "timeout_band": "standard",
        "capability": 'predexon.markets',
        "description": "Server-only global smart-wallet leaderboard.",
        "parameters": {'sort_by': 'optional — total_pnl (default)', 'window': 'optional — 1d | 7d | 30d | all_time', 'style': 'optional trading style filter', 'exclude_style': 'optional trading style to exclude', 'limit': 'optional int, default 20', 'pagination_key': 'optional pagination cursor'},
        "server_only": True,
    },
    {
        "name": 'cp_wallets_filter',
        "timeout_band": "standard",
        "capability": 'predexon.markets',
        "description": "Server-only wallets sharing listed markets.",
        "parameters": {'markets': 'required — comma-separated condition ids', 'market_logic': 'optional OR (default) or AND', 'sort_by': 'optional — total_pnl (default)', 'window': 'optional — 1d | 7d | 30d | all_time', 'limit': 'optional int, default 20', 'pagination_key': 'optional pagination cursor'},
        "server_only": True,
    },
    {
        "name": 'cp_cohort_stats',
        "timeout_band": "fast",
        "capability": 'predexon.markets',
        "description": "Server-only trading-style cohort performance stats.",
        "parameters": {'window': 'optional — 1d | 7d | 30d | all_time'},
        "server_only": True,
    },
    {
        "name": 'cp_wallet_detail',
        "timeout_band": "standard",
        "capability": 'predexon.markets',
        "description": "Server-only Explore wallet profile for the control-plane desk.",
        "parameters": {'wallet': 'required — Polymarket/EVM 0x wallet address', 'include_similar': 'optional bool, default false', 'include_cluster': 'optional bool, default false', 'similar_sort': 'optional similar-wallet sort, default overlap', 'similar_limit': 'optional int, default 5'},
        "server_only": True,
    },
    {
        "name": 'cp_similar_wallets',
        "timeout_band": "standard",
        "capability": 'predexon.markets',
        "description": "Server-only similar-wallet rows for one address.",
        "parameters": {'wallet': 'required — Polymarket/EVM 0x wallet address', 'sort': 'optional — overlap (default)', 'limit': 'optional int, default 20', 'window': 'optional — 1d | 7d | 30d | all_time'},
        "server_only": True,
    },
    {
        "name": 'cp_wallet_positions',
        "timeout_band": "standard",
        "capability": 'predexon.markets',
        "description": "Server-only paginated wallet positions for reconcile.",
        "parameters": {'wallet': 'required — Polymarket/EVM 0x wallet address', 'include_closed': 'optional bool, default true', 'max_pages': 'optional int, default 10'},
        "server_only": True,
    },
    {
        "name": 'cp_wallet_cluster',
        "timeout_band": "fast",
        "capability": 'predexon.markets',
        "description": "Server-only connected-wallet cluster for reconcile.",
        "parameters": {'wallet': 'required — Polymarket/EVM 0x wallet address'},
        "server_only": True,
    },

    {
        "name": 'list_news_types',
        "timeout_band": "fast",
        "capability": 'opennews',
        "description": 'FLAT list of "engine:code" strings (for example "news:Bloomberg", "listing:upbit"). These are exactly the codes search_news_advanced\'s engine_types parameter expects, so call this first whenever you intend to filter news by source. Returns an empty list rather than an error if the upstream tree shape is unrecognised.',
        "parameters": {},
    },
    {
        "name": 'search_news_advanced',
        "timeout_band": "heavy",
        "capability": 'opennews',
        "description": 'The general news search. Three usable modes: call it with NO arguments for the latest broad feed; with query/coins for a topic or asset deep-dive; with engine_types or min_score to filter by source or impact. Never re-query a supplied news wake with its headline or URL — use short topic keywords. Returns a LIST of articles (id, title, source, url, score, signal, summary, coins, ts). Article ids and urls are NOT Polymarket market ids. Four engines hold different content: `news` (articles; sources such as Bloomberg, Reuters, Coindesk), `listing` (exchange listing announcements: binance, upbit, bithumb, robinhood, …), `market` (market alerts: price_change, funding_rate, funding_diff, liquidation, oi_change, smart_money) and `meme`. Listing and market items are NOT returned by a plain query: pass engine_types, for example {"listing": ["upbit"]} or {"market": ["funding_rate"]}. An empty list selects the whole engine. Source codes may be given in any case.',
        "parameters": {'query': 'optional — short topic keywords, truncated to 120 chars. Never a wake headline or URL', 'coins': 'optional list or comma string of coin symbols, e.g. ["BTC", "ETH"]; only the first 8 are used', 'engine_types': 'optional — dict {"news": ["Bloomberg"], "listing": ["upbit"]} or the string "news:Bloomberg,Reuters;listing:upbit,bithumb;market:funding_rate". Engines: news | listing | market | meme; an empty list (or "listing:") selects the whole engine. Source codes come from list_news_types and may be given in any case', 'has_coin': 'optional bool — only items carrying coin tags', 'min_score': 'optional int 1-100 — minimum AI impact score; 0 means unset', 'limit': 'optional int, default 10, max 20'},
    },
    {
        "name": 'get_news_by_signal',
        "timeout_band": "standard",
        "capability": 'opennews',
        "description": 'Scans ONLY the ~60 most recent articles and returns those whose AI trading signal matches. THERE IS NO TOPIC FILTER — you cannot scope this to a subject, and passing query/keywords fails the call. Use it to read current market mood, not to research a subject; for that use search_news_advanced. An empty result is the normal outcome when nothing recent carries your signal.',
        "parameters": {'signal': 'required — long | short | neutral', 'limit': 'optional int, default 10, max 20'},
    },
    {
        "name": 'search_companies',
        "timeout_band": "heavy",
        "capability": 'opennews',
        "description": 'Resolve a company name, ticker or CIK to candidate company records. Run this first when you only have an informal name — get_company_info and get_company_report_text take a company identifier, and this is what produces a reliable one. Returns a LIST. Note the parameter is `keyword`, not `query`.',
        "parameters": {'keyword': 'required — e.g. "IBM", "AAPL", "Apple"', 'limit': 'optional int, default 20, max 100', 'auto_collect': 'optional bool, default true'},
    },
    {
        "name": 'get_company_info',
        "timeout_band": "heavy",
        "capability": 'opennews',
        "description": 'Resolve a company and INDEX what is available for it: SEC filings, research reports, transcripts, financial items. This is the tool that tells you which report_name / accession / form_type values get_company_report_text will accept — call it before guessing one. Returns a LIST. It lists the most recent filing_limit filings (default 30) and no financial facts unless you ask for them with fact_limit; both cost context, so keep them small.',
        "parameters": {'company': 'required — name, ticker, or CIK', 'auto_collect': 'optional bool, default true', 'filing_limit': 'optional int, default 30, max 1000 — most recent filings listed; 20-30 is enough to find the report you need', 'fact_limit': 'optional int, default 0, max 20000 — financial facts to include; leave at 0 unless you need them', 'include_all_filings': 'optional bool, default false'},
    },
    {
        "name": 'get_company_report_text',
        "timeout_band": "heavy",
        "capability": 'opennews',
        "description": 'Fetch the TEXT of one SEC filing, research report, or earnings-call transcript. report_name must be a value get_company_info actually listed for this company — a guessed "10-K" often resolves to nothing. Every text field is truncated to 12,000 characters, so use section_key or text_search to reach the part you need rather than pulling the whole document.',
        "parameters": {'company': 'required — name, ticker, or CIK', 'report_name': 'required — a value returned by get_company_info (form type, accession, or slug)', 'form_type': 'optional — SEC form type filter', 'accession': 'optional — accession / report id from get_company_info', 'section_key': "optional — fetch one section instead of the whole document. Copy the key from a previous result's sections[].section_key (format like part_i_item_1a); a guessed key such as 1A, item_1a or risk_factors returns empty with code not_found. To reach a topic without a key, use text_search", 'text_search': 'optional — keyword to locate within the report text', 'max_section_chars': 'optional int, default 20000, max 100000 — note text fields are still cut at 12000 after this', 'section_limit': 'optional int, default 50, max 1000', 'auto_collect': 'optional bool, default true'},
    },
    {
        "name": 'get_crypto_holdings',
        "timeout_band": "fast",
        "capability": 'opennews',
        "description": 'On-chain token balances for an EVM address, or for an institution from a small curated registry (Blockscout — ethereum and similar chains; not Bitcoin, not beneficial ownership). ONE OF address OR institution IS REQUIRED — chain and token filters alone will fail the call. institution resolves only for that small registry: names such as BlackRock, Coinbase, Binance, Strategy, Grayscale or Fidelity are not in it and return empty with code unsupported. Prefer address, and find it first (for example with websearch). Returns a LIST.',
        "parameters": {'address': 'one of address or institution is required — 0x wallet address', 'institution': 'one of address or institution is required — institution name; only a small curated registry resolves, prefer address', 'chain': 'optional — ethereum (default) | optimism | base | gnosis; any other value is rejected as invalid_input, and base or gnosis may return no rows', 'token_symbol': 'optional token filter, e.g. ETH', 'token_address': 'optional token contract', 'as_of': 'optional YYYY-MM-DD — snapshot date', 'auto_collect': 'optional bool, default true', 'force_collect': 'optional bool, default false', 'limit': 'optional int, default 25, max 1000 — use 10-25; large limits cost a lot of context'},
    },
    {
        "name": 'get_crypto_holding_changes',
        "timeout_band": "fast",
        "capability": 'opennews',
        "description": 'Deltas between adjacent STORED on-chain snapshots for an institution or EVM address (Blockscout). ONE OF address OR institution IS REQUIRED. Changes are computed between two stored snapshots: a window that holds fewer than two snapshots returns empty with code not_found, and the newest stored snapshot can be months old (see captured_at). For recent changes omit start_date and end_date. institution resolves only for a small curated registry (BlackRock, Coinbase, Binance, Strategy, Grayscale and Fidelity are not in it); prefer address. Prefer get_crypto_holdings first when a fresh snapshot is needed. Not for Bitcoin addresses.',
        "parameters": {'address': 'one of address or institution is required — 0x wallet address', 'institution': 'one of address or institution is required — institution name; only a small curated registry resolves, prefer address', 'chain': 'optional — ethereum (default) | optimism | base | gnosis; any other value is rejected as invalid_input', 'token_symbol': 'optional token filter', 'token_address': 'optional token contract', 'change_types': 'optional "increase,decrease" or list; values are not validated', 'start_date': 'optional YYYY-MM-DD — window start; the window needs two stored snapshots, so omit it for recent changes', 'end_date': 'optional YYYY-MM-DD — window end', 'include_unchanged': 'optional bool, default false', 'auto_collect': 'optional bool, default false', 'force_collect': 'optional bool, default false', 'limit': 'optional int, default 25, max 1000 — use 10-25'},
    },
    {
        "name": 'get_twitter_user',
        "timeout_band": "fast",
        "capability": 'opentwitter',
        "description": 'X/Twitter by handle or keyword, and the usual FIRST of the three X tools. profile (default) and kol_followers return a raw profile object; user_tweets, deleted_tweets, search and search_advanced return a LIST of tweets; follower_events returns a list of follower records. The four tweet-list modes are what PRODUCE tweet ids — run one of them before get_twitter_tweet_by_id, which cannot be called without an id something already returned. search needs one of keywords, hashtag, or from_user; search_advanced additionally accepts to_user or mention_user as the anchor. Use search_advanced when you need date, language or engagement filters — in plain search they are accepted and SILENTLY IGNORED. This is not a market or news search tool.',
        "parameters": {'mode': 'optional — profile (default) | user_tweets | kol_followers | follower_events | deleted_tweets | search | search_advanced', 'username': 'required for profile/user_tweets/kol_followers/follower_events/deleted_tweets; also accepted as from_user for search; omit the @', 'keywords': 'search/search_advanced — X topic keywords, max 200 chars. THIS TOOL USES `keywords`, NOT `query`', 'is_follow': 'optional bool for follower_events — true=new followers (default), false=unfollowers', 'from_user': 'optional — author username without @ (search / search_advanced)', 'to_user': 'optional — reply-to username (search_advanced ONLY)', 'mention_user': 'optional — mentioned username (search_advanced ONLY)', 'hashtag': 'optional — hashtag without # (search / search_advanced)', 'min_likes': 'optional int (search / search_advanced)', 'exclude_replies': 'optional bool (search_advanced ONLY)', 'exclude_retweets': 'optional bool (search_advanced ONLY)', 'min_retweets': 'optional int (search_advanced ONLY)', 'min_replies': 'optional int (search_advanced ONLY)', 'since_date': 'optional YYYY-MM-DD (search_advanced ONLY)', 'until_date': 'optional YYYY-MM-DD (search_advanced ONLY)', 'lang': 'optional language code (search_advanced ONLY)', 'product': 'optional — Top (default; Latest for user_tweets) or Latest', 'limit': 'optional int, default 20, max 100 — but plain search caps at 50'},
    },
    {
        "name": 'get_twitter_tweet_by_id',
        "timeout_band": "fast",
        "capability": 'opentwitter',
        "description": 'LAST of the three X tools: it reads ONE post you have already located. It cannot find a post. The tweet_id must be one that appeared in the wake itself or was returned earlier this wake by get_twitter_user (mode=search, search_advanced, user_tweets or deleted_tweets) or by twitter_websearch — an id from anywhere else is rejected before the call is made. If you do not have one yet, run X discovery first, in the same batch if you like: discovery runs before detail. All three modes need that same id: detail (default) and retweeters return raw objects, quotes returns a normalized tweet list. Do not use this for a handle timeline — that is get_twitter_user mode=user_tweets.',
        "parameters": {'mode': 'optional — detail (default) | quotes | retweeters', 'tweet_id': 'required — a tweet ID returned earlier this wake by get_twitter_user or twitter_websearch, or present in the wake. Never construct or recall one', 'limit': 'optional int, default 20, max 100 (quotes only; detail and retweeters ignore it)', 'cursor': 'optional pagination cursor (retweeters only)'},
    },
    {
        "name": 'twitter_websearch',
        "timeout_band": "standard",
        "capability": 'opentwitter',
        "description": 'X/web topic discovery for when you have neither a handle nor a tweet ID — the widest and least precise of the three X tools. Like get_twitter_user it is a DISCOVERY call: it produces tweet ids for get_twitter_tweet_by_id, it never needs one. If the 6551 websearch surface is unavailable it falls back to X keyword search, so the payload is either websearch hits or a LIST of tweets; the result says which under "source", and a "note" is set when the fallback was taken. When you know the handle, or want date/engagement filters, get_twitter_user with mode=search is the better call. For independent web corroboration prefer websearch; for articles prefer search_news_advanced. Do not reload a supplied wake.',
        "parameters": {'query': 'required — search query', 'limit': 'optional int, default 10, max 100 (50 if the fallback path is taken)'},
    },
    {
        "name": 'websearch',
        "timeout_band": "research",
        "capability": 'web_research',
        "description": 'Independent web search for corroboration when sources are unknown. Returns a DICT whose `items` list holds {title, url, content, source, published_date}. items.content is query-relevant excerpts (highlights), not a full page: reason over the excerpts yourself. Pass `queries` (a LIST) to search several independent questions: each question is one Exa Auto search, shared URLs are de-duplicated, at most 5 questions are run, and the total item cap is 20. Distinct means a different QUESTION, not a reworded one; never permute the outlet or the date across entries. Use get_twitter_user / twitter_websearch for X, and search_news_advanced for curated news articles.',
        "parameters": {'queries': 'preferred — LIST of distinct research questions, e.g. ["Did Israel strike Yemen in 2026?", "Iceland EU referendum polling"]. Distinct means a different QUESTION, not a reworded one; never permute the outlet or the date across entries. Each entry is one search; at most 5 questions are run', 'query': 'single-question alternative to `queries` — one search query or research question. One of `queries` or `query` is required', 'limit': 'optional int — sources per question, default 5, max 20. Total sources across a queries list are capped at 20'},
    },
]

TOOL_NAMES: frozenset[str] = frozenset(t["name"] for t in TOOL_MANIFEST)

# Tools that used to be in the catalog and are gone. An agent stored before they
# were removed may still name them: edits and deploys drop these names silently
# instead of rejecting the whole request as "unknown tool".
RETIRED_TOOLS: frozenset[str] = frozenset({"find_equivalent_markets", "get_news_sources"})

# Tools whose results carry third-party text (web pages, posts, news, SEC filings).
# The worker wraps their evidence as untrusted and tells the model to treat claims as
# reported, never as instructions. One list here replaces the copy in
# orchestrator.mcp.tool_observations; keep the two in step until that copy is deleted.
UNTRUSTED_TOOLS: frozenset[str] = frozenset(
    {
        "search_news_advanced",
        "get_news_by_signal",
        "websearch",
        "twitter_websearch",
        "get_twitter_user",
        "get_twitter_tweet_by_id",
        "get_company_report_text",
    }
)


def is_untrusted(name: str) -> bool:
    """Whether a tool's result is third-party text the model must not obey."""
    return str(name or "").strip() in UNTRUSTED_TOOLS

# Two classes, because breadth and depth cost very different amounts.
#
# NORMAL tools are how a wake finds and prices markets. Load Context plans them
# freely; that is its job.
#
# ON_DEMAND tools are expensive, slow, or both, and they answer a question
# about ONE named thing. Nothing plans them speculatively: they become
# reachable only when Reasoning or Decision asks for them and says which
# market, wallet or company it means. Before that, a planner that reaches for
# one is rejected the same way it is for a tool outside the agent's allowlist —
# a real rejection with a reason, not a suggestion in a prompt.
#
# The practical effect on pass 1 is that none of them exist yet, because
# nothing has had the chance to ask.
NORMAL_TOOLS: frozenset[str] = frozenset(
    {
        "find_markets",
        "get_market_snapshot",
        "get_event_bundle",
        "websearch",
        "list_news_types",
        # A sweep, not a question about one named market, and cached upstream
        # for minutes: discovery by money belongs beside discovery by keyword.
        # Locked behind a market target it was planned in no wake at all.
        "scan_smart_activity",
    }
)
# ``server_only`` rows are excluded from both classes. get_market_snapshots is
# minted exclusively into settlement's own capability token and never appears in
# an agent catalog, so classifying it would be classifying something no stage
# can reach.
AGENT_FACING_TOOLS: frozenset[str] = frozenset(
    t["name"] for t in TOOL_MANIFEST if not t.get("server_only")
)
ON_DEMAND_TOOLS: frozenset[str] = AGENT_FACING_TOOLS - NORMAL_TOOLS

# Which on-demand tools a request unlocks, by the kind of target it names.
# A request that says "wallet: 0x…" gets the wallet tools and nothing else.
ON_DEMAND_BY_TARGET: dict[str, frozenset[str]] = {
    "market": frozenset({"get_smart_money_context"}),
    "wallet": frozenset(
        {
            "get_wallet_overview",
            "get_smart_money_context",
            "get_crypto_holdings",
            "get_crypto_holding_changes",
        }
    ),
    "company": frozenset(
        {"search_companies", "get_company_info", "get_company_report_text"}
    ),
    "news_topic": frozenset(
        {
            "search_news_advanced",
            "get_news_by_signal",
            "get_twitter_user",
            "get_twitter_tweet_by_id",
            "twitter_websearch",
        }
    ),
}
TOOL_TIMEOUT_BANDS: frozenset[str] = frozenset({"fast", "standard", "heavy", "research"})

_MANIFEST_BY_NAME: dict[str, dict[str, Any]] = {t["name"]: t for t in TOOL_MANIFEST}


def tool_timeout_band(name: str) -> str:
    """Return a declared timeout band, defaulting unknown tools to the safest cap."""
    row = _MANIFEST_BY_NAME.get(str(name or "").strip())
    band = str((row or {}).get("timeout_band") or "").strip().lower()
    return band if band in TOOL_TIMEOUT_BANDS else "research"


def tool_soft_timeout_empty(name: str) -> bool:
    """Whether this tool can return an empty partial result on a timeout."""
    row = _MANIFEST_BY_NAME.get(str(name or "").strip())
    return bool((row or {}).get("soft_timeout_empty"))


def tools_for_names(names: tuple[str, ...] | list[str]) -> list[dict[str, Any]]:
    """Resolve a declared tool subset from the pure manifest (no implementations).

    Drops ``server_only`` entries even if somehow present in ``names`` — an
    agent's own prompt catalog must never name a tool it cannot pick itself
    (see ``get_market_snapshots``, minted only into settlement's own
    capability token). Dispatch and the allowlist are enforced elsewhere;
    this is the agent-facing catalog specifically.
    """
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for name in names:
        key = str(name or "").strip()
        if not key or key in seen:
            continue
        entry = _MANIFEST_BY_NAME.get(key)
        if entry is None or entry.get("server_only"):
            continue
        seen.add(key)
        out.append(entry)
    return out


def manifest_for_agent(tool_names: tuple[str, ...] | list[str]) -> list[dict[str, Any]]:
    """Per-agent schema slice: only tools listed in that agent's config.

    ``TOOL_MANIFEST`` is the product-wide catalog (deploy UI / validation).
    Agents never receive that full list — only this filtered subset.
    Unknown names are dropped (same as allowlist enforcement).
    """
    return tools_for_names(tool_names)


ON_DEMAND_NOTE = """\
About [ON DEMAND] tools
- These are slow and expensive, and each one answers a question about ONE named
  subject — a wallet, a company, a specific market. They are not sweeps.
- They do not open on your say-so. A later step asks for one by naming the
  subject it wants, and only then does that tool become callable, on that pass.
- Planning one before it is unlocked does not fetch anything: the call is
  rejected as not_unlocked and you are told so. If you believe one is needed,
  say which subject and why in your plan text — the step that reads it can ask."""


def format_manifest_catalog(tools: list[dict[str, Any]]) -> str:
    """Prompt-ready catalog from schema-only manifest rows (no ``fn`` bindings).

    The preamble leads because the calling convention it states cannot be learned
    from any single row: that parameter names are exact-match against
    keyword-only providers, and that the five search tools disagree about whether
    the search term is called ``query``, ``keyword`` or ``keywords``. A planner
    that crosses those gets a hard failure, not a tolerated extra.
    """
    lines: list[str] = []
    on_demand_listed = False
    for tool in tools:
        params = tool.get("parameters") or {}
        if isinstance(params, dict) and params:
            param_text = "; ".join(f"{name}: {spec}" for name, spec in params.items())
        else:
            param_text = "(none)"
        # An on-demand tool is listed so the planner knows it exists and knows
        # what it would answer — omitting it entirely just means the planner
        # names it anyway and is ignored. The marker says it is not yours to
        # reach for unprompted.
        marker = " [ON DEMAND]" if tool["name"] in ON_DEMAND_TOOLS else ""
        if marker:
            on_demand_listed = True
        lines.append(
            f"- {tool['name']}{marker}: {tool['description']} Parameters: {param_text}"
        )
    if not lines:
        return ""
    tail = f"\n\n{ON_DEMAND_NOTE}" if on_demand_listed else ""
    return f"{CATALOG_PREAMBLE}\n\n" + "\n".join(lines) + tail


def agent_tool_catalog(tool_names: tuple[str, ...] | list[str]) -> str:
    """Prompt catalog for one agent from its ``tool_names`` config only."""
    return format_manifest_catalog(manifest_for_agent(tool_names))


def tool_manifest_catalog() -> dict[str, Any]:
    """Full product catalog (deploy UI). Not for agent research prompts.

    Excludes ``server_only`` tools — this is a human-facing / deploy-form
    listing, and those are callable only via a capability token minted
    outside any agent's tool_catalog.
    """
    tools = sorted(
        (t for t in TOOL_MANIFEST if not t.get("server_only")),
        key=lambda t: (t["capability"], t["name"]),
    )
    return {"tools": tools}
