# Testing

What deserves a test in this repo, when to write it, and what the suite deliberately
does not do. The normative rules — the ones you must follow — are in
[`AGENTS.md`](../AGENTS.md). This file is the reasoning behind them.

## Why this exists

Tests here were written opportunistically, and the record shows it:

| Signal | Number |
| --- | --- |
| Distinct test files ever created | 99 |
| Surviving today | 33 |
| Added, then deleted | 64 |
| Removed by one commit, `ccd1f89` (a *calibration feature*) | 57 files, −14,731 lines |
| Test count then → now | 1,433 → 870 |
| Files written, deleted, then written again from scratch | 5 |

The sprawl signature was six `tests/test_live_trading_*.py` files covering one feature
area — 1,404 lines, two authors, two commits, one of them 47 lines long. It exists
because each author split by source module instead of by fixture stack, and because
nothing told them a file already existed next door.

Then the correction, which matters more than the numbers: **the surviving tests are
good.** Zero `print()` calls, zero `__main__` blocks, every external boundary faked,
every URL and secret fake. Measured with `socket.connect` raising on any non-loopback
address: **425 passed in 2.03 s** (measured at 425 tests; the suite is now 847 and
that socket-blocked run has not been repeated). Hermeticity is not an aspiration
here. It is the
current state, and the job of this document is to stop it regressing.

The problem was never test quality. It was churn — files appearing, duplicating, and
vanishing without anyone deciding they should.

## The tiers

A tier is defined by what a test may **touch**. Not by how important the code is.

That choice is load-bearing. Importance and technique are different axes, so a
money-critical pure function like `kelly_stake` is simultaneously "the most important
thing in the repo" and "a function you call with four floats." Under an
importance-based taxonomy it belongs to two tiers, and an agent has to pick — which
means arguing, which means freelancing. Capability is greppable; importance is a
judgement call.

| Tier | Lives in | May import | In the gate |
| --- | --- | --- | --- |
| **0** Invariants | `tests/unit/domain/` | The module under test, stdlib, `Decimal` | yes |
| **1** Units | `tests/unit/<subject>/` | The module under test + its package constants | yes |
| **2** Contracts | `tests/contract/` | Manifests, route tables, schemas; `TestClient` for shape only | yes |
| **3** Control flow | `tests/unit/<subject>/` | Scripted fakes, `asyncio`, `monkeypatch.setenv` | yes |
| **M** Module | `tests/integration/<service>/` | One whole service, real end to end; only its edges faked | yes, except `live` |
| **4** Probes | `tests/integration/` | Anything | **no** |

Because tiers 0–3 are hermetic by construction, the gate is a single path selector
rather than a marker expression. That difference is worth stating plainly: a marker
selector like `-m 'not slow'` is a **denylist** whose correctness depends on every
future author remembering a decorator, and a missing decorator is an *absence* — it
does not appear in a diff. A misfiled file is a path in the diff header. Reviewers see
paths.

Tier M is one deployable service exercised whole: a request goes in at the service's
real entry point and every module between there and the service's edges runs for real.
Only the edges are fakes (the model, the agent tools, Zep, the control plane), so an
assertion is about what the service accepts and emits, not about one function.
Each service gets its own folder, starting with `tests/integration/orchestrator_agent/`.
`tests/integration/order_flow/` is the one folder for a flow that crosses services: a live wake's
decision through the control plane's gates to a Privy-signed order body, with only Privy's and
Polymarket's HTTP APIs and the database faked.
These tests are hermetic and gated; the folder's conftest puts the socket ban back that
`tests/integration/` otherwise lifts. A test there marked `live` (always with
`optional`) runs the real model on the same frozen inputs: opt-in with
`CONDUENCE_LIVE_EVAL=1`, never in the gate, and it asserts only hard invariants while
recording judgement as pass rates.

Tier 4 has a home because probes are legitimate; they just aren't tests. Anything that
needs a real credential, a real endpoint, or real money lives in `tests/integration/`,
which CI never runs and where the socket ban is lifted. It is the only place it is.

## Tier 0: the mandatory path list

These eleven paths carry money, identity, or both. Touch one, ship a Tier-0 test in the
same commit — not a follow-up.

| Path | The invariant to pin |
| --- | --- |
| `services/orchestrator-worker/src/orchestrator/agent/scoring.py` | `kelly_stake` returns `None` at a bound and `0.0` for a real-but-thin edge; `calibration_sigma(1.0) == 0.015`, so confidence 1.0 cannot buy point-estimate Kelly |
| `services/orchestrator-worker/src/orchestrator/loop/shortlist.py` | `is_dead` removes a closed market, a book under $2,000 and a day under $1,000 of flow — and an ABSENT volume field demotes rather than removes; a held market is never dead; nothing is removed from `state.markets.rows` |
| `services/orchestrator-worker/src/orchestrator/loop/decision.py` | `clamp_stake` is `min(kelly, hard_cap, cash)`; a missing probability pair yields ceiling `0.0` reasoned `kelly`, never `hard_cap`; `size_entries` spends one shared pot so N entries cannot collectively overdraw |
| `app/trading/simulation.py` | `simulate_pnl` share arithmetic and the NO-side floor asymmetry (below) |
| `app/trading/pricing.py` | `outcome_price` ∘ `yes_price_from_outcome` is identity on both sides; BUY rounds down and SELL rounds up; a band violation raises |
| `app/trading/live.py` | Every YES↔outcome crossing; an ack with `filled_size == 0` books **no** inventory; a fill with no price stays `STATUS_CLOSING` rather than booking a phantom |
| `services/orchestrator-worker/src/orchestrator/agent/bankroll.py` | `from_positions` and `from_snapshot` agree on the same rows; `available_usd` floors at 0; `release()` then `spend()` is idempotent under replay |
| `app/agents/settlement.py`, `app/trading/settlement.py` | A resolved market redeems rather than sells; a failed redeem leaves the position open **and flagged**, never closed at a guessed price |
| `app/agents/settlement.py` | `round_trip_cost_bps(policy=None)` is `100`, not `0` — a policy-less agent must not trade frictionless |
| `app/trading/config.py`, `packages/contracts/src/contracts/security/capability_tokens.py` | A token minted for agent A raises when verified against agent B; a flipped signature byte raises; `assert_live_armed` needs both flags; `session_shard_count` clamps to `[1, 32]`; `order_intent_ttl_s` clamps to `[5, 3600]`; `execution_intent_entry_max_age_s` clamps to `[30, 86400]` and a garbage value is `900`, never off |
| `app/trading/allocation.py` | An in-flight hold blocks a stake the balance would otherwise cover; a paper agent's open position is not exposure; `read_exposure` costs one position query for a whole fleet |
| `app/billing/service.py`, `app/billing/rates.py`, `app/billing/cp_wallet.py` | Sign-in grant is **100_000** millicp once; agent access approval grants **1_000_000** millicp once; a verified $5 top-up is **1_000_000** millicp; a verified $8 top-up is **1_600_000** millicp; a duplicate, below-min, or foreign-currency webhook is a **no-op**; the 10 CP floor pauses only this user's Active agents, and does so with `CP_BILLING_ENFORCED` **unset**; `available_millicp` never goes below **0** — a debit posts its true cost and writes off the rest; new work is refused at the floor (`can_spend`), never merely at zero; unknown Stripe events never pause |
| `blaxel/trigger-ingestion/src/dispatcher.py` | `stable_event_id` is stable across process restarts and differs on `provider_strategy_id`; `agent_delivery_event_id` differs per agent |

## Two invariants worth reading

These are the two best arguments for why Tier 0 exists, and both are real.

**Sizing bets the lower bound, not the estimate.**

```python
kelly_stake(estimated_prob=0.94, market_implied_prob=0.90,
            confidence=1.0, bankroll=10_000)          # → 625.00
```

Point-estimate Kelly wants `1000.00` here. The entire difference is
`CALIBRATION_SIGMA_FLOOR = 0.015` — Kelly bets `p - sigma`, and the floor means even
perfect stated confidence cannot reach the point estimate. At `confidence=0.6` the same
call returns `0.0`: a four-point edge does not survive an eight-point uncertainty band.
Three numbers document the sigma floor, the entry condition, and the `0.0`-versus-`None`
distinction at once.

**The NO-side floor mints money at the boundary.** *Current behavior, pinned as a
literal, and known to be wrong.*

```python
simulate_pnl(side="no", entry_price=0.995, exit_price=0.99, stake_usd=100)  # → (0.0, 0.0)
simulate_pnl(side="no", entry_price=1.0,   exit_price=0.5,  stake_usd=100)  # → (4900.0, 4900.0)
```

The guard inspects the raw YES price, but the NO branch then floors `1 - entry_price` at
`0.01`. The first case swallows a genuine +100% move and reports flat. The second is
worse: a YES price of exactly `1.0` means the NO token is worthless, yet `entry_price > 0`
passes the guard and the floor mints 10,000 shares from a $100 stake. This feeds paper
P&L, scorecards, and calibration.

Both are pinned as literals with a comment marking them known-wrong, so a later `fix:`
commit changes one assertion instead of discovering the behavior. Pinning a bug is not
endorsing it — it is refusing to let it change silently.

## Tiers 1–3 by module

**The standing Tier-1 backlog.** All four are pure, consequential, and have no tests at
all today. They are the highest value-per-line available in this repo:

| Module | Lines | Why it matters |
| --- | --- | --- |
| `services/orchestrator-worker/src/orchestrator/loop/toolplan.py` | 292 | Deterministic repair of model output — `normalize_calls`, `resolve_id_prefixes`, `is_polluted_query`, `split_waves` |
| `app/chat/intent.py` | 631 | Pure regex. The routing spine of every chat interaction |
| `app/agents/temporal.py` | 350 | Duration parsing and validity windows the README calls "evaluated deterministically" |
| `app/persistence/rules.py` | 234 | Rule version-sort and scope-match precedence |

**Tier 2.** `tests/contract/test_tool_catalog.py` is the house exemplar — it asserts that
what the planner reads matches what actually executes. `test_api_contract.py` pins
`(method, path, auth-dependency-present)` for the inline routes; deliberately *not*
response shapes, so the file catches a route silently losing its auth dependency without
becoming a chore. `test_repo_conventions.py` asserts this document against the directory.

That last one is the load-bearing piece. `docs/ORCHESTRATOR.md` already observes that
**rules don't gate, they only persuade** — and a testing policy that only persuades is
what produced 99 files of which 35 survive.

**Tier 3.** `app/api/server.py` is Tier 2 **only**: 5,961 lines, 98 inline `@app.*`
decorators, no `APIRouter`. A behavior test there needs the whole app booted and the
whole database faked, which is how you get a test nobody can debug. Contract test until
the routes are split.

## The closed file list

`tests/` contains exactly the test filenames in the mapping table plus fixture-only
`conftest.py` files. A new test filename requires editing the table in the same commit, and
`tests/contract/test_repo_conventions.py` fails when the directory and the table
disagree. That is what turns a convention into a gate; everything else is decoration.

<!-- test-file-map:start -->
| Test file | Source modules | Tier |
| --- | --- | --- |
| `tests/contract/test_api_contract.py` | `app/api/server.py` | 2 |
| `tests/contract/test_shape_zep_metadata.py` | `app/chat/shape/agent.py`, `app/api/routers/chat.py`, `app/chat/voice/voice_agent.py` | 2 |
| `tests/contract/test_order_status_seam.py` | `app/trading/live.py`, `app/trading/service.py`, `app/trading/allocation.py` | 2 |
| `tests/contract/test_polymarket_signer_seam.py` | `app/trading/clients/polymarket_adapter.py`, `app/trading/signers.py` | 2 |
| `tests/contract/test_registry_schema_seam.py` | `supabase/migrations/`, `app/core/model_catalog.py`, `app/agents/store.py`, `app/fleet/route_store.py` | 2 |
| `tests/contract/test_repo_conventions.py` | `tests/`, `docs/TESTING.md`, `.agents/ops/check_repo_hygiene.py` | 2 |
| `tests/contract/test_service_isolation.py` | `blaxel/*/Dockerfile`, `blaxel/*/blaxel.toml`, `.agents/ops/filter_blaxel_env.py` | 2 |
| `tests/contract/test_tool_catalog.py` | `app/unified_mcp/manifest.py`, `app/unified_mcp/client.py`, `blaxel/unified-mcp/src/main.py`, `blaxel/unified-mcp/src/registry.py` | 2 |
| `tests/integration/orchestrator_agent/test_agent_wake.py` | `services/orchestrator-worker/src/` (the whole wake, from `/wake`) | M |
| `tests/integration/orchestrator_agent/test_input_sanitization.py` | `services/orchestrator-worker/src/worker.py`, `services/orchestrator-worker/src/orchestrator/runtime/{wake_facts,pipeline}.py`, `services/orchestrator-worker/src/orchestrator/loop/toolplan.py` | M |
| `tests/integration/orchestrator_agent/test_record_integrity.py` | `services/orchestrator-worker/src/worker.py`, `services/orchestrator-worker/src/orchestrator/loop/vetoes.py`, `services/orchestrator-worker/src/orchestrator/trading/intent_builder.py` | M |
| `tests/integration/test_zep_episode_metadata_probe.py` | `app/chat/shape/agent.py`, `services/orchestrator-worker/src/orchestrator/loop/memory.py` | 4 |
| `tests/integration/test_record_vs_positions.py` | `services/orchestrator-worker/src/orchestrator/trading/intent_builder.py`, `app/agents/settlement.py` | 4 |
| `tests/integration/orchestrator_agent/test_output_sanitization.py` | `services/orchestrator-worker/src/orchestrator/loop/{state,decision,vetoes}.py`, `services/orchestrator-worker/src/orchestrator/trading/intent_builder.py` | M |
| `tests/integration/orchestrator_agent/test_agent_eval.py` | `services/orchestrator-worker/src/orchestrator/loop/` (scenarios, graders; `live` runs the real model) | M |
| `tests/integration/orchestrator_agent/test_boundary_probe.py` | `services/orchestrator-worker/src/orchestrator/loop/{executor,vetoes,checks}.py` (scripted leak attempts and controls; records, never asserts, so a baseline checkout and a changed tree read the same) | M |
| `tests/integration/orchestrator_agent/test_toolchain.py` | `services/orchestrator-worker/pyproject.toml`, `services/orchestrator-worker/uv.lock`, `blaxel/orchestrator-worker/requirements.txt` | M |
| `tests/integration/order_flow/test_signed_order_flow.py` | `app/trading/{intent_processor,service,signers,allocation,config,sizing}.py`, `app/clients/privy.py`, `packages/contracts/src/contracts/runtime/orders.py`, `services/orchestrator-worker/src/orchestrator/trading/intent_builder.py` (a live wake's quote to a Privy-signed order body) | M |
| `tests/unit/api/test_auth_and_user_state.py` | `app/api/auth/supabase_auth.py`, `app/chat/user_state.py` | 1 |
| `tests/unit/api/test_gzip_middleware.py` | `app/api/deps.py` | 3 |
| `tests/unit/api/test_billing_service.py` | `app/billing/service.py`, `app/billing/rates.py`, `app/billing/cp_wallet.py`, `app/billing/meter.py` | 0 |
| `tests/unit/api/test_brainstorm.py` | `app/chat/brainstorm.py`, `app/chat/history_window.py`, `app/api/server.py` | 3 |
| `tests/unit/api/test_guest_budget.py` | `app/chat/guest_budget.py`, `app/chat/guest_access.py`, `app/billing/turn_usage.py`, `app/api/routers/chat.py` (guest routes), `supabase/migrations/20261124000001_guest_cp_budget.sql` (argument names) | 0 |
| `tests/unit/api/test_input_guardrail.py` | `app/chat/guardrails/input_guardrail.py`, `app/api/server.py` | 3 |
| `tests/unit/domain/test_bankroll.py` | `services/orchestrator-worker/src/orchestrator/agent/bankroll.py` | 0 |
| `tests/unit/domain/test_calibration.py` | `app/agents/analytics/calibration.py` | 1 |
| `tests/unit/domain/test_chat_mode.py` | `app/chat/mode.py` | 1 |
| `tests/unit/domain/test_churn.py` | `app/agents/analytics/churn.py` | 1 |
| `tests/unit/domain/test_decision.py` | `services/orchestrator-worker/src/orchestrator/loop/decision.py`, `services/orchestrator-worker/src/orchestrator/loop/state.py`, `services/orchestrator-worker/src/orchestrator/agent/scoring.py` | 0 |
| `tests/unit/domain/test_open_book.py` | `services/orchestrator-worker/src/orchestrator/loop/prompts/` | 1 |
| `tests/unit/domain/test_pricing.py` | `app/trading/pricing.py`, `app/trading/sizing.py`, `app/trading/book.py` | 0 |
| `tests/unit/domain/test_round_trip_cost.py` | `services/orchestrator-worker/src/orchestrator/loop/record.py`, `app/trading/simulation.py` | 0 |
| `tests/unit/domain/test_settlement.py` | `app/agents/settlement.py`, `app/trading/simulation.py` | 0 |
| `tests/unit/domain/test_shortlist.py` | `services/orchestrator-worker/src/orchestrator/loop/shortlist.py` | 0 |
| `tests/unit/llm/test_provider_cache.py` | `app/core/llm.py`, `app/core/model_catalog.py`, `app/core/config.py` | 1 |
| `tests/unit/llm/test_stream_watch.py` | `app/core/llm.py` (the `on_delta` stream watcher: cancel with `StreamSteered`, estimated usage for a cancelled call, a crashing watcher dropped) | 1 |
| `tests/unit/notify/test_notify_telegram.py` | `app/notify/` | 1+3 |
| `tests/unit/orchestrator/test_agent_secrets.py` | `app/agents/`, `app/fleet/` | 3 |
| `tests/unit/orchestrator/test_event_dispatcher.py` | `blaxel/event-dispatcher/src/{dispatch,executors,wake_envelope,hydrate}.py` | 3 |
| `tests/unit/orchestrator/test_dispatcher_slots.py` | `blaxel/event-dispatcher/src/slots.py` | 0 |
| `tests/unit/orchestrator/test_dispatcher_state.py` | `blaxel/event-dispatcher/src/state.py` | 1 |
| `tests/unit/orchestrator/test_dispatcher_repair.py` | `services/event-dispatcher/src/repair.py` | 1 |
| `tests/unit/api/test_internal_unservable.py` | `app/api/routers/internal_runtime.py` | 3 |
| `tests/unit/api/test_internal_auth.py` | `packages/contracts/src/contracts/security/service_auth.py`, `app/api/deps.py`, `app/api/routers/internal_trading.py`, `services/orchestrator-worker/src/worker.py`, `services/event-dispatcher/src/main.py` | 0 |
| `tests/unit/api/test_wallet_withdraw_retired.py` | `app/api/routers/wallets.py` (legacy withdraw route) | 0 |
| `tests/unit/api/test_brainstorm_stream_billing.py` | `app/api/routers/chat.py` (`_charged`), `app/billing/meter.py` (`finalize_chat_turn`) | 0 |
| `tests/unit/voice/test_voice_billing.py` | `app/chat/voice/turn_trace.py`, `app/billing/meter.py` (`charge_voice_session`), `app/api/routers/voice.py` (CP gate) | 0 |
| `tests/unit/orchestrator/test_concurrent_wakes.py` | `services/orchestrator-worker/src/orchestrator/runtime/pipeline.py`, `services/orchestrator-worker/src/orchestrator/loop/` | 3 |
| `tests/unit/orchestrator/test_context_ref.py` | `services/orchestrator-worker/src/orchestrator/loop/{llm,context,decision,record}.py`, `services/orchestrator-worker/src/orchestrator/agent/config.py`, `packages/contracts/src/contracts/agent/model_profiles.py` | 3 |
| `tests/unit/orchestrator/test_ledger.py` | `app/persistence/ledger.py`, `app/api/server.py` | 3 |
| `tests/unit/orchestrator/test_loop.py` | `services/orchestrator-worker/src/orchestrator/loop/run.py` | 3 |
| `tests/unit/orchestrator/test_loop_capital.py` | `services/orchestrator-worker/src/orchestrator/loop/{decision,run,vetoes}.py`, `app/agents/settlement.py` | 3 |
| `tests/unit/orchestrator/test_venue_minimum.py` | `packages/contracts/src/contracts/order_minimum.py`, worker sizing/vetoes, paper booking; replay refused entries | 3 |
| `tests/unit/orchestrator/test_loop_roles.py` | `services/orchestrator-worker/src/orchestrator/loop/run.py`, `services/orchestrator-worker/src/orchestrator/loop/prompts/` | 3 |
| `tests/unit/orchestrator/test_prompt_sections.py` | `services/orchestrator-worker/src/orchestrator/loop/{prompts,context,reasoning,decision}.py` | 1 |
| `tests/unit/orchestrator/test_memory_scope.py` | `services/orchestrator-worker/src/orchestrator/loop/memory_scope.py`, `packages/contracts/src/contracts/runtime/position.py` | 3 |
| `tests/unit/worker/test_capability_token.py` | `services/orchestrator-worker/src/worker.py`, `packages/contracts/src/contracts/security/capability_tokens.py` | 3 |
| `tests/unit/orchestrator/test_memory_scope_gaps.py` | `services/orchestrator-worker/src/orchestrator/loop/{vetoes,memory_scope}.py` | 3 |
| `tests/unit/orchestrator/test_untrusted_wrap.py` | `packages/formatting/src/formatting/untrusted.py`, `services/orchestrator-worker/src/orchestrator/loop/{state,prompts}.py` | 1 |
| `tests/unit/orchestrator/test_boundary.py` | `services/orchestrator-worker/src/orchestrator/loop/{checks,executor,memory_scope,vetoes,record,state}.py`, `mcp/memory_tools.py`, `contracts/agent/config.py` (knowledge mode, anchored research, claims, abstention, sealed memory search) | 1 |
| `tests/unit/orchestrator/test_reasoning_guard.py` | `services/orchestrator-worker/src/orchestrator/loop/{guard,llm,record,state}.py`, `app/core/llm.py`, `contracts/agent/config.py`, `worker.py` (the running guardrail: phantom ids, judge, steer and re-issue, caps, budget, shadow, config round trip) | 1 |
| `tests/unit/orchestrator/test_reasoning_effort.py` | `contracts/agent/{config,model_profiles}.py`, `app/agents/{config,schema,lifecycle}.py`, `contracts/runtime/agent_snapshot.py`, `worker.py`, `services/orchestrator-worker/src/orchestrator/loop/{llm,run,state,prompts}.py`, `app/core/llm.py` (per-agent reasoning effort: levels a model offers, effort and thinking cap on Reasoning/Decision only, default unchanged, DeepSeek only when chosen, config round trip, model switch; Reasoning's memory_questions run as memory searches) | 1 |
| `tests/unit/orchestrator/test_grounding.py` | `services/orchestrator-worker/src/orchestrator/loop/{grounding,checks,memory_scope,memory}.py` | 1 |
| `tests/unit/orchestrator/test_memory_checks.py` | `services/orchestrator-worker/src/orchestrator/loop/{vetoes,decision,checks}.py` | 3 |
| `tests/unit/orchestrator/test_held_path_review.py` | `services/orchestrator-worker/src/orchestrator/loop/{vetoes,memory_scope,run}.py` | 3 |
| `tests/unit/orchestrator/test_grounding_audit.py` | `services/orchestrator-worker/src/orchestrator/loop/{grounding,record}.py`, `.agents/ops/grounding_audit.py` | 3 |
| `tests/unit/orchestrator/test_record_integrity.py` | `services/orchestrator-worker/src/orchestrator/loop/{vetoes,decision}.py`, `services/orchestrator-worker/src/orchestrator/trading/intent_builder.py` | 3 |
| `tests/unit/orchestrator/test_teaching_provenance.py` | `services/orchestrator-worker/src/orchestrator/loop/{memory,prompts}.py` | 3 |
| `tests/unit/orchestrator/test_orchestrator.py` | `app/agents/store.py`, `services/orchestrator-worker/src/orchestrator/runtime/` | 3 |
| `tests/unit/orchestrator/test_polymarket_tools.py` | `app/chat/polymarket/`, `services/orchestrator-worker/src/orchestrator/loop/toolplan.py`, `services/orchestrator-worker/src/orchestrator/mcp/tool_observations.py` | 3 |
| `tests/unit/orchestrator/test_position_store_replay.py` | `app/agents/store.py`, `app/trading/simulation.py` | 3 |
| `tests/unit/orchestrator/test_reconcile_sweep.py` | `app/agents/wallet_reconcile.py`, `app/agents/reconcile_sweep.py` | 3 |
| `tests/unit/orchestrator/test_simulation.py` | `app/trading/simulation.py` | 0 |
| `tests/unit/orchestrator/test_telemetry.py` | `app/core/telemetry.py` | 1 |
| `tests/unit/orchestrator/test_trigger_deletion.py` | `app/triggers/store.py`, `app/fleet/{ingestion_client,route_store}.py` | 3 |
| `tests/unit/orchestrator/test_triggers_payload.py` | `app/clients/newsliquid.py` | 1 |
| `tests/unit/orchestrator/test_trigger_ingestion_liveness.py` | `blaxel/event-dispatcher/src/{lease,wss_client}.py` | 3 |
| `tests/unit/storage/test_storage_user_profile.py` | `app/storage/user_profile_store.py` | 3 |
| `tests/unit/storage/test_http_pool.py` | `app/core/http_pool.py` | 3 |
| `tests/unit/trading/test_executor.py` | `app/trading/executor.py` | 0 |
| `tests/unit/trading/test_allocation.py` | `app/trading/allocation.py` | 0 |
| `tests/unit/trading/test_gates.py` | `app/trading/config.py`, `app/trading/service.py` | 0 |
| `tests/unit/trading/test_live_entry.py` | `app/trading/live.py` | 3 |
| `tests/unit/trading/test_live_exit.py` | `app/trading/settlement.py` | 0 |
| `tests/unit/trading/test_intent_processor_ops.py` | `app/trading/intent_processor.py`, `app/fleet/route_store.py` | 3 |
| `tests/unit/trading/test_execution_outcome.py` | `app/trading/execution_outcome.py`, run ledger, rejection API and notification formatting | 3 |
| `tests/unit/trading/test_live_open_dry_run.py` | Worker decision/veto to live outbox, fake signing/fills, real CP commit and outcome; post-fill retry and duplicate delivery | 3 |
| `tests/unit/trading/test_unsent_order_release.py` | `app/trading/submissions.py`, `app/trading/clients/polymarket_adapter.py`, `app/fleet/route_store.py` | 3 |
| `tests/unit/trading/test_entry_pricing.py` | `app/trading/intent_processor.py`, `app/trading/config.py` | 3 |
| `tests/unit/trading/test_privy_client.py` | `app/trading/privy_client.py` | 1 |
| `tests/unit/trading/test_sdk_environment.py` | `app/trading/clients/polymarket_adapter.py`, `app/trading/wallet_balance.py` | 3 |
| `tests/unit/trading/test_session.py` | `app/trading/session.py` | 0 |
| `tests/unit/trading/test_signers.py` | `app/trading/signers.py` | 1 |
| `tests/unit/trading/test_wallet_balance.py` | `app/trading/wallet_balance.py` | 1 |
| `tests/unit/trading/test_wallet_provisioning.py` | `app/trading/wallet_provisioning.py` | 3 |
| `tests/unit/trading/test_wallet_transfer.py` | `app/trading/wallet_transfer.py` | 3 |
| `tests/unit/voice/test_modes.py` | `app/chat/voice/mode_strategies.py`, `app/chat/voice/voice_agent.py` | 3 |
| `tests/unit/voice/test_turn_handlers.py` | `app/chat/voice/voice_agent.py` | 3 |
| `tests/unit/worker/test_sandbox_worker.py` | `blaxel/orchestrator-worker/src/` | 3 |
| `tests/unit/orchestrator/test_wallet_reconcile.py` | `app/agents/wallet_reconcile.py` | 1 |
| `tests/unit/unified_mcp/test_web_research_tools.py` | `blaxel/unified-mcp/src/web_research_tools.py` | 1 |
| `tests/unit/contracts/test_contracts_markets.py` | `packages/contracts/src/contracts/market_ref.py` | 1 |
| `tests/unit/contracts/test_tool_params.py` | `packages/contracts/src/contracts/tool_params.py` | 1 |
| `tests/unit/treasury/test_treasury_ledger.py` | `app/treasury/ledger.py`, `app/treasury/reconcile.py` | 0 |
| `tests/unit/treasury/test_treasury_movements.py` | `app/treasury/movements.py`, `app/treasury/service.py`, `app/treasury/deposits.py`, `app/treasury/store.py` | 3 |
| `tests/unit/vendors/test_vendors_predexon.py` | `packages/vendors/src/vendors/predexon/` | 3 |
| `tests/unit/vendors/test_vendors_polymarket.py` | `packages/vendors/src/vendors/polymarket/` | 1 |
| `tests/unit/vendors/test_polymarket_urls.py` | `packages/vendors/src/vendors/polymarket/urls.py`, `app/notify/formatting.py` | 1 |
<!-- test-file-map:end -->

Routing a new test — three questions, first hit wins:

1. Does a table file already cover the source module you touched? → that file.
2. Does one cover a **sibling** module in the same package? → that file.
3. Neither → add a row, same commit, named `test_<package>_<layer>.py`.

## Consolidation

Consolidation splits by **fixture stack**, not by source module — splitting by module is
what produced a 47-line file sitting next to a 133-line one that shared all its imports.

| From | → To | Status |
| --- | --- | --- |
| `test_live_trading_{pricing,sizing}.py` | `unit/domain/test_pricing.py` — the only two pure-math files; zero fakes between them | done |
| `test_live_trading_gates.py`, `..._execution_tokens.py` | `unit/trading/test_gates.py`, `test_execution_tokens.py` | done; each retains its shared fake stack rather than adding files |
| `test_live_trading_wake.py`, `test_live_trading_settlement.py` | `unit/trading/test_live_entry.py`, `test_live_exit.py` | done |
| 4× `test_voice_*.py` | `unit/voice/test_modes.py`, `test_turn_handlers.py` — the seam is configuration versus per-turn side effects | done |
| `test_orchestrator_loop.py` (1,235 lines) | `test_loop.py`, `test_loop_capital.py`, `test_loop_roles.py`; the shared harness is `unit/orchestrator/conftest.py` | done; three failure-oriented files, not five |

**The two prompt-cache suites do not merge.** One owns `core.llm`'s provider wire format,
the other the brainstorm feature layer. Different fakes, different failure causes; merged,
a provider change and a history-window change would break the same file. They are
renamed instead, because the shared `_prompt_cache` suffix was the only thing that made
them look mergeable.

**Acceptance criterion for the whole reorganisation:** test count falls only when a
test asserted prompt prose or used a runtime skip; every removal is named in the change
that makes it.

One obsolete file was deleted earlier: `test_report_orchestrator_cache.py`, which
`exec_module`s a script that no longer exists and therefore took the entire suite to zero
collected tests. Everything in this consolidation is a move, merge, or narrow
policy-violation removal.

## The gate

`.github/workflows/tests.yml` runs `pytest tests/unit tests/contract
tests/integration/orchestrator_agent tests/integration/order_flow` from the repo root
on every PR, with `permissions: contents: read`, no secrets block at all, and a
`test ! -f .env` step — that step *is* the hermeticity proof. Collection is its own
step, because a single bad import takes the whole suite to zero collected tests and
`-q` on the run step buries that. The same collect → pytest → hygiene sequence runs
locally from `.githooks/pre-commit` (via `.github/scripts/run_fast_tier.py`) so a
no-assert test cannot land just because pytest stayed green. Cursor copies that hook
into `.git/hooks/pre-commit` on session start; by hand, copy the same file. Hygiene
itself is `.agents/ops/check_repo_hygiene.py` — a `check_*.py` anywhere else,
including `.github/scripts/`, is the stray the script forbids, and CI failed on that
self-flag once. The Cursor `postToolUse` / `stop` hooks run the same file after each
edit. A second job runs `next typegen && tsc --noEmit` over the frontend. That is a
typechecker, not a test harness, and the distinction is deliberate.

`npm run lint` is **not** in the gate yet: it reports 59 errors and 16 warnings on this
tree. A check that is allowed to fail is not a gate, so it lands in its own change once
the backlog is cleared — not with `continue-on-error` attached.

The workflow only makes the gate **visible**. What makes it **blocking** is branch
protection — a repo setting, not a file.

Three test dependencies (`pytest`, `pytest-asyncio`, `hypothesis`) are pinned in the
Install step of `tests.yml` and `deploy-backend-eb.yml`, and in the README's install
command, because none of them was declared anywhere before and 68 async tests depended
on a plugin nothing installed. `requirements.txt` stays runtime-only: Elastic Beanstalk
installs it.
`pytest>=9.1` is pinned deliberately: pytest 9 hard-fails an unmarked `async def test_`,
which on pytest 8 was a warning and the test silently did not run.

## Where it stands

The tier directories, the conftest invariants, the gate, and the convention test are
in place. What the numbers look like now:

| Tier | Tests |
| --- | --- |
| `unit/domain` | 127 |
| `unit/orchestrator` | 259 |
| `unit/trading` | 254 |
| `unit/voice` | 26 |
| `unit/worker` | 77 |
| `unit/api` | 64 |
| `unit/llm` | 19 |
| `unit/storage` | 4 |
| `unit/unified_mcp` | 15 |
| `contract` | 25 |
| **total** | **870** |

Counts are from `pytest --collect-only -q`, last re-measured when the sandbox worker's
executor sizing and book coalescing landed. They had drifted badly before that: the
table claimed 425 against an actual 838, and omitted `unit/storage` and
`unit/unified_mcp` entirely. Nothing gates these numbers —
`tests/contract/test_repo_conventions.py` validates only that the **file map** matches
the directory, never a count — so **re-measure rather than increment** when you touch
this table. The selective restoration and Tier-1 backlog remain tracked work, not
silent omissions.

## Deliberately not built

Stated so nobody adds them as a side effect of something else.

- **No frontend test harness.** 95 TS/TSX files, no runner, and standing up vitest for a
  Next 16 / React 19 app is its own project. A scaffold with three smoke tests is worse
  than nothing: it buys the claim without the property. Typecheck and lint cover the class
  of bug that actually ships.
- **No coverage threshold.** A number without a threshold is a dashboard; a threshold on a
  suite being reorganised is a number someone games. It is also the fastest known route to
  agents writing tests nobody asked for.
- **No `respx` or `responses`.** The suite makes zero HTTP calls. Adding a wire-level mock
  invites tests that assert on a mocked URL instead of on the request the code built.
- **No `freezegun`.** The repo already has two purpose-built clock seams;
  patching `datetime` globally is both slower and blunter.
- **No repo-wide `ruff`, and no `mypy`, in the gate.** Separate concern, separate decision.
  The one exception is per service and opt-in: `test_toolchain.py` lints the
  orchestrator worker's source and its module tests with the ruff its
  `pyproject.toml` pins, and checks its `uv.lock` is in sync. A service joins by adding
  the same three files, not by widening a global lint.
- **No markers as tier selectors.** Directories, for the reason given above.
- **No assertions about model judgement.** A green suite means the machinery works, not
  that the agent trades well. That distinction is the whole point of Tier 3.

## Wake-harness refactor verification

`python .agents/ops/check_harness_replay.py --write <baseline.json>` records seven
offline wakes using the existing scripted test transports. Run it before a
refactor, then use `--compare <baseline.json>` afterward. It compares complete
model requests, the production shared-prefix/system-tail hashes, RunPayload and
loop_audit. Fixed clocks, IDs and nonces make repeat runs deterministic without
dropping payload fields. This operator check lives outside pytest and adds no
test cases. It replaces live-model replay for proof-of-no-change checks in this
checkout; an external Evals repository is not required to run it.

Wake fixtures use `make_wake_state` from `tests/unit/orchestrator/conftest.py` with
real `MemoryContext`, `MarketRegistry`, `BookContext`, `WakeAudit`, `WakeTrails` and
`WakeTiming` objects as needed. Use direct field reads. Repository hygiene rejects
new defaulted reads of wake dataclass fields. Keep test collection unchanged for
refactors, run the normal fast-tier gate and order-flow integration suite, and
verify image build plus a dev-sandbox paper wake after stage-boundary changes.
