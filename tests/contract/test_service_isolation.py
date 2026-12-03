"""Blaxel image contents and credential grants, asserted against the repo.

`event-dispatcher`, `orchestrator-worker`, and `unified-mcp` copy explicit
allowlists. Dispatcher and worker source live under `services/<name>/src`.

**This file is a ratchet, not a target.** Every number below records what is true
now. A change that makes a service reach further fails here; a change that makes it
reach less fails here too, and the fix is to lower the number in the same commit.
That is the point — the counts only move deliberately, and the diff shows it.

Why a ratchet and not the eventual allowlist: measuring the graph showed the
allowlist cannot be reached by cutting import edges one at a time. `billing/service.py`
has eight importers and `agents/lifecycle.py` six, and the two form a
cycle, so cutting the single worst edge (`trading/executor.py:46 -> trading.service`,
which is what drags Privy into both wholesale images) moved the measured closure only
from 97 files to 89 and from 12 risky modules to 10. The remaining ten survive on
redundant paths. Only removing files from the image removes them from the closure.

Hermetic by construction: `ast` and `Path` only. No imports of the modules under
test — parsing is what lets this file assert on `.agents/ops/` and `blaxel/` without
either being importable.
"""
from __future__ import annotations

import ast
import tomllib
from functools import lru_cache
from pathlib import Path

TESTS = Path(__file__).resolve().parents[1]
REPO = TESTS.parent
APP = REPO / "app"
BLAXEL = REPO / "blaxel"

#: Entrypoint per deployable service, relative to the repo root.
SERVICE_ENTRYPOINTS: dict[str, str] = {
    "event-dispatcher": "services/event-dispatcher/src/main.py",
    "orchestrator-worker": "services/orchestrator-worker/src/worker.py",
    "unified-mcp": "services/unified-mcp/src/main.py",
}

#: Import root that matches each image's /blaxel/src PYTHONPATH entry.
SERVICE_SRC_ROOTS: dict[str, str] = {
    "event-dispatcher": "services/event-dispatcher/src",
    "orchestrator-worker": "services/orchestrator-worker/src",
    "unified-mcp": "services/unified-mcp/src",
}

#: Modules that hold a credential, sign something, or reach a tenant's data.
#: Presence in an image is not execution, but it is what turns one bug into a
#: breach, so each one is named rather than counted.
RISKY_MODULES = frozenset({
    "providers/supabase_auth.py",
    "billing/store.py",
    "clients/stripe.py",
    "agents/lifecycle.py",
    "graph/store.py",
    "persistence/ledger.py",
    "triggers/store.py",
    "storage/user_profile_store.py",
    "clients/privy.py",
    "trading/service.py",
    "trading/signers.py",
})

#: Current reach. Lower these as isolation lands; never raise one silently.
CLOSURE_BUDGET: dict[str, int] = {
    # Dispatcher allowlist: app/core/telemetry.py only (src-first PYTHONPATH).
    "event-dispatcher": 1,
    # Wake loop lives in services/orchestrator-worker/src (src-first PYTHONPATH).
    # No control-plane trading module is copied into the worker image.
    "orchestrator-worker": 8,
    # PredExon HTTP and resource_usage live under services/unified-mcp/src.
    "unified-mcp": 1,
}

#: Services whose image is already limited to what it executes.
ISOLATED_SERVICES = frozenset({"unified-mcp", "orchestrator-worker", "event-dispatcher"})

#: Images that still `COPY app` wholesale. This set may only shrink.
WHOLESALE_APP_COPY = frozenset()


# --- closure walker ---------------------------------------------------------


def _imports_of(path: Path) -> set[str]:
    """Every module named by an import, at ANY scope.

    `ast.walk`, not `tree.body`: `dispatcher.py` has 13 function-local imports and
    `worker.py` 16, and a resolver that reads only module scope reports a clean
    closure for an image that fails on its first wake.
    """
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            found.add(node.module)
            # `from pkg import mod` — the name may itself be a module.
            found.update(f"{node.module}.{alias.name}" for alias in node.names)
    return found


def _resolve(module: str, roots: tuple[Path, ...]) -> Path | None:
    """Module name -> file, searched in image PYTHONPATH order."""
    rel = module.replace(".", "/")
    for root in roots:
        for candidate in (root / f"{rel}.py", root / rel / "__init__.py"):
            if candidate.is_file():
                return candidate
    return None


@lru_cache(maxsize=None)
def _app_closure_cached(service: str) -> frozenset[str]:
    """Walk once per service per session.

    Four services x ~97 files is ~400 `ast.parse` calls, and five tests below ask
    the same question. Uncached, three of them each took over the 1 s per-test
    ceiling in AGENTS.md on their own.
    """
    src_root = REPO / SERVICE_SRC_ROOTS[service]
    # Worker and dispatcher images put /blaxel/src first; MCP still searches
    # app/ first to match its Dockerfile.
    roots = (
        (src_root, APP)
        if service in {"orchestrator-worker", "event-dispatcher"}
        else (APP, src_root)
    )
    seen: set[Path] = set()
    queue = [REPO / SERVICE_ENTRYPOINTS[service]]
    while queue:
        current = queue.pop()
        if current in seen or not current.is_file():
            continue
        seen.add(current)
        for module in _imports_of(current):
            found = _resolve(module, roots)
            if found is not None and found not in seen:
                queue.append(found)
    return frozenset(
        f.relative_to(APP).as_posix() for f in seen if f.is_relative_to(APP)
    )


def app_closure(service: str) -> frozenset[str]:
    """Every `app/` file reachable from one service's entrypoint, as posix paths."""
    return _app_closure_cached(service)


# --- shared packages boundary -----------------------------------------------

#: Shared packages, each importable as a top-level module (`formatting.*`,
#: `contracts.*`, `vendors.*`). The whole point of Phase 1 is that these stay app-free, so
#: the boundary test is one direction: nothing under packages/ may resolve an
#: import inside app/.
PACKAGES = REPO / "packages"


def _package_sources() -> list[Path]:
    return sorted(
        list((PACKAGES / "contracts" / "src").rglob("*.py"))
        + list((PACKAGES / "formatting" / "src").rglob("*.py"))
        + list((PACKAGES / "vendors" / "src").rglob("*.py"))
    )


def _app_reach_of_packages() -> dict[str, set[str]]:
    offenders: dict[str, set[str]] = {}
    for path in _package_sources():
        reached: set[str] = set()
        for module in _imports_of(path):
            rel = module.replace(".", "/")
            if (APP / f"{rel}.py").is_file() or (APP / rel / "__init__.py").is_file():
                reached.add(module)
        if reached:
            offenders[path.relative_to(REPO).as_posix()] = reached
    return offenders


def _assign(path: Path, name: str) -> ast.expr | None:
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == name:
                    return node.value
        elif isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name) and node.target.id == name:
                return node.value
    return None


def env_keys_for(service_key: str) -> set[str]:
    """String literals in one SERVICE_KEYS entry of filter_blaxel_env.py.

    Parsed, not imported: `.agents/ops/` is not on the pythonpath and must not be
    put there just so a test can read one tuple.
    """
    path = REPO / ".agents" / "ops" / "filter_blaxel_env.py"
    literals: set[str] = set()
    for name in ("SHARED", service_key):
        value = _assign(path, name)
        if value is None:
            continue
        for node in ast.walk(value):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                literals.add(node.value)
    return literals


# --- image contents ---------------------------------------------------------


def test_every_blaxel_service_has_an_entrypoint_in_this_file() -> None:
    """A new service must be measured here before it can be deployed unnoticed."""
    on_disk = {
        d.name for d in BLAXEL.iterdir()
        if d.is_dir() and (d / "blaxel.toml").is_file()
    }
    assert on_disk == set(SERVICE_ENTRYPOINTS), (
        "blaxel/*/blaxel.toml and SERVICE_ENTRYPOINTS in "
        "tests/contract/test_service_isolation.py disagree:\n"
        f"  on disk only: {sorted(on_disk - set(SERVICE_ENTRYPOINTS))}\n"
        f"  in this file only: {sorted(set(SERVICE_ENTRYPOINTS) - on_disk)}"
    )


def test_unified_mcp_source_lives_under_services() -> None:
    """cleanup.md: blaxel/unified-mcp is deployment-only; source is services/."""
    src = REPO / "services" / "unified-mcp" / "src"
    assert (src / "main.py").is_file(), (
        "services/unified-mcp/src/main.py is the Unified MCP entrypoint"
    )
    assert (src / "unified_mcp" / "manifest.py").is_file(), (
        "app/unified_mcp moved to services/unified-mcp/src/unified_mcp"
    )
    assert not (BLAXEL / "unified-mcp" / "src").exists(), (
        "blaxel/unified-mcp/src must not remain as a second executable copy"
    )
    dockerfile = (BLAXEL / "unified-mcp" / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY services/unified-mcp/src" in dockerfile, (
        "blaxel/unified-mcp/Dockerfile must copy services/unified-mcp/src"
    )
    assert "COPY blaxel/unified-mcp/src" not in dockerfile
    assert "COPY app/unified_mcp" not in dockerfile


def test_orchestrator_worker_source_lives_under_services() -> None:
    """Wake worker source is services/; blaxel/orchestrator-worker is deploy-only."""
    src = REPO / "services" / "orchestrator-worker" / "src"
    assert (src / "worker.py").is_file(), (
        "services/orchestrator-worker/src/worker.py is the sandbox entrypoint"
    )
    assert (src / "orchestrator" / "loop" / "run.py").is_file(), (
        "the wake loop moved to services/orchestrator-worker/src/orchestrator"
    )
    assert not (BLAXEL / "orchestrator-worker" / "src").exists(), (
        "blaxel/orchestrator-worker/src must not remain as a second executable copy"
    )
    dockerfile = (BLAXEL / "orchestrator-worker" / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY services/orchestrator-worker/src" in dockerfile, (
        "blaxel/orchestrator-worker/Dockerfile must copy services/orchestrator-worker/src"
    )
    assert "COPY blaxel/orchestrator-worker/src" not in dockerfile
    assert not any(
        line.strip().startswith("COPY app ") or line.strip() == "COPY app"
        for line in dockerfile.splitlines()
    ), "orchestrator-worker must not COPY app wholesale"
    assert "COPY app/trading" not in dockerfile, (
        "orchestrator-worker must receive trading decision helpers from services/, "
        "not a control-plane trading module"
    )


def test_event_dispatcher_source_lives_under_services() -> None:
    """Dispatcher source is services/; blaxel/event-dispatcher is deploy-only."""
    src = REPO / "services" / "event-dispatcher" / "src"
    assert (src / "main.py").is_file(), (
        "services/event-dispatcher/src/main.py is the dispatcher entrypoint"
    )
    assert (src / "hydrate_store.py").is_file(), (
        "the GET-only hydrate reader lives next to the dispatcher process"
    )
    assert (src / "sandbox_client.py").is_file(), (
        "wake/interrupt/occupancy HTTP lives next to the dispatcher process"
    )
    assert not (BLAXEL / "event-dispatcher" / "src").exists(), (
        "blaxel/event-dispatcher/src must not remain as a second executable copy"
    )
    dockerfile = (BLAXEL / "event-dispatcher" / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY services/event-dispatcher/src" in dockerfile, (
        "blaxel/event-dispatcher/Dockerfile must copy services/event-dispatcher/src"
    )
    assert "COPY blaxel/event-dispatcher/src" not in dockerfile
    assert not any(
        line.strip().startswith("COPY app ") or line.strip() == "COPY app"
        for line in dockerfile.splitlines()
    ), "event-dispatcher must not COPY app wholesale"
    assert "COPY app/core/telemetry.py" in dockerfile
    assert "unified-mcp" not in dockerfile


def test_control_plane_does_not_import_worker_loop() -> None:
    """The API process must not import the sandbox worker as a library.

    Boundary is HTTP + packages/contracts. A `from worker import`,
    `orchestrator.*` or `services.orchestrator` edge would turn the worker tree
    into a hidden shared package and put wake-loop code back on the control
    plane — and since the deployed control plane does not ship
    services/orchestrator-worker, it would only ever resolve under pytest.
    """
    offenders: list[str] = []
    for path in APP.rglob("*.py"):
        rel = path.relative_to(APP).as_posix()
        for module in _imports_of(path):
            if module == "worker" or module.startswith("worker."):
                offenders.append(f"{rel} -> {module}")
            if module == "orchestrator" or module.startswith("orchestrator."):
                offenders.append(f"{rel} -> {module}")
            if module.startswith("services.orchestrator"):
                offenders.append(f"{rel} -> {module}")
    assert not offenders, (
        "control-plane app/ imported the orchestrator-worker library:\n  "
        + "\n  ".join(offenders)
    )


def test_no_control_plane_module_imports_the_mcp_client() -> None:
    """Control-plane code reaches vendor tools through app/clients/vendor_tools.py,
    which runs them in this process. An importer of unified_mcp.client is a
    frontend path that hops through MCP unseen."""
    # Parse only files that name the package at all: ast.parse of all of app/
    # is what puts a scan like this over the 1 s per-test ceiling.
    candidates = [
        path
        for path in APP.rglob("*.py")
        if "unified_mcp" in path.read_text(encoding="utf-8")
    ]
    offenders = sorted(
        f"{path.relative_to(APP).as_posix()} -> {module}"
        for path in candidates
        for module in _imports_of(path)
        if module == "unified_mcp.client" or module.startswith("unified_mcp.client.")
    )
    assert not offenders, (
        "app/ imports unified_mcp.client; vendor tools run in-process through "
        "app/clients/vendor_tools.py:\n  " + "\n  ".join(offenders)
    )


def test_every_deploy_path_carries_the_vendor_package() -> None:
    """Both processes import vendors.*: the control plane via Procfile, Unified
    MCP via its image. pytest.ini supplies the root in tests, so a missing one
    would only show up as a boot crash."""
    procfile = (REPO / "Procfile").read_text(encoding="utf-8")
    assert "packages/vendors/src" in procfile, "Procfile PYTHONPATH lacks packages/vendors/src"
    dockerfile = (BLAXEL / "unified-mcp" / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY packages/vendors " in dockerfile, (
        "blaxel/unified-mcp/Dockerfile does not copy packages/vendors"
    )
    assert "/blaxel/packages/vendors/src" in dockerfile, (
        "blaxel/unified-mcp/Dockerfile PYTHONPATH lacks /blaxel/packages/vendors/src"
    )


def test_wholesale_app_copy_set_only_shrinks() -> None:
    """`COPY app` is what makes the closure unbounded. Adding one is a regression."""
    offenders = {
        d.name for d in BLAXEL.iterdir()
        if (d / "Dockerfile").is_file()
        and any(
            line.strip().startswith("COPY app ") or line.strip() == "COPY app"
            for line in (d / "Dockerfile").read_text(encoding="utf-8").splitlines()
        )
    }
    assert offenders <= WHOLESALE_APP_COPY, (
        "A Blaxel Dockerfile added `COPY app` wholesale. Copy only the files the "
        "service executes, as blaxel/unified-mcp/Dockerfile does. New offenders: "
        f"{sorted(offenders - WHOLESALE_APP_COPY)}"
    )


def test_toml_env_pythonpath_does_not_shadow_dockerfile() -> None:
    """A toml [env] PYTHONPATH overrides the image ENV, which is how the
    dispatcher lost packages/contracts and crash-looped on boot."""
    offenders = {}
    for service in sorted(SERVICE_ENTRYPOINTS):
        service_dir = BLAXEL / service
        dockerfile = (service_dir / "Dockerfile").read_text(encoding="utf-8")
        image_path = None
        for line in dockerfile.splitlines():
            stripped = line.strip()
            if stripped.startswith("PYTHONPATH="):
                image_path = stripped.split("=", 1)[1].rstrip("\\").strip()
                break
        assert image_path, f"{service}/Dockerfile has no ENV PYTHONPATH to shadow"
        env = tomllib.loads((service_dir / "blaxel.toml").read_text(encoding="utf-8")).get("env", {})
        if "PYTHONPATH" in env and env["PYTHONPATH"] != image_path:
            offenders[service] = (env["PYTHONPATH"], image_path)
    assert not offenders, (
        "A blaxel.toml [env] PYTHONPATH disagrees with its Dockerfile ENV "
        "PYTHONPATH; the toml wins at runtime and shadows the packages/ entries, "
        f"making `contracts` unimportable: {offenders}"
    )


def test_event_dispatcher_scaling_matches_proven_single_replica_config() -> None:
    """maxScale=0 scaled the always-on dispatcher to zero and failed the
    rollout; the proven pairing (old trigger-ingestion agent) is maxScale=1
    with minScale=0, and the dispatcher toml must hold exactly that."""
    runtime = tomllib.loads(
        (BLAXEL / "event-dispatcher" / "blaxel.toml").read_text(encoding="utf-8")
    ).get("runtime", {})
    got = {k: runtime.get(k) for k in ("maxScale", "minScale")}
    assert got == {"maxScale": 1, "minScale": 0}, (
        "blaxel/event-dispatcher/blaxel.toml [runtime] lost the proven scaling "
        f"pairing maxScale=1/minScale=0 (old trigger-ingestion config): {got}. "
        "maxScale=0 lets the platform run zero replicas, which scaled the "
        "always-on dispatcher away and marked the deployment FAILED."
    )


def test_service_import_closure_stays_within_budget() -> None:
    """Reach per service, against CLOSURE_BUDGET in this file."""
    grew = {
        service: (len(app_closure(service)), budget)
        for service, budget in CLOSURE_BUDGET.items()
        if len(app_closure(service)) > budget
    }
    assert not grew, (
        "A service now reaches more of app/ than CLOSURE_BUDGET in "
        "tests/contract/test_service_isolation.py records. Either the import is "
        f"unnecessary, or lower the budget in the same commit: {grew}"
    )


def test_closure_budget_is_not_stale() -> None:
    """The ratchet only works if a win is recorded. Shrinking must edit the number."""
    shrank = {
        service: (len(app_closure(service)), budget)
        for service, budget in CLOSURE_BUDGET.items()
        if len(app_closure(service)) < budget
    }
    assert not shrank, (
        "A service reaches LESS of app/ than CLOSURE_BUDGET records — good. Lower "
        "the budget in tests/contract/test_service_isolation.py in this commit so "
        f"the gain cannot be silently given back: {shrank}"
    )


def test_isolated_services_reach_no_risky_module() -> None:
    """The services that have already been narrowed must stay narrow."""
    for service in sorted(ISOLATED_SERVICES):
        reached = sorted(app_closure(service) & RISKY_MODULES)
        assert not reached, (
            f"{service} is in ISOLATED_SERVICES but its entrypoint "
            f"({SERVICE_ENTRYPOINTS[service]}) now reaches credential-bearing "
            f"modules in app/: {reached}"
        )


def test_risky_module_reach_is_inventoried_not_discovered() -> None:
    """Non-isolated services pin their credential-module set by name.

    Pinning the exact set rather than a number means a change that swaps one risky
    module for another cannot pass — and the eventual fix shows up as a deletion
    from this list rather than as an unexplained smaller integer.
    """
    expected_by_service: dict[str, frozenset[str]] = {}
    for service in sorted(set(SERVICE_ENTRYPOINTS) - ISOLATED_SERVICES):
        reached = frozenset(app_closure(service) & RISKY_MODULES)
        expected = expected_by_service[service]
        assert reached == expected, (
            f"{service}'s reach into credential-bearing app/ modules changed. "
            "Update expected_by_service or ISOLATED_SERVICES in "
            f"tests/contract/test_service_isolation.py.\n  now: {sorted(reached)}\n"
            f"  recorded: {sorted(expected)}"
        )


# --- shared packages boundary -----------------------------------------------


def test_shared_packages_never_import_app() -> None:
    """cleanup.md Phase 1: packages/ is the app-free layer every image shares.

    One import back into app/ is the boundary gone: the next image that copies
    the package silently copies the control plane with it. Assert per module,
    not per file count, so the offender is named in the failure.
    """
    offenders = _app_reach_of_packages()
    assert not offenders, (
        "packages/contracts, packages/formatting or packages/vendors imports an app/ module. "
        "The shared packages must stay app-free (cleanup.md Phase 1):\n  "
        + "\n  ".join(
            f"{path} -> {sorted(reached)}" for path, reached in sorted(offenders.items())
        )
    )


# --- shared contract DTOs (cleanup.md Phase 1) ------------------------------
#
# Each DTO below crosses a process boundary (control plane, dispatcher,
# sandbox, Unified MCP) as a serializable dict. The contract each test pins
# is: packages/contracts X ``to_dict``/``from_dict`` round-trips the same
# DTO, and required fields reject. Imports are function-local so this file
# stays hermetic (ast+Path only) at module scope.


def test_agent_snapshot_v1_round_trips_through_wire_dicts() -> None:
    from contracts.runtime.agent_snapshot import AgentSnapshotV1

    snapshot = AgentSnapshotV1(
        user_id="user-1",
        agent_id="agent-1",
        agent_name="Oxion",
        status="testing",
        version=9,
        trading_mode="paper",
        max_slots=3,
        allowed_tools=["find_markets", "open_position"],
        runtime_config={"agent_id": "agent-1", "name": "Oxion"},
        graphs=[{"graph_id": "graph-1", "priority": 1, "zep_user_id": "zep-1"}],
        llm_provider="deepseek",
        model="DeepSeek-V4-Pro",
        user_prompt="trade oil",
        scoring_policy={"min_edge": 0.02},
        runtime_generation=2,
    )
    restored = AgentSnapshotV1.from_dict(snapshot.to_dict())
    assert restored.to_dict() == snapshot.to_dict(), (
        "contracts.runtime.agent_snapshot and its to_dict/from_dict must agree "
        "on every boundary field"
    )
    assert restored.status == "testing"


def test_agent_snapshot_v1_rejects_a_missing_owner() -> None:
    import pytest

    from contracts.base import ContractsValidationError
    from contracts.runtime.agent_snapshot import AgentSnapshotV1

    with pytest.raises(ContractsValidationError):
        AgentSnapshotV1.from_dict({"status": "active"})


def test_dispatcher_update_v1_carries_its_snapshot_round_trip() -> None:
    from contracts.events.dispatcher_updates import DispatcherUpsertV1
    from contracts.runtime.agent_snapshot import AgentSnapshotV1

    update = DispatcherUpsertV1(
        dispatch_id="disp-1",
        user_id="user-1",
        agent_id="agent-1",
        trigger_id="trig-1",
        snapshot=AgentSnapshotV1(
            user_id="user-1",
            agent_id="agent-1",
            status="testing",
            llm_provider="deepseek",
            model="DeepSeek-V4-Pro",
        ),
    )
    restored = DispatcherUpsertV1.from_dict(update.to_dict())
    assert restored.snapshot is not None
    assert restored.snapshot.agent_id == "agent-1"
    assert restored.snapshot.status == "testing"
    assert restored.dispatch_id == "disp-1", (
        "contracts.events.dispatcher_updates plus contracts.runtime.agent_snapshot "
        "must round-trip the embedded snapshot unchanged"
    )


def test_wake_envelope_v1_requires_snapshot_and_capability() -> None:
    import pytest

    from contracts.base import ContractsValidationError
    from contracts.events.wake import WakeEnvelopeV1
    from contracts.runtime.agent_snapshot import AgentSnapshotV1

    envelope = WakeEnvelopeV1(
        dispatch_id="disp-1",
        event_id="evt-1",
        trigger_id="trig-1",
        user_id="user-1",
        agent_id="agent-1",
        capability_token="tok",
        snapshot=AgentSnapshotV1(user_id="user-1", agent_id="agent-1"),
    )
    assert WakeEnvelopeV1.from_dict(envelope.to_dict()).event_id == "evt-1"
    stripped = {k: v for k, v in envelope.to_dict().items() if k != "capability_token"}
    with pytest.raises(ContractsValidationError):
        WakeEnvelopeV1.from_dict(stripped)


def test_wake_completed_and_usage_v1_round_trip() -> None:
    from contracts.events.wake import UsageReportedV1, WakeCompletedV1

    usage = UsageReportedV1(
        report_id="usage-1", user_id="user-1", agent_id="agent-1", tokens_in=12
    )
    completed = WakeCompletedV1(
        dispatch_id="disp-1",
        event_id="evt-1",
        user_id="user-1",
        agent_id="agent-1",
        run_id="run-1",
        usage=usage,
    )
    restored = WakeCompletedV1.from_dict(completed.to_dict())
    assert restored.usage is not None and restored.usage.tokens_in == 12, (
        "contracts.events.wake must round-trip WakeCompletedV1 including its "
        "nested UsageReportedV1"
    )


def test_order_intent_and_result_v1_round_trip_one_intent() -> None:
    from contracts.runtime.orders import OrderIntentV1, OrderResultV1

    intent = OrderIntentV1(
        intent_id="intent-1",
        user_id="user-1",
        agent_id="agent-1",
        trading_mode="live",
        operations=[
            {"operation_id": "reconcile-1", "kind": "reconcile"},
            {
                "operation_id": "enter-1",
                "kind": "enter",
                "condition_id": "cond-1",
                "side": "YES",
                "stake_usd": 25.0,
                "max_entry_price": 0.62,
            },
        ],
    )
    restored_intent = OrderIntentV1.from_dict(intent.to_dict())
    assert restored_intent.operations == intent.operations, (
        "contracts.runtime.orders must round-trip ordered high-level operations "
        "without adding executable venue fields"
    )
    result = OrderResultV1(
        intent_id="intent-1",
        user_id="user-1",
        agent_id="agent-1",
        order_id="order-1",
        status="accepted",
    )
    assert OrderResultV1.from_dict(result.to_dict()).status == "accepted", (
        "contracts.runtime.orders must round-trip OrderIntentV1 and "
        "OrderResultV1 against the same intent id"
    )


def test_run_payload_round_trips_the_execution_intent() -> None:
    """The worker's report and the control plane's parse keep one venue-free intent."""
    from contracts.runtime.run import RunPayload

    intent = {
        "version": 1,
        "intent_id": "intent-1",
        "user_id": "user-1",
        "agent_id": "agent-1",
        "trading_mode": "paper",
        "operations": [
            {
                "operation_id": "exit-1",
                "kind": "exit",
                "position_id": "sim-1",
                "reason": "market_closed",
                "exit_price": 1.0,
            }
        ],
    }
    payload = {
        "run": {
            "run_id": "run-1",
            "user_id": "user-1",
            "agent_id": "agent-1",
            "trigger_id": "trigger-1",
            "event_id": "event-1",
            "utc_now": "2026-09-22T00:00:00Z",
        },
        "execution_intent": intent,
    }
    received = RunPayload.from_dict(RunPayload.from_dict(payload).to_dict())
    assert received.execution_intent == intent, (
        "contracts.runtime.run.RunPayload must carry execution_intent from the "
        "worker's report (orchestrator.loop.record) to the control plane's parse "
        "(api.routers.internal_runtime) unchanged"
    )


def test_run_payload_round_trips_a_decisions_market_title() -> None:
    """Worker decisions keep the human market label at the control-plane seam."""
    from contracts.runtime.run import RunPayload

    payload = {
        "run": {
            "run_id": "run-1",
            "user_id": "user-1",
            "agent_id": "agent-1",
            "trigger_id": "trigger-1",
            "event_id": "event-1",
            "utc_now": "2026-10-06T00:00:00Z",
        },
        "decisions": [
            {
                "decision_id": "decision-1",
                "run_id": "run-1",
                "user_id": "user-1",
                "agent_id": "agent-1",
                "trigger_id": "trigger-1",
                "action": "enter_position",
                "title": "Will the market close above 100?",
            }
        ],
    }

    received = RunPayload.from_dict(RunPayload.from_dict(payload).to_dict())

    assert received.decisions[0].title == "Will the market close above 100?", (
        "contracts.runtime.run.DecisionRecord must carry the market title from "
        "orchestrator.loop.record to api.routers.internal_runtime"
    )


def test_notification_requested_v1_keeps_its_dedupe_key() -> None:
    from contracts.events.notifications import NotificationRequestedV1

    notification = NotificationRequestedV1(
        notification_key="close:pos-1:3",
        user_id="user-1",
        event_type="closed",
    )
    restored = NotificationRequestedV1.from_dict(notification.to_dict())
    assert restored.notification_key == "close:pos-1:3", (
        "contracts.events.notifications must round-trip the notification_key "
        "untouched — it is the no-duplicate-delivery guarantee"
    )


def test_capability_token_dto_agrees_with_the_wire_verifier() -> None:
    from contracts.security.capability_token_dto import CapabilityTokenV1

    minted = CapabilityTokenV1.mint(agent_id="agent-1", tool_catalog=["find_markets"])
    assert minted.verify(), "a freshly minted CapabilityTokenV1 must verify"
    parsed = CapabilityTokenV1.from_dict(minted.to_dict())
    assert parsed.to_token() == minted.to_token()
    expired = CapabilityTokenV1.mint(
        agent_id="agent-1", tool_catalog=["find_markets"], ttl_s=-120
    )
    assert not expired.verify(), (
        "contracts.security.capability_token_dto must agree with "
        "contracts.security.capability_tokens on expiry rejection"
    )


# --- credential grants ------------------------------------------------------


def test_every_service_has_an_env_allowlist() -> None:
    """A service with no entry in filter_blaxel_env.py cannot be deployed safely."""
    path = REPO / ".agents" / "ops" / "filter_blaxel_env.py"
    value = _assign(path, "SERVICE_KEYS")
    assert value is not None, "SERVICE_KEYS not found in .agents/ops/filter_blaxel_env.py"
    assert isinstance(value, ast.Dict)
    declared = {
        k.value for k in value.keys
        if isinstance(k, ast.Constant) and isinstance(k.value, str)
    }
    # filter_blaxel_env.py names the worker "orchestrator"; blaxel/ names its
    # directory "orchestrator-worker". One alias, spelled out rather than fuzzy-matched.
    aliases = {
        "orchestrator-worker": "orchestrator",
        "unified-mcp": "mcp",
    }
    needed = {aliases.get(s, s) for s in SERVICE_ENTRYPOINTS}
    assert needed <= declared, (
        "A Blaxel service under blaxel/ has no SERVICE_KEYS entry in "
        ".agents/ops/filter_blaxel_env.py, so `bl deploy -e` would hand it the "
        f"operator's whole .env: {sorted(needed - declared)}"
    )


def test_secret_grants_are_inventoried() -> None:
    """Which service may hold which secret. A new grant must be written down here.

    event-dispatcher is the only service parsing untrusted external input
    (NewsLiquid WSS frames) and it holds database root — that is the finding this
    inventory exists to keep visible, not to bless. Consolidating to one service
    put both concerns back together, which is the price paid for deleting the
    forward hop.
    """
    inventory = {
        # EXA_API_KEY: Unified MCP and the control plane (Brainstorm websearch
        # runs direct there; the control plane is not a Blaxel service, so it
        # has no row here). Asserted again below from the other direction.
        "MCP_KEYS": {"BL_API_KEY", "CONDUENCE_MCP_SIGNING_SECRET", "EXA_API_KEY"},
        "EVENT_DISPATCHER_KEYS": {
            "BL_API_KEY",
            "CONDUENCE_MCP_SIGNING_SECRET",
            "SUPABASE_SERVICE_ROLE_KEY",
            "CONDUENCE_WAKE_AUTH_TOKEN",
            # Same workspace key as BL_API_KEY under a name the platform does
            # not strip, so the self-heartbeat can authenticate at the gateway.
            # Widens no blast radius: BL_API_KEY is already granted here.
            "SELF_HEARTBEAT_TOKEN",
            # Tracing vendor key. Held here because the dispatcher creates the
            # pool fleet and _apply_signing_and_tracing copies this key into
            # every pool VM's creation env; a tracing key, not tenant data.
            "LANGSMITH_API_KEY",
            # Vendor credentials the WORKER needs, held here only because this
            # service is the one that creates the VM: _shared_sandbox_env reads
            # them from the creating process, and _sandbox_create_payload drops
            # empty values, so absent here means absent in the sandbox. The
            # dispatcher never calls Foundry or Zep itself. This grant is the
            # direct cost of moving provisioning out of the control plane; it
            # goes away if a VM ever fetches its own credentials at bootstrap.
            "AZURE_AI_FOUNDRY_API_KEY",
            "ZEP_API_KEY",
        },
        "ORCHESTRATOR_KEYS": {
            "BL_API_KEY",
            "CONDUENCE_MCP_SIGNING_SECRET",
            "CONDUENCE_WAKE_AUTH_TOKEN",
            # The worker is the one service that actually calls these.
            "AZURE_AI_FOUNDRY_API_KEY",
            "ZEP_API_KEY",
        },
    }
    tracked = {
        "SUPABASE_SERVICE_ROLE_KEY",
        "CONDUENCE_MCP_SIGNING_SECRET",
        "BL_API_KEY",
        "CONDUENCE_WAKE_AUTH_TOKEN",
        "STRIPE_SECRET_KEY",
        "EXA_API_KEY",
        "SELF_HEARTBEAT_TOKEN",
        "LANGSMITH_API_KEY",
        "AZURE_AI_FOUNDRY_API_KEY",
        "ZEP_API_KEY",
    }
    for name, expected in inventory.items():
        actual = env_keys_for(name) & tracked
        assert actual == expected, (
            f"{name} in .agents/ops/filter_blaxel_env.py grants a different secret "
            "set than tests/contract/test_service_isolation.py records.\n"
            f"  granted: {sorted(actual)}\n  recorded: {sorted(expected)}"
        )


def test_worker_services_receive_dispatcher_completion_url() -> None:
    """The services that create workers must pass their completion endpoint."""
    assert "EVENT_DISPATCHER_URL" in env_keys_for("EVENT_DISPATCHER_KEYS"), (
        "event-dispatcher and its pool workers must agree on completion routing"
    )
    assert "EVENT_DISPATCHER_URL" in env_keys_for("ORCHESTRATOR_KEYS"), (
        "orchestrator-created workers must agree on completion routing"
    )


def test_no_blaxel_service_but_mcp_holds_the_exa_key() -> None:
    """filter_blaxel_env.py's own docstring rule, asserted rather than requested.
    The control plane holds it too, but is deployed outside Blaxel."""
    for name in ("INGESTION_KEYS", "ORCHESTRATOR_KEYS"):
        assert "EXA_API_KEY" not in env_keys_for(name), (
            f"EXA_API_KEY appears in {name}. .agents/ops/filter_blaxel_env.py "
            "documents it as Unified MCP and control plane only."
        )


def _async_method_names(path: Path, class_name: str) -> set[str]:
    """Names of ``async def`` methods on one class, by parsing only."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            return {
                child.name
                for child in node.body
                if isinstance(child, ast.AsyncFunctionDef)
            }
    return set()


def test_dispatcher_entrypoint_awaits_every_dispatcher_coroutine_it_calls() -> None:
    """A missing `await` made the occupancy backstop a no-op that only logged.

    `EventDispatcher.refresh_occupancy` in blaxel/event-dispatcher/src/dispatch.py
    is `async def`; blaxel/event-dispatcher/src/main.py called it bare and then
    subscripted the coroutine, so every 300s tick raised
    "'coroutine' object is not subscriptable" and no leaked slot was ever
    reclaimed. The completion POST is the only other release path, so an agent
    whose worker missed one report lost that capacity until restart.
    """
    src = REPO / "services" / "event-dispatcher" / "src"
    coroutines = _async_method_names(src / "dispatch.py", "EventDispatcher")
    assert "refresh_occupancy" in coroutines, (
        "services/event-dispatcher/src/dispatch.py no longer defines "
        "EventDispatcher.refresh_occupancy as async — this contract is stale"
    )

    tree = ast.parse((src / "main.py").read_text(encoding="utf-8"))
    awaited = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Await)}
    # A coroutine handed to the scheduler is deliberately not awaited here.
    scheduled: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr in ("create_task", "ensure_future", "gather"):
                scheduled.update(id(arg) for arg in node.args)

    unawaited = [
        f"{node.func.attr}() at main.py:{node.lineno}"
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in coroutines
        and id(node) not in awaited
        and id(node) not in scheduled
    ]
    assert not unawaited, (
        "services/event-dispatcher/src/main.py calls a coroutine defined by "
        "EventDispatcher in services/event-dispatcher/src/dispatch.py without "
        f"awaiting or scheduling it: {unawaited}"
    )


def _getenv_chains(func: ast.FunctionDef) -> list[set[str]]:
    """One set per value expression: the names it tries, in `or` order.

    A chain is satisfied if ANY of its names is granted, which is what
    ``os.getenv(A) or os.getenv(B)`` actually means.
    """
    chains: list[set[str]] = []
    for node in ast.walk(func):
        if not isinstance(node, ast.Dict):
            continue
        for value in node.values:
            names = {
                call.args[0].value
                for call in ast.walk(value)
                if isinstance(call, ast.Call)
                and isinstance(call.func, ast.Attribute)
                and call.func.attr == "getenv"
                and call.args
                and isinstance(call.args[0], ast.Constant)
                and isinstance(call.args[0].value, str)
            }
            if names:
                chains.append(names)
    return chains


def test_dispatcher_holds_every_credential_it_stamps_onto_a_pool_vm() -> None:
    """The fleet's creator must hold what creation copies, or the VM gets nothing.

    `_shared_sandbox_env` in app/fleet/manager.py builds each
    pool VM's env from `os.getenv` on the CREATING process, and
    `_sandbox_create_payload` drops empty values — so a credential the creator
    lacks is not blank in the sandbox, it is absent. Provisioning moved from
    the control plane, which holds everything, into the event dispatcher, which
    held almost none of it: every worker built its Foundry client with an empty
    key and every wake died on the OpenAI SDK's "Missing credentials" before a
    single tool was planned.

    Only credentials and endpoints are checked. Tuning knobs fall back to
    literal defaults, so their absence is a slower fleet, not a dead one.
    """
    manager = ast.parse(
        (REPO / "app" / "fleet" / "manager.py").read_text(
            encoding="utf-8"
        )
    )
    shared = next(
        (
            node
            for node in ast.walk(manager)
            if isinstance(node, ast.FunctionDef) and node.name == "_shared_sandbox_env"
        ),
        None,
    )
    assert shared is not None, (
        "app/fleet/manager.py no longer defines "
        "_shared_sandbox_env — this contract is stale"
    )

    granted = env_keys_for("EVENT_DISPATCHER_KEYS")
    load_bearing = ("_API_KEY", "_TOKEN", "_SECRET", "_ENDPOINT", "_URL")
    ungranted = [
        sorted(chain)
        for chain in _getenv_chains(shared)
        if any(n.endswith(load_bearing) for n in chain) and not (chain & granted)
    ]
    assert not ungranted, (
        "app/fleet/manager.py::_shared_sandbox_env reads these "
        "to stamp onto every pool VM, but EVENT_DISPATCHER_KEYS in "
        ".agents/ops/filter_blaxel_env.py grants no name in the chain — the "
        f"dispatcher creates the fleet, so each VM gets nothing: {ungranted}"
    )

    # Read at import as the MCP_URL constant rather than inside the function,
    # so the walk above cannot see it.
    assert "UNIFIED_MCP_URL" in granted, (
        "MCP_URL in app/fleet/manager.py is os.getenv("
        "'UNIFIED_MCP_URL') at module scope, and the dispatcher imports that "
        "module to create pool VMs. Ungranted, every VM is created pointing at "
        "an empty Unified MCP endpoint."
    )


def test_config_snapshot_never_reaches_the_zep_sdk_the_dispatcher_lacks() -> None:
    """The dispatcher builds wake config, and its image has no zep-cloud.

    `app/agents/lifecycle.py` is what the event dispatcher calls to
    hydrate a snapshot, and it used to import `graph.zep_client` for one pure
    identifier helper. That module imports `zep_cloud` at module scope, which
    `blaxel/event-dispatcher/requirements.txt` does not install: every snapshot
    load raised ModuleNotFoundError, the envelope shipped with no `config`, and
    the wake died on "sandbox config snapshot missing". The helpers now live in
    `app/graph/identity.py`, which imports no SDK.
    """
    reqs = (REPO / "blaxel" / "event-dispatcher" / "requirements.txt").read_text(
        encoding="utf-8"
    )
    assert "zep" not in reqs.lower(), (
        "blaxel/event-dispatcher/requirements.txt now ships a Zep package. If "
        "that is deliberate, this contract is stale; if not, the dispatcher is "
        "carrying an SDK it never calls."
    )

    identity = ast.parse(
        (REPO / "app" / "graph" / "identity.py").read_text(encoding="utf-8")
    )
    reached = {
        (node.module or "")
        for node in ast.walk(identity)
        if isinstance(node, ast.ImportFrom)
    } | {
        alias.name
        for node in ast.walk(identity)
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    assert not any(name.startswith("zep") for name in reached), (
        "app/graph/identity.py imports the Zep SDK. It exists precisely so a "
        f"service without zep-cloud can derive an identifier: {sorted(reached)}"
    )

    lifecycle = ast.parse(
        (REPO / "app" / "agents" / "lifecycle.py").read_text(
            encoding="utf-8"
        )
    )
    offenders = [
        f"line {node.lineno}"
        for node in ast.walk(lifecycle)
        if isinstance(node, ast.ImportFrom) and (node.module or "") == "graph.zep_client"
    ]
    assert not offenders, (
        "app/agents/lifecycle.py imports graph.zep_client at "
        f"{offenders}. The event dispatcher calls config_snapshot from this "
        "module and does not install zep-cloud — import graph.identity instead."
    )
