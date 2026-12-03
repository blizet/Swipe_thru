"""The testing policy, asserting itself.

`docs/ORCHESTRATOR.md` observes that rules don't gate, they only persuade. A
testing policy that only persuades is how this repo reached 99 test files created
and 35 surviving. This file is the part that gates, and it runs in about 50 ms.

Every rule here is stated in `AGENTS.md`. If you are changing one, change it there
too — a rule that lives in only one of the two places is a rule nobody follows.
"""
from __future__ import annotations

import ast
from pathlib import Path

TESTS = Path(__file__).resolve().parents[1]
REPO = TESTS.parent

# A tier is a directory. `unit/<subject>/` is open-ended on purpose: a new subject
# is a normal thing to add, and so is `integration/<service>/` (one service's
# module tests). A new *tier* is not, and would need this list edited.
TIERS = ("unit", "contract", "integration")

BANNED_PREFIXES = (
    "smoke_", "check_", "verify_", "regress_",
    "probe_", "demo_", "bench_", "scratch_", "tmp_", "report_",
)

# Reaching any of these at module scope makes the network reachable at import
# time, before any fixture can stop it. conftest.py imports socket precisely so it
# can ban it, so it is exempt.
NETWORK_MODULES = {"httpx", "requests", "aiohttp", "socket", "urllib3", "websockets"}


SELF = Path(__file__).resolve()


def _all_test_files() -> list[Path]:
    return sorted(TESTS.rglob("test_*.py"))


def _test_files() -> list[Path]:
    """Every test file except this one.

    The content scans below search for the literal tokens they forbid, so this
    file necessarily contains all of them. Excluding it is the alternative to
    obfuscating the patterns, which would be worse to read.
    """
    return [p for p in _all_test_files() if p.resolve() != SELF]


def _source(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_every_test_file_lives_in_a_tier_directory() -> None:
    """`tests/` root holds conftest.py and nothing else executable."""
    stray = [
        p.relative_to(REPO).as_posix()
        for p in _test_files()
        if p.relative_to(TESTS).parts[0] not in TIERS
    ]
    assert not stray, (
        "These test files sit outside a tier directory. A tier is "
        f"{TIERS} — see docs/TESTING.md:\n  " + "\n  ".join(stray)
    )


def test_no_test_file_uses_a_probe_name() -> None:
    """A thing that needs a key is a probe, and probes live in .agents/ops/."""
    bad = [
        p.relative_to(REPO).as_posix()
        for p in TESTS.rglob("*.py")
        if p.resolve() != SELF and p.name.startswith(BANNED_PREFIXES)
    ]
    assert not bad, (
        "Probe-named file inside tests/. Move it to .agents/ops/ or delete it:\n  "
        + "\n  ".join(bad)
    )


def test_no_test_reaches_the_network_at_module_scope() -> None:
    """An import-time client construction beats every fixture that would stop it."""
    offenders: list[str] = []
    for path in _test_files():
        tree = ast.parse(_source(path))
        for node in tree.body:  # module scope only, not inside functions
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [a.name.split(".")[0] for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module.split(".")[0]]
            hit = NETWORK_MODULES.intersection(names)
            if hit:
                offenders.append(
                    f"{path.relative_to(REPO).as_posix()}:{node.lineno} imports {sorted(hit)}"
                )
    assert not offenders, (
        "Network client imported at module scope in a test. Import it inside the "
        "test, or stub the caller:\n  " + "\n  ".join(offenders)
    )


def test_no_test_uses_importorskip() -> None:
    """A dropped pythonpath root once turned 7 contract assertions into 1 skipped.

    A path regression must be a loud collection error, never a green checkmark.
    """
    bad = [
        p.relative_to(REPO).as_posix()
        for p in _test_files()
        if "importorskip" in _source(p)
    ]
    assert not bad, (
        "pytest.importorskip in a test. Import plainly so a missing path is a "
        "collection error:\n  " + "\n  ".join(bad)
    )


def test_no_test_reports_instead_of_asserting() -> None:
    """Zero print() and zero __main__ across tests/. Both were already true."""
    offenders: list[str] = []
    for path in _test_files():
        src = _source(path)
        if "print(" in src:
            offenders.append(f"{path.relative_to(REPO).as_posix()} calls print()")
        if "if __name__" in src:
            offenders.append(f"{path.relative_to(REPO).as_posix()} has a __main__ block")
    assert not offenders, (
        "A test asserts; it does not report, and it does not need manual "
        "invocation:\n  " + "\n  ".join(offenders)
    )


def test_a_check_prefix_hygiene_script_in_github_scripts_is_a_stray() -> None:
    """The gate once lived at `.github/scripts/check_repo_hygiene.py` and failed on itself."""
    github_copy = REPO / ".github" / "scripts" / "check_repo_hygiene.py"
    ops_copy = REPO / ".agents" / "ops" / "check_repo_hygiene.py"
    assert not github_copy.exists(), (
        "A check_*.py under .github/scripts/ is a stray (see docs/TESTING.md). "
        "The hygiene checker belongs at .agents/ops/check_repo_hygiene.py."
    )
    assert ops_copy.is_file(), (
        "Repo hygiene must live at .agents/ops/check_repo_hygiene.py so its "
        "check_ prefix is not itself a stray."
    )


def test_no_committed_fixture_blob() -> None:
    """Build fixtures in Python, where a reader can see what they encode."""
    big = [
        f"{p.relative_to(REPO).as_posix()} ({p.stat().st_size // 1024} KB)"
        for p in TESTS.rglob("*")
        if p.is_file()
        and p.suffix in {".json", ".jsonl", ".har", ".log", ".csv"}
        and p.stat().st_size > 20 * 1024
    ]
    assert not big, (
        "Captured API output committed under tests/. Delete it and build the "
        "fixture in Python:\n  " + "\n  ".join(big)
    )
