"""Background UI hygiene for orchestrator run event_details.

Formats multilingual / noisy NewsLiquid text into short English headline +
summary after the run row is persisted. The call goes to Azure AI Foundry
(deployment ``gpt-6-luna``), not the public OpenAI API. Fail-open, no agent telemetry.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from typing import Any

from core.config import Settings
from core.llm import generate_reply

logger = logging.getLogger(__name__)

FORMATTER_MODEL = "gpt-6-luna"
# Reasoning models spend hidden tokens out of this budget. A small cap
# returns an empty message and the row stays in the provider language.
_FORMATTER_MAX_COMPLETION_TOKENS = 4096
_MIN_SOURCE_CHARS = 8
_MAX_SOURCE_CHARS = 4000
_TRIGGER_TRIGGER_RE = re.compile(
    r"^Trigger\s+'[^']*'\s+(?:just\s+)?triggered(?:\s*:\s*|\s+)?",
    re.IGNORECASE,
)

_SYSTEM_PROMPT = """\
You clean prediction-market trigger event text for a product UI.

Return JSON with:
- headline: short English title (max ~12 words). No "Trigger '…' triggered" prefix.
- summary: 1–2 English sentences with the key facts only.

Rules:
- Always write in English (translate if needed).
- Strip HTML, URLs spam, and boilerplate.
- Preserve facts; do not invent details.
- If the text is already clean English, lightly polish it.
"""


def _foundry_credentials() -> tuple[str, str]:
    """Key and ``/openai/v1`` base URL for the shared Foundry resource."""
    key = (os.environ.get("AZURE_AI_FOUNDRY_API_KEY") or "").strip()
    endpoint = (os.environ.get("AZURE_AI_FOUNDRY_ENDPOINT") or "").strip().rstrip("/")
    return key, endpoint


def formatter_configured() -> bool:
    """True when Foundry can take an English-rewrite call."""
    key, endpoint = _foundry_credentials()
    return bool(key and endpoint)


def _json_schema_response_format() -> dict[str, Any]:
    return {
        "type": "json_schema",
        "json_schema": {
            "name": "EventDisplayCopy",
            "strict": True,
            "schema": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "headline": {"type": "string"},
                    "summary": {"type": "string"},
                },
                "required": ["headline", "summary"],
            },
        },
    }


def _clean_text(value: Any) -> str:
    return str(value or "").strip()


def _unwrap_trigger_prefix(text: str) -> str:
    cleaned = _TRIGGER_TRIGGER_RE.sub("", text or "").strip()
    return cleaned or (text or "").strip()


def extract_source_text(event_details: dict[str, Any] | None) -> str:
    """Best raw event text for the formatter (prefer unwrapped NewsLiquid text)."""
    details = event_details if isinstance(event_details, dict) else {}
    raw = details.get("raw") if isinstance(details.get("raw"), dict) else {}

    candidates = [
        details.get("source_text"),
        raw.get("text"),
        details.get("heading"),
        details.get("summary"),
        raw.get("title"),
        raw.get("heading"),
        details.get("headline"),
    ]
    for candidate in candidates:
        text = _unwrap_trigger_prefix(_clean_text(candidate))
        if len(text) >= _MIN_SOURCE_CHARS:
            return text[:_MAX_SOURCE_CHARS]
    return ""


def extract_trigger_name(event_details: dict[str, Any] | None) -> str:
    details = event_details if isinstance(event_details, dict) else {}
    raw = details.get("raw") if isinstance(details.get("raw"), dict) else {}
    trigger = raw.get("trigger") if isinstance(raw.get("trigger"), dict) else {}
    name = _clean_text(trigger.get("name"))
    if name:
        return name[:120]
    return ""


def needs_formatting(event_details: dict[str, Any] | None) -> bool:
    details = event_details if isinstance(event_details, dict) else {}
    if details.get("formatted") is True:
        return False
    return bool(extract_source_text(details))


async def format_event_copy(
    *,
    source_text: str,
    heading: str = "",
    trigger_name: str = "",
) -> dict[str, str] | None:
    """Call Foundry ``gpt-6-luna`` for English headline/summary. None on failure."""
    text = _clean_text(source_text)
    if len(text) < _MIN_SOURCE_CHARS:
        return None

    api_key, endpoint = _foundry_credentials()
    if not api_key or not endpoint:
        logger.warning(
            "event_formatter skipped: AZURE_AI_FOUNDRY_API_KEY/ENDPOINT missing"
        )
        return None

    user_parts = [f"EVENT_TEXT:\n{text[:_MAX_SOURCE_CHARS]}"]
    heading_clean = _clean_text(heading)
    if heading_clean and heading_clean != text:
        user_parts.append(f"HEADING:\n{heading_clean[:500]}")
    trigger_clean = _clean_text(trigger_name)
    if trigger_clean:
        user_parts.append(f"TRIGGER_NAME:\n{trigger_clean}")

    try:
        # Through ``core.llm``: the pooled client, the stall-only timeout and
        # the shared retry rules, where its own ``AsyncOpenAI`` retried blindly
        # and cut the call at a fixed 45s.
        content = await asyncio.to_thread(
            generate_reply,
            Settings(
                zep_api_key="",
                llm_provider="openai",
                model=FORMATTER_MODEL,
                azure_api_key=api_key,
                azure_endpoint=endpoint,
            ),
            system_prompt=_SYSTEM_PROMPT,
            messages=[{"role": "user", "content": "\n\n".join(user_parts)}],
            max_tokens=_FORMATTER_MAX_COMPLETION_TOKENS,
            reasoning_max_tokens=_FORMATTER_MAX_COMPLETION_TOKENS,
            reasoning_effort="low",
            append_utc=False,
            response_format=_json_schema_response_format(),
            # Explicit mode with no breakpoints: caching off, as before.
            prompt_cache=False,
        )
        if not content:
            raise RuntimeError("empty formatter response")
        parsed = json.loads(content)
        headline = _clean_text(parsed.get("headline"))
        summary = _clean_text(parsed.get("summary"))
        if not headline or not summary:
            raise RuntimeError("formatter returned empty headline/summary")
        return {
            "headline": headline[:240],
            "summary": summary[:1200],
        }
    except Exception as exc:  # noqa: BLE001
        logger.warning("event_formatter failed: %s", exc)
        return None


def merge_formatted_details(
    event_details: dict[str, Any] | None,
    *,
    headline: str,
    summary: str,
) -> dict[str, Any]:
    """Merge formatted copy into event_details, preserving raw + prior text."""
    details = dict(event_details) if isinstance(event_details, dict) else {}
    prior_headline = _clean_text(details.get("headline"))
    prior_summary = _clean_text(details.get("summary"))
    if prior_headline and "raw_headline" not in details:
        details["raw_headline"] = prior_headline
    if prior_summary and "raw_summary" not in details:
        details["raw_summary"] = prior_summary
    details["headline"] = headline
    details["summary"] = summary
    details["formatted"] = True
    return details


def _attach_root_otel_context() -> Any:
    """Detach from parent agent spans so OpenAI auto-instrumentation stays root-level."""
    try:
        from opentelemetry import context as otel_context

        return otel_context.attach(otel_context.Context())
    except Exception:  # noqa: BLE001
        return None


def _detach_otel_context(token: Any) -> None:
    if token is None:
        return
    try:
        from opentelemetry import context as otel_context

        otel_context.detach(token)
    except Exception:  # noqa: BLE001
        pass


async def format_and_patch_run_event_details(
    *,
    run_id: str,
    event_details: dict[str, Any] | None,
    trigger_name: str = "",
) -> None:
    """Format display fields and patch the ledger. Fail-open; never raises."""
    rid = _clean_text(run_id)
    details = dict(event_details) if isinstance(event_details, dict) else {}
    if not rid or not needs_formatting(details):
        return

    source = extract_source_text(details)
    heading = _clean_text(details.get("heading"))
    name = _clean_text(trigger_name) or extract_trigger_name(details)

    token = _attach_root_otel_context()
    try:
        formatted = await format_event_copy(
            source_text=source,
            heading=heading,
            trigger_name=name,
        )
        if not formatted:
            return
        merged = merge_formatted_details(
            details,
            headline=formatted["headline"],
            summary=formatted["summary"],
        )
        from persistence import update_run_event_details

        await asyncio.to_thread(update_run_event_details, rid, merged)
    except Exception as exc:  # noqa: BLE001
        logger.warning("event_formatter patch failed run_id=%s: %s", rid, exc)
    finally:
        _detach_otel_context(token)


def schedule_event_formatting(
    *,
    run_id: str,
    event_details: dict[str, Any] | None,
    trigger_name: str = "",
) -> None:
    """Fire-and-forget format+patch outside the agent reply path."""
    if not needs_formatting(event_details):
        return
    rid = _clean_text(run_id)
    if not rid:
        return

    async def _runner() -> None:
        await format_and_patch_run_event_details(
            run_id=rid,
            event_details=event_details,
            trigger_name=trigger_name,
        )

    def _on_done(task: asyncio.Task[Any]) -> None:
        try:
            task.result()
        except Exception as exc:  # noqa: BLE001
            logger.warning("event_formatter task failed run_id=%s: %s", rid, exc)

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        logger.warning("event_formatter schedule skipped (no event loop) run_id=%s", rid)
        return

    # Clear inherited agent/delivery OTel context before scheduling.
    token = _attach_root_otel_context()
    try:
        task = loop.create_task(_runner(), name=f"event-format-{rid}")
    finally:
        _detach_otel_context(token)
    task.add_done_callback(_on_done)
