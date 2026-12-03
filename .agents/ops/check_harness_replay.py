"""Offline before/after comparison of whole wakes, including model replies.

Run from the repository root with the test environment::

    python .agents/ops/check_harness_replay.py --write <baseline.json>
    python .agents/ops/check_harness_replay.py --compare <baseline.json>

Uses the existing scripted test transports, never credentials or live APIs.
Snapshots include every rendered model request, the production cache hashes,
RunPayload and loop_audit. Clocks, generated IDs and wrapper nonces are fixed
at their sources; no payload fields are dropped from the comparison.
This is an operator check, not an additional pytest test.
"""
from __future__ import annotations

import argparse
import difflib
import hashlib
import importlib.util
import itertools
import json
from pathlib import Path
import sys
from datetime import datetime, timezone
import uuid

ROOT = Path(__file__).resolve().parents[2]
for source in (
    "app", "packages/contracts/src", "packages/formatting/src",
    "packages/vendors/src", "services/unified-mcp/src",
    "services/orchestrator-worker/src", "services/event-dispatcher/src",
):
    sys.path.insert(0, str(ROOT / source))


def _load(name: str, relative: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def snapshot() -> dict:
    # Root conftest disables dotenv before any application import, as in pytest.
    _load("harness_root_fixtures", "tests/conftest.py")
    fixtures = _load("harness_loop_fixtures", "tests/unit/orchestrator/conftest.py")
    import pytest
    import time
    import secrets
    from contracts.runtime.time import TimeCapability
    from orchestrator.loop import llm, record, memory
    from orchestrator.loop.state import WakeBudget, WakeState
    from orchestrator.runtime import book_signals

    cap = TimeCapability.from_iso("2026-01-01T00:00:00Z")

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 1, 1, tzinfo=timezone.utc).astimezone(tz)

    out = {}
    for scenario in ("entry", "skip", "gather", "reason", "budget", "book", "memory"):
        with pytest.MonkeyPatch.context() as patch:
            memory.reset_memory_cache()
            patch.setattr(time, "time", lambda: cap.epoch_ms / 1000)
            patch.setattr(time, "perf_counter", lambda: 100.0)
            # dataclass default_factory captures perf_counter at class creation.
            original_init = WakeState.__init__

            def fixed_state_init(self, *args, **kwargs):
                original_init(self, *args, **kwargs)
                target = self.timing if hasattr(self, "timing") else self
                target.wake_started_monotonic_s = 100.0

            patch.setattr(WakeState, "__init__", fixed_state_init)
            patch.setattr(secrets, "token_hex", lambda n=None: "abcdef01")
            ids = itertools.count(1)
            patch.setattr(uuid, "uuid4", lambda: uuid.UUID(int=next(ids) << 80))
            patch.setattr(TimeCapability, "capture", classmethod(lambda cls: cap))
            patch.setattr("core.utc_clock.utc_now", lambda: cap.utc_now)
            for name, module in list(sys.modules.items()):
                if name.startswith(("orchestrator.", "contracts.runtime.")) and getattr(module, "datetime", None) is datetime:
                    patch.setattr(module, "datetime", FrozenDatetime)
            patch.setattr(book_signals, "market_fetcher", lambda state: fixtures._bulk_fetcher(price=0.36))
            patch.setenv("ORCHESTRATOR_MEMORY_PIN", "0")
            config = fixtures.make_config(agent_id="agent-replay")
            plans = [fixtures.PLAN_FIND, fixtures.PLAN_NOTHING]
            reasoning = [fixtures.reasoning_says(candidates=[{"condition_id": "0x1"}])]
            decisions = [fixtures.decision_enter(fixtures.entry())]
            kwargs = {}
            if scenario == "skip":
                decisions = [fixtures.DECISION_SKIP]
            elif scenario == "gather":
                decisions.insert(0, {"act": "gather", "context_request": fixtures.context_request()})
            elif scenario == "reason":
                decisions.insert(0, {"act": "reason", "summary": "consider the base rate"})
            elif scenario == "budget":
                kwargs["budget"] = WakeBudget(max_llm_calls=4)
            elif scenario == "book":
                kwargs.update(wake_role="book", open_positions=[fixtures.held_position()])
                decisions = [{**fixtures.DECISION_SKIP, "exits": [fixtures.exit_item()]}]
            elif scenario == "memory":
                patch.setenv("ORCHESTRATOR_MEMORY_PIN", "1")
                config = fixtures.memory_config(agent_id="agent-replay")
                kwargs.update(zep=fixtures.FakeZep(graphs={fixtures.MEMORY_ZEP_USER: fixtures.memory_graph()}), wake_role="research")
                plans[0] = fixtures.seeded(fixtures.PLAN_FIND, "strait of hormuz")
            model = fixtures.ScriptedLLM(load_context=plans, reasoning=reasoning, decision=decisions)
            tools = fixtures.tool_stub({"find_markets": {"markets": [fixtures.market()]}, "get_market_snapshot": fixtures.market()})
            state = fixtures.run_loop(patch, llm=model, tools=tools, config=config, **kwargs)
            requests = []
            for call in model.calls:
                blocks = call["system_blocks"]
                requests.append({
                    "stage": call["step"], "system_blocks": blocks,
                    "messages": call["messages"], "response_format": call["response_format"],
                    "shared_prefix_hash": llm._shared_prefix_hash(blocks),
                    "system_tail_hash": llm._system_tail_hash(blocks),
                    "full_hash": hashlib.sha256(json.dumps([blocks, call["messages"]], sort_keys=True).encode()).hexdigest(),
                })
            out[scenario] = {"requests": requests, "payload": record.build_run_payload(state).to_dict(), "loop_audit": record.build_loop_audit(state)}
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", type=Path)
    mode.add_argument("--compare", type=Path)
    args = parser.parse_args()
    current = json.dumps(snapshot(), sort_keys=True, indent=2, ensure_ascii=False) + "\n"
    if args.write:
        args.write.write_text(current, encoding="utf-8")
        print(f"Recorded seven offline wakes in {args.write}")
        return 0
    expected = args.compare.read_text(encoding="utf-8")
    if expected != current:
        sys.stdout.writelines(itertools.islice(difflib.unified_diff(expected.splitlines(True), current.splitlines(True), fromfile="baseline", tofile="current"), 200))
        return 1
    print("Seven offline wakes: zero prompt, payload and audit differences")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
