# Can an agent fill tool inputs from the catalog? A measured test

Date: 2026-11-20 · Companion to [TOOL_IO_AUDIT.md](TOOL_IO_AUDIT.md).

> **Scope update (2026-11-20): the product is Polymarket-only.** The figures in §1 to §7 include six scenarios about other venues (D4, H11, Y6, Z4, Z6, Z7). [§9](#9-polymarket-only-scope-restated-results-and-plan) restates the results without them; the conclusions about the catalog hold, and one conclusion about the planner doctrine changes.

## 1. Answer

**For the shape of a call, yes. For the values, no.** Fresh agents given only the application's catalog (`agent_tool_catalog`) never used a wrong parameter name, never omitted a required field and never sent a malformed call: 0 unknown or hidden parameters and 0 argument errors across **320 executed calls** (the only 6 failed executions were upstream 6551 timeouts). The planner doctrine on top of the catalog added almost nothing for argument filling.

What the catalog does not tell an agent is **which values work and what a result means**. Those gaps caused every real failure in the test. Adding about 11 % more catalog text for them raised a held-out set from **3/10 to 9/10 (Haiku) and 10/10 (Sonnet)** with no real regressions elsewhere.

## 2. What was compared

"Skills" is ambiguous here. No existing skill covers these tools (the repo's skills are Zep, Blaxel and codegraph), so the comparison uses the application's own equivalent.

| Condition | What the agent saw |
|-----------|--------------------|
| **A. Catalog only** | The exact text `agent_tool_catalog()` renders for the 20 agent tools (calling-convention preamble, one row per tool, on-demand note), plus a task wrapper |
| **B. Catalog + application doctrine** | A, plus `PLANNER_SYSTEM` (the production planner's tool-use guidance: query shape, discovery order, grounding, on-demand, X two-step, websearch batching) |
| **C. Improved catalog** | A with text-only edits (§5), rendered by the same function |

Method: each run is a fresh subagent with no repository knowledge, no skills and exactly two tool uses (read one prompt file, write one answer file; every run's tool-use count was checked). Models: Haiku (closer to the app's cheaper models) and Sonnet. Every proposed call was then **executed live** against the real tools and scored against a fixed rubric for correct arguments **and** for a usable result (an empty result or a soft error inside `data` counts as a miss).

| Set | Size | Purpose |
|-----|------|---------|
| D + H | 12 + 12 | Straightforward gaps across all 20 tools |
| Y + Z | 7 + 7 | Hard: value vocabularies, modes, dates, venue traps |
| N | 10 | Held out: written after the diagnosis, same gap classes with new values; used only for A vs C |

## 3. Results

| Comparison | Haiku | Sonnet |
|------------|-------|--------|
| D+H, semantic, A (H1 excluded: my rubric was defective, see §7) | 20/23 | 23/23 |
| D+H, semantic, B | 22/23 | 23/23 |
| Y+Z, semantic, A | 12/14 | 12/14 |
| Y+Z, semantic, B | 12/14 | 12/14 |
| **N (held out), A** | **3/10** | **3/10** |
| **N (held out), C** | **9/10** | **10/10** |
| D+H+Y+Z regression, 35 scenarios, A → C | 30 → 35 | 33 → 34 |

Reading it:
- **A vs B:** the doctrine fixed one wrong tool choice (Haiku used `find_markets` instead of `find_equivalent_markets`) and nothing else. On the hard set the two are identical, failing the same two scenarios.
- **A vs C:** the gain is concentrated where the catalog was silent (table in §4). Where it already said enough, nothing changed.
- The one Sonnet shortfall under C (D1) is a deliberate behaviour change, discussed in §6.

## 4. Gaps the test exposed

Each is verified against the live tools, not inferred.

| Gap | Evidence | Catalog fix | Code fix needed |
|-----|----------|-------------|-----------------|
| **News engines are undescribed.** Listing and market-alert items exist only behind `engine_types`, but the catalog never says the engines exist or what they hold. | Y5 and Z1 each failed in **all 4** A/B runs (8/8 scenario-runs): agents used a plain query ("Upbit Bithumb listing") which returned nothing; `engine_types={"listing":["upbit"]}` and `{"market":["funding_rate"]}` return rows | Name the four engines and example sources in the `search_news_advanced` description | none |
| **News `news`-engine source filters always return 0 rows.** | Raw API: `{"news":["Coindesk"]}` → 3 rows, `{"news":["coindesk"]}` → 0; likewise `Bloomberg`/`Reuters`. `opennews._engine_types_dict` lowercases every code (lines 394–415) and the catalog says "lowercased for you". `listing` codes are natively lowercase, so they work | Temporary: tell agents to filter by each result's `source` | **Yes.** Preserve case and match case-insensitively against `list_news_types`; then delete the stopgap and the "lowercased" claim |
| **`get_crypto_holdings(institution=…)` never resolves.** | All 15 names tried (BlackRock, Coinbase, Binance, Strategy, Grayscale, Fidelity, …) → `status: no_known_institutional_addresses`, 0 rows, under `success: true`. 4/4 runs on D10 and 2/2 on N7 (A) sent it | Say it works only for a small curated registry; prefer `address` | Publish the registry or return the supported names |
| **`chain` accepts only some values, silently.** | `ethereum`, `optimism` ok; `base`, `gnosis` valid but may be empty; `arbitrum`, `polygon`, `bsc`, `avalanche`, `op`, `eth` → `status: invalid_input` under `success: true`. N6 (A) failed 2/2 | List the accepted values | Return `success: false` for `invalid_input` |
| **Holdings-change windows are snapshot-based.** | `get_crypto_holding_changes(address, start_date=<last 7 days>)` → `entity_not_found` although the address exists; with no dates or an older start it returns rows. Newest stored snapshot is `captured_at 2026-07-21`. D11, H8 and N3 (A) failed in every run | Explain the semantics; advise omitting dates for "recent" | Rename the status (`no_snapshot_pair_in_window`) |
| **`section_key` has no vocabulary.** | `1A`, `item_1a`, `risk_factors`, `item_7`, `mda` all → `section_not_found` (success: true, 0 text); `part_i_item_1a` and `text_search="risk factors"` work | Say keys come from `sections[].section_key`; use `text_search` otherwise | none |
| **Row-cost is invisible.** | Agents chose `find_markets limit` 50 (Sonnet, 4/4) or 25 (Haiku, 5/5); 50 rows ≈ 253K chars (~63K tokens). `get_company_info` at defaults ≈ 229K chars; agents never set `filing_limit` (N9 A: 2/2) | State the per-row cost; give the defaults' size | Lower the defaults |
| **Success hides failure.** Soft errors ride inside `data.status` while the envelope says `success: true`. | `invalid_input`, `section_not_found`, `entity_not_found`, `no_known_institutional_addresses` all observed | Preamble rule: read `data.status` | **Yes.** Promote these to the envelope's `status`/`success` |

Not caught by this test but confirmed in the earlier audit: the harness injects a wake-derived `query` into `search_news_advanced` calls that do not use one.

## 5. Proposed catalog text (what condition C changed)

Text-only edits to `unified_mcp/manifest.py` rows and the preamble; the full rendered text is 25,670 chars vs 23,038 (+11.4 %).

**Preamble** (append to the calling-convention list):
```
- A call can succeed (success: true) and still not have done what you asked. When a result
  carries a `status` other than complete/ok (for example invalid_input, section_not_found,
  entity_not_found, no_known_institutional_addresses, no_holdings), read its `note`/`message`
  and change the arguments; repeating the call returns the same answer.
- Every row you request is paid for out of your context window: a find_markets row is about
  5,000 characters (~1,200 tokens) and get_company_info at its defaults about 230,000
  characters. Ask for what you will read.
```

| Tool | Edit |
|------|------|
| `find_markets` `limit` | "…Each row costs ~1,200 tokens of context (50 rows ≈ 60K tokens). Use 10–25; go to 50 only for a deliberately wide opening sweep" (was "Stay high on an opening sweep") |
| `search_news_advanced` description | Append the engine overview: `news` (articles; Bloomberg, Reuters, Coindesk), `listing` (binance, upbit, bithumb, robinhood, …), `market` (price_change, funding_rate, funding_diff, liquidation, oi_change, smart_money), `meme`; listing/market items are NOT returned by a plain query, use `engine_types`; empty list = whole engine; **temporary** known-issue line for the `news` engine |
| `search_news_advanced` `engine_types` | Add the string form `"listing:upbit,bithumb;market:funding_rate"`; listing/market codes are lowercase |
| `get_crypto_holdings` description | `institution` works only for a small curated registry; BlackRock, Coinbase, Binance, Strategy, Grayscale, Fidelity return `no_known_institutional_addresses`; prefer `address`, find it first (e.g. websearch) |
| `get_crypto_holdings` `chain` / `limit` | Accepted: ethereum (default), optimism, base, gnosis; others → `invalid_input`; default `limit` returns ~100K chars, use 10–25 |
| `get_crypto_holding_changes` description | Changes are between stored snapshots; a window with fewer than two snapshots returns `entity_not_found`; omit dates for recent changes; newest snapshot may be months old (`captured_at`) |
| `get_company_report_text` `section_key` | Copy from a previous result's `sections[].section_key` (format `part_i_item_1a`); guessed keys → `section_not_found`; use `text_search` to reach a topic |
| `get_company_info` `filing_limit` / `fact_limit` | Default returns ~230K chars; pass 20 or less; `fact_limit` 0 unless financial facts are needed |

## 6. Decisions for the team

1. **Row-cost note vs breadth doctrine.** The planner doctrine asks for "40-50 distinct markets on the table". With the cost note, Sonnet chose `limit` 15 (vs 50) and Haiku 20–25 (vs 25), and one Sonnet run fell below the "wide sweep" bar (D1). Breadth now comes from more queries rather than larger ones. This is a product call; the information is factual either way. Raising the default would not change agents that already ask for 50.
2. **The temporary `news` known-issue line** exists only because the case bug is unfixed. Fix the code, then delete the line and the "lowercased for you" claim. Keeping both would teach agents a workaround for a bug that no longer exists.
3. **Two rubric items now encode behaviours the improved catalog intentionally changes** (D7 expects the broken `news` source filter; D10 expects an `institution` lookup). They were excluded from the adjusted regression figure above; C did the right thing in both.

## 7. Limits of this test

- The simulated planners are Claude Haiku and Sonnet, not the app's grok / gpt / DeepSeek models. One sample per cell; no variance estimate.
- The N set shares gap classes with the diagnosis, so it shows the added text is **read and used**, not that it generalises to unseen classes.
- Rubric defect: H1 asked for "as few calls as possible", so one `find_markets` was a defensible answer; it was excluded from the adjusted figures.
- Empty results are partly upstream flakiness (D12 returned empty once, then 10 rows). Only deterministic gaps are counted in §4.
- **Not tested:** error recovery (feeding an agent the failing result and asking it to fix the call), multi-step plans across passes, the in-process memory tools, and the app's grounding and on-demand gates (every tool was declared unlocked).

## 8. Recommended order

1. Fix the `news` case bug (`opennews._engine_types_dict`) and the `cp_wallets_filter` casing bug from the audit.
2. Make soft failures real failures: map `invalid_input`, `section_not_found`, `entity_not_found`, `no_known_institutional_addresses` to the envelope's `success`/`status`. This fixes the class, instead of documenting each instance.
3. Ship the catalog text in §5 (minus the news stopgap once step 1 lands).
4. Lower the heavy defaults (`find_markets`, `get_event_bundle`, `get_company_info`, on-chain `limit`).
5. Promote the scenario sets and live scorer to a repeatable eval (e.g. `tests/eval/`, opt-in like the existing live evals) so a catalog edit can be checked the way this one was.

---

## 9. Polymarket-only scope: restated results and plan

The files affected by removing the other venues (not only the catalog) are listed in `POLYMARKET_ONLY_REMOVAL.md` (deleted; see git history).

Dropped scenarios: D4, H11 (`find_equivalent_markets`), Y6, Z6, Z7 (non-Polymarket ids) and Z4 (`venues`), plus the defective H1. That leaves 31 of the 38 earlier scenarios; the 10 held-out N scenarios had no venue content and are unchanged.

| Semantic score, 31 scenarios | Haiku | Sonnet |
|------------------------------|-------|--------|
| A (catalog only) | 27/31 | 29/31 |
| B (catalog + doctrine) | 28/31 | 29/31 |
| C (improved catalog) | 29/31 | 28/31 |
| Same, also excluding D7 and D10 (rubrics that encode the broken news filter and the unsupported `institution` lookup), 29 scenarios: A → C | 25 → 29 | 27 → 28 |
| **N (held out, unchanged): A → C** | **3 → 9 /10** | **3 → 10 /10** |

What changes:
- **The doctrine finding is stronger.** B's only measurable benefit was the `find_equivalent_markets` choice in H11. Without venue scenarios, A and B differ only on a Haiku selection slip (D2, "most liquid"); on Sonnet they are identical, and B's outcome score is lower. The planner doctrine adds nothing for filling arguments.
- **The catalog conclusion holds.** The improved text still moves the held-out set from 3/10 to 9–10/10, and its edits contain nothing venue-specific.
- **The plan shrinks.** Without `find_equivalent_markets` and the `venues` parameter there are 19 agent tools, and the catalog sheds ~2.6K chars before venue wording elsewhere is trimmed (see [TOOL_IO_AUDIT.md §9](TOOL_IO_AUDIT.md)).
- **Decision 1 (row-cost note vs breadth) is unchanged.** It never depended on venues.

Revised order: fix the `news` case bug; promote soft failures to real failures; ship the §5 text (minus the news stopgap once fixed); remove the venue surface and normalise the four field names (`liquidity_usd`, `volume_1d`, `resolution_criteria`, `open_interest_usd`) so catalog, doctrine and payload agree; lower the heavy defaults; then build the repeatable eval.
