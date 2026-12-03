#!/usr/bin/env python3
"""Run the same fast-tier gate as CI job `fast` in .github/workflows/tests.yml.

Used by `.githooks/pre-commit`. Collection is its own step so a bad import is
not buried under pytest `-q`. Hygiene is Python so the gate runs on Windows.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HYGIENE = ROOT / ".agents" / "ops" / "check_repo_hygiene.py"


def _run(args: list[str]) -> None:
    print("+", " ".join(args), flush=True)
    completed = subprocess.run(args, cwd=ROOT)
    if completed.returncode:
        raise SystemExit(completed.returncode)


def main() -> int:
    python = sys.executable
    print("pre-commit: fast tier (collect, pytest unit+contract, hygiene)", flush=True)
    _run([python, "-m", "pytest", "--collect-only", "-q"])
    _run([python, "-m", "pytest", "tests/unit", "tests/contract", "-q", "--durations=10"])
    _run([python, str(HYGIENE)])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
