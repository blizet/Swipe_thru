# Tool harness plan (reconsidered)

Date: 2026-11-21 · Supersedes the work order in [TOOL_IO_AUDIT.md §7 and §9](TOOL_IO_AUDIT.md) and `POLYMARKET_ONLY_REMOVAL.md` §5 (deleted; see git history). Their findings and file inventories still stand.

## 1. Why the plan changed

External review of the audit agreed with the direction and made one structural point: **build one normalization, projection and error-semantics layer first, then move the tools onto it**, instead of fixing 20 tool builders one by one. The audit's own evidence supports this: the `salient` builders drifted from live payloads (findings 7 and 8), and nothing compared them to a real response, so per-tool fixes would drift again.

Principle: the model plans research; tools retrieve evidence; infrastructure validates, normalizes, compresses and grounds it; deterministic code enforces execution and risk.

### What was accepted, adjusted or deferred

| Review point | Decision | Reason |
|--------------|----------|--------|
| Layer before per-tool fixes | **Accept** | Matches finding 7. Replaces the old step order |
| One projection contract per tool; raw kept separately | **Accept**, with one change | Raw must not ride in the run payload (`tool_trail` copies it; see [TOOL_IO_AUDIT.md §6](TOOL_IO_AUDIT.md)). Keep it server-side by request id and content hash |
| Canonical field names in the model view | **Accept** | Resolves the alias-vs-rename question: canonicalize in the new layer, leave raw names alone so vetoes keep working |
| Fix `salient` builders (e.g. `_compact_holder_row`) as P0 | **Adjust** | The layer replaces those builders, so fixing them is wasted work. Register ids for grounding from the canonical record instead |
| Fix news query injection, `cp_wallets_filter`, `scan_smart_activity`, wallet partial status as P0 | **Accept, and do them now in parallel** | Each is a few lines in the vendor or harness layer, independent of the new layer, and already verified live |
| New five-status error contract (`complete / partial / unavailable / failed / invalid_input`) | **Adjust** | The envelope already has `complete / empty / partial / timeout / error` plus a `code` (`vendors/envelope.py`, consumed by `result_status`). Extend it (§4) instead of introducing a second vocabulary |
| Wake-level budgets | **Adjust** | `WakeBudget` already caps tool calls (60) and time (600 s), and the decider prompt tells the model what remains. The gap is an **evidence-size budget** (chars/tokens) and per-tool cost estimates, enforced today only after the fact by window eviction |
| Evidence metadata (source, retrieved_at, published_at, hash, untrusted) | **Adjust** | `EvidenceItem` already has id, tool, arguments, `created_at`, `untrusted`, `evidence_class`, `status`, `fingerprint`. Add `published_at`, a content hash and a source family; keep infrastructure fields out of the model view |
| Polymarket-only cleanup as P1, after the layer | **Disagree on placement** | Do the tool-surface part first: the layer then covers 19 Polymarket-only tools with no `venue`/`payoff_kind`/id-format fields, and it removes dead breaker code in `executor.py`, the file the layer touches. Treasury and wallet removal stays a separate, later track |
| Contract testing last (P2) | **Disagree on placement** | Recorded live payloads are how projections get written correctly and what prevents drift. They come first |
| Snapshot caching | **Defer** | Predexon reads already have short TTL caches, and the loop deliberately re-fetches prices to verify them. A longer cache risks silent price staleness. Cache only non-price fields if measured worthwhile |
| Cross-source evidence dedupe | **Defer, measure first** | Plausible but unmeasured: the dev DB has too few wakes to estimate overlap, and fuzzy story matching can merge distinct claims. Measure URL/title overlap on real wakes before building |
| Source reliability scores, "minimum relevance threshold", adaptive retrieval | **Defer** | No evidence in the audit, and each needs a definition nobody has written (who scores reliability, against what) |

## 2. Target design

| Layer | Owns | Lives in | Why there |
|-------|------|----------|-----------|
| **Tool spec** | One definition per tool: parameters (type, enum, range, required / one-of, default), statuses, timeout band, untrusted flag, grounding keys, cost estimate, canonical output schema | `unified_mcp/manifest.py` (extend `TOOL_MANIFEST`) | It is already the pure-schema module the worker, control plane and server all import, and already carries `timeout_band`, `soft_timeout_empty`, `capability`, `server_only` |
| **Gateway** | Validate and coerce arguments, drop unknown keys, repair queries, grounding, allowlist and on-demand unlock, bounded error text | Worker (`toolplan.py` / `executor._prepare`) and server (`call_unified_tool`), both driven by the spec | Today this is scattered across `toolplan.py`, `executor.py`, `scope_tool_args` and two dispatchers that disagree on error codes |
| **Canonicalization** | Vendor shape → canonical record: canonical names, in-payload dedupe, junk filtering (spam tokens), status mapping, `published_at` | `packages/vendors` (inside each tool function) | The orchestrator-worker image does not carry `packages/vendors`, and the control plane runs the same functions in-process ("an MCP fallback is a pure transport switch"), so doing it in the function keeps both paths identical |
| **Projection** | Per-stage, size-bounded model view of the canonical record; renders `EvidenceItem` | Worker (`state.EvidenceItem.render`, `build_window`) | Needs the wake's budget and stage |
| **Evidence store** | Canonical records plus metadata; raw by request id and hash, not in the run payload | Worker state and run record | Fixes the double copy |
| **Deterministic code** | Vetoes, sizing, execution read the **canonical record** (or the few raw fields they need, kept in it) | Unchanged logic | They read `conditionId`, `slug`, `question`, `endDate`, `status`, `closed`, `outcomePrices`, ask fields and `tradeable` |

Non-goals for now: the 12 `cp_*` tools and the `/markets` router keep their current shapes (UI and Brainstorm consume them); the canonical layer covers the 19 agent-facing tools first.

### The model view (illustration, not a schema)

For `find_markets` the model needs roughly: `condition_id`, `question`, `slug`, `yes_price`, `no_price`, `yes_ask`, `no_ask`, `liquidity_usd`, `volume_1d`, `open_interest_usd`, `end_date`, `status`, plus quality flags when present. The names the catalog and doctrine already use (`liquidity_usd`, `volume_1d`, `open_interest_usd`, `resolution_criteria`) become the canonical names; the canonical record maps Predexon's `liquidity`, `volume24hr`/`rollingMetrics.volume_1d`, `openInterest`, `description` onto them. Final field lists are decided against recorded payloads (§5, phase 0), not here.

## 3. Tool spec contents

| Field | Drives |
|-------|--------|
| `parameters` (type, enum, range, required, one-of, default, agent-visible) | Catalog prose (generated), argument validation, coercion, unknown-key rejection, frontend tool docs (`mcpToolDocs.ts`, `toolLabels.ts`, `toolPlaygroundLabels.ts` are hand-copies today) |
| `statuses` / `codes` the tool can return | Preamble rule, executor handling |
| `output` canonical schema + `model_view` projection | Canonicalization, projection, contract tests |
| `grounding` (which argument keys must come from an earlier result, which output keys register them) | `GROUNDED_FOLLOWUP_TOOLS`, `register_ids`; replaces key tables in `toolplan.py` |
| `untrusted` | `_observe` list and the wrapper (6 tools today; adds `get_company_report_text` and market descriptions) |
| `cost` (typical chars per row/unit, default and max rows) | Evidence-size budget, planner-facing cost note, default limits |
| `timeout_band` | Already present |

## 4. Status contract: extend, do not replace

Keep `complete | empty | partial | timeout | error`; require a `code` on anything that is not `complete`; put the human reason in `note`. Soft failures that today ride inside `data.status` under `success: true` map as follows.

| Today (`success: true`, `data.status`) | Becomes |
|----------------------------------------|---------|
| `invalid_input` (e.g. `chain=polygon`) | `error`, code `invalid_input`, `success: false` |
| `section_not_found`, `entity_not_found` | `empty`, code `not_found`, note says to change the arguments |
| `no_known_institutional_addresses` | `empty`, code `unsupported` |
| `no_holdings` | `empty`, code `no_data` |
| `get_wallet_overview` with non-empty `partial_errors` | `partial`, code naming the sub-fetch; no fabricated `wallet_cluster: {member_count: 0}` |
| `scan_smart_activity` when every fallback page fails | `error` (or `partial` if some pages answered), echoing the window actually served |

Retryability follows the existing `retryable` flag. `call_unified_tool` and `call_vendor_tool` must emit the same codes (they disagree today).

## 5. Work order

**Track A: harness.** Track B (venue infrastructure removal: trading, treasury, wallets, DB, frontend; steps 2 to 4 of the removal doc) runs independently, ends with the funds check, and shares only phase 3 with Track A.

| Phase | Scope | Exit criteria |
|-------|-------|---------------|
| **0. Foundation** (no behaviour change) | Record live payloads for the 19 tools as fixtures (the audit's probe outputs are the start). Write the tool spec for all of them. Generate the catalog from the spec and diff it against today's text | Generated catalog equals the current one except intended edits; fixtures load in tests |
| **1. Independent fixes** (parallel, small) | `news` source-case bug (`opennews._engine_types_dict`); stop injecting `query` into `search_news_advanced`; `cp_wallets_filter` lowercase; `scan_smart_activity` fallback failure; `get_wallet_overview` partial status and cluster | Each has a failing-then-passing test on a recorded payload |
| **2. Status contract** | §4 mapping in the vendor functions and `result_status`; align the two dispatchers; bounded error text, no Python exception messages | No tool returns `success: true` with a failing `data.status`; fixture tests per failure state |
| **3. Polymarket-only tool surface** | Removal doc step 1 (deleted; see git history): drop `find_equivalent_markets`, `venues`, venue ids and fields, the empty-search breaker, venue doctrine in `prompts.py` | Catalog is 19 tools and ~2.6K chars smaller; `rg` for the three venues over the tool surface is empty |
| **4. Canonical record and projection** | Per tool, in order: `find_markets`, `get_market_snapshot`, `get_smart_money_context`, `get_wallet_overview`, `get_event_bundle`, then news, company, on-chain, X, web. Register grounding ids from the canonical record; remove in-payload duplicates; drop raw from the run payload; tag untrusted from the spec | Illustrative wake falls from ~421K to ~82K chars on recorded payloads; every projection keeps its required fields non-blank; vetoes and `_fill_metrics` read the canonical record with unchanged tests |
| **5. Input gateway** | Validate, coerce and drop unknown keys from the spec for all tools; defaults and clamps from the spec (`find_markets` ~10–15, `get_event_bundle` 3 × 8, on-chain and company limits) | Bad-argument probes return a bounded message and a code; no raw Python text |
| **6. Budgets and metadata** | Evidence-size budget alongside `WakeBudget`, per-tool cost from the spec, remaining-evidence budget in the planner prompt; add `published_at`, content hash, source family to `EvidenceItem` | Wakes stop spilling evidence to index lines in the replay of the illustrative wake |
| **7. Catalog text** | Ship the [catalog edits](TOOL_CATALOG_AGENT_TEST.md) (drop the news stopgap once phase 1 lands); regenerate `mcpToolDocs.ts` and labels | Held-out agent-fill set stays at or above 9/10; frontend tool docs generated, not hand-copied |

Phases 1 and 3 can start immediately and in parallel with phase 0.

## 6. Gates and risks

- **Prompt caching.** The window renders a stable full section first so providers can match a shared prefix. Projection must keep rendering deterministic. Run `.agents/ops/bench_loop_prompt_cache.py --compare base new` after phase 4 and again after phase 6.
- **Decision quality is not measurable offline** (the dev DB has too few wakes to replay). Ship behind a version stamp like `LOOP_DOCTRINE_VERSION` and compare in production: gather rounds, tokens per wake, schema-repair rate, skip rate. Offline, assert field coverage (required fields present and non-blank) on fixtures; that is what the audit's drift findings failed to check.
- **Information loss.** A projection can drop something the model used. Each projection's allowlist is reviewed against the doctrine's references (it names fields by name) and the vetoes' reads before it ships.
- **Other consumers of raw shapes:** `cp_*` tools, the `/markets` router, Brainstorm trimmers and the frontend market cards. Out of scope for the canonical layer until each is migrated deliberately.
- **Concurrent work** on `prompts.py`, `state.py`, `context.py` and the loop tests (loop-v10 sections). Rebase onto it; the files are CRLF.
- **Funds** for Track B, as in the removal doc: Solana and HyperCore balances and open positions on other venues must be zero before the rails go.

## 7. Open questions

1. Where should raw payloads live for audit: server-side log keyed by request id with a TTL, or object storage? Needs a retention decision.
2. Should the canonical record also serve Brainstorm (replacing its trimmers) or stay separate? Default: separate until phase 4 is stable.
3. Source reliability and cross-source dedupe: are they wanted enough to define and measure (§1, deferred)?
