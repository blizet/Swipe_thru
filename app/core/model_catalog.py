"""Canonical agent-model catalog for Azure AI Foundry.

``provider_group`` is a display grouping (who trained the model), not a
client or endpoint selector. Every id here is called through one Foundry
resource (``AZURE_AI_FOUNDRY_ENDPOINT``). Keep this list in step with
``docs/MODEL_CATALOG.md`` and ``frontend/lib/llmModelCatalog.ts``.

``available=True`` means a deployment with this exact id exists on the
platform Foundry resource. Flip that flag when you deploy another model;
do not change the endpoint.
"""
from __future__ import annotations

from dataclasses import dataclass

PROVIDER_GROUPS: tuple[str, ...] = ("openai", "alibaba", "deepseek", "grok")

PROVIDER_LABELS: dict[str, str] = {
    "openai": "OpenAI",
    "alibaba": "Alibaba",
    "deepseek": "DeepSeek",
    "grok": "Grok",
}

PROVIDER_ALIASES: dict[str, str] = {
    "anthropic": "openai",
    "google": "openai",
    "google-ai": "openai",
    "google_ai": "openai",
    "vertex": "openai",
    "gemini": "openai",
}


@dataclass(frozen=True)
class ModelEntry:
    id: str
    label: str
    provider_group: str
    default: bool = False
    legacy: bool = False
    available: bool = False


_OPENAI: tuple[ModelEntry, ...] = (
    ModelEntry(
        "gpt-5-mini",
        "GPT-5 mini",
        "openai",
        default=True,
        available=True,
    ),
    ModelEntry("gpt-5.6-sol", "GPT-5.6 Sol", "openai"),
    ModelEntry("gpt-6-sol", "GPT-6 Sol", "openai", available=True),
    ModelEntry("gpt-5.6-terra", "GPT-5.6 Terra", "openai", available=True),
    ModelEntry("gpt-5.6-luna", "GPT-5.6 Luna", "openai", available=True),
    ModelEntry("gpt-5.5", "GPT-5.5", "openai"),
    ModelEntry("gpt-5.5-pro", "GPT-5.5 Pro", "openai"),
    ModelEntry("gpt-5.4", "GPT-5.4", "openai"),
    ModelEntry("gpt-5.4-pro", "GPT-5.4 Pro", "openai"),
    ModelEntry("gpt-5.4-mini", "GPT-5.4 mini", "openai"),
    ModelEntry("gpt-5.4-nano", "GPT-5.4 nano", "openai"),
    ModelEntry("gpt-5", "GPT-5", "openai"),
    ModelEntry("gpt-5-nano", "GPT-5 nano", "openai"),
    ModelEntry("o3", "OpenAI o3", "openai"),
    ModelEntry("o4-mini", "OpenAI o4-mini", "openai"),
    ModelEntry("gpt-4.1", "GPT-4.1", "openai"),
    ModelEntry("gpt-4.1-mini", "GPT-4.1 mini", "openai"),
    ModelEntry("gpt-4.1-nano", "GPT-4.1 nano", "openai", legacy=True),
    ModelEntry("gpt-4o", "GPT-4o", "openai", legacy=True),
    ModelEntry("gpt-4o-mini", "GPT-4o mini", "openai", legacy=True),
)

_ALIBABA: tuple[ModelEntry, ...] = (
    ModelEntry("qwen3.5-max-preview", "Qwen 3.5 Max Preview", "alibaba"),
    ModelEntry("qwen3.5-plus", "Qwen 3.5 Plus", "alibaba"),
    ModelEntry("qwen3.5-397b-a17b", "Qwen 3.5 397B-A17B", "alibaba"),
    ModelEntry("qwen3.5-122b-a10b", "Qwen 3.5 122B-A10B", "alibaba"),
    ModelEntry("qwen3.5-35b-a3b", "Qwen 3.5 35B-A3B", "alibaba"),
    ModelEntry(
        "qwen--qwen38-27b",
        "Qwen 3.5 27B",
        "alibaba",
        default=True,
        available=True,
    ),
    ModelEntry("qwen3.5-9b", "Qwen 3.5 9B", "alibaba"),
    ModelEntry("qwen3-32b", "Qwen 3 32B", "alibaba"),
)

_DEEPSEEK: tuple[ModelEntry, ...] = (
    ModelEntry(
        "DeepSeek-V4.1-Flash",
        "DeepSeek V4.1 Flash",
        "deepseek",
        default=True,
        available=True,
    ),
    # Azure disabled the Fireworks deployment (every request 400s with
    # BadRequestForDependentService); agents bound to it run on V4.1 Flash.
    ModelEntry(
        "FW-DeepSeek-V4-Pro",
        "DeepSeek V4 Pro (Fireworks)",
        "deepseek",
        legacy=True,
    ),
    ModelEntry(
        "DeepSeek-V4-Pro",
        "DeepSeek V4 Pro (Azure direct, no prefix cache)",
        "deepseek",
        legacy=True,
    ),
)

_GROK: tuple[ModelEntry, ...] = (
    ModelEntry("grok-4.7", "Grok 4.7", "grok", default=True, available=True),
    ModelEntry("grok-4.6", "Grok 4.6", "grok", legacy=True, available=True),
)

MODELS: tuple[ModelEntry, ...] = _OPENAI + _ALIBABA + _DEEPSEEK + _GROK

_BY_ID: dict[str, ModelEntry] = {entry.id.lower(): entry for entry in MODELS}

DEFAULT_MODEL_BY_PROVIDER: dict[str, str] = {
    entry.provider_group: entry.id for entry in MODELS if entry.default
}

DEFAULT_MODEL = DEFAULT_MODEL_BY_PROVIDER["openai"]


def normalize_provider_group(value: str | None) -> str:
    raw = str(value or "").strip().lower()
    raw = PROVIDER_ALIASES.get(raw, raw)
    if raw in PROVIDER_GROUPS:
        return raw
    return ""


def models_for_provider(provider_group: str | None) -> tuple[ModelEntry, ...]:
    group = normalize_provider_group(provider_group) or "openai"
    return tuple(entry for entry in MODELS if entry.provider_group == group)


def default_model_for_provider(provider_group: str | None) -> str:
    group = normalize_provider_group(provider_group) or "openai"
    models = models_for_provider(group)
    for entry in models:
        if entry.available:
            return entry.id
    return DEFAULT_MODEL_BY_PROVIDER.get(group) or DEFAULT_MODEL


def lookup_model(model_id: str | None) -> ModelEntry | None:
    key = str(model_id or "").strip().lower()
    if not key:
        return None
    return _BY_ID.get(key)


def is_known_model(model_id: str | None) -> bool:
    return lookup_model(model_id) is not None


def is_available_model(model_id: str | None) -> bool:
    entry = lookup_model(model_id)
    return bool(entry and entry.available)


def _prefix_provider_group(model_id: str) -> str:
    m = model_id.strip().lower()
    if m.startswith("qwen"):
        return "alibaba"
    if m.startswith(("deepseek", "fw-deepseek")):
        return "deepseek"
    if m.startswith("grok-"):
        return "grok"
    if m.startswith(("gpt-", "o1", "o3", "o4", "chatgpt")):
        return "openai"
    raise ValueError(
        f"Cannot infer LLM provider group from model '{model_id}'. "
        "Use a catalog id (gpt-*/o*, qwen*, or deepseek*)."
    )


def provider_group_for_model(model_id: str) -> str:
    """Map a model id to its display provider group."""
    entry = lookup_model(model_id)
    if entry is not None:
        return entry.provider_group
    return _prefix_provider_group(model_id)
