#!/usr/bin/env python3
"""Mechanical guards for failure modes this repo has actually shipped.

Every check below is at zero as of the testing-policy commit. A new hit is a
regression, not a style opinion. Rationale: docs/TESTING.md.

This file is named ``check_*.py`` on purpose: the stray-script rule below
only allows that prefix under ``tests/`` or ``.agents/ops/``. CI once kept
a copy at ``.github/scripts/check_repo_hygiene.py`` and the gate failed on
itself. Keep it here.

CI, pre-commit, and the Cursor and Claude Code after-edit hooks all run this
file so Windows clones are not gated on bash. The script never writes; ``--dry-run`` is the
same report.
"""
from __future__ import annotations

import argparse
import ast
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SKIP_TEST_SCAN = frozenset(
    {
        "tests/conftest.py",
        "tests/contract/test_repo_conventions.py",
    }
)
STRAY_RE = re.compile(
    r"(^|/)(smoke|check|verify|regress|probe|demo|bench|scratch|tmp)_[^/]*\.py$"
)
STRAY_OK = re.compile(r"^(tests/|\.agents/ops/)")
ARTIFACT_RE = re.compile(
    r"(_regression\.(json|log)|\.bench\.json|\.prof)$|(^|/)_[^/]*\.(log|json)$"
)


def _listed() -> list[str]:
    # Tracked plus untracked-but-not-ignored, so a newly written check_*.py
    # is visible to the after-edit hook before anyone git-adds it.
    out = subprocess.check_output(
        ["git", "ls-files", "-c", "-o", "--exclude-standard"],
        cwd=ROOT,
        text=True,
    )
    paths: list[str] = []
    for line in out.splitlines():
        if not line:
            continue
        rel = line.replace("\\", "/")
        # Skip index entries whose working-tree file is already gone. A
        # deleted-but-not-yet-staged check_*.py is not a stray.
        if (ROOT / rel).is_file():
            paths.append(rel)
    return paths


def _note(message: str) -> None:
    print(f"::error::{message}")


def _tests_py(files: list[str]) -> list[str]:
    return [
        path
        for path in files
        if path.startswith("tests/")
        and path.endswith(".py")
        and path not in SKIP_TEST_SCAN
    ]


def _contains(path: str, needle: str) -> bool:
    return needle in (ROOT / path).read_text(encoding="utf-8")


def _has_assert(fn: ast.AST) -> bool:
    for node in ast.walk(fn):
        if isinstance(node, ast.Assert):
            return True
        if isinstance(node, ast.Call):
            func = node.func
            name = getattr(func, "attr", None) or getattr(func, "id", "") or ""
            # pytest.raises / pytest.warns / mock.assert_called_with / a bare
            # assert_* helper such as trading.pricing.assert_within_slippage
            if name in ("raises", "warns") or name.startswith("assert"):
                return True
    return False


def _defaulted_wake_reads() -> list[str]:
    """Wake fields always exist: fallback reads can conceal a broken rename."""
    source_root = ROOT / "services/orchestrator-worker/src/orchestrator"
    state_tree = ast.parse((source_root / "loop/state.py").read_text(encoding="utf-8"))
    state_classes = {"WakeState", "MemoryContext", "MarketRegistry", "BookContext", "WakeAudit", "WakeTrails", "WakeTiming"}
    fields = {
        node.target.id
        for cls in state_tree.body
        if isinstance(cls, ast.ClassDef) and cls.name in state_classes
        for node in cls.body
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name)
    }
    hits = []
    for directory in ("loop", "runtime", "trading"):
        for path in sorted((source_root / directory).rglob("*.py")):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                        and node.func.id == "getattr" and len(node.args) >= 3):
                    continue
                target = node.args[0]
                while isinstance(target, ast.Attribute):
                    target = target.value
                key = node.args[1]
                if (isinstance(target, ast.Name) and target.id == "state"
                        and isinstance(key, ast.Constant) and key.value in fields):
                    hits.append(f"{path.relative_to(ROOT).as_posix()}:{node.lineno}")
    return hits


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Same as a normal run: this script never writes.",
    )
    parser.parse_args(argv)

    fail = 0
    files = _listed()

    defaulted = _defaulted_wake_reads()
    if defaulted:
        _note("Defaulted getattr on a WakeState field; use direct typed access:")
        print("\n".join(f"  {path}" for path in defaulted))
        fail = 1

    stray = [path for path in files if STRAY_RE.search(path) and not STRAY_OK.search(path)]
    if stray:
        _note("One-off script outside tests/ or .agents/ops/ (see docs/TESTING.md):")
        print("\n".join(f"  {path}" for path in stray))
        fail = 1

    artifacts = [path for path in files if ARTIFACT_RE.search(path)]
    if artifacts:
        _note("Committed measurement output. Delete it; the pattern is in .gitignore:")
        print("\n".join(f"  {path}" for path in artifacts))
        fail = 1

    scanned = _tests_py(files)
    printers = [path for path in scanned if _contains(path, "print(")]
    if printers:
        _note("print() in a test. A test asserts; it does not report:")
        print("\n".join(f"  {path}" for path in printers))
        fail = 1

    mains = [path for path in scanned if _contains(path, "if __name__")]
    if mains:
        _note("__main__ block in a test. If it needs manual invocation it is a script:")
        print("\n".join(f"  {path}" for path in mains))
        fail = 1

    skips = [path for path in scanned if _contains(path, "importorskip")]
    if skips:
        _note("pytest.importorskip in a test. A path regression must be a collection error:")
        print("\n".join(f"  {path}" for path in skips))
        fail = 1

    bad: list[str] = []
    tests_root = ROOT / "tests"
    if tests_root.is_dir():
        for path in sorted(tests_root.rglob("test_*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if (
                    isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and node.name.startswith("test_")
                    and not _has_assert(node)
                ):
                    bad.append(f"{path.relative_to(ROOT).as_posix()}::{node.name}")
    if bad:
        _note("Test with no assert, no pytest.raises, and no assert_* call.")
        _note("'It did not raise' is not an assertion — pin the return value.")
        print("\n".join(f"  {item}" for item in bad))
        fail = 1
    return fail


if __name__ == "__main__":
    raise SystemExit(main())
