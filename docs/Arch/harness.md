# Prediction-market wake harness

The worker runs the state machine in
`services/orchestrator-worker/src/orchestrator/loop/run.py`. A wake loads context,
reasons, chooses a decision, and prepares a commit. The model selects routing
signals; the driver enforces budgets and cycle caps. The refactor preserves the
existing graph, rendered prompts, serialized payloads and trading behavior.

## Edges and entry points

| From | Signal | To |
| --- | --- | --- |
| Load Context | Always, after gathering | Reasoning |
| Reasoning | `route: decide` | Decision |
| Reasoning | `route: request_context` | Load Context |
| Decision | `act: gather` | Load Context |
| Decision | `act: reason` | Reasoning |
| Decision | `act: enter` or `act: skip` | Commit |

Research wakes start at Load Context, discover markets and may open positions.
They skip the initial book check; a paired book wake handles existing positions.
Book wakes check resolutions and stops, then start at Reasoning with the held
positions. They may exit or revise positions, but may not open new ones. An empty
book produces a skip. Unified wakes start at Load Context and can do both jobs.

`runtime.pipeline.run_agent_goal` resolves local positions and bankroll, then
calls `run_agent_goal_split`. The split entry point runs research outside the
per-agent commit lock. The existing lock encloses snapshot refresh, sizing,
vetoes, payload preparation and the committed callback. Book checks and mid-wake
paper flushes retain their existing lock boundaries.

## Budgets and caps

`WakeBudget` tracks provider calls (including repairs), dispatched tools and a
monotonic deadline. Production ceilings come from `core.config`:

| Limit | Default | Configuration / enforcement |
| --- | --- | --- |
| Provider calls per wake | 24 | `ORCHESTRATOR_MAX_LLM_CALLS`, clamped to 4–80 |
| Dispatched tools per wake | 60 | `ORCHESTRATOR_MAX_TOOL_CALLS`, clamped to 8–200 |
| Wake deadline | 600 seconds | `ORCHESTRATOR_WAKE_DEADLINE_S`, clamped to 60–1500 |
| Reserved provider calls | 2 | Final Decision and its JSON repair |
| Planner steps per context pass | 3 | `context.MAX_CONTEXT_STEPS` |
| Tools per context pass | 26 | `context.MAX_CALLS_PER_ROUND` |
| Reasoning → Load Context requests | 2 per wake | Driver; repeated questions share exhaustion accounting with Decision |
| Consecutive Decision → Reasoning laps | 2 | Driver |
| New entries per wake | 3 | Prompt/schema and decision parsing |
| Background research launches / in flight | 3 / 3 | Executor |

Budget checks run before stages. Exhaustion blocks further context requests and
forces Decision to commit with the cause in its prompt. A spent wake still emits
an audited outcome. Skipped or deduplicated tool calls do not consume dispatch
budget. Planned tool batches, grounding and wake-wide deduplication are unchanged.

## Stage contracts

| Stage | Inputs | Outputs |
| --- | --- | --- |
| Load Context | Event, memory, structured request, working state, tool permissions and budget | Planned/repaired calls, whole evidence records, explicit market registrations, evidence window and live-market shortlist |
| Reasoning | Identity/memory prefix, open book, evidence, shortlist and recalled material | Narrative, assessments, candidates and routing signal or context request |
| Decision | Evidence, reasoning, decision board, working state and executable price checks | Enter/skip/gather/reason, proposed entries, exits, adjustments and revised working state |
| Commit | Decision plus refreshed positions and bankroll | Sized/vetoed decisions, linked decision records, execution intent and RunPayload |

`loop.commit.size_and_veto` applies stake-independent vetoes, sizes survivors from
the shared pot, then reruns all factual vetoes. `loop.commit.prepare_records`
creates decision records and the execution intent. `CommitResult` passes those
outputs to `record._assemble_run_payload`; record assembly makes no money decisions.
`record.build_run_payload` and `trading.intent_builder` retain their import paths
through compatibility exports. The control plane books operations and owns fills,
costs and P&L. A sandbox never books a position itself.

Paper book exits, adjustments and resolutions can be flushed mid-wake. Flushed
identifiers prevent duplicate final operations. Live operations remain deferred
to the final intent.

## Memory and stake sizing

Memory temperature controls which claims and markets a trade may use. It does
not impose a stake discount on trades marked outside memory: those retain their
proposed stake subject to the usual Kelly, capital, exposure and venue checks.
This is an intentional policy. A trade connected to memory receives a hop-based
multiplier: 1.0 at hops 0–1, 0.75 at hop 2 and 0.5 at hop 3. A discount stops at
the market's known minimum when the original stake could meet that minimum.
An outside-memory trade therefore can be larger than a deep-hop memory trade;
the memory label alone is not a confidence ranking across these two cases.

## State and observation ownership

`WakeState` retains budget, evidence, passes, working state, request and decision.
Related fields live in typed dataclasses:

- `memory`: operator memory, rendered blocks, causal scope, graph bindings and verdicts.
- `markets`: raw rows, aliases, first-seen prices, priced IDs, shortlist and decision board.
- `book`: held positions, bankroll, signals and marks.
- `audit`: windows, citations, dropped IDs, shadow vetoes and guard records.
- `trails`: tool/model histories, grounding IDs, deduplication and failure accounting.
- `timing`: clocks, commit lock, refresh/flush hooks and flushed identifiers.

Executor observation ingest returns `ToolObservation`. The explicit
`MarketRegistry.record` step merges rows and prices before evidence storage,
including timeout partials. Verification can refresh known rows but cannot introduce
undiscovered markets. First-seen prices remain immutable. Serialized evidence,
audit, intent and payload keys are unchanged by the internal grouping.

Production functions accept `WakeState` and access its fields directly. Tests use
`make_wake_state` in the existing orchestrator conftest. Repository hygiene rejects
new defaulted `getattr` reads of wake fields.

## Prompts and verification

`loop/prompts/` separates shared framing, planner, reasoner, decider and rendering
blocks. Its `__init__.py` preserves previous exports, including private test helpers.
Rendered bytes and cache breakpoints remain unchanged.

Run the normal gate from the repository root:

```powershell
python .github/scripts/run_fast_tier.py
python -m pytest tests/integration/order_flow -q
```

The offline operator check replays seven whole wakes with scripted tool and model
replies: entry, skip, gather, another reasoning pass, budget exhaustion, book exit
and memory scope. It fixes clocks, generated IDs and wrapper nonces at their
sources, then compares complete model requests, production prefix/tail hashes,
RunPayload and loop_audit. It never calls live services or removes payload fields.

```powershell
python .agents/ops/check_harness_replay.py --write <baseline.json>
# Apply the refactor, then compare against the same baseline:
python .agents/ops/check_harness_replay.py --compare <baseline.json>
```

Refactors preserve test count. Worker image builds and a paper wake in a dev
sandbox complete deployment validation; a local replay alone does not prove those.
