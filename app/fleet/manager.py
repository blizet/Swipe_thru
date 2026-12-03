"""Blaxel SandboxManager — wake sandboxes and reconcile pool node bindings.

Every agent is pooled: placement is decided per wake by claiming a slot on
the shared research/book fleets provisioned by ops tooling, never
by a sandbox this manager owns and provisions itself. The control plane is
the only holder of ``BL_WORKSPACE`` / ``BL_API_KEY``. Sandboxes never
receive those credentials. Isolation between agents is logical (agent-keyed
state + fair scheduling), not a second VM.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from dataclasses import dataclass
from typing import Any

from agents.config import AgentConfig
from fleet.route_store import (
    AgentModelBinding,
    RouteStoreError,
    get_route_store,
)
# Re-exported: callers across the control plane, the wake worker, trigger
# ingestion, tests and eval harnesses import these from here. The
# implementations live in an import-safe module so the Blaxel-hosted MCP can
# verify tokens without pulling AgentConfig and the loop.
from contracts.security.capability_tokens import (  # noqa: F401
    mint_capability_token,
    remint_capability_token,
    verify_capability_token,
)
from core.telemetry import (
    Timer,
    agent_trace_attrs,
    incr,
    set_span_attrs,
    traced_span_async,
)

logger = logging.getLogger(__name__)

WAKE_PORT = 3000
ORCHESTRATOR_IMAGE = (
    os.getenv("BLAXEL_ORCHESTRATOR_IMAGE") or "blaxel/py-app:latest"
).strip()
# BLAXEL_ORCHESTRATOR_IMAGE should be the deployed sandbox template image
# (e.g. sandbox/conduence-orchestrator:<rev>). Every pool node is provisioned
# from this image; see pool.pool_image().
MCP_URL = (os.getenv("UNIFIED_MCP_URL") or "").rstrip("/")
ORCHESTRATOR_REGION = (
    os.getenv("BL_REGION") or os.getenv("BLAXEL_ORCHESTRATOR_REGION") or "us-pdx-1"
).strip()


def _timeout_from_env(name: str, default: float) -> float:
    """Read a positive operation timeout without making malformed env fatal."""
    try:
        value = float(os.getenv(name) or default)
        return value if value > 0 else default
    except ValueError:
        return default


def _epoch_from_iso(value: str) -> float | None:
    """Parse a Blaxel ``createdAt`` into epoch seconds, or None if unusable."""
    raw = str(value or "").strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        from datetime import datetime

        return datetime.fromisoformat(raw).timestamp()
    except ValueError:
        return None


def _memory_mb_from_env(default: int = 2048) -> int:
    """Read sandbox memory MB without making a malformed env fatal."""
    try:
        value = int(os.getenv("BLAXEL_ORCHESTRATOR_MEMORY_MB") or default)
        return value if value > 0 else default
    except ValueError:
        return default


def _blaxel_configured() -> bool:
    """True when sandbox wake via Blaxel SDK is available.

    Local/control-plane needs ``BL_WORKSPACE`` + ``BL_API_KEY``. On Blaxel-hosted
    agents the platform injects workspace auth and often strips ``BL_API_KEY``.
    """
    if (os.getenv("BLAXEL_WAKE_ENABLED") or "").strip().lower() in {"1", "true", "yes"}:
        return True
    # Trigger ingestion / production agents always wake via Blaxel SDK.
    if (os.getenv("CONDUENCE_ENV") or "").strip().lower() == "production":
        return True
    workspace = (os.getenv("BL_WORKSPACE") or "").strip()
    api_key = (os.getenv("BL_API_KEY") or "").strip()
    return bool(workspace and api_key)


def _meta_value(meta: Any, *keys: str) -> str:
    """Read an attribute/key from Blaxel Metadata (object or dict)."""
    if meta is None:
        return ""
    for key in keys:
        if isinstance(meta, dict):
            raw = meta.get(key)
        else:
            raw = getattr(meta, key, None)
        if raw is None:
            continue
        # Blaxel Unset sentinel has no useful string form.
        if type(raw).__name__ == "Unset":
            continue
        text = str(raw).strip()
        if text and text not in {"Unset", "<Unset>"}:
            return text
    return ""


def _sandbox_id(sandbox: Any, fallback_name: str) -> str:
    """Stable sandbox id from SDK response (Metadata is not a dict)."""
    meta = getattr(sandbox, "metadata", None)
    return (
        _meta_value(meta, "external_id", "name", "id", "uid")
        or str(getattr(sandbox, "id", "") or "").strip()
        or fallback_name
    )


def _sandbox_url(sandbox: Any) -> str:
    """The sandbox's own public URL, if the SDK response carries one.

    Cannot be known before the sandbox is created (env is sent IN the create
    request), so this is read AFTER ``create_if_not_exists``/``get`` returns
    and pushed into the running worker separately — see ``push_runtime_env``.
    Same attribute path ``_wake_inner``'s own preview-URL fallback already
    reads (``manager.py``, the ``sandbox.fetch`` absent branch).
    """
    meta = getattr(sandbox, "metadata", None)
    return _meta_value(meta, "url")


def _sandbox_create_payload(
    *,
    name: str,
    image: str,
    env: dict[str, str],
    labels: dict[str, str],
    memory_mb: int | None = None,
    region: str | None = None,
) -> dict[str, Any]:
    """``region`` defaults to ``ORCHESTRATOR_REGION``. A pool node MUST pass
    its own region explicitly (``SANDBOX_POOL_REGION``): this default silently
    created every pool node in ``ORCHESTRATOR_REGION`` instead, leaving the
    fleet in a different region than the operator asked for. See
    the ops provisioner's ``ensure_pool_node``.
    """
    payload: dict[str, Any] = {
        "name": name,
        "image": image,
        "memory": int(memory_mb) if memory_mb and int(memory_mb) > 0 else _memory_mb_from_env(),
        "region": (str(region).strip() if region else "") or ORCHESTRATOR_REGION,
        "ports": [{"target": WAKE_PORT, "protocol": "HTTP"}],
        "labels": labels,
        # Always include CONDUENCE_MCP_SIGNING_SECRET when present on the
        # control plane (even if somehow empty after strip) so sandboxes never
        # silently fall through to the hardcoded "dev" signing secret.
        "envs": [
            {"name": k, "value": v}
            for k, v in env.items()
            if v or k == "CONDUENCE_MCP_SIGNING_SECRET"
        ],
    }
    return payload


def _sandbox_llm_timeout_env() -> dict[str, str]:
    """Forward provider stall budgets into the worker when the creator has them.

    ``filter_blaxel_env`` already grants these to the dispatcher, but without
    stamping them here the sandbox falls back to code defaults and never sees
    an override set in the fleet env. Empty values are omitted so
    ``_sandbox_create_payload`` does not have to drop them again.
    """
    out: dict[str, str] = {}
    for key in (
        "LLM_GROK_STALL_TIMEOUT_S",
        "LLM_GPT_STALL_TIMEOUT_S",
        "LLM_DEEPSEEK_STALL_TIMEOUT_S",
        "LLM_STALL_TIMEOUT_S",
        "LLM_CALL_CEILING_TIMEOUT_S",
    ):
        value = (os.getenv(key) or "").strip()
        if value:
            out[key] = value
    return out


def _shared_sandbox_env(*, memory_mb: int, slots: int) -> dict[str, str]:
    """Everything a worker needs that is identical on every sandbox we run.

    Split out so the per-user and pool builders cannot drift: a credential or
    an MCP knob added to one and missed on the other is a class of bug that
    only shows up as a half-working fleet.
    """
    return {
        "UNIFIED_MCP_URL": MCP_URL,
        "AZURE_AI_FOUNDRY_API_KEY": (
            os.getenv("AZURE_AI_FOUNDRY_API_KEY") or ""
        ).strip(),
        "AZURE_AI_FOUNDRY_ENDPOINT": (
            os.getenv("AZURE_AI_FOUNDRY_ENDPOINT") or ""
        ).strip(),
        "ZEP_API_KEY": (os.getenv("ZEP_API_KEY") or "").strip(),
        "WAKE_AUTH_TOKEN": os.getenv("CONDUENCE_WAKE_AUTH_TOKEN")
        or os.getenv("BL_API_KEY")
        or "",
        "CONTROL_PLANE_URL": (os.getenv("CONTROL_PLANE_URL") or "").rstrip("/"),
        # Wake-completion POST: where the dispatcher is and how to answer its
        # app-level Bearer gate. Unset in dev keeps the sandbox silent and the
        # occupancy poll does the releasing.
        "EVENT_DISPATCHER_URL": (os.getenv("EVENT_DISPATCHER_URL") or "").rstrip("/"),
        "EVENT_DISPATCHER_AUTH_TOKEN": (
            os.getenv("EVENT_DISPATCHER_AUTH_TOKEN")
            or os.getenv("INGESTION_AUTH_TOKEN")
            or ""
        ).strip(),
        "WAKE_PORT": str(WAKE_PORT),
        "PORT": str(WAKE_PORT),
        "MAX_CONCURRENT_WAKES": str(slots),
        "MEMORY_MB": str(int(memory_mb)),
        # Deliberately absent unless pinned: the worker derives one reserved
        # book lane per configured agent, and stamping a default here takes
        # its `explicit` branch and freezes every sandbox at one lane.
        **(
            {"MAX_BOOK_WAKES": os.getenv("ORCHESTRATOR_MAX_BOOK_WAKES", "").strip()}
            if (os.getenv("ORCHESTRATOR_MAX_BOOK_WAKES") or "").strip()
            else {}
        ),
        "BOOK_WAKE_MIN_INTERVAL_S": os.getenv("ORCHESTRATOR_BOOK_WAKE_MIN_INTERVAL_S")
        or "600",
        "MAX_BOOK_QUEUE_DEPTH": os.getenv("ORCHESTRATOR_MAX_BOOK_QUEUE_DEPTH") or "50",
        **_sandbox_llm_timeout_env(),
        **_sandbox_mcp_env(),
    }


def _apply_signing_and_tracing(env: dict[str, str], *, label: str) -> dict[str, str]:
    signing_secret = (os.getenv("CONDUENCE_MCP_SIGNING_SECRET") or "").strip()
    if not signing_secret:
        logger.error(
            "CONDUENCE_MCP_SIGNING_SECRET is unset — sandbox %s would "
            "fall back to the insecure 'dev' HMAC secret.",
            label,
        )
    else:
        env["CONDUENCE_MCP_SIGNING_SECRET"] = signing_secret
    ls_key = (
        os.getenv("LANGSMITH_API_KEY") or os.getenv("LANGCHAIN_API_KEY") or ""
    ).strip()
    if ls_key:
        env["LANGSMITH_API_KEY"] = ls_key
        env["LANGSMITH_TRACING"] = (
            os.getenv("LANGSMITH_TRACING")
            or os.getenv("LANGCHAIN_TRACING_V2")
            or "true"
        ).strip() or "true"
        env["LANGSMITH_PROJECT"] = (
            os.getenv("LANGSMITH_PROJECT")
            or os.getenv("LANGCHAIN_PROJECT")
            or "conduence-orchestrator"
        ).strip()
    return env


def _pool_sandbox_env(
    *, pool_index: int, memory_mb: int, total_slots: int
) -> dict[str, str]:
    """Worker env for a SHARED pool VM.

    No ``USER_ID``: this VM serves many tenants, so a single owner baked into
    the process is exactly the assumption pooling removes. The worker's
    identity fence therefore becomes "the envelope must carry a user_id",
    not "it must equal mine".

    ``MAX_CONCURRENT_WAKES`` is the node's whole slot count and is authoritative
    here in a way it never was per-user: the allocator already refused anything
    beyond it, so the worker applies no second limit of its own and a /config
    push can no longer resize a VM that other tenants are sharing.
    """
    env = {
        "POOL_SANDBOX_RUNTIME": "1",
        "POOL_INDEX": str(int(pool_index)),
        "POOL_IMAGE_VERSION": (
            os.getenv("SANDBOX_POOL_IMAGE") or ""
        ).strip() or ORCHESTRATOR_IMAGE,
        "BL_SERVICE_NAME": f"conduence-pool-{int(pool_index):03d}"[:60],
        # No AGENT_STATE_* here any more. A pool node used to mount the Agent
        # Drive at /{user_id} and read config.json / book.json from it, because
        # a wake floats to whichever node is free and that node might never have
        # seen the agent. The wake envelope carries config and open positions
        # now, so there is nothing to mount and no version check to get wrong.
        **_shared_sandbox_env(memory_mb=memory_mb, slots=max(1, int(total_slots))),
    }
    return _apply_signing_and_tracing(env, label=f"pool {pool_index}")


def _sandbox_mcp_env() -> dict[str, str]:
    """Env vars sandboxes need to call the private Unified MCP URL.

    ``MCP_GATEWAY_TOKEN`` must be a Blaxel API key/JWT for
    ``X-Blaxel-Authorization``. Never inject ``UNIFIED_MCP_SERVICE_TOKEN``
    there — Blaxel returns ``JWT error: InvalidToken`` (401).
    """
    # Prefer a dedicated gateway token; fall back to Blaxel API key without
    # exposing it under the BL_API_KEY name inside the sandbox.
    #
    # SELF_HEARTBEAT_TOKEN is third because this function runs *inside the
    # event dispatcher*, which has neither of the first two: it is deliberately
    # denied MCP_GATEWAY_TOKEN, and the platform strips BL_API_KEY (see the
    # module docstring above). Both therefore resolved to "" and every sandbox
    # was created with an empty gateway token -- which is why the workers'
    # wake-complete POSTs and self-heartbeats both answered 401, leaving slot
    # release to the 5-minute occupancy poll.
    gateway = (
        os.getenv("MCP_GATEWAY_TOKEN")
        or os.getenv("BL_API_KEY")
        or os.getenv("SELF_HEARTBEAT_TOKEN")
        or ""
    ).strip()
    return {
        "MCP_GATEWAY_TOKEN": gateway,
        "UNIFIED_MCP_SERVICE_TOKEN": (os.getenv("UNIFIED_MCP_SERVICE_TOKEN") or "").strip(),
        "BL_WORKSPACE": (os.getenv("BL_WORKSPACE") or "").strip(),
    }


@dataclass
class ProvisionResult:
    model: AgentModelBinding | None
    created: bool
    error: str | None = None


class SandboxManager:
    """Dispatch authenticated wakes onto shared pool nodes."""

    def __init__(self) -> None:
        self._enabled = _blaxel_configured()
        self._health_errors: dict[str, str] = {}

    @property
    def enabled(self) -> bool:
        return self._enabled

    async def provision(
        self,
        config: AgentConfig,
        *,
        llm_provider: str,
        model: str,
        image: str | None = None,
    ) -> ProvisionResult:
        """Every agent is pooled: nothing is provisioned, only the LLM mirror
        columns on agent_registry are re-asserted so readers stay in step."""
        del image
        timer = Timer()
        incr("sandbox_provisions")
        attrs = {
            **agent_trace_attrs(
                agent_id=config.agent_id,
                user_id=config.user_id,
            ),
            "conduence.llm.provider": llm_provider,
            "conduence.llm.model": model,
        }
        async with traced_span_async("sandbox.provision", attrs):
            created = True
            error: str | None = None
            model_binding = AgentModelBinding(
                user_id=config.user_id,
                agent_id=config.agent_id,
                llm_provider=llm_provider,
                model=model,
            )
            store = get_route_store(require=False)
            if store is not None:
                try:
                    saved = store.upsert_model_binding(model_binding)
                    model_binding = saved
                except Exception as exc:  # noqa: BLE001
                    logger.warning("mirror agent model binding failed: %s", exc)
                    error = str(exc)[:300]
            set_span_attrs(
                {
                    "conduence.sandbox.provision_ms": round(timer.ms(), 3),
                    "conduence.sandbox.error": error or "",
                }
            )
            return ProvisionResult(model=model_binding, created=created, error=error)

    async def _post_worker_once(
        self, sandbox_name: str, path: str, body: dict[str, Any], timeout_s: float
    ) -> bool:
        from blaxel.core import SandboxInstance

        sandbox = await asyncio.wait_for(
            SandboxInstance.get(sandbox_name),
            timeout=timeout_s,
        )
        token = (
            os.getenv("CONDUENCE_WAKE_AUTH_TOKEN")
            or os.getenv("BL_API_KEY")
            or ""
        )
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        if not hasattr(sandbox, "fetch"):
            return False
        res = await asyncio.wait_for(
            sandbox.fetch(
                WAKE_PORT,
                path,
                method="POST",
                json=body,
                headers=headers,
            ),
            timeout=timeout_s,
        )
        status = getattr(res, "status_code", None) or getattr(res, "status", 200)
        return int(status) in {200, 202}

    async def _post_worker(
        self, sandbox_name: str, path: str, body: dict[str, Any]
    ) -> bool:
        """POST a payload to the sandbox worker, tolerating cold resume.

        ``SandboxInstance.get`` is the same call ``wake()`` uses to resume a
        sleeping sandbox, so a config/state push right after idle time needs
        the same cold-start budget as a wake — otherwise the push silently
        times out while the sandbox is still resuming, and the running agent
        is left on a stale config snapshot until something else re-pushes it.
        """
        if not sandbox_name:
            return False
        if not self._enabled:
            return True
        timeout_s = _timeout_from_env("BLAXEL_CONFIG_PUSH_TIMEOUT_S", 45.0)
        attempts = 2
        last_exc: Exception | None = None
        for attempt in range(1, attempts + 1):
            try:
                return await self._post_worker_once(sandbox_name, path, body, timeout_s)
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                if attempt < attempts:
                    logger.warning(
                        "%s attempt %d/%d failed sandbox=%s (retrying): %s",
                        path, attempt, attempts, sandbox_name, exc,
                    )
                    await asyncio.sleep(_timeout_from_env("BLAXEL_CONFIG_PUSH_RETRY_DELAY_S", 2.0))
        logger.warning("%s failed sandbox=%s: %s", path, sandbox_name, last_exc)
        return False


    async def push_runtime_env(self, sandbox_name: str, sandbox_url: str) -> bool:
        """Refresh the runtime URLs a worker cannot reliably receive at creation.

        Chicken-and-egg: env is sent IN the create request, but the sandbox's
        own URL and, on the dispatcher's first deployment, the dispatcher's URL
        may only be known AFTER creation returns. Reconciliation calls this for
        existing nodes too, so a corrected dispatcher URL reaches live workers
        without replacing a running pool VM.
        """
        dispatcher_url = (os.getenv("EVENT_DISPATCHER_URL") or "").rstrip("/")
        if not sandbox_url and not dispatcher_url:
            return False
        return await self._post_worker(
            sandbox_name,
            "/runtime-env",
            {
                "sandbox_public_url": sandbox_url,
                "event_dispatcher_url": dispatcher_url,
            },
        )


    async def verify_orchestrator_image(self) -> dict[str, Any]:
        """Check at boot that the pinned sandbox template actually exists.

        ``ORCHESTRATOR_IMAGE`` is read from the env at import and nothing
        validates it. Redeploying the template mints a new content-addressed
        tag, so an env that still names the previous tag leaves a control plane
        that looks completely healthy and fails *every* agent creation with
        ``Image '<tag>' not found``, surfaced only as a provision error on an
        agent that reads like an ordinary bad deploy.

        Fail loudly here instead: a control plane that cannot provision should
        say so at boot, not at the first customer action.
        """
        image = ORCHESTRATOR_IMAGE
        result: dict[str, Any] = {"image": image, "ok": True, "checked": False}
        if not self._enabled or not image:
            return result
        try:
            from blaxel.core import SandboxInstance
        except ImportError:
            return result
        template = image.split("/")[-1].split(":")[0]
        try:
            found = await asyncio.wait_for(
                SandboxInstance.get(template),
                timeout=_timeout_from_env("BLAXEL_HEALTH_ATTEMPT_TIMEOUT_S", 5.0),
            )
        except Exception as exc:  # noqa: BLE001
            result.update(ok=False, checked=True, error=f"{type(exc).__name__}: {exc}"[:300])
            logger.error(
                "BLAXEL_ORCHESTRATOR_IMAGE=%s cannot be resolved (%s). Every agent "
                "creation will fail with 'Image not found' until this env is "
                "pointed at a deployed template tag.",
                image, result["error"],
            )
            return result
        spec = getattr(found, "spec", None)
        runtime = getattr(spec, "runtime", None) if spec is not None else None
        live = str(getattr(runtime, "image", "") or "")
        result.update(checked=True, live_image=live)
        if live and live != image:
            result["ok"] = False
            logger.error(
                "BLAXEL_ORCHESTRATOR_IMAGE=%s does not match the deployed template "
                "image %s. Agent creation will fail until the env is updated.",
                image, live,
            )
        else:
            logger.info("orchestrator template image verified: %s", image)
        return result


    async def health_check(
        self, sandbox_name: str, *, timeout_s: float | None = None
    ) -> bool:
        """Poll a worker's /health to a deadline. Readiness, nothing else.

        There is no agent identity here any more. This used to refuse unless a
        registry lookup said the agent was Active, which made sense when a VM
        belonged to one agent. A pool node belongs to no one, the only caller
        is pool warming, and it has no agent to name -- so the check answered
        "Active" for an empty id on every call and gated nothing.
        """
        if not self._enabled:
            return True
        total_timeout = timeout_s or _timeout_from_env(
            "BLAXEL_HEALTH_TIMEOUT_S", 15.0
        )
        per_attempt = min(
            _timeout_from_env("BLAXEL_HEALTH_ATTEMPT_TIMEOUT_S", 5.0),
            total_timeout,
        )
        poll_s = _timeout_from_env("BLAXEL_HEALTH_RETRY_DELAY_S", 1.0)
        deadline = time.monotonic() + total_timeout
        last_error = "worker did not answer /health"
        attempts = 0
        try:
            from blaxel.core import SandboxInstance
            from fleet.sandbox_health import is_dead_sandbox_error
        except ImportError as exc:
            self._health_errors[sandbox_name] = f"health check unavailable: {exc}"
            return False

        while True:
            attempts += 1
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._health_errors[sandbox_name] = (
                    f"worker readiness deadline expired after {total_timeout:.1f}s "
                    f"({attempts - 1} attempts): {last_error}"
                )[:1000]
                return False
            try:
                attempt_timeout = max(0.05, min(per_attempt, remaining))
                sandbox = await asyncio.wait_for(
                    SandboxInstance.get(sandbox_name),
                    timeout=attempt_timeout,
                )
                if not hasattr(sandbox, "fetch"):
                    self._health_errors.pop(sandbox_name, None)
                    return True
                res = await asyncio.wait_for(
                    sandbox.fetch(WAKE_PORT, "/health", method="GET"),
                    timeout=attempt_timeout,
                )
                status = getattr(res, "status_code", None) or getattr(res, "status", 200)
                if int(status) == 200:
                    self._health_errors.pop(sandbox_name, None)
                    return True
                last_error = f"worker /health returned HTTP {status}"
            except Exception as exc:  # noqa: BLE001
                error = f"{type(exc).__name__}: {exc}"
                if is_dead_sandbox_error(error):
                    last_error = f"sandbox missing or terminated: {error}"
                else:
                    last_error = f"worker still booting: {error}"

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                continue
            await asyncio.sleep(min(poll_s, remaining))


_manager: SandboxManager | None = None


def get_sandbox_manager() -> SandboxManager:
    global _manager
    if _manager is None:
        _manager = SandboxManager()
    return _manager
