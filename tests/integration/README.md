# Integration tier

Two kinds of thing live here, told apart by where they sit.

## `tests/integration/<service>/` — module tests (gated)

One folder per deployable service, starting with `orchestrator_agent/`. Each drives
the whole service from its real entry point (for the orchestrator, the worker's
`/wake` handler) through to what it emits, with only its edges faked: the model, the
agent tools, Zep and the control plane. They are hermetic — the folder's
`conftest.py` puts back the socket ban this directory otherwise lifts — and CI runs
them with the fast tier.

A test in a service folder marked `live` (always together with `optional`) runs the
real model on the same frozen inputs. It is opt-in and never in the gate:

```bash
CONDUENCE_LIVE_EVAL=1 python -m pytest tests/integration/orchestrator_agent -m live -q
python .agents/ops/report_orchestrator_eval.py
```

It reads model credentials from `.env`, asserts only hard invariants (run health,
memory bound), and records judgement graders as pass rates in
`_scratch/orchestrator_eval/results.jsonl`. See `orchestrator_agent/test_agent_eval.py`.

## `tests/integration/test_*.py` — probes (never gated)

A test belongs at this level only if it needs a real credential, a real endpoint, or
real money — in other words, if it cannot pass on a laptop with no `.env`. CI never
runs these, and the off-box socket ban in `tests/conftest.py` is lifted for them.

That exemption is the reason this tier exists. Without it, a test that genuinely needs
the network has two options: fake something it does not understand, or quietly
`pytest.skip()` and stop being a test. The second one is what actually happens, and it
is invisible — which is why an unmarked skip now fails the run.

If you are reaching for this directory to make a failing test pass, you want a fake
instead. See [docs/TESTING.md](../../docs/TESTING.md).
