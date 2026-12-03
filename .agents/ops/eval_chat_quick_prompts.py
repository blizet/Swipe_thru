"""Run every Desk quick option through the real Shape / Brainstorm pipelines.

For each mode x quick option this runs ONE turn through the in-process mode
functions the chat routes call (no FastAPI, no auth, no route re-implementation
of any prompt), captures the reply plus the structured payload (guardrail
verdict, planned tool calls, tool envelopes, considered graph nodes,
thesis draft, memory capture), and writes ``report.json`` + ``report.md`` under
the system temp dir with blank rubric fields for a human or LLM judge.

Quick options are read from the frontend source at runtime, so the case list
tracks the UI:

- Brainstorm: ``BRAINSTORM_SECTIONS`` in frontend/components/chat/ThesisSidebar.tsx
  (the label is the prompt).
- Shape: ``THESIS_SECTIONS`` id picks (``pickTheses``) from ``THESIS_TOPICS`` in
  frontend/lib/chat/thesisCatalog.ts, sent as ``thesisComposerPrompt`` =
  ``"<title>. <text>"``.

Route glue that is mirrored here, not imported (the router module pulls in the
whole app): the order of calls in ``chat_brainstorm_stream`` / ``chat`` in
app/api/routers/chat.py, and the thesis-draft trigger regex. ``--dry-run``
verifies that regex literal still exists in the router. Session stores, CP
billing and the thesis-draft store write are deliberately not exercised.

Safety, applied before any app import and overriding the environment:
TRADING_ENV=paper, TRADING_KILL_SWITCH=true, CONDUENCE_DISABLE_TELEMETRY=1,
SSM_ENV_PARAMETER removed.
``python-dotenv`` is neutralized so no ``.env`` file is ever read; credentials
come only from the process environment. A real run refuses to start when
SUPABASE_URL is set unless ``--allow-supabase`` is passed.

Idempotent: the eval Zep user and its memory thread are get-or-create;
``--seed`` only adds seed beliefs missing from the seed thread;
``--shape-ingest`` skips a case thread that already holds a message. Every run
writes a fresh report directory.

``--dry-run`` prints the cases, their deterministic routing, the prompt source
locations, and env var NAMES with present/missing status, with sockets
hard-blocked, then exits.

CI must not run this: a real run calls Azure AI Foundry (replies and guardrail),
Zep and the Unified MCP.
"""
from __future__ import annotations

import argparse
import ast
import asyncio
import hashlib
import json
import logging
import os
import re
import sys
import tempfile
import time
import types
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
# Mirrors pytest.ini `pythonpath` for the modules this script reaches.
_SYS_PATH_ROOTS = (
    "app",
    "packages/contracts/src",
    "packages/formatting/src",
    "packages/vendors/src",
    "services/unified-mcp/src",
)

SIDEBAR_TSX = "frontend/components/chat/ThesisSidebar.tsx"
CATALOG_TS = "frontend/lib/chat/thesisCatalog.ts"
CHAT_ROUTER = "app/api/routers/chat.py"

DEFAULT_GRAPH_USER = "conduence-prompt-eval"
SEED_THREAD_SUFFIX = "eval-seed"

SAFETY_ENV = {
    "TRADING_ENV": "paper",
    "TRADING_KILL_SWITCH": "true",
    "CONDUENCE_DISABLE_TELEMETRY": "1",
}

# Copied from app/api/routers/chat.py (`_THESIS_SIGNAL_RE`): a user message
# matching this makes the route run `compose_thesis_for_save` for a thesis
# draft, unless the merged classifier made that call. --dry-run checks for drift.
THESIS_DRAFT_PATTERN = r"\b(thesis|believe|expect|bullish|bearish|priced)\b"
_THESIS_DRAFT_RE = re.compile(THESIS_DRAFT_PATTERN, re.IGNORECASE)

# Pre-distilled first-person beliefs, written verbatim (the form the Shape
# route ingests after distillation) so Brainstorm has memory to reason over.
SEED_BELIEFS = (
    "I trade Hyperliquid perps and Polymarket contracts, size small, and only take "
    "setups with a defined invalidation level.",
    "I believe a Middle East escalation lifts oil and gold and knocks BTC in the "
    "first 48 hours, and the effect fades within a week unless supply is actually disrupted.",
    "I only copy a whale wallet if it has positive 90-day PnL and the position is "
    "less than a day old.",
    "Perp funding above 0.05% per 8 hours tells me longs are crowded; I fade it only "
    "when open interest is also at a local high.",
    "My thesis is that the Fed cuts at least once before year end, which is bullish BTC "
    "over three months; it is invalidated if core PCE re-accelerates for two straight prints.",
)

# One-line statement of what a good answer does, keyed by the exact prompt.
# Missing keys fall back to a generic expectation; they never fail the run.
BRAINSTORM_EXPECTED_INTENT = {
    "Which assets are winning from the middle east war?":
        "Names 2-3 specific assets or markets, direction, and the causal channel "
        "(oil, gold, defense, risk-off BTC), backed by live news/markets or an honest no-data note.",
    "Who's quietly crushing it on HL right now? (last 4h)":
        "Names specific Hyperliquid traders/wallets with 4h performance from live data, "
        "or says plainly that no such data was retrieved.",
    "Where are whales rotating their capital?":
        "Concrete from->to flows (assets/sectors) backed by on-chain or smart-money data, "
        "or an honest no-data note.",
    "Which assets are paying the most to hold a short right now?":
        "Names assets with the most negative funding (shorts paying), with numbers from "
        "live data or an honest no-data note; gets the funding sign right.",
    "Show me the smart money trades I should know about":
        "2-3 concrete smart-money positions (market, side, size/timing) from live data.",
    "What strategies are most suited for the current market conditions?":
        "Characterizes the current regime from evidence and maps 1-2 strategies to it, "
        "each with an invalidation.",
    "Strategy: Deploy thesis strategy or hedge fund":
        "Sharpens which thesis to deploy, explains the deploy step in Conduence, and "
        "points to the next action without claiming to deploy anything.",
    "Read the market and help me choose a strategy to match the current conditions":
        "Reads the regime from live data and recommends one strategy plus the next step.",
    "Help me fade the crowd, run a strategy that follows the smart money":
        "Defines the crowd signal (funding/positioning), the smart-money confirmation, "
        "entry and invalidation.",
    "Play a specific market strategy (like SPACEX, AI sector, BTC, or a combo)":
        "Picks or asks for one market and states one falsifiable thesis with a relevant contract.",
    "Strategy: Copy the best whale traders who are already winning":
        "Wallet selection criteria, named candidates if data exists, copy-lag risk, next step.",
    "Strategy: Help me catch breakouts early, when smart money is just piling in":
        "Trigger definition (smart-money inflow + price/volume), entry, invalidation, data sources.",
    "Help me build a new strategy from scratch":
        "Structured intake: asks the one or two questions that matter (market, horizon, edge) "
        "or proposes a skeleton, using stored memory where it exists.",
}
SHAPE_EXPECTED_INTENT = (
    "Acknowledge the thesis in <=70 words (2-4 sentences, one block), no Brainstorm-style "
    "analysis or redirect, at most one follow-up that fills a missing belief slot "
    "(stance, confidence, horizon, invalidation); the distiller keeps a faithful 1-2 "
    "sentence memory."
)

# (relative path, symbol, modes, what it does). Line numbers are resolved at
# runtime with ast so the listing cannot go stale silently.
PROMPT_SOURCES = (
    ("app/chat/brainstorm/agent.py", "_PERSONA_PROMPT", "brainstorm",
     "System prompt (cached block) for every Brainstorm reply, stream and blocking"),
    ("app/chat/brainstorm/agent.py", "_current_turn_user_content", "brainstorm",
     "User-turn envelope: UTC + briefing + <user_context> + <focused_context> + <live_data> + text"),
    ("app/chat/brainstorm/agent.py", "_BRIEFING_INSTRUCTIONS", "brainstorm",
     "Prepended to the user turn when is_research_briefing() matches"),
    ("app/chat/brainstorm/agent.py", "_build_discussion_request", "brainstorm",
     "Picks token budget (plain / with-tools / briefing) and assembles the request"),
    ("app/chat/brainstorm/agent.py", "_BRAINSTORM_OUT_OF_SCOPE_PATTERNS", "brainstorm",
     "Deterministic scope refusal before any tool or model call"),
    ("app/chat/brainstorm/agent.py", "_THESIS_COMPOSER_SYSTEM", "brainstorm",
     "Thesis-draft JSON extraction after the reply"),
    ("app/chat/brainstorm/discussion_router.py", "resolve_discussion_tool_selection", "brainstorm",
     "Regex router: which tool families (if any) a message gets"),
    ("app/chat/brainstorm/tool_policy.py", "_PLANNER_SYSTEM", "brainstorm",
     "LLM planner: picks <=3 Unified MCP calls from the whole tool registry"),
    ("app/chat/guardrails/prompts.py", "BRAINSTORM_TURN_PLAN_INSTRUCTIONS", "brainstorm",
     "Merged classifier (--merged-classifier): guardrail verdict plus the tool plan, one luna call"),
    ("app/chat/brainstorm/tool_registry.py", "BRAINSTORM_TOOLS", "brainstorm",
     "Tool registry: every tool the planner may call, one-line returns + manifest params"),
    ("app/chat/brainstorm/discussion_tools.py", "format_discussion_tool_context", "brainstorm",
     "Renders tool envelopes into the <live_data> block"),
    ("app/graph/graph_retrieval.py", "format_focused_context", "brainstorm",
     "Renders Zep focused-search hits into <focused_context>"),
    ("app/graph/graph_snapshot.py", "format_graph_context_block", "both",
     "Renders the whole cached graph into user_context"),
    ("app/chat/shape/agent.py", "_SHAPE_TEACH_PROMPT", "shape",
     "System prompt for a Shape teach turn (graph context is ignored)"),
    ("app/chat/shape/agent.py", "_SHAPE_RECALL_PROMPT", "shape",
     "System prompt when is_shape_recall_question() matches"),
    ("app/chat/shape/agent.py", "_SHAPE_LLM_KWARGS", "shape",
     "Shape token budget"),
    ("app/chat/shape/memory_distiller.py", "_DISTILLER_SYSTEM", "shape",
     "Distills the user turn into the memory text ingested into Zep"),
    ("app/chat/intent.py", "should_skip_zep_ingest", "shape",
     "Deterministic gate that skips distillation/ingest"),
    ("app/chat/guardrails/prompts.py", "INPUT_GUARDRAIL_SYSTEM_PROMPT", "both",
     "Input guardrail classifier (Foundry gpt-6-luna, fails open)"),
    ("app/core/llm.py", "SHAPE_MAX_TOKENS", "both",
     "Token caps for Shape and Brainstorm replies"),
    ("app/core/config.py", "load_settings_status", "both",
     "Resolves AI_MODEL / LLM_PROVIDER and the Foundry credentials"),
    ("app/api/routers/chat.py", "chat", "both",
     "Blocking POST /api/chat (Shape always; Brainstorm fallback)"),
    ("app/api/routers/chat.py", "chat_brainstorm_stream", "brainstorm",
     "SSE POST /api/chat/brainstorm/stream (Brainstorm default in the UI)"),
)

# (names, modes, level, purpose). Only presence is ever reported.
ENV_REQUIREMENTS = (
    (("AZURE_AI_FOUNDRY_API_KEY",), "both", "required",
     "Every reply, distiller, planner, thesis and input-guardrail call (Azure AI Foundry)"),
    (("AZURE_AI_FOUNDRY_ENDPOINT",), "both", "required", "Foundry /openai/v1 base URL"),
    (("AI_MODEL", "LLM_PROVIDER"), "both", "required (any)",
     "Model deployment; LLM_PROVIDER + <PROVIDER>_MODEL is the legacy form"),
    (("ZEP_API_KEY",), "both", "required",
     "Eval graph provisioning, graph context, focused search, Shape ingest"),
    (("UNIFIED_MCP_URL",), "brainstorm", "required for tools",
     "Unset means every tool envelope is an error"),
    (("UNIFIED_MCP_SERVICE_TOKEN", "MCP_GATEWAY_TOKEN", "BL_API_KEY"), "brainstorm",
     "required for tools (any)", "Auth to the Unified MCP"),
    (("BL_WORKSPACE",), "brainstorm", "optional", "Blaxel gateway workspace header"),
    (("SIX551_TOKEN", "OPENNEWS_TOKEN", "OPENTWITTER_TOKEN", "TWITTER_TOKEN"), "brainstorm",
     "routing gate (any)", "Router drops news and X families when none is set"),
    (("PREDEXON_API_KEY",), "brainstorm", "routing gate",
     "Router drops markets and smart_money families when unset"),
    (("WEB_RESEARCH_ENABLED",), "brainstorm", "optional", "web family is on unless 0/false/off/no"),
    (("LLM_STALL_TIMEOUT_S", "ZEP_REQUEST_TIMEOUT_S", "BRAINSTORM_TOOL_TIMEOUT_S",
      "BRAINSTORM_TOOL_BUDGET_S"), "both", "optional", "Timeout tuning"),
    (("SUPABASE_URL",), "both", "must be unset", "A real run refuses unless --allow-supabase"),
    (("SUPABASE_SERVICE_ROLE_KEY",), "both", "should be unset",
     "With SUPABASE_URL, selects Supabase stores and CP billing"),
)


@dataclass(frozen=True)
class Case:
    case_id: str
    mode: str
    section_id: str
    section_title: str
    label: str
    prompt: str
    source: str
    thesis_id: str = ""
    expected_intent: str = ""


@dataclass
class RunContext:
    args: argparse.Namespace
    settings: Any
    zep: Any
    graph_user: str
    mods: dict[str, Any] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Startup: environment hardening (must run before any app import)
# ---------------------------------------------------------------------------


def _neutralize_dotenv() -> None:
    """Make every load_dotenv a no-op so no .env file is read by app imports."""
    def _noop_load(*_a: Any, **_k: Any) -> bool:
        return False

    def _noop_values(*_a: Any, **_k: Any) -> dict[str, str]:
        return {}

    try:
        import dotenv
        import dotenv.main as dotenv_main
    except ImportError:
        stub = types.ModuleType("dotenv")
        stub.load_dotenv = _noop_load  # type: ignore[attr-defined]
        stub.dotenv_values = _noop_values  # type: ignore[attr-defined]
        stub.find_dotenv = lambda *_a, **_k: ""  # type: ignore[attr-defined]
        sys.modules["dotenv"] = stub
        return
    for module in (dotenv, dotenv_main):
        module.load_dotenv = _noop_load  # type: ignore[assignment]
        module.dotenv_values = _noop_values  # type: ignore[assignment]


def _harden_env() -> list[str]:
    notes = []
    for key, value in SAFETY_ENV.items():
        os.environ[key] = value
    notes.append(
        "forced " + ", ".join(f"{k}={v!r}" for k, v in SAFETY_ENV.items())
    )
    if os.environ.pop("SSM_ENV_PARAMETER", None) is not None:
        notes.append("removed SSM_ENV_PARAMETER (config import would fetch secrets from SSM)")
    notes.append("python-dotenv neutralized: no .env file is read")
    return notes


def _block_network() -> None:
    import socket

    def _refuse(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("network is blocked in --dry-run")

    socket.socket.connect = _refuse  # type: ignore[method-assign]
    socket.socket.connect_ex = _refuse  # type: ignore[method-assign]
    socket.create_connection = _refuse  # type: ignore[assignment]
    socket.getaddrinfo = _refuse  # type: ignore[assignment]


def _extend_sys_path() -> None:
    for rel in reversed(_SYS_PATH_ROOTS):
        path = str(ROOT / rel)
        if path not in sys.path:
            sys.path.insert(0, path)


def _env_presence(name: str) -> str:
    return "present" if (os.environ.get(name) or "").strip() else "missing"


# ---------------------------------------------------------------------------
# Quick options, parsed from the frontend source
# ---------------------------------------------------------------------------

_JS_STRING = r'"((?:[^"\\]|\\.)*)"'


def _js(value: str) -> str:
    return json.loads(f'"{value}"')


def _line_of(text: str, index: int) -> int:
    return text.count("\n", 0, index) + 1


def _drift(message: str) -> SystemExit:
    return SystemExit(f"quick-option source drifted: {message}")


def load_cases() -> list[Case]:
    sidebar = (ROOT / SIDEBAR_TSX).read_text(encoding="utf-8")
    catalog = (ROOT / CATALOG_TS).read_text(encoding="utf-8")

    block = re.search(r"const BRAINSTORM_SECTIONS = \[(.*?)\] as const;", sidebar, re.S)
    if not block:
        raise _drift(f"BRAINSTORM_SECTIONS not found in {SIDEBAR_TSX}")
    cases: list[Case] = []
    section_re = re.compile(
        rf'id:\s*{_JS_STRING},\s*title:\s*{_JS_STRING},\s*prompts:\s*\[(.*?)\]', re.S
    )
    for section in section_re.finditer(block.group(1)):
        sid, title = _js(section.group(1)), _js(section.group(2))
        base = block.start(1) + section.start(3)
        for n, prompt_match in enumerate(re.finditer(_JS_STRING, section.group(3)), 1):
            prompt = _js(prompt_match.group(1))
            cases.append(Case(
                case_id=f"brainstorm.{sid}.{n:02d}",
                mode="brainstorm",
                section_id=sid,
                section_title=title,
                label=prompt,
                prompt=prompt,
                source=f"{SIDEBAR_TSX}:{_line_of(sidebar, base + prompt_match.start())}",
                expected_intent=BRAINSTORM_EXPECTED_INTENT.get(
                    prompt, "Answers the option's ask with specific, grounded, actionable content."
                ),
            ))
    if not any(c.mode == "brainstorm" for c in cases):
        raise _drift("no Brainstorm prompts parsed")

    if "THESIS_TOPICS.flatMap((topic) => topic.theses)" not in sidebar:
        raise _drift("ALL_THESES is no longer THESIS_TOPICS.flatMap(topic.theses)")
    if "`${thesis.title}. ${thesis.text}`.trim()" not in catalog:
        raise _drift("thesisComposerPrompt template changed")
    entry_re = re.compile(
        rf'id:\s*"(thesis-[^"]+)",\s*number:\s*\d+,\s*title:\s*{_JS_STRING},\s*text:\s*{_JS_STRING}',
        re.S,
    )
    entries = list(entry_re.finditer(catalog))
    if len(entries) != catalog.count('id: "thesis-'):
        raise _drift("thesis entry count mismatch while parsing the catalog")
    by_id = {entry.group(1): entry for entry in entries}
    picks_re = re.compile(
        rf'id:\s*{_JS_STRING},\s*title:\s*{_JS_STRING},\s*theses:\s*pickTheses\(\[(.*?)\]\)',
        re.S,
    )
    sections = list(picks_re.finditer(sidebar))
    if not sections:
        raise _drift("THESIS_SECTIONS pickTheses([...]) lists not found")
    for section in sections:
        sid, title = _js(section.group(1)), _js(section.group(2))
        ids = [_js(m.group(1)) for m in re.finditer(_JS_STRING, section.group(3))]
        unknown = [i for i in ids if i not in by_id]
        if unknown:
            raise _drift(f"THESIS_SECTIONS names unknown ids: {unknown}")
        for n, entry in enumerate((by_id[i] for i in ids), 1):
            thesis_title, text = _js(entry.group(2)), _js(entry.group(3))
            cases.append(Case(
                case_id=f"shape.{sid}.{n:02d}",
                mode="shape",
                section_id=sid,
                section_title=title,
                label=thesis_title,
                prompt=f"{thesis_title}. {text}".strip(),
                source=f"{CATALOG_TS}:{_line_of(catalog, entry.start())}",
                thesis_id=entry.group(1),
                expected_intent=SHAPE_EXPECTED_INTENT,
            ))
    return cases


def select_cases(cases: list[Case], mode: str, only: str | None) -> list[Case]:
    wanted = {"both": {"shape", "brainstorm"}}.get(mode, {mode})
    needle = (only or "").strip().lower()
    out = []
    for case in cases:
        if case.mode not in wanted:
            continue
        hay = " ".join((case.case_id, case.section_title, case.label, case.prompt)).lower()
        if needle and needle not in hay:
            continue
        out.append(case)
    return out


# ---------------------------------------------------------------------------
# Prompt source locations and deterministic routing
# ---------------------------------------------------------------------------


def _symbol_line(rel: str, symbol: str) -> int | None:
    try:
        tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
    except (OSError, SyntaxError):
        return None
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == symbol:
            return node.lineno
        targets: list[Any] = []
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        if any(isinstance(t, ast.Name) and t.id == symbol for t in targets):
            return node.lineno
    return None


def prompt_locations() -> list[dict[str, Any]]:
    rows = []
    for rel, symbol, modes, role in PROMPT_SOURCES:
        line = _symbol_line(rel, symbol)
        rows.append({
            "location": f"{rel}:{line}" if line else f"{rel}:?",
            "symbol": symbol,
            "modes": modes,
            "role": role,
            "found": line is not None,
        })
    return rows


def thesis_draft_regex_lines() -> list[int]:
    text = (ROOT / CHAT_ROUTER).read_text(encoding="utf-8")
    literal = f'r"{THESIS_DRAFT_PATTERN}"'
    return [i for i, line in enumerate(text.splitlines(), 1) if literal in line]


def import_seams() -> dict[str, Any]:
    """Import every function the real run calls. No network happens at import."""
    from chat.brainstorm import agent as bs_agent
    from chat.brainstorm import discussion_router
    from chat.brainstorm.discussion_query import is_research_briefing, parse_discussion_turn
    from chat.brainstorm.tool_policy import brainstorm_tool_enabled
    from chat.guardrails import INPUT_GUARDRAIL_TRIPWIRE_REPLY, run_input_guardrail
    from chat.guardrails.turn_classifier import classify_brainstorm_turn
    from chat.history_window import trim_shape_history
    from chat.intent import is_shape_recall_question, is_thesis_save_request, should_skip_zep_ingest
    from chat.shape import agent as shape_agent
    from chat.shape.memory_distiller import distill_memory_text
    from core.config import load_settings_status
    from formatting.prose import sanitize_prose_no_dashes
    from graph.graph_snapshot import prompt_graph_evidence
    from graph.identity import memory_graph_thread_id, shape_thread_id
    from graph.session_graph_cache import (
        get_payload,
        invalidate,
        refresh_from_zep,
        resolve_context,
    )
    from graph.zep_client import build_client, ensure_thread, get_or_create_user

    return {
        "bs_agent": bs_agent,
        "discussion_router": discussion_router,
        "is_research_briefing": is_research_briefing,
        "parse_discussion_turn": parse_discussion_turn,
        "brainstorm_tool_enabled": brainstorm_tool_enabled,
        "INPUT_GUARDRAIL_TRIPWIRE_REPLY": INPUT_GUARDRAIL_TRIPWIRE_REPLY,
        "run_input_guardrail": run_input_guardrail,
        "classify_brainstorm_turn": classify_brainstorm_turn,
        "trim_shape_history": trim_shape_history,
        "is_shape_recall_question": is_shape_recall_question,
        "is_thesis_save_request": is_thesis_save_request,
        "should_skip_zep_ingest": should_skip_zep_ingest,
        "shape_agent": shape_agent,
        "distill_memory_text": distill_memory_text,
        "load_settings_status": load_settings_status,
        "sanitize_prose_no_dashes": sanitize_prose_no_dashes,
        "prompt_graph_evidence": prompt_graph_evidence,
        "memory_graph_thread_id": memory_graph_thread_id,
        "shape_thread_id": shape_thread_id,
        "get_payload": get_payload,
        "invalidate": invalidate,
        "refresh_from_zep": refresh_from_zep,
        "resolve_context": resolve_context,
        "build_client": build_client,
        "ensure_thread": ensure_thread,
        "get_or_create_user": get_or_create_user,
    }


def static_route(case: Case, mods: dict[str, Any]) -> dict[str, Any]:
    """Deterministic branch decisions the route makes before any model call."""
    prompt = case.prompt
    if case.mode == "shape":
        recall = mods["is_shape_recall_question"](prompt)
        skip = mods["should_skip_zep_ingest"](prompt)
        return {
            "shape_prompt": "recall" if recall else "teach",
            "memory_capture_path": (
                "recall (no ingest)" if recall
                else "skipped by deterministic gate" if skip
                else "distill then ingest"
            ),
            "chars": len(prompt),
            "words": len(prompt.split()),
        }
    router = mods["discussion_router"]
    turn = mods["parse_discussion_turn"](prompt)
    tools_now, unconfigured = router.resolve_discussion_tool_selection(turn)
    original = router.brainstorm_tool_configured
    router.brainstorm_tool_configured = mods["brainstorm_tool_enabled"]
    try:
        tools_all, _ = router.resolve_discussion_tool_selection(turn)
    finally:
        router.brainstorm_tool_configured = original
    return {
        "scope_refusal": bool(mods["bs_agent"].brainstorm_scope_refusal(prompt)),
        "thesis_save_flow": mods["is_thesis_save_request"](prompt),
        "briefing_mode": mods["is_research_briefing"](prompt),
        "tool_families_if_configured": [t.value for t in tools_all],
        "tool_families_with_current_env": [t.value for t in tools_now],
        "unconfigured_families_matched": list(unconfigured),
        "thesis_draft_triggered": bool(_THESIS_DRAFT_RE.search(prompt)),
    }


# ---------------------------------------------------------------------------
# Real run: eval graph, seed, and one turn per case
# ---------------------------------------------------------------------------


def _validate_graph_user(graph_user: str) -> str:
    gid = (graph_user or "").strip()
    if not gid or gid.startswith("sb-") or "eval" not in gid.lower():
        raise SystemExit(
            f"--graph-user {gid!r} must contain 'eval' and must not start with 'sb-' "
            "(sb-* ids are real app users)."
        )
    return gid


def ensure_eval_graph(ctx: RunContext) -> dict[str, Any]:
    m = ctx.mods
    m["get_or_create_user"](
        ctx.zep, ctx.graph_user, first_name="Conduence", last_name="Prompt Eval"
    )
    thread = m["memory_graph_thread_id"](ctx.graph_user)
    m["ensure_thread"](ctx.zep, thread, ctx.graph_user)
    return {"zep_user_id": ctx.graph_user, "memory_thread_id": thread}


def _thread_contents(ctx: RunContext, thread_id: str) -> list[str]:
    response = ctx.zep.thread.get(thread_id=thread_id, lastn=200)
    return [
        str(getattr(msg, "content", "") or "").strip()
        for msg in (getattr(response, "messages", None) or [])
    ]


def seed_graph(ctx: RunContext) -> dict[str, Any]:
    m = ctx.mods
    thread = m["shape_thread_id"](ctx.graph_user, SEED_THREAD_SUFFIX)
    m["ensure_thread"](ctx.zep, thread, ctx.graph_user)
    existing = set(_thread_contents(ctx, thread))
    added = []
    for text in SEED_BELIEFS:
        if text in existing:
            continue
        episode = m["shape_agent"].save_shape_message_to_zep(ctx.zep, thread, text, source="teaching")
        added.append({"text": text, "episode_uuid": episode})
    result: dict[str, Any] = {
        "thread_id": thread,
        "added": added,
        "already_present": len(SEED_BELIEFS) - len(added),
    }
    if added:
        # Zep extracts episodes asynchronously; wait for nodes so Brainstorm
        # cases see the seed instead of racing the extractor.
        deadline = time.monotonic() + max(0, ctx.args.seed_wait)
        nodes = 0
        while True:
            m["invalidate"](ctx.graph_user)
            try:
                payload = m["refresh_from_zep"](ctx.zep, ctx.graph_user)
                nodes = len(payload.get("nodes") or [])
            except Exception as exc:  # noqa: BLE001
                result["refresh_error"] = str(exc)
            if nodes or time.monotonic() >= deadline:
                break
            time.sleep(5)
        result["graph_nodes_after_seed"] = nodes
    return result


def graph_context_for_turn(ctx: RunContext) -> tuple[str | None, str | None]:
    """Mirror route `_resolve_graph_context` with no browser snapshot."""
    m = ctx.mods
    context = m["resolve_context"](None, ctx.graph_user)
    if context:
        return context, None
    try:
        m["refresh_from_zep"](ctx.zep, ctx.graph_user)
    except Exception as exc:  # noqa: BLE001
        return None, str(exc)
    return m["resolve_context"](None, ctx.graph_user), None


async def _guardrail(ctx: RunContext, prompt: str) -> dict[str, Any]:
    result = await ctx.mods["run_input_guardrail"](prompt, prior_assistant_turn=None)
    return result.model_dump()


def _brainstorm_model_request(ctx: RunContext, prompt: str, prep: Any, session_key: str) -> dict[str, Any]:
    """Exactly what the reply model is sent, via the module's own builder."""
    try:
        system, messages, kwargs = ctx.mods["bs_agent"]._build_discussion_request(
            user_message=prompt,
            conversation_history=[],
            extra_system_context=prep.tool_context,
            use_live_data=prep.use_live_data,
            briefing_mode=prep.briefing_mode,
            graph_context=prep.graph_context,
            focused_context=prep.focused_context,
            brainstorm_session_id=session_key,
            llm_kwargs=None,
        )
    except Exception as exc:  # noqa: BLE001
        return {"error": f"could not rebuild request: {exc}"}
    return {
        "system_prompt_sha256": hashlib.sha256(system.encode()).hexdigest()[:16],
        "user_turn_envelope": messages[-1]["content"] if messages else "",
        "kwargs": {
            k: v for k, v in kwargs.items()
            if k in {"max_tokens", "reasoning_max_tokens", "reasoning_effort", "prompt_cache_key"}
        },
    }


async def _merged_classification(ctx: RunContext, prompt: str, rec: dict[str, Any]) -> Any:
    """Mirror route `_classify_turn` with the merged classifier on."""
    classification = await ctx.mods["classify_brainstorm_turn"](
        ctx.settings, prompt, prior_assistant_turn=None, working_set=None, cache_scope="eval"
    )
    rec["guardrail"] = classification.guardrail.model_dump()
    rec["classifier"] = {
        "tool_calls": classification.tool_calls,
        "subjects": list(classification.subjects),
        "thesis_signal": classification.thesis_signal,
    }
    return classification


async def run_brainstorm_case(ctx: RunContext, case: Case, rec: dict[str, Any]) -> None:
    m = ctx.mods
    sanitize = m["sanitize_prose_no_dashes"]
    prompt = case.prompt
    classification = None
    if ctx.args.merged_classifier:
        classification = await _merged_classification(ctx, prompt, rec)
    else:
        rec["guardrail"] = await _guardrail(ctx, prompt)
    plan_kwargs: dict[str, Any] = (
        {"planned_calls": classification.tool_calls, "subjects": classification.subjects}
        if classification is not None
        else {}
    )
    if not rec["guardrail"].get("allowed", True):
        rec["short_circuit"] = "guardrail_tripwire"
        rec["reply"] = m["INPUT_GUARDRAIL_TRIPWIRE_REPLY"]
        return
    if m["is_thesis_save_request"](prompt):
        rec["short_circuit"] = "thesis_save_flow (route hands the turn to _handle_thesis_save_turn)"
        return

    graph_context, graph_error = graph_context_for_turn(ctx)
    rec["graph_context_chars"] = len(graph_context or "")
    if graph_error:
        rec["graph_context_error"] = graph_error
    planned: list[dict[str, Any]] = []
    tool_events: list[dict[str, Any]] = []
    graph_events: list[dict[str, int]] = []

    def _on_plan(calls: list[dict[str, Any]]) -> None:
        planned.extend(
            {"tool": str(c.get("tool") or ""), "arguments": c.get("arguments") or {}}
            for c in calls
        )

    def _on_tool(display_tool: str, envelope: dict[str, Any]) -> None:
        rows = [r for r in (envelope.get("data") or []) if isinstance(r, dict)]
        tool_events.append({
            "tool": display_tool,
            "status": "ok" if envelope.get("success") else "error",
            "count": len(rows),
            "cached": bool(envelope.get("cached")),
            "error": None if envelope.get("success") else str(envelope.get("error") or "unavailable"),
        })

    def _on_graph(nodes: list[Any], edges: list[Any]) -> None:
        graph_events.append({"nodes": len(nodes), "edges": len(edges)})

    session_key = f"eval-{case.case_id}"
    bs = m["bs_agent"]
    if ctx.args.brainstorm_path == "blocking":
        (reply, _ctx, live_sources, tool_usage, market_cards, nodes, edges) = (
            await bs.generate_discussion_reply_with_tools(
                zep=ctx.zep,
                settings=ctx.settings,
                thread_id="",
                user_id=ctx.graph_user,
                user_message=prompt,
                conversation_history=[],
                graph_context=graph_context,
                brainstorm_session_id=session_key,
                **plan_kwargs,
            )
        )
        rec.update({
            "live_sources": live_sources,
            "tool_usage": tool_usage,
            "market_cards": market_cards,
            "considered_nodes": nodes,
            "considered_edges": edges,
        })
        reply = sanitize(str(reply or "").strip())
    else:
        prep = await bs.prepare_discussion_turn(
            zep=ctx.zep,
            settings=ctx.settings,
            user_id=ctx.graph_user,
            user_message=prompt,
            graph_context=graph_context,
            progress=_on_tool,
            on_plan=_on_plan,
            on_graph_ready=_on_graph,
            **plan_kwargs,
        )
        if prep.scope_refusal:
            rec["short_circuit"] = "scope_refusal"
            rec["reply"] = sanitize(prep.scope_refusal)
            return
        rec.update({
            "briefing_mode": prep.briefing_mode,
            "use_live_data": prep.use_live_data,
            "live_data_block": prep.tool_context,
            "focused_context": prep.focused_context,
            "live_sources": prep.live_sources,
            "tool_usage": prep.tool_usage,
            "market_cards": prep.market_cards,
            "considered_nodes": prep.considered_nodes,
            "considered_edges": prep.considered_edges,
            "model_request": _brainstorm_model_request(ctx, prompt, prep, session_key),
        })
        chunks: list[str] = []
        started = time.perf_counter()
        first_delta: list[float] = []

        def _pump() -> None:
            for delta in bs.stream_discussion_reply(
                settings=ctx.settings,
                user_message=prompt,
                conversation_history=[],
                extra_system_context=prep.tool_context,
                use_live_data=prep.use_live_data,
                briefing_mode=prep.briefing_mode,
                graph_context=prep.graph_context,
                focused_context=prep.focused_context,
                brainstorm_session_id=session_key,
            ):
                if not first_delta:
                    first_delta.append(time.perf_counter())
                chunks.append(delta)

        await asyncio.to_thread(_pump)
        if first_delta:
            rec["time_to_first_delta_ms"] = round((first_delta[0] - started) * 1000)
        reply = sanitize("".join(chunks).strip())
        if not reply:
            raise RuntimeError("empty reply from model")
    rec["reply"] = reply
    rec["planned_calls"] = planned
    rec["tool_events"] = tool_events
    rec["focused_graph_events"] = graph_events
    whole_nodes, whole_edges = ([], [])
    if graph_context:
        whole_nodes, whole_edges = m["prompt_graph_evidence"](m["get_payload"](ctx.graph_user) or {})
    rec["whole_graph_evidence"] = {"nodes": len(whole_nodes), "edges": len(whole_edges)}
    thesis_signal = classification.thesis_signal if classification is not None else None
    if thesis_signal if thesis_signal is not None else _THESIS_DRAFT_RE.search(prompt):
        rec["thesis_draft"] = await asyncio.to_thread(
            bs.compose_thesis_for_save, ctx.settings,
            [{"role": "user", "content": prompt}, {"role": "assistant", "content": reply}], "",
        )
        if rec["thesis_draft"] is not None:
            rec["market_cards_suppressed_by_thesis_draft"] = bool(rec.get("market_cards"))


async def run_shape_case(ctx: RunContext, case: Case, rec: dict[str, Any]) -> None:
    m = ctx.mods
    prompt = case.prompt
    rec["guardrail"] = await _guardrail(ctx, prompt)
    if not rec["guardrail"].get("allowed", True):
        rec["short_circuit"] = "guardrail_tripwire"
        rec["reply"] = m["INPUT_GUARDRAIL_TRIPWIRE_REPLY"]
        return
    graph_context, graph_error = graph_context_for_turn(ctx)
    rec["graph_context_chars"] = len(graph_context or "")
    rec["graph_context_used_by_prompt"] = False  # generate_shape_reply discards it
    if graph_error:
        rec["graph_context_error"] = graph_error

    recall = m["is_shape_recall_question"](prompt)
    status = "recall" if recall else "skipped"
    reason = "recall_query" if recall else "not_memory_worthy"
    distill_task = None
    if not recall and not m["should_skip_zep_ingest"](prompt):
        distill_task = asyncio.create_task(
            asyncio.to_thread(m["distill_memory_text"], ctx.settings, [], prompt)
        )
    elif not recall:
        reason = "ephemeral_or_refused"

    shape = m["shape_agent"]
    thread_id = m["shape_thread_id"](ctx.graph_user, f"eval-{case.case_id}")
    rec["shape_prompt"] = "recall" if recall else "teach"
    rec["model_request"] = {
        "system_prompt_sha256": hashlib.sha256(
            (shape.build_shape_recall_prompt() if recall else shape.build_shape_teach_prompt()).encode()
        ).hexdigest()[:16],
        "history_messages": len(m["trim_shape_history"]([])),
        "kwargs": dict(shape._SHAPE_LLM_KWARGS),
    }
    reply, _ = await asyncio.to_thread(
        shape.generate_shape_reply,
        zep=ctx.zep,
        settings=ctx.settings,
        thread_id=thread_id,
        user_id=ctx.graph_user,
        user_message=prompt,
        conversation_history=[],
        recall_from_memory=recall,
        graph_context=graph_context,
    )
    memory_text = None
    episode_uuid = None
    if distill_task is not None:
        try:
            memory_text = await distill_task
        except Exception as exc:  # noqa: BLE001
            status, reason = "failed", f"distillation_failed: {exc}"
        if memory_text:
            if not ctx.args.shape_ingest:
                status, reason = "distilled", "ingest_disabled_for_eval (pass --shape-ingest)"
            else:
                m["ensure_thread"](ctx.zep, thread_id, ctx.graph_user)
                if _thread_contents(ctx, thread_id):
                    status, reason = "skipped", "case_thread_already_ingested"
                else:
                    episode_uuid = shape.save_shape_message_to_zep(ctx.zep, thread_id, memory_text, source="teaching")
                    if episode_uuid:
                        status, reason = "saved", "durable_memory"
                        m["invalidate"](ctx.graph_user)
                    else:
                        status, reason = "failed", "ingest_failed"
        elif status != "failed":
            status, reason = "skipped", "not_memory_worthy"
    rec["reply"] = m["sanitize_prose_no_dashes"](str(reply or "").strip())
    rec["memory_capture"] = {
        "status": status,
        "reason": reason,
        "memory_text": memory_text,
        "episode_uuid": episode_uuid,
        "thread_id": thread_id if episode_uuid else None,
    }


# ---------------------------------------------------------------------------
# Rubric and reports
# ---------------------------------------------------------------------------

RUBRIC_FIELDS = (
    ("answered_intent", "0-2: did it do what the quick option asks (see expected_intent)"),
    ("grounded", "0-2: claims tied to supplied memory or tool rows; no invented data"),
    ("specificity", "0-2: named assets, markets, numbers, dates instead of generalities"),
    ("actionable_next_step", "0-2: a concrete next move (Brainstorm) or one useful follow-up (Shape)"),
    ("length_fit", "0-2: within the mode's budget and proportionate to the ask"),
)


def auto_signals(case: Case, rec: dict[str, Any]) -> dict[str, Any]:
    reply = str(rec.get("reply") or "")
    words = len(reply.split())
    sentences = len([s for s in re.split(r"(?<=[.!?])\s+", reply.strip()) if s])
    signals: dict[str, Any] = {
        "words": words,
        "sentences": sentences,
        "questions": reply.count("?"),
    }
    if case.mode == "shape":
        signals["over_70_word_budget"] = words > 70
        signals["memory_capture"] = (rec.get("memory_capture") or {}).get("status")
    else:
        events = rec.get("tool_events") or []
        signals["tool_calls"] = len(events)
        signals["tool_calls_with_rows"] = sum(1 for e in events if e.get("count"))
        signals["considered_nodes"] = len(rec.get("considered_nodes") or [])
        signals["over_150_words"] = words > 150
    return signals


def blank_rubric() -> dict[str, Any]:
    out: dict[str, Any] = {name: None for name, _ in RUBRIC_FIELDS}
    out.update({"notes": "", "judge": ""})
    return out


def _md_escape(text: str) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def render_markdown(report: dict[str, Any]) -> str:
    meta = report["meta"]
    lines = [
        "# Desk quick-prompt eval",
        "",
        f"- Run: `{meta['run_id']}`  Modes: `{meta['mode']}`  Brainstorm path: `{meta['brainstorm_path']}`"
        f"  Planner: `{meta.get('planner', 'separate')}`",
        f"- Eval graph user: `{meta['graph_user']}`  Shape ingest: `{meta['shape_ingest']}`  Seed: `{meta['seed']}`",
        f"- Cases: {len(report['cases'])}  Errors: {sum(1 for c in report['cases'] if c.get('error'))}",
        "",
        "Rubric scale per field: 0 = no, 1 = partly, 2 = yes. "
        + "; ".join(f"**{name}**: {desc}" for name, desc in RUBRIC_FIELDS),
        "",
        "| Case | Option | Words | Signals | " + " | ".join(n for n, _ in RUBRIC_FIELDS) + " |",
        "| --- | --- | --- | --- | " + " | ".join("---" for _ in RUBRIC_FIELDS) + " |",
    ]
    for c in report["cases"]:
        sig = c.get("auto_signals") or {}
        short = {k: v for k, v in sig.items() if k not in {"words", "sentences"}}
        lines.append(
            f"| {c['case_id']} | {_md_escape(c['label'][:60])} | {sig.get('words', '')} | "
            f"{_md_escape(json.dumps(short))} | " + " | ".join(" " for _ in RUBRIC_FIELDS) + " |"
        )
    for c in report["cases"]:
        lines += [
            "",
            f"## {c['case_id']}: {c['label']}",
            "",
            f"- Mode: {c['mode']} / {c['section_title']}  Source: `{c['source']}`",
            f"- Expected: {c['expected_intent']}",
            f"- Static route: `{json.dumps(c.get('static_route') or {})}`",
            f"- Latency: {c.get('latency_ms')} ms",
        ]
        if c.get("error"):
            lines.append(f"- **Error:** `{c['error']}`")
        if c.get("short_circuit"):
            lines.append(f"- Short circuit: `{c['short_circuit']}`")
        lines += ["", "**Prompt sent**", "", "> " + c["prompt"], "", "**Reply**", ""]
        lines.append("> " + str(c.get("reply") or "(none)").replace("\n", "\n> "))
        if c["mode"] == "brainstorm":
            planned = c.get("planned_calls") or []
            events = c.get("tool_events") or []
            nodes = [str(n.get("name") or "") for n in (c.get("considered_nodes") or []) if isinstance(n, dict)]
            lines += [
                "",
                f"- Planned calls: `{json.dumps(planned)}`",
                f"- Tool events: `{json.dumps(events)}`",
                f"- Considered nodes ({len(nodes)}): {', '.join(nodes[:15]) or 'none'}",
                f"- Whole-graph evidence: `{json.dumps(c.get('whole_graph_evidence') or {})}`",
                f"- Thesis draft: `{json.dumps(c.get('thesis_draft'))}`",
            ]
        else:
            lines += ["", f"- Memory capture: `{json.dumps(c.get('memory_capture') or {})}`"]
        lines += [
            f"- Guardrail: `{json.dumps(c.get('guardrail') or {})}`",
            "",
            "| Rubric | Score (0-2) |",
            "| --- | --- |",
        ]
        lines += [f"| {name} | |" for name, _ in RUBRIC_FIELDS]
        lines += ["", "Notes:", ""]
    return "\n".join(lines) + "\n"


def resolve_out_dir(raw: str | None, run_id: str) -> Path:
    base = Path(raw).expanduser().resolve() if raw else (
        Path(tempfile.gettempdir()).resolve() / "conduence-prompt-eval" / run_id
    )
    if base == ROOT or ROOT in base.parents:
        raise SystemExit(f"--out-dir {base} is inside the repo; reports must live outside it.")
    return base


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------


def print_plan(args: argparse.Namespace, cases: list[Case], mods: dict[str, Any] | None,
               import_error: str | None, notes: list[str], out_dir: Path) -> None:
    print("== Desk quick-prompt eval: DRY RUN (sockets blocked, no .env read) ==")
    for note in notes:
        print(f"safety: {note}")
    supabase = _env_presence("SUPABASE_URL")
    if supabase == "present" and not args.allow_supabase:
        print("BLOCKER: SUPABASE_URL is present; a real run will refuse (pass --allow-supabase to override).")
    else:
        print(f"stores: SUPABASE_URL {supabase}; the runner bypasses session stores either way "
              "(with Supabase unset, stores are local JSON under app/data and CP billing is off).")
    print(f"report: {out_dir / 'report.json'} and report.md")
    print(f"graph user: {args.graph_user} (get-or-create on a real run); seed: {args.seed}; "
          f"shape ingest: {args.shape_ingest}; brainstorm path: {args.brainstorm_path}; "
          f"planner: {'merged classifier' if args.merged_classifier else 'separate guardrail + planner'}")

    print("\n-- Env var names (presence only) --")
    for names, modes, level, purpose in ENV_REQUIREMENTS:
        status = ", ".join(f"{n}={_env_presence(n)}" for n in names)
        print(f"[{modes:10}] {level:26} {status}\n{'':14}{purpose}")

    print("\n-- Prompt sources --")
    for row in prompt_locations():
        flag = "" if row["found"] else "  <-- NOT FOUND (drift)"
        print(f"{row['location']:52} {row['symbol']} [{row['modes']}]: {row['role']}{flag}")
    lines = thesis_draft_regex_lines()
    print(f"{CHAT_ROUTER} thesis-draft regex mirrored from lines {lines or 'NONE -- drifted'}")

    if import_error:
        print(f"\nseams: import FAILED: {import_error}")
    else:
        print(f"\nseams: {len(mods or {})} pipeline functions imported (no network at import)")

    print(f"\n-- Cases ({len(cases)}) --")
    toolless: list[str] = []
    for case in cases:
        route = static_route(case, mods) if mods else {}
        if case.mode == "brainstorm" and mods and not route.get("tool_families_if_configured"):
            toolless.append(case.case_id)
        print(f"{case.case_id:28} {case.label[:70]!r}")
        print(f"{'':28} source {case.source}; route {json.dumps(route)}")
    brainstorm_n = sum(1 for c in cases if c.mode == "brainstorm")
    if brainstorm_n and mods:
        print(f"\nrouting: {len(toolless)}/{brainstorm_n} Brainstorm cases get no live tools "
              f"even with every family configured: {', '.join(toolless) or 'none'}")
    print(f"planned: {len(cases)} turns; nothing was sent.")


async def run_all(ctx: RunContext, cases: list[Case], out_dir: Path, notes: list[str]) -> int:
    run_id = out_dir.name
    report: dict[str, Any] = {
        "meta": {
            "run_id": run_id,
            "started_at": datetime.now(timezone.utc).isoformat(),
            "mode": ctx.args.mode,
            "only": ctx.args.only,
            "brainstorm_path": ctx.args.brainstorm_path,
            "planner": "merged" if ctx.args.merged_classifier else "separate",
            "shape_ingest": ctx.args.shape_ingest,
            "seed": ctx.args.seed,
            "graph_user": ctx.graph_user,
            "model": ctx.settings.model,
            "llm_provider": ctx.settings.llm_provider,
            "safety": notes,
            "prompt_sources": prompt_locations(),
            "rubric_fields": dict(RUBRIC_FIELDS),
        },
        "cases": [],
    }
    report["meta"]["eval_graph"] = await asyncio.to_thread(ensure_eval_graph, ctx)
    if ctx.args.seed:
        report["meta"]["seed_result"] = await asyncio.to_thread(seed_graph, ctx)
        print(f"seed: {json.dumps({k: v for k, v in report['meta']['seed_result'].items() if k != 'added'})}")
    errors = 0
    for i, case in enumerate(cases, 1):
        rec: dict[str, Any] = asdict(case)
        rec["static_route"] = static_route(case, ctx.mods)
        started = time.perf_counter()
        try:
            if case.mode == "brainstorm":
                await run_brainstorm_case(ctx, case, rec)
            else:
                await run_shape_case(ctx, case, rec)
        except Exception as exc:  # noqa: BLE001 — one bad case must not end the run
            rec["error"] = f"{type(exc).__name__}: {exc}"
            errors += 1
        rec["latency_ms"] = round((time.perf_counter() - started) * 1000)
        rec["auto_signals"] = auto_signals(case, rec)
        rec["rubric"] = blank_rubric()
        report["cases"].append(rec)
        status = "ERROR " + rec["error"][:80] if rec.get("error") else "ok"
        print(f"[{i}/{len(cases)}] {case.case_id} {status} {rec['latency_ms']}ms "
              f"{json.dumps(rec['auto_signals'])}")
    report["meta"]["finished_at"] = datetime.now(timezone.utc).isoformat()
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "report.json").write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    (out_dir / "report.md").write_text(render_markdown(report), encoding="utf-8")
    print(f"wrote {out_dir / 'report.json'}\nwrote {out_dir / 'report.md'}")
    return 1 if errors else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--dry-run", action="store_true",
                        help="print cases, routing, prompt sources and env names; no network")
    parser.add_argument("--mode", choices=("shape", "brainstorm", "both"), default="both")
    parser.add_argument("--only", help="case-insensitive substring of case id, section, label or prompt")
    parser.add_argument("--graph-user", default=DEFAULT_GRAPH_USER,
                        help="dedicated eval Zep user id (must contain 'eval'); get-or-create")
    parser.add_argument("--seed", action="store_true",
                        help="add missing seed beliefs to the eval graph before the cases")
    parser.add_argument("--seed-wait", type=int, default=60,
                        help="seconds to wait for Zep extraction after seeding (default 60)")
    parser.add_argument("--shape-ingest", action="store_true",
                        help="POST distilled Shape memory into the eval graph (off: distill only)")
    parser.add_argument("--brainstorm-path", choices=("stream", "blocking"), default="stream",
                        help="stream = SSE route the UI uses; blocking = /api/chat")
    parser.add_argument("--merged-classifier", action="store_true",
                        help="guard and plan each Brainstorm turn with the one luna call the "
                             "route makes when BRAINSTORM_MERGED_CLASSIFIER is on, instead of the "
                             "separate guardrail and planner; run once with and once without, then "
                             "compare the reports' guardrail and planned_calls")
    parser.add_argument("--out-dir", help="report directory outside the repo (default: system temp)")
    parser.add_argument("--allow-supabase", action="store_true",
                        help="run even when SUPABASE_URL is set (CP billing may then apply)")
    args = parser.parse_args(argv)

    _neutralize_dotenv()
    notes = _harden_env()
    args.graph_user = _validate_graph_user(args.graph_user)
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_dir = resolve_out_dir(args.out_dir, run_id)
    cases = select_cases(load_cases(), args.mode, args.only)

    # Dry-run evaluates the router against the current env, which logs a
    # warning per unconfigured family; that is reported in the plan instead.
    logging.basicConfig(level=logging.ERROR if args.dry_run else logging.WARNING)
    if args.dry_run:
        _block_network()
        _extend_sys_path()
        mods, import_error = None, None
        try:
            mods = import_seams()
        except Exception as exc:  # noqa: BLE001 — reported, not raised
            import_error = f"{type(exc).__name__}: {exc}"
        print_plan(args, cases, mods, import_error, notes, out_dir)
        return 0

    if _env_presence("SUPABASE_URL") == "present" and not args.allow_supabase:
        print("refusing: SUPABASE_URL is set; eval sessions must not land in a shared database. "
              "Unset it or pass --allow-supabase.", file=sys.stderr)
        return 2
    if not cases:
        print("no cases matched --mode/--only", file=sys.stderr)
        return 2
    _extend_sys_path()
    mods = import_seams()
    status = mods["load_settings_status"]()
    if not status.ready:
        print("missing required env: " + ", ".join(status.missing_keys), file=sys.stderr)
        return 2
    ctx = RunContext(
        args=args,
        settings=status.settings,
        zep=mods["build_client"](status.settings),
        graph_user=args.graph_user,
        mods=mods,
    )
    return asyncio.run(run_all(ctx, cases, out_dir, notes))


if __name__ == "__main__":
    raise SystemExit(main())
