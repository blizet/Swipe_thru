# CP Pricing Structure (Rate Card v5 — proposed)

Anchor: **1 CP = $0.005** (200 CP per $1) · ledger unit = millicp (1 CP = 1,000 millicp) ·
minimum top-up **$5 = 1,000 CP** · agent floor **10 CP** (below it, new agent work stops; the low-balance warning starts here).
Rates = observed provider cost × 2 margin. Source: `app/billing/rates.py`.

## LLM calls — billed per token, per model (CP per 1M tokens)

| Model | Input | Cached input | Output |
| --- | --- | --- | --- |
| gpt-5.6-terra | 800 | 80 | 4,800 |
| gpt-5.6-luna | 80 | 8 | 6,400 * |
| gpt-5-mini | 100 | 10 | 3,600 * |
| DeepSeek-V4-Pro (Foundry) | 2,000 | — | 6,000 |
| DeepSeek V4.1 Flash (native) | 120 | 5 | 480 |
| qwen38-27b | 400 (blended) | — | — |

\* Output rate includes hidden reasoning tokens (calibrated on observed cost, not reported
`completion_tokens`). No flat per-wake fee — every call settles at its own model rate.

## Tool calls — CP per call

| Tool | CP |
| --- | --- |
| Predexon find_markets / get_market_snapshot / get_event_bundle | **free** (no MCP compute either) |
| Predexon get_smart_money_context / get_wallet_overview / scan_smart_activity | 0.25 |
| Exa websearch | 2 + 0.2 per extra 10 results (cap 10) |
| 6551 news_search / twitter_search / user_tweets / quote_tweets (per 20 items) | 0.5 |
| 6551 user_info / tweet_by_id / follower_events / deleted_tweets / retweets / kol_followers | 0.5 |
| 6551 strategy_list / strategy_hits | 0.5 |
| 6551 company_search / politician_stock_activity / institution_managers | 1.5 |
| 6551 institution_stock_holdings / agent_chat | 2 |
| 6551 websearch / twitter_watch_add | 4 |
| 6551 company_info | 4 + 0.5 per 1K chars |
| 6551 crypto_holdings / key_market_events | 4 + per-item ×2 |
| 6551 crypto_holding_changes | 12 + per-item ×2 |
| 6551 company_report_text | 40 + 8 per 1K chars |
| Zep search_memory_graph | 0.5 |
| Zep memory write (episode ingest) | 1 per episode |
| MCP function compute | pass-through ($0.000007/GiB-s × 2 GB × active time) |

## Surfaces & compute

| Event | CP |
| --- | --- |
| Brainstorm turn (incl. streaming + its tool calls) | tokens at model rate, 5 CP reserve/turn |
| Shape mode | **free** |
| Agent mode | tokens (settled per run from `llm_call_trail`) + tools + sandbox + events |
| Agent wake dispatch | 0 (covered by sandbox active time) |
| Sandbox active time (2 GB base) | ~20.7 CP/hr floor (1.25× Blaxel cost), thread ladder above 15 threads |
| **Pooled thread (slot-second)** | **2.76 CP/hr per held thread** — see below |
| Sandbox standby | 0 |

### Pooled compute

A dedicated VM bills the whole node to one customer even when one of its six
threads is busy. A pooled account is billed for the threads it actually holds,
for the seconds it holds them:

```
usd_per_pool_slot_second = tier_usd_per_second(2048) / base_wake_slots()
                         = 0.0000230 / 6
```

so one slot-hour is **2,760 millicp (2.76 CP)**, exactly one sixth of the
16,560 millicp a 6-thread node-hour costs. That ratio is the pooling dividend,
and `test_a_slot_second_is_exactly_one_sixth_of_a_base_node_second` fails if it
ever drifts.

Two deliberate choices:

- The divisor is the **documented base tier ratio**, not
  `SANDBOX_POOL_SLOTS_PER_SANDBOX`. Pool density is an ops decision still being
  measured; wiring the customer's price to it would reprice every account the
  day someone tunes it, and would turn denser packing into a discount instead of
  margin.
- `charge_sandbox_interval` does **not** run for a pooled account. That meter
  bills a whole node's active wall time to its one owner; on a shared node it
  would charge every tenant for everyone else's seconds. Both the worker and the
  control plane refuse it.

Billing happens once per lease, on release. Slots are released three ways — the
worker's callback, the dispatcher's `finally`, and the lease reaper — and the
idempotency key `pool-slot:{pool}:{slot}:{event}:{sequence}` is what makes that
safe: only the first release of a given lease posts.
| Incoming NewsLiquid event | 0.5 |
| Voice | 2 CP/minute of speech (voiced input audio, not connected time), plus the voice model's tokens at the chat token rate |

## Top-ups

| Pack | CP | Bonus |
| --- | --- | --- |
| $5 | 1,000 | — (minimum) |
| $20 | 4,200 | +5% |
| $50 | 11,000 | +10% |
| Guest allowance | 5 | no account; per browser, per network + browser for 30 days, 25 CP a day per network, 2,000 CP a day across all guests |
| Sign-in grant | 100 | one-time, on first sign-in |
| Agent access grant | 1,000 | one-time, when an agent access request is approved |
