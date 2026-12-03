"""Shared JSON parsing helpers (moved from app/core/json_util.py).

Behavior-preserving move into packages/formatting per cleanup.md Phase 1.
This package must never import app code: it is copied into every Blaxel
image as a standalone module.
"""
from __future__ import annotations

import json
import re
from typing import Any


def _strip_code_fence(text: str) -> str:
    stripped = text.strip()
    if not stripped.startswith("```"):
        return stripped
    lines = stripped.splitlines()
    if lines and lines[0].startswith("```"):
        lines = lines[1:]
    if lines and lines[-1].strip() == "```":
        lines = lines[:-1]
    return "\n".join(lines).strip()


def parse_json_object(text: str) -> dict[str, Any] | None:
    """Parse the first JSON object from model output.

    Reasoning models sometimes repeat the same JSON blob or concatenate multiple
    objects; ``json.loads`` on the full string then fails and callers fall back
    to showing raw tool-call JSON to the user.
    """
    cleaned = _strip_code_fence(text)
    if not cleaned:
        return None

    try:
        parsed = json.loads(cleaned)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        pass

    decoder = json.JSONDecoder()
    idx = 0
    length = len(cleaned)
    while idx < length:
        while idx < length and cleaned[idx].isspace():
            idx += 1
        if idx >= length or cleaned[idx] != "{":
            next_brace = cleaned.find("{", idx)
            if next_brace < 0:
                break
            idx = next_brace
        try:
            parsed, end = decoder.raw_decode(cleaned, idx)
        except json.JSONDecodeError:
            idx += 1
            continue
        if isinstance(parsed, dict):
            return parsed
        idx = end

    match = re.search(r"\{.*\}", cleaned, flags=re.DOTALL)
    if not match:
        return None
    try:
        parsed = json.loads(match.group(0))
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        return None
