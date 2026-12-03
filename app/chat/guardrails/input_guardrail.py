from __future__ import annotations

import asyncio
import logging
import os
import re
from typing import Any

from core.config import Settings
from core.llm import generate_reply

from .prompts import INPUT_GUARDRAIL_SYSTEM_PROMPT
from .schemas import InputGuardrailResult

logger = logging.getLogger(__name__)

GUARDRAIL_MODEL = "gpt-6-luna"
# Reasoning models spend hidden tokens out of this budget. A small cap
# returns an empty message and the guardrail fails open on every turn.
_GUARDRAIL_MAX_COMPLETION_TOKENS = 2048


def _foundry_credentials() -> tuple[str, str]:
    """Key and ``/openai/v1`` base URL for the shared Foundry resource."""
    key = (os.environ.get("AZURE_AI_FOUNDRY_API_KEY") or "").strip()
    endpoint = (os.environ.get("AZURE_AI_FOUNDRY_ENDPOINT") or "").strip().rstrip("/")
    return key, endpoint


def _settings(api_key: str, endpoint: str) -> Settings:
    """The luna deployment on the shared Foundry resource.

    Called through ``core.llm`` so the guardrail shares the pooled client,
    the stall-only timeout and the retry rules every other model call has.
    Its own ``AsyncOpenAI`` had the SDK's blind retries and no timeout.
    """
    return Settings(
        zep_api_key="",
        llm_provider="openai",
        model=GUARDRAIL_MODEL,
        azure_api_key=api_key,
        azure_endpoint=endpoint,
    )


def _json_schema_response_format() -> dict[str, Any]:
    return {
        "type": "json_schema",
        "json_schema": {
            "name": "InputGuardrailResult",
            "strict": True,
            "schema": InputGuardrailResult.model_json_schema(),
        },
    }


def _fail_open_result() -> InputGuardrailResult:
    return InputGuardrailResult(
        allowed=True,
        category="unknown",
        subcategory=None,
        recommended_tools=[],
        confidence=0.0,
        reason="guardrail_unavailable",
    )


_PRIOR_ASSISTANT_TURN_MAX_CHARS = 800
_FINANCIAL_FILING_RE = re.compile(
    r"\b(?:"
    r"(?:sec|securities\s+and\s+exchange\s+commission)\s+(?:filing|filings|form)"
    r"|(?:10-[kq]|8-k|20-f|6-k|form\s+4|form\s+s-?1)"
    r"|edgar\s+(?:filing|filings|search)"
    r"|(?:annual|quarterly)\s+(?:report|reports|filing|filings)"
    r"|proxy\s+statement"
    r")\b",
    re.IGNORECASE,
)


def _build_user_content(
    message: str, prior_assistant_turn: str | None
) -> str:
    """Wrap the user turn with the assistant's preceding question when available.

    Short answers ("no", "mostly", "the first one") are only classifiable in
    context; the guardrail otherwise trips them as out_of_scope. Any prior
    assistant turn in this conversation has already passed the guardrail
    itself, so we can trust it as an in-scope anchor.
    """
    latest = (message or "").strip()
    prior = (prior_assistant_turn or "").strip()
    if not prior:
        return latest
    prior = prior[:_PRIOR_ASSISTANT_TURN_MAX_CHARS]
    return (
        "PRIOR_ASSISTANT_TURN (context only, do not classify this):\n"
        f"{prior}\n\n"
        "LATEST_USER_MESSAGE (classify this):\n"
        f"{latest}"
    )


def _obvious_financial_request(message: str) -> InputGuardrailResult | None:
    """Allow unambiguous public-company disclosures without model classification."""
    if not _FINANCIAL_FILING_RE.search(message or ""):
        return None
    return InputGuardrailResult(
        allowed=True,
        category="company_analysis",
        subcategory="regulatory_filings",
        recommended_tools=["Research Topic"],
        confidence=1.0,
        reason="financial_regulatory_filing",
    )


async def run_input_guardrail(
    message: str, prior_assistant_turn: str | None = None
) -> InputGuardrailResult:
    """Classify the latest user message before any routing, memory, or tools run.

    ``prior_assistant_turn`` is the assistant reply the user is likely
    answering. When provided, the guardrail may treat short answers ("no",
    "mostly", "yes twice") as in-scope if the prior assistant turn is
    itself an in-scope question.
    """
    obvious_financial_request = _obvious_financial_request(message)
    if obvious_financial_request is not None:
        return obvious_financial_request

    try:
        api_key, endpoint = _foundry_credentials()
        if not api_key or not endpoint:
            raise RuntimeError(
                "AZURE_AI_FOUNDRY_API_KEY/ENDPOINT are not configured for input guardrail."
            )

        # gpt-6 rejects a non-default temperature and has no "minimal" effort.
        content = await asyncio.to_thread(
            generate_reply,
            _settings(api_key, endpoint),
            system_prompt=INPUT_GUARDRAIL_SYSTEM_PROMPT,
            messages=[
                {
                    "role": "user",
                    "content": _build_user_content(message, prior_assistant_turn),
                },
            ],
            max_tokens=_GUARDRAIL_MAX_COMPLETION_TOKENS,
            reasoning_max_tokens=_GUARDRAIL_MAX_COMPLETION_TOKENS,
            reasoning_effort="low",
            append_utc=False,
            response_format=_json_schema_response_format(),
            # No breakpoints: keeps Foundry's implicit caching, as before.
            prompt_cache=True,
        )
        if not content:
            raise RuntimeError("Input guardrail returned empty content.")
        return InputGuardrailResult.model_validate_json(content)
    except Exception:
        logger.exception(
            "input_guardrail_failed",
            extra={
                "message_length": len(message or ""),
                "tripwire_triggered": False,
            },
        )
        return _fail_open_result()
