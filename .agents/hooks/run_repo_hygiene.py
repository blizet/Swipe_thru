#!/usr/bin/env python3
"""Cursor hook adapter for `.agents/ops/check_repo_hygiene.py`.

postToolUse (Write/StrReplace): inject the hygiene failure so the agent
fixes it in the same turn.

stop: one follow-up if the agent ended with hygiene still red.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HYGIENE = ROOT / ".agents" / "ops" / "check_repo_hygiene.py"

PASS = json.dumps({})


def _event() -> dict:
    raw = sys.stdin.read()
    if not raw.strip():
        return {}
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _hygiene_output() -> tuple[int, str]:
    completed = subprocess.run(
        [sys.executable, str(HYGIENE)],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    text = (completed.stdout or "") + (completed.stderr or "")
    return completed.returncode, text.strip()


def _failure_text(output: str) -> str:
    body = output or "(no output)"
    return (
        "Repo hygiene failed (same gate as CI job `tests / Fast tier (pytest)` "
        "and `.githooks/pre-commit`). Fix this before finishing. "
        "One-off `check_`/`probe_`/`smoke_` scripts belong in `.agents/ops/`, "
        "not `.github/scripts/`.\n\n"
        f"{body}"
    )


def main() -> None:
    event = _event()
    try:
        code, output = _hygiene_output()
    except OSError:
        print(PASS)
        return

    if code == 0:
        print(PASS)
        return

    message = _failure_text(output)
    status = event.get("status")
    if status == "completed":
        print(json.dumps({"followup_message": message}))
        return
    if status in {"aborted", "error"}:
        print(PASS)
        return
    print(json.dumps({"additional_context": message}))


if __name__ == "__main__":
    main()
