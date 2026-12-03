"""Step 2 of the loop — Reasoning.

One call over everything gathered: the wake, the open book, the working state's
compact reasoning ledger, the shortlist, and the evidence window. It runs no
tools of its own — when it needs something it names it and the loop routes.

The reply is one JSON object whose ``narrative`` is the prose this step has
always produced; that string is still appended verbatim to
``state.reasoning_blocks`` and is still what Decision reads. The structure
around it carries the per-candidate assessments and the routing decision. A
reply that fails to parse is NOT discarded: the raw text becomes the narrative,
because any text this step returns is usable.

It runs no market tools. Exa and ``recall`` are the two things it may reach
for directly, because neither can register a market identifier and so neither
can make an untraded market enterable. For anything else it emits a
``ContextRequest`` and the loop routes to Load Context.

The open book is not incidental — item 6 of the reasoner's coverage list asks this step
to walk every position it holds, and this is the step that has to produce the
reasoning behind any close the Decision step names.
"""
from __future__ import annotations

import logging
from typing import Any

from core.llm import output_contract_block
from orchestrator.loop import prompts, shortlist
from orchestrator.loop.context import memory_tail_blocks, render_reasoning_history
from formatting.json import parse_json_object
from orchestrator.loop.llm import complete
from orchestrator.loop.state import ROUTE_DECIDE, ReasoningResult, WakeState

logger = logging.getLogger(__name__)

# Raised from 3000: the narrative is unchanged in length and the candidate
# array now shares the same budget.
_REASONING_MAX_TOKENS = 4000
# Hidden reasoning shares this budget. gpt-6-sol at reasoning_effort high spent
# 5.4k-6.1k of 8,192 on reasoning and ran out mid-answer in 3 of 12 replayed
# reasoning calls (2026-10-29), so the cap is the model default instead.
_REASONING_THINK_TOKENS = 16000


def _blocks(state: WakeState) -> list[dict[str, Any]]:
    static = [
        {
            "text": prompts.reasoner_system(state.wake_role),
            "role": "reasoner_doctrine",
        },
    ]
    # Item 6 of the reasoner's coverage list asks this step to walk the open book — not this
    # research worker's job (see docs/ORCHESTRATOR.md, "Reserved book
    # reanalysis slot"): a paired reserved worker on the same event reviews it,
    # and this doctrine's close-reason vocabulary would only teach a research
    # wake a schema it does not have.
    if state.wake_role != "research":
        static.append(
            {
                "text": prompts.holdings_doctrine_block(state.wake_role),
                "role": "holdings_doctrine",
            }
        )
    # Same gap, one item further down: item 7 asks this step whether another
    # gather round would change its answer, which is precisely what the
    # judgement doctrine rules on — and that doctrine reached only Decision.
    static.append(
        {
            "text": prompts.judgement_doctrine_block(state.wake_role),
            "role": "judgement_doctrine",
        }
    )
    static.append(output_contract_block(prompts.REASONING_RESPONSE_FORMAT, role="reasoning_contract"))
    # Identity and memory first, byte-identical to the planner's and Decision's
    # opening group, so this step reads the prefix the planner already wrote.
    blocks = prompts.with_group_breakpoints(
        [prompts.shared_prefix_blocks(state), static], enabled=True
    )
    # Per-wake memory and the evidence window ride AFTER every breakpoint. With
    # the schema sent as response_format the provider ignored these breakpoints
    # and cached each prompt whole, so this step read 0% back; the contract now
    # travels as text (core.llm) and the doctrine above is read from cache.
    blocks += memory_tail_blocks(state)
    blocks.append(
        {
            "text": prompts.wrap_block(
                "gathered_evidence", f"Evidence:\n{state.window_text or '(none)'}"
            ),
            "role": "evidence_window",
            "cache": False,
        }
    )
    return blocks


def _user_turn(state: WakeState) -> str:
    utc = getattr(state.time_cap, "iso", "")
    parts = [
        f"Current UTC: {utc}",
        "",
        prompts.wake_block(state.wake_facts, nonce=state.untrusted_nonce),
        "",
        prompts.open_book_block(
            state.book.positions,
            marks=state.book.marks,
            bankroll=state.book.bankroll,
            now_ms=state.timing.now_ms,
            # A research worker does not review the book — it only needs to
            # know what is already held so it never proposes a market it owns.
            compact=state.wake_role == "research",
        ),
    ]
    board = prompts.shortlist_block(
        state.markets.rows,
        state.markets.shortlist,
        priced=state.markets.priced_ids,
        rejected_summary=shortlist.summarize(state.markets.rejected_markets),
        title=(
            f"Markets — every one of the {len(state.markets.shortlist)} live market(s) "
            "Load Context passed you, after dead ones were removed:"
        ),
    )
    if board:
        parts += ["", board]
    degraded = prompts.degradations_block(state)
    if degraded:
        parts += ["", degraded]
    capabilities = prompts.stage_capability_block(state)
    if capabilities:
        parts += ["", capabilities]
    if state.budget.exhausted():
        parts.append(
            "This wake's budget is exhausted. The decision step must commit "
            "now — make sure your prose settles which candidates to act on "
            "and which to pass over, so it does not have to choose blind."
        )
    parts += [
        "",
        prompts.wrap_block(
            "working_state", "Your working state:\n" + state.working.render()
        ),
    ]

    history = render_reasoning_history(state)
    if history:
        parts += [
            "",
            "Structured carryover from earlier passes — build on it rather than "
            "restating prior prose, and say plainly where you have changed your mind:",
            history,
        ]
    if state.gap:
        parts += [
            "",
            f"You asked for more context because: {state.gap}",
            "The evidence below is what came back. Did it close the gap?",
        ]
    parts += [
        "",
        "Now reason, and answer with the JSON object: your reasoning as prose in "
        '"narrative".',
    ]
    appendix = prompts.runtime_prompt_appendix(
        state.config,
        active_rules=state.active_rules,
        bankroll=state.book.bankroll,
    )
    if appendix:
        parts += ["", appendix]
    return "\n".join(parts)


async def reason(state: WakeState) -> ReasoningResult:
    """Run one Reasoning step. Returns its result, and records it on the state."""
    blocks = _blocks(state)
    turn = [{"role": "user", "content": _user_turn(state)}]
    # One call, deliberately not ``complete_json``. That helper pays a repair
    # retry when the object is malformed, which is the right trade for the
    # planner and the decider — their output is unusable without structure. It
    # is the wrong trade here: this step's value is the prose, so a second call
    # would buy nothing the fallback below does not already recover, at twice
    # the price on exactly the passes where the model is struggling.
    raw_text = await complete(
        state,
        system_blocks=blocks,
        messages=turn,
        max_tokens=_REASONING_MAX_TOKENS,
        reasoning_max_tokens=_REASONING_THINK_TOKENS,
        response_format=prompts.REASONING_RESPONSE_FORMAT,
        label="reasoning",
        window_in_prompt=True,
    )
    parsed = parse_json_object(raw_text)
    if isinstance(parsed, dict) and str(parsed.get("narrative") or "").strip():
        result = ReasoningResult.parse(parsed)
    else:
        # Structure failed; the thinking did not. Any text this step returns is
        # usable — that is why it never had a repair retry before — so the raw
        # reply becomes the narrative rather than being thrown away for missing
        # a schema. Routing falls back to "decide", which is always safe: the
        # decider can still send it back, and a malformed request must not be
        # able to buy a pass.
        logger.warning(
            "loop reasoning unstructured agent_id=%s pass=%s preview=%s",
            getattr(state.config, "agent_id", ""),
            state.round_no,
            (raw_text or "")[:200],
        )
        result = ReasoningResult(narrative=str(raw_text or "").strip())

    if not result.narrative:
        # An empty reasoning block is not fatal — Decision still sees the
        # evidence window and the working state — but it is worth knowing about.
        logger.warning(
            "loop empty reasoning agent_id=%s pass=%s",
            getattr(state.config, "agent_id", ""),
            state.round_no,
        )
        result.narrative = "(the reasoning step returned nothing this pass)"

    state.reasoning_blocks.append(result.narrative)
    state.reasoning_results.append(result)
    state.current_record.reasoning = result.narrative
    return result


def reuse_previous_reasoning(state: WakeState) -> ReasoningResult:
    """Carry the prior reasoning forward when Load Context did not change.

    The block remains a single prior record rather than being appended again:
    duplicating it would make the audit look like a new LLM judgement and would
    inflate the cross-pass history count.

    The carried result is forced to ``route="decide"``. A block produced by no
    model call is not a routing decision, and replaying one would let a single
    context request re-fire itself for free on exactly the passes where it is
    most likely — a pass that gathered nothing is the pass that reuses.
    """
    previous = state.reasoning_results[-1] if state.reasoning_results else None
    block = state.reasoning_blocks[-1] if state.reasoning_blocks else ""
    if not block:
        block = "(no earlier reasoning block was available to reuse)"
    result = ReasoningResult(
        narrative=block,
        route=ROUTE_DECIDE,
        candidates=list(previous.candidates) if previous else [],
        reused=True,
    )
    state.current_record.reasoning = block
    state.current_record.reasoning_reused = True
    return result
