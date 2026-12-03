"""Pass rates from the orchestrator eval's live runs.

Reads the JSON lines ``tests/integration/orchestrator_agent/test_agent_eval.py``
appends (one per graded wake) and prints a pass rate per grader for each
(commit, arm, case), so a baseline checkout and the working tree, or C3
``shadow`` and ``on``, can be read side by side.

    python .agents/ops/report_orchestrator_eval.py [results.jsonl]

Default input: ``_scratch/orchestrator_eval/results.jsonl``.
"""
from __future__ import annotations

import json
import sys
from collections import defaultdict
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
GRADERS = ("run_health", "memory_bound", "grounding", "coverage", "outcome")


def main(argv: list[str]) -> int:
    path = Path(argv[1]) if len(argv) > 1 else REPO / "_scratch" / "orchestrator_eval" / "results.jsonl"
    if not path.is_file():
        print(f"no results at {path}")
        return 1
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    groups: dict[tuple[str, str, str], list[dict]] = defaultdict(list)
    for row in rows:
        commit = f"{row.get('commit') or '?'}{'+dirty' if row.get('dirty') else ''}"
        groups[(commit, row.get("arm") or "default", row["case"])].append(row)

    header = f"{'commit':<16} {'arm':<9} {'case':<34} {'runs':>4} " + " ".join(f"{g[:12]:>12}" for g in GRADERS)
    print(header)
    print("-" * len(header))
    for (commit, arm, case), group in sorted(groups.items()):
        rates = []
        for grader in GRADERS:
            passed = sum(1 for r in group if (r.get("grades") or {}).get(grader, {}).get("passed"))
            rates.append(f"{passed}/{len(group)}".rjust(12))
        print(f"{commit:<16} {arm:<9} {case:<34} {len(group):>4} " + " ".join(rates))

    tokens = sum(int(r.get("input_tokens") or 0) + int(r.get("output_tokens") or 0) for r in rows)
    print(f"\n{len(rows)} wakes, {tokens:,} tokens")
    for row in rows:
        failed = {g: d["detail"] for g, d in (row.get("grades") or {}).items() if not d.get("passed")}
        if failed:
            print(f"  {row['case']} run {row.get('run')} [{row.get('arm')}]: {failed}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
