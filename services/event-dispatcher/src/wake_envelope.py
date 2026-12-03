"""Build the wake envelope from memory alone.

Three things ride to the sandbox and nothing else: the agent's **config**, its
**open positions**, and the **event**. No slot identity, no sandbox id -- the
worker does not need to know where it is running, and making it echo a
``pool_slot`` back on completion made the sandbox a participant in capacity
accounting it has no business seeing. ``SlotTable`` keys the slot by
``event_id`` locally instead.

Carrying config and positions is what deletes the last read the worker used
to perform on its own: ``/api/internal/agents/{id}/sandbox-bootstrap`` against
the control plane. The worker already applies both from the
envelope -- ``_bootstrap_agent`` reads ``envelope["config"]`` and
``envelope["state"]`` before it considers any other source -- so this fills a
path that already existed rather than adding one.

**No I/O.** Every input is a dict this process already holds. The only
computation is the HMAC capability token, which is stdlib-only by design (see
``contracts.security.capability_tokens``). That is what makes the whole
build a Tier-1 unit test instead of a fixture-heavy integration.
"""
from __future__ import annotations

from typing import Any

from contracts.security.capability_tokens import mint_capability_token
from triggers.event_identity import (
    NEWSLIQUID_EVENT_TIME_SOURCE,
    normalize_trigger_params,
    parse_created_at_ms,
    parse_iso_created_at_ms,
    provider_created_at_str,
    provider_meta_from_params,
)

ENVELOPE_VERSION = 1


def tool_catalog_for(config: dict[str, Any]) -> list[str]:
    """Tools from the in-memory config only -- never a registry read.

    ``find_markets`` is appended unconditionally because an agent with no
    market discovery cannot do anything with a trigger, and a config that
    omitted it would produce a wake that burns a slot to accomplish nothing.
    """
    cached = config.get("tool_catalog")
    tools = [str(t) for t in cached if str(t).strip()] if isinstance(cached, list) else []
    if "find_markets" not in tools:
        tools = [*tools, "find_markets"]
    return tools


def trigger_policy_for(config: dict[str, Any], *, local_trigger_id: str) -> dict[str, Any]:
    """The per-trigger thresholds the loop gates entries on."""
    raw_cfg = config.get("raw_config") if isinstance(config.get("raw_config"), dict) else {}
    return {
        "trigger_id": local_trigger_id,
        "agent_status": str(config.get("agent_status") or "active"),
        "enabled_capabilities": list(config.get("enabled_capabilities") or [])
        if isinstance(config.get("enabled_capabilities"), list)
        else [],
        "thesis_text": str(config.get("thesis_text") or ""),
        "min_edge": config.get("min_edge", raw_cfg.get("min_edge")),
        "entry_confidence_threshold": config.get("entry_confidence_threshold"),
        "entry_conviction_threshold": config.get("entry_conviction_threshold"),
        "topic_filters": config.get("topic_filters") or config.get("market_filters"),
    }


def build_envelope(
    *,
    event_id: str,
    provider_strategy_id: int,
    config: dict[str, Any],
    positions: dict[str, Any],
    params: dict[str, Any],
    wss_received_at: str = "",
) -> tuple[dict[str, Any] | None, str]:
    """``(envelope, skip_reason)``. A skip reason means do not dispatch.

    One gate, answered from memory:

    * **agent_status** -- the pause fence, pushed by the control plane. This
      used to be a live ``agent_registry`` read immediately before the wake, on
      the grounds that a cached copy could not be trusted to catch a pause
      racing a delivery. A synchronous push closes the same race without the
      hop.

    The CP wallet is deliberately not part of this decision. The dispatcher is
    never told a balance; when an account runs out, the control plane pauses
    the agent, and the pause push above is what stops dispatch.
    """
    if not bool(config.get("enabled", True)):
        return None, "route disabled"
    if str(config.get("agent_status") or "active") != "active":
        return None, f"agent_status={config.get('agent_status')}"
    # No config, no wake. This used to fall through and merely omit the
    # ``config`` key below, which spent a fleet slot to deliver an envelope
    # the worker refuses -- it applies nothing, increments
    # ``envelope_config_miss`` and the wake dies on "sandbox config snapshot
    # missing". Refusing here costs nothing and keeps the slot.
    snapshot = config.get("config_snapshot")
    if not (isinstance(snapshot, dict) and snapshot):
        return None, "config snapshot missing"

    params = normalize_trigger_params(params)
    trigger = provider_meta_from_params(params)

    agent_id = str(config.get("agent_id") or "")
    user_id = str(config.get("user_id") or "")
    local_trigger_id = str(config.get("trigger_id") or "").strip()
    policy = trigger_policy_for(config, local_trigger_id=local_trigger_id)

    name = str(trigger.get("name") or f"trigger {provider_strategy_id}")
    text = str(params.get("text") or "").strip()
    # Headline and summary are wake facts only. The research goal is the
    # agent's own user_prompt and must not be overwritten by trigger copy.
    headline = text or f"Trigger '{name}' triggered"

    payload: dict[str, Any] = {
        "headline": headline,
        "summary": text or headline,
        "trigger_id": provider_strategy_id,
        "local_trigger_id": local_trigger_id,
        "raw": params,
        "trigger_policy": policy,
    }

    created_raw = params.get("createdAt")
    created_at = provider_created_at_str(created_raw)
    if created_at:
        payload["provider_created_at"] = created_at
        payload["event_time_source"] = NEWSLIQUID_EVENT_TIME_SOURCE
    created_ms = parse_created_at_ms(created_raw)
    if created_ms is not None:
        payload["provider_created_at_ms"] = created_ms
    wss = str(wss_received_at or "").strip()
    if wss:
        payload["wss_received_at"] = wss
        # Derived from the receive stamp itself, a pure parse with no second
        # clock read, so the ISO string and the epoch-ms SLO metric cannot
        # drift apart.
        wss_ms = parse_iso_created_at_ms(wss)
        if wss_ms is not None:
            payload["wss_received_at_ms"] = wss_ms

    envelope: dict[str, Any] = {
        "version": ENVELOPE_VERSION,
        "event_id": event_id,
        "kind": "trigger",
        "user_id": user_id,
        "agent_id": agent_id,
        "source": "newsliquid",
        "runtime_generation": int(config.get("runtime_generation") or 0),
        "config_version": int(config.get("config_version") or 0),
        "payload": payload,
        "trigger_policy": policy,
        "capability_token": mint_capability_token(
            agent_id=agent_id, tool_catalog=tool_catalog_for(config)
        ),
    }

    # The agent's config, as the worker's _apply_config_snapshot expects it.
    # Always present: the gate above refused the wake when it was not.
    envelope["config"] = dict(snapshot)

    # The book. Same rule, and it matters more: _apply_state_payload rewrites
    # the sandbox's positions whenever ``open_positions`` is a list, and an
    # empty list is indistinguishable from "genuinely flat". Sending one for an
    # agent whose positions this process has not learned yet would tell the
    # sandbox it holds nothing -- after which it would neither close those
    # positions nor veto re-entering markets it already owns.
    if isinstance(positions, dict) and positions.get("open_positions") is not None:
        envelope["state"] = dict(positions)
        try:
            envelope["position_version"] = int(positions.get("position_version") or 0)
        except (TypeError, ValueError):
            envelope["position_version"] = 0

    return envelope, ""


__all__ = [
    "ENVELOPE_VERSION",
    "build_envelope",
    "tool_catalog_for",
    "trigger_policy_for",
]
