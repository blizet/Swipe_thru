"""
Centralized settings loading for the app.

Everyone running this locally should point ZEP_API_KEY at the same Zep
project so that the graph being built is shared across all of you,
regardless of who is running the chat at any given moment.

Set AZURE_AI_FOUNDRY_API_KEY, AZURE_AI_FOUNDRY_ENDPOINT, and AI_MODEL.
The provider group (openai, alibaba, deepseek) is inferred from the model catalog.
Every agent model is served through one Foundry resource and one endpoint.
"""
from __future__ import annotations

import json
import logging
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from core.model_catalog import (
    DEFAULT_MODEL,
    PROVIDER_GROUPS,
    default_model_for_provider,
    provider_group_for_model,
)

logger = logging.getLogger(__name__)

# core/config.py lives one level under app/
_APP_DIR = Path(__file__).resolve().parent.parent
_PROJECT_DIR = _APP_DIR.parent

load_dotenv(_PROJECT_DIR / ".env")
load_dotenv(_APP_DIR / ".env")


def _fetch_ssm_env(client: Any | None = None) -> dict[str, str]:
    """Fetch the bundled secret set from one SSM Parameter Store parameter.

    Inert unless ``SSM_ENV_PARAMETER`` is set — every existing deploy path
    (local .env, the bundled-.env EB deploy) is untouched by default. Never
    raises: a missing parameter, a denied IAM call, or malformed JSON must not
    block process startup, so any failure here degrades to an empty dict and
    the app falls back to whatever is already in os.environ.

    ``client`` is an injection seam for tests — a real boto3 SSM client is
    built lazily only when the feature is actually enabled, so importing this
    module never requires boto3 or a network call.
    """
    name = os.environ.get("SSM_ENV_PARAMETER", "").strip()
    if not name:
        return {}
    try:
        if client is None:
            import boto3

            region = os.environ.get("SSM_ENV_PARAMETER_REGION", "").strip() or None
            client = boto3.client("ssm", region_name=region)
        response = client.get_parameter(Name=name, WithDecryption=True)
        raw = response["Parameter"]["Value"]
        data = json.loads(raw)
        if not isinstance(data, dict):
            logger.warning("SSM parameter %s did not decode to a JSON object", name)
            return {}
        return {str(k): str(v) for k, v in data.items()}
    except Exception as exc:  # noqa: BLE001
        logger.warning("SSM env parameter fetch failed (%s): %s", name, exc)
        return {}


def _apply_ssm_env(values: dict[str, str]) -> None:
    """Backfill os.environ from SSM without ever overriding an existing value.

    EB-native vars (the few that need a live update without a redeploy — see
    deploy-backend-eb.yml) and anything already loaded from a bundled .env
    always win; SSM only fills the gaps left by the ~4096-char EB option cap.
    """
    for key, value in values.items():
        os.environ.setdefault(key, value)


_apply_ssm_env(_fetch_ssm_env())

SUPPORTED_PROVIDERS = PROVIDER_GROUPS


@dataclass(frozen=True)
class Settings:
    zep_api_key: str
    llm_provider: str
    model: str
    azure_api_key: str
    azure_endpoint: str


@dataclass(frozen=True)
class SettingsStatus:
    settings: Settings
    missing_keys: tuple[str, ...]

    @property
    def ready(self) -> bool:
        return not self.missing_keys

def infer_provider_from_model(model: str) -> str:
    """Map a model id to its display provider group.

    Catalog lookup first; prefix fallback covers ids not yet listed. Gemini
    remains a voice-only prefix so VOICE_LLM_PROVIDER=gemini still resolves.
    """
    try:
        return provider_group_for_model(model)
    except ValueError:
        m = model.strip().lower()
        if m.startswith("gemini"):
            return "gemini"
        raise


def _resolve_model(model_override: str | None) -> str:
    if model_override:
        return model_override.strip()

    ai_model = os.environ.get("AI_MODEL", "").strip()
    if ai_model:
        return ai_model

    llm_provider = os.environ.get("LLM_PROVIDER", "").strip().lower()
    if llm_provider in SUPPORTED_PROVIDERS:
        legacy_model = os.environ.get(f"{llm_provider.upper()}_MODEL", "").strip()
        return legacy_model or default_model_for_provider(llm_provider)

    return DEFAULT_MODEL


def _resolve_provider(model: str, provider_override: str | None) -> str:
    if provider_override:
        llm_provider = provider_override.strip().lower()
        if llm_provider not in SUPPORTED_PROVIDERS:
            sys.exit(
                f"Invalid LLM provider '{llm_provider}'. "
                f"Must be one of: {', '.join(SUPPORTED_PROVIDERS)}"
            )
        return llm_provider

    if os.environ.get("AI_MODEL", "").strip():
        try:
            return infer_provider_from_model(model)
        except ValueError as exc:
            sys.exit(str(exc))

    legacy_provider = os.environ.get("LLM_PROVIDER", "").strip().lower()
    if legacy_provider in SUPPORTED_PROVIDERS:
        return legacy_provider

    try:
        return infer_provider_from_model(model)
    except ValueError as exc:
        sys.exit(str(exc))


def _resolve_azure_credentials() -> tuple[str, str]:
    """Return (api_key, endpoint) for the platform Foundry resource."""
    key = os.environ.get("AZURE_AI_FOUNDRY_API_KEY", "").strip()
    endpoint = os.environ.get("AZURE_AI_FOUNDRY_ENDPOINT", "").strip()
    return key, endpoint


def load_settings_status(
    model_override: str | None = None,
    provider_override: str | None = None,
) -> SettingsStatus:
    """Load settings without exiting; missing keys are returned in `missing_keys`."""
    zep_api_key = os.environ.get("ZEP_API_KEY", "").strip()
    model = _resolve_model(model_override)
    llm_provider = _resolve_provider(model, provider_override)

    missing: list[str] = []
    if not zep_api_key:
        missing.append("ZEP_API_KEY")

    azure_api_key, azure_endpoint = _resolve_azure_credentials()
    if not azure_api_key:
        missing.append("AZURE_AI_FOUNDRY_API_KEY")
    if not azure_endpoint:
        missing.append("AZURE_AI_FOUNDRY_ENDPOINT")

    if not (
        model_override
        or os.environ.get("AI_MODEL", "").strip()
        or any(os.environ.get(f"{p.upper()}_MODEL", "").strip() for p in SUPPORTED_PROVIDERS)
        or os.environ.get("LLM_PROVIDER", "").strip().lower() in SUPPORTED_PROVIDERS
    ):
        missing.append("AI_MODEL")

    settings = Settings(
        zep_api_key=zep_api_key,
        llm_provider=llm_provider,
        model=model,
        azure_api_key=azure_api_key,
        azure_endpoint=azure_endpoint,
    )
    return SettingsStatus(settings=settings, missing_keys=tuple(missing))


def load_settings(
    model_override: str | None = None,
    provider_override: str | None = None,
) -> Settings:
    status = load_settings_status(
        model_override=model_override,
        provider_override=provider_override,
    )
    if status.missing_keys:
        sys.exit(
            "Missing required environment variable(s): "
            + ", ".join(status.missing_keys)
            + "\nCopy .env.example to .env and fill them in."
        )
    return status.settings


def _clamped_env_int(name: str, default: int, low: int, high: int) -> int:
    """One env int, clamped. Shared by every wake-budget ceiling below."""
    raw = os.environ.get(name, "").strip()
    try:
        value = int(raw) if raw else int(default)
    except (TypeError, ValueError):
        value = int(default)
    return max(low, min(high, value))


# --- Wake budget ---------------------------------------------------------
# The loop is a state machine with no numbered passes; these three ceilings
# are its only terminator besides a committed decision. The budget check runs
# at every node entry while a two-call reserve still covers the forced final
# Decision, so a spent wake can always say so.
DEFAULT_ORCHESTRATOR_MAX_LLM_CALLS = 24
DEFAULT_ORCHESTRATOR_MAX_TOOL_CALLS = 60
DEFAULT_ORCHESTRATOR_WAKE_DEADLINE_S = 600
DEFAULT_ORCHESTRATOR_STALE_PRICE_BPS = 300


def orchestrator_max_llm_calls() -> int:
    """Provider calls one wake may make, JSON repair retries included."""
    return _clamped_env_int("ORCHESTRATOR_MAX_LLM_CALLS", DEFAULT_ORCHESTRATOR_MAX_LLM_CALLS, 4, 80)


def orchestrator_max_tool_calls() -> int:
    """Tool calls one wake may dispatch. Skipped/deduped calls do not count."""
    return _clamped_env_int(
        "ORCHESTRATOR_MAX_TOOL_CALLS", DEFAULT_ORCHESTRATOR_MAX_TOOL_CALLS, 8, 200
    )


def orchestrator_wake_deadline_s() -> int:
    """Wall-clock ceiling for one wake. Clamped to [60, 1500].

    This is the FIRST real wake-level deadline in the system: the sandbox
    worker's ``WAKE_TIMEOUT_S`` defaults to 0 (no hard abort), and its only
    backstop is the stall watchdog at ``STALL_MAX_WAKE_AGE_S`` = 1800s. The
    ceiling here stays strictly below that so a wake always reaches its own
    forced commit before the watchdog decides it is stalled — a committed skip
    is an outcome, a watchdog kill is a lost wake.
    """
    return _clamped_env_int(
        "ORCHESTRATOR_WAKE_DEADLINE_S", DEFAULT_ORCHESTRATOR_WAKE_DEADLINE_S, 60, 1500
    )


def orchestrator_stale_price_bps() -> int:
    """Price drift, in basis points, that invalidates an entry before commit.

    The price the agent reasoned over is not necessarily the price it would
    pay. On the paper path that number is persisted verbatim as ``entry_price``.
    """
    return _clamped_env_int(
        "ORCHESTRATOR_STALE_PRICE_BPS", DEFAULT_ORCHESTRATOR_STALE_PRICE_BPS, 50, 2000
    )


# --- Operator memory ------------------------------------------------------
# A wake loads its operator's memory once and pins it into every stage, outside
# anything the evidence window can evict (orchestrator.loop.memory).
DEFAULT_ORCHESTRATOR_MEMORY_HOPS = 2
DEFAULT_ORCHESTRATOR_MEMORY_PIN_MAX_CHARS = 80_000
DEFAULT_ORCHESTRATOR_MEMORY_CACHE_TTL_S = 60


def orchestrator_memory_pin_enabled() -> bool:
    """Whether wakes pin their operator's memory. ``ORCHESTRATOR_MEMORY_PIN=0`` is the kill switch."""
    raw = os.environ.get("ORCHESTRATOR_MEMORY_PIN", "").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def orchestrator_memory_hops() -> int:
    """How many connected facts away the event-relevance probe follows memory."""
    return _clamped_env_int(
        "ORCHESTRATOR_MEMORY_HOPS", DEFAULT_ORCHESTRATOR_MEMORY_HOPS, 1, 3
    )


def orchestrator_memory_pin_max_chars() -> int:
    """Pinned-memory budget. Teachings are never trimmed to meet it; derived facts are."""
    return _clamped_env_int(
        "ORCHESTRATOR_MEMORY_PIN_MAX_CHARS",
        DEFAULT_ORCHESTRATOR_MEMORY_PIN_MAX_CHARS,
        8_000,
        400_000,
    )


def orchestrator_memory_cache_ttl_s() -> int:
    """How long one sandbox process reuses a memory graph it already fetched."""
    return _clamped_env_int(
        "ORCHESTRATOR_MEMORY_CACHE_TTL_S", DEFAULT_ORCHESTRATOR_MEMORY_CACHE_TTL_S, 0, 900
    )
