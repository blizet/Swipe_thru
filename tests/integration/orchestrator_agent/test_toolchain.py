"""The orchestrator worker's lint, lock and image manifest agree.

Three gates over ``services/orchestrator-worker/pyproject.toml``:

- **ruff** is clean over the worker's source and these module tests, at the
  version the pyproject pins (a different ruff reports different things).
- **uv.lock** is in sync with the pyproject. Checked ``--offline`` against an
  empty cache: a lock that needs the network to validate is a stale lock.
- **The image installs what is locked.** The Dockerfile installs
  ``blaxel/orchestrator-worker/requirements.txt``; it must name exactly the
  pyproject's dependencies, or the lock describes an image that is not shipped.

``ruff`` and ``uv`` are executables the gate installs (``.github/workflows/
tests.yml``). A missing one fails here with the command to install it, never a
skip.

The lock check also needs a Python 3.13 interpreter: the worker is its own
service on ``python:3.13`` while the backend (and so the gate's default Python)
follows ``.python-version``. ``--offline`` means uv cannot download one, so the
workflow installs 3.13 beside the default and hands it over as ``UV_PYTHON``.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
SERVICE = REPO / "services" / "orchestrator-worker"
PYPROJECT = SERVICE / "pyproject.toml"
IMAGE_REQUIREMENTS = REPO / "blaxel" / "orchestrator-worker" / "requirements.txt"
LINTED = (SERVICE / "src", REPO / "tests" / "integration" / "orchestrator_agent")


def _project() -> dict:
    return tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))


def _pinned(package: str) -> str:
    for spec in _project()["dependency-groups"]["dev"]:
        name, _, version = spec.partition("==")
        if name.strip().lower() == package:
            return version.strip()
    raise AssertionError(f"{PYPROJECT.relative_to(REPO)} pins no {package} in [dependency-groups].dev")


def _tool(name: str, install: str) -> list[str]:
    found = shutil.which(name)
    if found:
        return [found]
    module = subprocess.run([sys.executable, "-m", name, "--version"], capture_output=True, text=True)
    if module.returncode == 0:
        return [sys.executable, "-m", name]
    raise AssertionError(f"`{name}` is not installed. Install it with: {install}")


def _run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=REPO, capture_output=True, text=True, timeout=120, **kwargs)


def test_ruff_is_clean_at_the_pinned_version() -> None:
    pinned = _pinned("ruff")
    ruff = _tool("ruff", f'pip install "ruff=={pinned}"')
    version = _run([*ruff, "--version"]).stdout.strip().split()[-1]
    assert version == pinned, f"ruff {version} installed, the pyproject pins {pinned}"
    result = _run([*ruff, "check", "--config", str(PYPROJECT), "--no-cache", *map(str, LINTED)])
    assert result.returncode == 0, result.stdout + result.stderr


def test_uv_lock_is_in_sync_without_the_network(tmp_path) -> None:
    uv = _tool("uv", 'pip install "uv>=0.11"')
    env = {**os.environ, "UV_CACHE_DIR": str(tmp_path / "uv-cache"), "UV_NO_PROGRESS": "1"}
    result = _run([*uv, "lock", "--check", "--offline", "--project", str(SERVICE)], env=env)
    assert result.returncode == 0, _lock_failure(result.stdout + result.stderr)


def _lock_failure(output: str) -> str:
    """What a failed ``uv lock --check`` means. uv exits 2 both for a stale lock
    and for having no interpreter to check it with; blaming the lock for the
    second sends the reader to the wrong file."""
    if "No interpreter found" in output:
        return (
            "uv found no Python interpreter satisfying the worker's requires-python "
            "(3.13), so it could not check the lock at all. The lock may be fine. "
            "In CI, tests.yml installs 3.13 beside the default and passes it as "
            "UV_PYTHON; locally, install Python 3.13 or set UV_PYTHON to one.\n" + output
        )
    return (
        "uv.lock is out of date with pyproject.toml. Run "
        "`uv lock --project services/orchestrator-worker` and commit both.\n" + output
    )


def test_a_missing_interpreter_is_not_reported_as_a_stale_lock() -> None:
    uv_said = (
        "error: No interpreter found for Python ==3.13.* in managed installations or search path\n\n"
        "hint: A managed Python download is available for Python ==3.13.*, but uv is set to offline mode\n"
    )
    message = _lock_failure(uv_said)
    assert "UV_PYTHON" in message and "may be fine" in message
    assert "out of date" not in message
    assert uv_said in message  # uv's own words are kept


def test_a_stale_lock_is_still_reported_as_one() -> None:
    message = _lock_failure("error: The lockfile at `uv.lock` needs to be updated, but `--check` was provided.\n")
    assert message.startswith("uv.lock is out of date with pyproject.toml")
    assert "uv lock --project services/orchestrator-worker" in message


def test_the_lock_targets_the_images_python() -> None:
    dockerfile = (REPO / "blaxel" / "orchestrator-worker" / "Dockerfile").read_text(encoding="utf-8")
    image = re.search(r"^FROM\s+\S*python:(\d+\.\d+)", dockerfile, flags=re.MULTILINE)
    assert image, "the worker image is no longer a python base image"
    from packaging.specifiers import SpecifierSet

    lock = tomllib.loads((SERVICE / "uv.lock").read_text(encoding="utf-8"))
    allowed = SpecifierSet(lock["requires-python"])
    assert f"{image.group(1)}.0" in allowed, (lock["requires-python"], image.group(1))


def _requirement_lines(text: str) -> list[str]:
    return [
        re.sub(r"\s+", "", line.split("#", 1)[0])
        for line in text.splitlines()
        if line.split("#", 1)[0].strip()
    ]


def test_the_image_installs_exactly_the_locked_dependencies() -> None:
    image = sorted(_requirement_lines(IMAGE_REQUIREMENTS.read_text(encoding="utf-8")))
    declared = sorted(re.sub(r"\s+", "", spec) for spec in _project()["project"]["dependencies"])
    only_image = sorted(set(image) - set(declared))
    only_declared = sorted(set(declared) - set(image))
    assert not only_image and not only_declared, (
        f"{IMAGE_REQUIREMENTS.relative_to(REPO)} and {PYPROJECT.relative_to(REPO)} disagree."
        f"\n  only in the image: {only_image}\n  only in the pyproject: {only_declared}"
        "\nChange both, then `uv lock --project services/orchestrator-worker`."
    )
