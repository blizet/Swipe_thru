# Tool input / output sanitization audit

Date: 2026-11-20 · Scope: every tool in the agent `tool_catalog` (20 vendor tools in Unified MCP + 2 in-process memory tools) and the 13 server-only tools beside them (12 `cp_*` plus `get_market_snapshots`).

> **Scope update (2026-11-20): the product is Polymarket-only.** Jupiter, Hyperliquid and Limitless, and the tools and parameters that exist only for them, are being removed. Rows and findings below that concern other venues are superseded; [§9](#9-polymarket-only-scope-revised-plan) lists what drops out and the revised plan.

This is a measured audit, not a code read. Every vendor tool was called live (Predexon, 6551 OpenNews/OpenTwitter, Exa), each raw payload was run through the real `format_observation`, `EvidenceItem.render` and `prepare_arguments`, and the results are below.

---

## 1. Headline findings

| # | Finding | Evidence |
|---|---------|----------|
| 1 | **The model reads the raw tool payload, not the compact observation.** `salient` (the sanitized form) feeds only the 400-char index line, id grounding and the trace UI. `render_observations_for_llm` has **no callers**. | `executor._ingest` → `capped_result_text(result["data"])` → `EvidenceItem.full_text` → `EvidenceItem.render()` → `build_window`. Rendered a real `find_markets` block: `rollingMetrics`, `image`, `createdAt`, `eventText`, `tagsList`, `archived`, `quality`, `trades1d`, `bestBid` are all in the window text and absent from `salient`. |
| 2 | **Context cost is dominated by unused fields.** One `find_markets` at its default limit is ~30K tokens; at its maximum (50) it is ~63K tokens and overflows the 200K-char evidence cap. | §4. 59.6 % of every market row is `description` (3.2 KB), which discovery rows do not need (only `get_market_snapshot` carries resolution wording). |
| 3 | **A typical wake overflows the window budget.** Illustrative wake (2× `find_markets`, 3 snapshots, 2 smart-money, 1 event bundle, 2 websearch, 1 news) = **~421K chars (~105K tokens)** raw vs `WINDOW_CHAR_BUDGET` 190K. Projected: **~82K chars (~21K tokens)**. | §4 totals. Over budget, the oldest evidence is spilled to index lines, so raw noise causes real evidence loss. |
| 4 | **Literal duplicates are shipped.** `get_wallet_overview.recent_activity == recent_redeems` (7.1 KB, 35 % of the payload); `get_smart_money_context.top_holders.entries == .holders` (4.6 KB); `get_company_info`/`report_text` repeat `company.companies == company_candidates == sec_company_candidates` ×3. | MD5 comparison of every sub-object ≥150 chars within one live payload (§8). |
| 5 | **Input sanitization exists for 9 of the 20 vendor tools.** Query hygiene covers 5 search tools; id-prefix repair and grounding cover 4 detail tools. The other 11 pass arguments straight through; unknown keys fail the whole call, and Python exception text comes back as the error. | `toolplan.py`, live bad-argument probes (§3). |
| 6 | **Harness input repair breaks a documented mode.** `search_news_advanced` is documented to work with no args, `coins` only, or `min_score`/`engine_types` only. `prepare_arguments` always injects a wake-derived `query` (`"tanker seized the strait hormuz irgc"`), so those modes cannot run as designed. | Verified: `prepare_arguments("search_news_advanced", {})` → `{"query": "tanker seized…"}`. |
| 7 | **The observation builders have drifted from live payload shapes** (so `salient`, and everything fed from it, is wrong or blank for 7 tools). One consequence is verified end to end: wallet grounding rejects a wallet the tool really returned. | §4 "Salient fidelity" column; finding 8. |
| 8 | **Verified bug: smart-money holders can never be grounded.** Live `get_smart_money_context` holders use `user` / `position_shares` / `position_value_usd`; `_compact_holder_row` reads `address` / `position_size` / `value` → `address: ""`. The leaderboard lives under `entries`, the builder reads `leaderboard\|items\|results` → 0 rows. Result: `register_ids` registers no wallet, and `get_wallet_overview(address=<holder>)` is refused as `ungrounded_wallet … not returned by any tool in this wake`. | Reproduced by running `format_observation` then `register_ids` / `ungrounded_reason` on the live payload (§8). |
| 9 | **Silent failures reported as success.** (a) `scan_smart_activity` returned `status: complete` with 0 markets after a Predexon timeout, because its Polymarket fallback got **10/10 HTTP 410** from `data-api /v1/leaderboard` and swallows page errors (`polymarket_smart.leaderboard`, `return_exceptions=True`); it also answered `window: month` for a `7d` request. (b) `get_wallet_overview` returns `status: complete` with `partial_errors: ["positions unavailable", "wallet cluster unavailable"]` and a clean-looking `wallet_cluster: {member_count: 0, members: []}`. | Live calls. (b) reads as "no connected wallets" when the truth is "unknown". |
| 10 | **`cp_wallets_filter` is broken for every input** (server-only). Client does `.upper()` on `market_logic` (`predexon/client.py:1872`); upstream returns 422 "Input should be 'and' or 'or'". Lowercase input is also upper-cased, so it still fails. | Live: default and `"or"` both 422. |

Not verified: an end-to-end LLM wake (the model-visible claim is proven by running the same render path on real payloads, not by a model call); the two memory tools (need a bound Zep graph; the local `.env` DB is a 2-agent dev project); `scan_smart_activity` row shape (live fallback returned 0 rows); non-Polymarket venue rows beyond one 3-row Jupiter size check.

---

## 2. Where sanitization happens today

| Stage | File | What it does | Gap |
|-------|------|--------------|-----|
| Plan → call | `loop/toolplan.py` `normalize_calls` | Drops non-dict calls, enforces allowlist (`not_in_allowlist`) and on-demand unlock (`not_unlocked`) | Fine |
| Argument repair | `toolplan.prepare_arguments` | Replaces URL / verbatim-headline / empty / `trigger…` queries for 5 search tools; dedupes `queries` | Injects a query where none is valid (finding 6); no schema, type or unknown-key handling for any tool |
| Id repair + grounding | `resolve_id_prefixes`, `ungrounded_reason` | Completes unambiguous truncated ids; refuses ids no tool returned this wake, for 4 tools | Not applied to `find_equivalent_markets`, crypto, company tools; registry is fed from `salient` (finding 8) |
| Venue scope | `contracts.market_ref.scope_tool_args` | Clamps `venues` to the agent's own; refuses off-venue ids; Polymarket-only tools refused for non-Polymarket agents | Fine |
| Transport | `unified_mcp/client.py`, `unified-mcp/main.py` | Capability-token allowlist, band deadlines (fast 2s / standard 3s / heavy 7–8s / research 12–15s) | No arg or output validation; appends `resource_usage` to the envelope (not shown to the model) |
| Vendor fn | `vendors/*` | Clamps `limit` (50 / 20 / 20), validates enums for some tools, error text sanitized for Exa/6551 | Returns the provider's full row shape; the two Predexon/venue shapes carry 30–48 fields per market |
| Ingest | `executor._ingest` | Builds `salient`, fingerprint, ids; stores **whole** `data` as `full_text` (cap 200K) | `full_text` is what the model reads and what `tool_trail` copies into the run payload |
| Render | `state.EvidenceItem.render`, `context.build_window` | `neutralize_markup` on every body; `untrusted_source` wrapper for 6 tools; current + previous pass inline, older → index line | No field projection. Only the memory tools keep a UI-only copy out of `data` |
| Memory tools | `mcp/memory_tools.py` | Only `{query, graph_id, depth}` are read; `depth` clamped 1–3; block clipped to 6,000 chars | The one tool with a true input allowlist and bounded output |

Brainstorm (`app/chat/brainstorm`) calls the same 20 vendor tools but formats each family's rows through its own trimmers (`_UI_TRIMMERS`, `_format_tool_result`), so it already projects output. The wake loop does not.

---

## 3. Inputs

**Legend.** `name*` = required (the call errors without it). **†** = the harness rewrites, clamps or gates it. **‡** = the function accepts it but the catalog never shows it to the agent. "Agent can edit" is yes for every catalog parameter; the column that matters is what is repaired, and what is not validated.

### 3.1 Markets and venues

| Tool | Required | Optional (agent-settable) | Harness today | Hidden ‡ / unvalidated | Expected sanitized input |
|------|----------|---------------------------|---------------|------------------------|--------------------------|
| `find_markets` | `query*` (≥3 chars; `"ab"` → error) † | `limit` (≤50, default 25), `venues` † | `query` replaced if URL / headline / empty / `trigger…`; `venues` ∩ agent venues; literal in-order dedupe; 3 empty answers close a hinted venue set | ‡ `tags`, `sort`. `limit="lots"` → raw `invalid literal for int()` (code `upstream`); `limit=-5` → 1 row; unknown key → hard fail | Drop unknown keys; coerce `limit` to int 1–50; **lower default to ~10–15** (each row ≈ 4.8K chars raw); enum-filter `venues`; remove or document `tags`/`sort` |
| `get_market_snapshot` | one of `condition_id` / `slug` / `title` | — | `condition_id` †: prefix repair (≥12 chars, unique), grounding gate, venue refusal; wake-wide dedupe | A truncated id is silently discarded and the error says "required" | Accept `condition_id` only (venue-format check: `0x`+64 hex \| `hyperliquid:<n>` \| `jupiter:<code>` \| `limitless:<slug>`); slug/title are the guess path |
| `find_equivalent_markets` | `condition_id*` † | `limit` (≤10, default 5), `venues` † | `venues` clamp; venue refusal; **not grounded** (`ungrounded_reason(…"0xdeadbeef")` → `""`) | — | Add to `GROUNDED_FOLLOWUP_TOOLS`; prefix repair |
| `get_smart_money_context` | `condition_id*` † (Polymarket only) | `window` (1d\|7d\|30d\|all_time) | Grounded, prefix repair, refused for non-Polymarket agents, on-demand | `window` not validated; an unknown value is forwarded upstream | Enum-validate `window` |
| `scan_smart_activity` | — | `window`, `min_realized_pnl` (floor 5000), `sort_by`, `limit` (≤50) | Refused for non-Polymarket agents | Enums not validated. Fallback answers `window: month` whatever was asked | Enum-validate `window` / `sort_by`; coerce numbers |
| `get_event_bundle` | one of `query` / `event_slug` / `tag` | `limit` (≤20, default 5), `markets_per_event` (≤50, default 15) | `event_slug`/`tag` untouched; bare `query` repaired; Polymarket-only | Defaults = 75 market rows = 97K chars | Lower defaults (e.g. 3 × 8); keep slug/tag precedence |
| `get_wallet_overview` | `address*` † (0x + 40 hex) | `include_cluster` | Grounded in the wallet bucket (but see finding 8); prefix repair; Polymarket-only; on-demand | `include_cluster` is advertised, but the upstream cluster endpoint is disabled (503 "deprecated") and the tool returns an empty cluster as if it were real | Hide `include_cluster` until upstream is fixed, or return a hard `unavailable` |

### 3.2 News

| Tool | Required | Optional | Harness today | Hidden ‡ / unvalidated | Expected sanitized input |
|------|----------|----------|---------------|------------------------|--------------------------|
| `get_news_sources` | — | — | — | — | Do not expose to the agent (static tree; see §4) |
| `list_news_types` | — | — | — | — | Resolve harness-side; hand the agent a compact code list |
| `search_news_advanced` | — (three modes) | `query` (≤120), `coins` (≤8), `engine_types`, `has_coin`, `min_score` (1–100), `limit` (≤20, default 10) | `query` † **always injected** when absent (finding 6) | ‡ `keyword` alias. `min_score="high"` → TypeError surfaced as "bad arguments … '>' not supported" | **Stop injecting a query**; validate `engine_types` against `list_news_types` codes; coerce `min_score` |
| `get_news_by_signal` | `signal*` (long\|short\|neutral) | `limit` (≤20) | none | Validated in-tool with a clear message (`"bullish"` → "signal must be long, short, or neutral") | Move the enum check client-side to save a call |
| `search_companies` | `keyword*` | `limit` (≤100), `auto_collect` | none: a verbatim headline passes through | `auto_collect` (default true) triggers server-side ingestion | Add to query hygiene; hide `auto_collect` |
| `get_company_info` | `company*` | `auto_collect`, `filing_limit` (≤1000, default 300), `fact_limit` (≤20000, default 5000), `include_all_filings` | none | Defaults return 229K chars | Pin `filing_limit` ≤30, `fact_limit` 0 unless asked, `include_all_filings` false |
| `get_company_report_text` | `company*`, `report_name*` | `form_type`, `accession`, `section_key`, `text_search`, `max_section_chars` (≤100000), `section_limit` (≤1000), `auto_collect` | none; `report_name` not checked against `get_company_info`'s list | ‡ `filing_search_limit`. Text fields are cut at 12K regardless of `max_section_chars` | Clamp `max_section_chars` ≤12000, `section_limit` ≤5; require `section_key` or `text_search` |

### 3.3 On-chain, X and web

| Tool | Required | Optional | Harness today | Hidden ‡ / unvalidated | Expected sanitized input |
|------|----------|----------|---------------|------------------------|--------------------------|
| `get_crypto_holdings` | one of `address` / `institution` | `chain`, `token_symbol`, `token_address`, `as_of`, `auto_collect`, `force_collect`, `limit` (≤1000, default 100) | none; address not grounded | ‡ `collect_max_rows`. `force_collect` triggers upstream collection. Default = 100K chars | Validate `0x`+40 hex; default `limit` ≤25; hide `force_collect` / `auto_collect` |
| `get_crypto_holding_changes` | one of `address` / `institution` | same, plus `change_types`, `start_date`, `end_date`, `include_unchanged` | none | ‡ `collect_max_rows`. `change_types` values not validated. Default = 98K chars | Same; validate dates `YYYY-MM-DD` |
| `get_twitter_user` | `username*` for profile / user_tweets / kol_followers / follower_events / deleted_tweets; one of `keywords` / `hashtag` / `from_user` for search | `mode`, `is_follow`, `to_user`, `mention_user`, `exclude_*`, `min_*`, `since_date`, `until_date`, `lang`, `product`, `limit` (≤100; search caps at 50) | none on `keywords` (a headline passes through) | `mode` validated with a clear error. `search_advanced`-only filters are "accepted and SILENTLY IGNORED" in plain `search` | Strip `@`; drop advanced-only filters when `mode != search_advanced`; validate dates |
| `get_twitter_tweet_by_id` | `tweet_id*` † | `mode` (detail\|quotes\|retweeters), `limit`, `cursor` | Grounded (wake or earlier tool) | ‡ `tw_id` alias | Fine |
| `twitter_websearch` | `query*` † | `limit` (≤100; 50 on fallback) | Query repaired | ‡ `keywords`, `q` aliases | Fine |
| `websearch` | one of `queries` / `query` † | `limit` (≤20 per question, 20 total) | `queries` deduped per question wake-wide; polluted terms replaced; runs in the background; ≤5 questions; round and in-flight launch caps | ‡ `keywords`, `q` aliases | Fine |

### 3.4 Memory (in-process)

| Tool | Required | Optional | Harness today | Expected |
|------|----------|----------|---------------|----------|
| `search_memory_graph`, `load_memory_graph` | `query*` | `graph_id` (validated against the manifest), `depth` (clamped 1–3, default 2) | Only `{query, graph_id, depth}` are read; everything else is dropped | The model for the other tools |

---

## 4. Outputs

**Sizes** are `render_result_full` characters (what `full_text` holds) at the arguments an agent would actually use; tokens ≈ chars ÷ 4. **Target** is an estimate from the allowlist in the "Needed" column, anchored on the measured `salient` ratio where the existing builder is correct. **Salient fidelity**: OK = matches the live shape; STALE = reads keys the provider no longer sends.

### 4.1 Markets and venues

| Tool | Fields returned (live) | Agent sees today | Needed (expected sanitized output) | Safe to drop | Salient fidelity | Size now → target |
|------|------------------------|------------------|-------------------------------------|--------------|------------------|-------------------|
| `find_markets` | Per row (~44 fields): `conditionId`, `venue`, `question`, `slug`, `outcomePrices`, `yes_ask`, `no_ask`, `liquidity`, `volume24hr`, `volume`, `status`, `closed`, `endDate`, `payoff_kind`, `tradeable`, `min_order_usd`, `settlement_source`, `qualityFlags`, `cross_venue` + `description`, `eventText`, `image`, `id`, `url`, `rollingMetrics`, `volume1wk/1mo`, `openInterest`, `oneDayPriceChange`, `createdAt`, `startDate`, `bestBid/bestAsk`, `yes_bid/no_bid`, `archived`, `active`, `quality`, `source`, `tagsList`, `trades1d`, `market_ref` | **All of it**, every row | The 18 fields before the `+`, with prices as `yes`/`no` probability | `description` (59.6 %), `eventText`, `image`, `id`, `url`, `rollingMetrics`, `volume1wk/1mo`, `openInterest`, `createdAt`, `startDate`, `archived`, `active`, `quality`, `source`, `tagsList`, `trades1d`, `market_ref`, bid-side duplicates | OK | 120K (25 rows, ~30K tok) / **253K (50 rows, over the 200K cap)** → ~18K (~0.7K/row) |
| `get_market_snapshot` | `{condition_id, market{…~50 fields}}` incl. `description`, depth, `priceChange1d`, `openInterestChange1d` | All | `condition_id`, price/ask/bid/spread/depth, liquidity, `volume1d`, `open_interest`, `endDate`, `status`, `payoff_kind`, `tradeable`, `min_order_usd`, `settlement_source`, **`resolution_criteria` (full)**, `qualityFlags`, `tags`≤8 | `image`, `id`, `createdAt`, `startDate`, `rollingMetrics`, `volume1wk/1mo`, `archived`, `active`, `quality`, `bestBid/bestAsk` duplicates | OK | 5.8K → ~4.6K (description is the point of this call) |
| `find_equivalent_markets` | `anchor`, `groups[relation, reason, members[venue, ids, yes/no, asks, liquidity, min_order_usd, payoff_kind, settlement_source], price_gap, locked_edge, basis_risk]`, `searched.venue_status` | All | Same, minus reason prose | `group_id`, member ids already in `anchor` | STALE: no builder, falls to a 1,200-char generic preview that cuts `members` | 2.5K → ~2K (low priority) |
| `get_smart_money_context` | `positioning` (19 fields), `top_holders` (`entries` **and** `holders`, 14 fields/row, up to 20), `market_leaderboard` (`entries`, 12 fields/row) | All, duplicates included | `smart_wallet_count`, `net_buyers`/`net_sellers`/`neutral`, `net_buyers_pct`, `avg_smart_buy_price`, `avg_smart_roi`, `avg_smart_win_rate`, total smart volume; top 8 holders: `user`, `side`, `position_shares`, `position_value_usd`, `avg_price`, `total_pnl`; top 5 leaderboard: `address`, `roi`, `win_rate`, `realized_pnl` | `top_holders.entries` (duplicate of `holders`), `pagination`, `title`, `market_slug`, `total_count`, `token_id`, `outcome_index`, `first/last_trade_at`, `trade_count`, `profit_factor`, `entry_edge`, `trading_styles` | **STALE** (finding 8): holders blank, leaderboard empty | 24.8K → ~3K |
| `scan_smart_activity` | `window`, `source`, `smart_wallet_criteria`, `markets[]`, `pagination` | All | `condition_id`, `question`, `smart_wallet_count`, `smart_volume`, `net_buyers_pct`, `avg_smart_roi` | `pagination` | Unverified (0 rows live); builder matches the documented shape | 0.2K live (silently empty, finding 9) → ~6K expected at 25 rows |
| `get_event_bundle` | `events[event_slug, title, event_id, image, tags, end_date, open_interest_usd, rolling_metrics, markets[…market row…]]`, `pagination` | All | `event_slug`, `title`, `end_date`, `tags`≤8, `markets` as in `find_markets` | `event_id`, `image`, `rolling_metrics`, `pagination`, every market field dropped for `find_markets` | OK | 97K (5 × 15 rows) → ~14K |
| `get_wallet_overview` | `identity` (8), `windows` (4 PnL windows), `performance_flags`, `trading_styles` (8 booleans), `open_positions`, `recent_activity` **= `recent_redeems`**, `summary`, `trading_summary`, `similar_wallets`, `wallet_cluster`, `partial_errors` | All | `display_name`, `windows` (PnL/ROI per window), `summary`, true `trading_styles`, ≤6 positions, ≤5 recent trades (`title`, `side`, `amount_usd`, `won`), ≤5 similar wallets, **`partial_errors`** | `recent_redeems` (duplicate), `bio`, `pseudonym`, `created_at`, `usdc_balance`, `verified_badge`, per-trade `market_slug`/`condition_id`/`price`/`redeemed_usd`, false style flags | STALE: `name ""`, `pnl null` (live key is `windows`), activity `type ""` and `amount null` (live key `amount_usd`), `partial_errors` ignored | 20K (22K with cluster) → ~4K |

### 4.2 News and companies

| Tool | Fields returned (live) | Agent sees today | Needed | Safe to drop | Salient fidelity | Size now → target |
|------|------------------------|------------------|--------|--------------|------------------|-------------------|
| `get_news_sources` | 4 engine groups with `code`, `name`, `icon`, `categories`, `sort` | All | Nothing at plan time: this is a static catalog | everything | n/a | **54.7K → 0** (it is a `NORMAL` tool, so it is planned freely) |
| `list_news_types` | 206 × `{engine_type, news_type}` | All | `engine:news_type` strings | per-row key names | OK | 13.2K → ~2.1K |
| `search_news_advanced` | `id`, `title`, `source`, `engine`, `url`, `score`, `grade`, `signal`, `status`, `summary`, `coins`, `coin_ratings`, `ts` | All (wrapped untrusted) | `title`, `source`, `url`, `score`, `signal`, `coins`, `ts`, `summary` if non-empty | `coin_ratings` (22 % of a row), `grade`, `status`, `engine`, `id` | Lossy: drops `signal`, `coins`, `ts`, `summary` (the point of the tool) | 8.4K (10 items) → ~5.5K |
| `get_news_by_signal` | same row shape | All (untrusted) | same, `signal` is the filter key | same | Lossy as above | 1.5K / 3 rows → ~−30 % |
| `search_companies` | `company_name`, `ticker`, `cik`, `exchange`, `match_confidence`, `securities`, `primary_security`, `canonical_issuer_id`, `dart_corp_code`, `krx_stock_code`, `stock_code`, `market`, `source`, `status`, … (27 paths) | All | `company_name`, `ticker`, `cik`, `exchange`, `match_confidence` | KR/DART codes, `securities`, canonical ids, `source`, `status` | OK | 0.8K → ~0.3K |
| `get_company_info` | `available_reports` (69 %), `available_financial_item_names` (15 %), `company` (8 %; 3 identical candidate lists), `counts`, `limits`, notes | All | `form`, `accession`, `filing_date`, `report_date` for the latest ≤30 relevant filings (10-K, 10-Q, 8-K) | `available_financial_item_names`, `company.*candidates` ×3, `canonical_issuer_id`, `source_url`, `primary_document`, `limits`, notes | **STALE**: `rows: [{}]` | **229K (~57K tok, over the cap) → ~4K** |
| `get_company_report_text` | `sections` (29 %), `candidate_filings` (24 %), `company` (20 %), `full_text` (16 %), `selected_report`, ranges, parser metadata | All (**not** wrapped untrusted despite SEC / third-party text) | One of `sections[].section_text` or `full_text`, `selected_report`, truncation flag | `candidate_filings`, `company`, parser/range metadata, `raw`, `text_excerpt` (duplicates `section_text`) | **STALE**: `section ""`, `text ""` | 57K → ≤12K |

### 4.3 On-chain, X and web

| Tool | Fields returned (live) | Agent sees today | Needed | Safe to drop | Salient fidelity | Size now → target |
|------|------------------------|------------------|--------|--------------|------------------|-------------------|
| `get_crypto_holdings` | Per row (20 fields): `address`, `amount`, `chain`, `token_symbol`, `token_name`, `token_address`, `institution_name`, `token_type` + `as_of_captured_at`, `captured_at`, `inserted_at`, `evidence_url`, `holders_count`, `raw_value`, `row_index`, `snapshot_block`, `source`, `source_key`, `token_decimals`, `token_id`. Includes spam tokens (`amount 1.16e+59`). | All | `token_symbol`, `token_name`, `amount`, `chain`, `token_address`, `institution_name`; drop spam by `holders_count` / magnitude | The 12 internal/DB columns after the `+`, `evidence_url` | **STALE**: dumps the whole `holdings` list into one `balance` cell (4.6K); the builder looks for a USD value the API does not send | 100K (100 rows) → ~8K |
| `get_crypto_holding_changes` | 22 fields/row incl. `amount`, `amount_delta`, `previous_amount`, `change_type`, `token_symbol` + hashes, blocks, raw values | All | `token_symbol`, `amount`, `amount_delta`, `previous_amount`, `change_type`, `captured_at`, `chain` | `raw_value*`, `previous_raw_value`, `previous_snapshot_block`, `*_source_key`, `holding_key`, `inserted_at`, `evidence_url` | **STALE**: one blank row | 98K → ~10K |
| `get_twitter_user` (profile) | `userId`, `screenName`, `name`, `description`, `followersCount`, `friendsCount`, `statusesCount`, `verified`, `profileImageUrl`, `profileBannerUrl`, `success` | All (untrusted) | `screenName`, `name`, `description`, counts, `verified` | `userId`, image URLs, `success` | STALE: camelCase keys, so `username ""`, followers `null` | 0.5K → ~0.35K |
| `get_twitter_user` (search/timeline) | `id`, `text`, `user`, `user_followers`, `created_at`, `likes`, `retweets`, `replies`, `views`, `hashtags` | All (untrusted) | `id`, `text`, `user`, `user_followers`, `created_at`, `likes`, `retweets` | `replies`, `views`, `hashtags` (in the text) | OK | 11.2K (20 rows) → ~9K |
| `get_twitter_tweet_by_id` | `id`, `text`, `createdAt`, counts, `userIdStr`, `conversationId`, `media[]`, `mentions[]`, `language` | All (untrusted) | `id`, `text`, `createdAt`, `likes`/`retweets`/`quotes`/`replies`, author | `media.*` URLs, `mentions.*`, `conversationId`, `language` | `user null` | 1.0K → ~0.5K |
| `twitter_websearch` | tweet rows as above or link hits | All (untrusted) | as above | as above | OK | 5.0K (10 rows) → ~4K |
| `websearch` | `{query, summary, findings, conflicts, open_questions, items[title, url, content, source, score, published_date]}` | All (untrusted) | `items[]` only | `summary`, `findings`, `conflicts`, `open_questions` (always empty), `score` | OK | 3.8K (5 items) → ~3.5K |

### 4.4 Memory (in-process)

| Tool | Fields returned | Agent sees | Needed | Notes |
|------|-----------------|------------|--------|-------|
| `search_memory_graph` / `load_memory_graph` | `graph_id`, `priority`, `label`, `source`, `query`, `depth`, `block`, `node_count`, `edge_count` | All 9, but `block` (≤6,000 chars) is the content. The structured hit list rides outside `data` (`memory_search`), for the trace UI only | `block`, `node_count`, `edge_count`, `graph_id` when several graphs are bound | The one tool whose raw and model-facing copies are already separated |

### 4.5 Illustrative wake

| Call | Count | Raw chars | Target chars |
|------|-------|-----------|--------------|
| `find_markets` (25 rows) | 2 | 240,092 | ~36,000 |
| `get_market_snapshot` | 3 | 17,535 | ~13,800 |
| `get_smart_money_context` | 2 | 49,668 | ~6,000 |
| `get_event_bundle` (defaults) | 1 | 97,391 | ~14,000 |
| `websearch` (defaults) | 2 | 7,594 | ~7,000 |
| `search_news_advanced` (defaults) | 1 | 8,425 | ~5,500 |
| **Total** | 11 | **~420,700 (~105K tok)** | **~82,300 (~21K tok)** |

`WINDOW_CHAR_BUDGET` is 190,000 and counts only the current and previous pass inline. JSON `indent=2` is only ~5 % of the overhead (26,344 compact vs 27,846 indented for 5 rows), so minifying alone would not help.

---

## 5. Server-only tools (not in any agent catalog)

Reached only through a capability token minted outside `tool_catalog`, or by the control plane.

| Tool | Live result | Note |
|------|-------------|------|
| `get_market_snapshots` | OK, 5.7K | Settlement bulk read |
| `cp_market_detail`, `cp_markets_keyset`, `cp_market_charts`, `cp_market_context` | OK, 5K–13K | Same noisy market row (`cp_markets_keyset`: 3 rows = 13K) |
| `cp_wallet_leaderboard`, `cp_cohort_stats`, `cp_wallet_detail` | OK | `cp_wallet_detail` has the same `recent_activity == recent_redeems` duplicate |
| `cp_wallets_filter` | **422 on every call** | Finding 10 |
| `cp_wallet_cluster` | 503 "Wallet cluster computation is disabled; this endpoint is deprecated" | Upstream removed it; `get_wallet_overview(include_cluster)` still advertises it |
| `cp_wallet_positions` | 429 for a 19,377-position wallet | Probe artifact (a whale); upstream asks for a `condition_id` filter |
| `cp_smart_money_feed`, `cp_similar_wallets` | Upstream timeouts (8 s) | Not reproduced under load; not investigated further |

---

## 6. Performance beyond size

| Item | Measurement | Implication |
|------|-------------|-------------|
| Latency vs deadline band | `get_market_snapshot` 3.45 s vs `standard` 3 s; `get_wallet_overview` 8.1 s / 12.3 s vs `fast` 2 s (whale wallet); `scan_smart_activity` 8.1 s vs `heavy` 7 s server deadline; `get_twitter_user` search 1.5–2.2 s vs `fast` 2 s | These can time out through MCP. Numbers are in-process from one laptop, so treat as indicative; the whale wallet is the worst case |
| Raw payload copied twice | `full_text` is held for the wake **and** copied into `tool_trail` → run payload | The comment on `EVIDENCE_ITEM_CHAR_CAP` in `state.py` says this is what made per-wake memory hard to size. Projecting the model copy and keeping raw only as a hash or on demand shrinks both |
| Untrusted wrapping | Only 6 tools are wrapped (`search_news_advanced`, `websearch`, `twitter_websearch`, `get_twitter_user`, `get_twitter_tweet_by_id`, `get_news_by_signal`) | `get_company_report_text` (SEC text, transcripts, third-party research), and market `description` / `resolution_criteria` (written by market creators) are third-party text with `neutralize_markup` only. The injection test shows the markup stays inert; the model is still not told to treat the claims as reported |
| Error text | `find_markets(bogus_param=1)` → `"find_markets() got an unexpected keyword argument…"`; `limit="lots"` → `"invalid literal for int()…"` | Python exception text reaches the model. `call_vendor_tool` (control-plane path) tags `invalid_input`, which `executor.PERMANENT_FAILURE_CODES` treats as permanent; `call_unified_tool` (the MCP server's path) attaches no code. The two dispatchers disagree |

---

## 7. Recommendations (in order)

> The order of work below and in §9 is superseded by [TOOL_HARNESS_PLAN.md](TOOL_HARNESS_PLAN.md) (shared normalization, projection and status layer first). The findings and recommendations themselves still stand.

**Correctness first**

1. **Sanitize at the model boundary, not at ingest.** Add one projection table `tool → allowlisted fields` and apply it in `EvidenceItem.render` / `_ingest`, keeping raw rows for `_collect_markets`, `decision._fill_metrics` and the vetoes. Those read `conditionId`, `slug`, `question`, `venue`, `payoff_kind`, `tradeable`, `endDate`, `status`, `closed`, `outcomePrices` and the ask fields `executable_yes_price` uses, so those must stay in the raw copy. Delete the dead `render_observations_for_llm` or make it the renderer.
2. **Fix `get_smart_money_context` compaction and register wallets from raw rows** (`user`, `entries`). This unblocks the holder → `get_wallet_overview` pivot.
3. **Stop injecting a `query` into `search_news_advanced`**; leave the three documented modes reachable.
4. **`scan_smart_activity`**: when every leaderboard page fails, return `error`/`partial`, not `complete`; echo the window actually served.
5. **`get_wallet_overview`**: report `status: partial` when `partial_errors` is non-empty; never emit `wallet_cluster: {member_count: 0}` when the cluster was unavailable (or hide `include_cluster`).
6. **`cp_wallets_filter`**: send `market_logic` lowercase (`client.py:1872`).

**Context and speed**

7. Lower default row counts (`find_markets` ~10–15, `get_event_bundle` 3 × 8, on-chain `limit` ≤25, `get_company_info` ≤30 filings) and clamp the company and on-chain params named in §3.
8. Never inline `get_news_sources` (54.7K) or the raw `list_news_types`; hand over the compact code list.
9. Remove the literal duplicates (`recent_redeems`, `top_holders.entries`, `company.*candidates`) at the vendor layer, since they are wasted regardless of projection.
10. Drop `description` / `eventText` from discovery rows; keep `resolution_criteria` on `get_market_snapshot`.

**Input hardening**

11. Validate every tool's arguments against the manifest in `prepare_arguments`: drop unknown keys, coerce types, check enums and id formats. Replace raw Python error text with a bounded message and a `code`, and make `call_unified_tool` and `call_vendor_tool` agree.
12. Add `find_equivalent_markets` (and the address-taking crypto tools) to grounding; hide `auto_collect`, `force_collect`, `collect_max_rows`, `filing_search_limit`.

**Keep it from drifting**

13. Promote recorded live payloads to `tests/contract/` fixtures, one per tool, and assert that each projection keeps its required fields non-blank. Findings 7 and 8 exist because the builders were written against shapes the providers later changed, and nothing compared them to a real response. The probe outputs from this audit are the starting set.

---

## 8. How this was measured

- Live calls: all 34 tool/mode combinations with small limits, then 12 more at default arguments for sizes, plus 13 bad-argument probes. `websearch` first failed only because `exa_py` was not installed in the local Python; it was re-run with the package installed in a temporary directory and succeeded.
- Field survival: a raw leaf counts as carried if its value (first 30 chars) or its key appears in `salient`. Renames (`outcomePrices` → `outcome_probabilities`, `volume24hr` → `volume_1d`) therefore count as dropped, so treat the per-path counts as approximate; the model-visible claim (finding 1) does not rely on them.
- Duplicates: MD5 over every sub-object ≥150 chars within one payload.
- Targets are estimates, not a prototype.

---

## 9. Polymarket-only scope: revised plan

The full inventory of files to change (trading, treasury, wallets, database, frontend, config, tests) is in `POLYMARKET_ONLY_REMOVAL.md` (deleted; see git history); this section covers the tool surface only.

**Drops out entirely** (do not spend effort on these):

| Item | Where it appears above |
|------|------------------------|
| `find_equivalent_markets` (its whole purpose is cross-venue comparison) | §3.1 and §4.1 rows; recommendation 12 (add to grounding). Remove it from the catalog, from `ON_DEMAND_BY_TARGET["market"]` and from the Brainstorm registry |
| `find_markets.venues`; the venue-id format check for `get_market_snapshot` (`hyperliquid:<n>`, `jupiter:<code>`, `limitless:<slug>`) | §3.1 |
| Venue scoping: `scope_tool_args`, "Polymarket-only tools refused for non-Polymarket agents", `VENUE_REFUSAL_CODE` handling in `executor.py` | §2 "Venue scope" row |
| Empty-search breaker: `venue_hints`, `EMPTY_SEARCH_LIMIT`, `closed_search_venues`, `SKIP_VENUE_SEARCH_CLOSED`, `search_venue_key` | It only closes venue sets whose every venue sent a hint, and Polymarket never does (`executor._track_search_outcome` docstring), so it is dead code once other venues go |
| Venue wording in the catalog | `find_markets` description and its `query`/`venues` parameters, "offered only to agents that trade Polymarket" in `get_smart_money_context` and `scan_smart_activity`, and three other rows that mention venues (`get_market_snapshot`, `get_news_by_signal`; to be checked) |

**Unchanged:** findings 1–4 and 6–10, everything for news, X, companies, on-chain and web tools, the memory tools, and the input-hardening and projection recommendations. Finding 5 becomes "9 of the 19 remaining vendor tools".

**New or simplified because of the scope change**

1. **Constant fields are pure noise.** On Polymarket rows `venue` ("polymarket"), `platform` ("Polymarket"), `payoff_kind` ("binary"), `settlement_source` ("polymarket"), `source` and `min_order_usd` (1.0) never vary in the sample, `tradeable` was always true, and `market_ref` is a copy of `conditionId` (84 chars). That is ~200 chars per row, ~4.7K at the default 25 rows. Add them to "safe to drop" for `find_markets`, `get_market_snapshot` and `get_event_bundle`, keeping `tradeable` only when false. The vetoes default safely when they are absent (`vetoes.py`: `market.get("venue") or VENUE_POLYMARKET`, `market.get("payoff_kind") or PAYOFF_BINARY`).
2. **The field-name mismatch has one clean fix.** The catalog and doctrine say `liquidity_usd`, `volume_1d`, `resolution_criteria`, `open_interest_usd`; Polymarket rows carry `liquidity`, `volume24hr` (and `volume_1d` only inside `rollingMetrics`), `description`, `openInterest`. The other venues' cards were the only rows that carried the catalog's names, so with them gone nothing matches. Either add the four names as aliases where the Predexon row is normalised (the vetoes keep reading the raw names), or rewrite the catalog and doctrine to the raw names. The doctrine quotes these names 18 times, so aliasing is the smaller change.
3. **The catalog gets smaller.** Measured: the `venues` parameter is 1,274 chars (37 % of the 3.4K `find_markets` row, the heaviest row) and `find_equivalent_markets` is 1,358 chars, together ~2.6K chars (~11 % of the 23K catalog) before the venue wording inside `query`, `description` and the other rows is cut.

**Revised order of work**

1. Fix the `news` source-case bug and the `cp_wallets_filter` casing bug.
2. Promote soft failures (`invalid_input`, `section_not_found`, `entity_not_found`, `no_known_institutional_addresses`) to real envelope failures.
3. Project the model-facing payload per tool; include the constant-field drops above and the duplicate removals (`recent_redeems`, `top_holders.entries`, `company.*candidates`).
4. Remove the venue surface (list above) and normalise the four field names.
5. Fix `get_smart_money_context` compaction so holder wallets ground; stop injecting a `query` into `search_news_advanced`; fix `scan_smart_activity`'s silent-empty fallback and `get_wallet_overview`'s fake-empty cluster.
6. Lower heavy defaults (`find_markets`, `get_event_bundle`, `get_company_info`, on-chain `limit`).
7. Schema-validate all inputs from one structured definition; add the recorded-fixture contract tests.
