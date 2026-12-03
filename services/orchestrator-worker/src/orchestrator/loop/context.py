"""Step 1 of the loop — Load Context.

Decision said what it was missing. This step turns that gap into tool calls,
runs them, stores every result whole, and assembles the window the Reasoning
step will read.

The planner is an LLM call: it sees the gap, the tool catalog, and an index of
everything already gathered, and picks the tools that answer the gap. What it
asks for is then repaired deterministically (``toolplan``) before anything runs.
"""
from __future__ import annotations

import json
import logging
from typing import Any

from core.llm import output_contract_block
from formatting.untrusted import neutralize_markup
from orchestrator.loop import prompts, shortlist, toolplan
from orchestrator.loop.llm import complete_json
from orchestrator.loop.state import EvidenceItem, PassRecord, WakeState
from orchestrator.mcp.memory_tools import MEMORY_TOOL_NAMES
from unified_mcp.manifest import NORMAL_TOOLS, ON_DEMAND_BY_TARGET
# Tool execution lives in ``executor``. Every name it owns is re-exported below
# so importers of the old ``context.`` locations keep working unchanged.
from orchestrator.loop.executor import (  # noqa: F401  (re-exported)
    DEFAULT_PENDING_RESEARCH_WAIT_S,
    MAX_CALLS_PER_WAVE,
    MAX_PENDING_RESEARCH_WAIT_S,
    MAX_RESEARCH_IN_FLIGHT,
    MAX_RESEARCH_LAUNCHES_PER_ROUND,
    _collect_markets,
    _drop_researched_questions,
    _ingest,
    _invoke_mcp,
    _budget_exhausted,
    _launch_research,
    _market_key,
    _market_rows,
    _prepared_call,
    _register_questions,
    _run_one,
    _run_wave,
    _utc_iso_now,
    await_pending_research,
    cancel_pending_research,
    harvest_research,
    pending_research_wait_s,
    run_readonly,
)

logger = logging.getLogger(__name__)

# How many plan→fetch steps one Load Context may take. More than one exists so
# a single pass can discover markets and then price the interesting ones: a
# detail tool cannot name an identifier that no earlier tool returned, so a
# plan written before anything ran can only guess at it. Each extra step costs
# one planner call and can save a whole pass, which costs three.
MAX_CONTEXT_STEPS = 3
# Ceiling on tool calls across all steps of one pass, so re-planning cannot
# turn into an unbounded fan-out. Sized for the shape the planner is now asked
# to use — go wide on discovery, then price the ten or fifteen worth pricing —
# rather than for the handful it used to make. These are backstops against a
# runaway loop, not a trading policy; if they start binding routinely the
# planner prompt is what should change, not these.
MAX_CALLS_PER_ROUND = 26
# Assembled evidence window. Current + previous pass are inlined whole; older
# evidence collapses to one index line each and is re-openable via ``recall``.
WINDOW_CHAR_BUDGET = 190_000

# A plan that asks for a dozen snapshots emits several times the JSON a plan
# asking for three does. Too small a budget here truncates the object and the
# whole pass is logged as "planner unusable" with no calls at all.
_PLANNER_MAX_TOKENS = 2_200





# ---------------------------------------------------------------------------
# Window assembly
# ---------------------------------------------------------------------------


def render_reasoning_history(state: WakeState) -> str:
    """A compact marker for conclusions carried in ``WorkingState``.

    Decision rewrites the structured working state after each pass (thesis,
    evidence and reasoning ledgers, candidate markets and open questions).
    Re-sending every free-form reasoning block made each additional pass grow
    every later prompt without preserving more machine-actionable context. The
    structured state is now the canonical cross-pass carryover; this marker
    tells the model how to treat it without duplicating prose.
    """
    if not state.reasoning_blocks:
        return ""
    prior = len(state.reasoning_blocks)
    return (
        "<reasoning_carryover>\n"
        f"{prior} earlier reasoning block(s) were compacted into the Working state "
        "above. Its thesis, evidence ledger, reasoning ledger, candidate markets "
        "and open questions are the authoritative carryover. The reasoning ledger "
        "holds compact answers to already-resolved questions: reuse an answer when "
        "the question recurs, and replace it only when new evidence changes it. Cite "
        "the evidence ids they name instead of restating prior prose.\n"
        "</reasoning_carryover>"
    )


def _working_state_recall_ids(state: WakeState) -> list[str]:
    """Re-open cited evidence directly from the structured carryover.

    Recall is evidence-window assembly, not a discovery action. Making the
    WorkingState ledger authoritative means a later pass can inspect its own
    citations without paying a planner round trip merely to name them again.
    """
    known = {item.evidence_id.lower() for item in state.evidence.items}
    recall: list[str] = []
    seen: set[str] = set()
    for row in [*state.working.evidence_ledger, *state.working.reasoning_ledger]:
        for raw_id in row.get("evidence_ids") or []:
            evidence_id = str(raw_id or "").strip()
            key = evidence_id.lower()
            if key and key in known and key not in seen:
                recall.append(evidence_id)
                seen.add(key)
    return recall


def _merge_recall_ids(*groups: list[str]) -> list[str]:
    """Keep stable, case-insensitive recall order across deterministic and LLM ids."""
    out: list[str] = []
    seen: set[str] = set()
    for group in groups:
        for raw_id in group:
            evidence_id = str(raw_id or "").strip()
            key = evidence_id.lower()
            if evidence_id and key not in seen:
                out.append(evidence_id)
                seen.add(key)
    return out


def _evidence_seq(item: EvidenceItem) -> int:
    """Monotonic gather order — the ``N`` in ``ev-N``. Lower is older.

    ``EvidenceStore.next_id`` assigns these once, in strict gather order, for
    the whole wake, so this is an exact recency signal across passes, not just
    within one. Sorting ``evidence_id`` as a string instead breaks past 9
    items ("ev-10" sorts before "ev-2"), which every multi-step pass exceeds.
    """
    try:
        return int(item.evidence_id.rsplit("-", 1)[-1])
    except (ValueError, IndexError):
        return 0


def _render_sections(full: list[EvidenceItem], indexed: list[EvidenceItem], *, nonce: str = "") -> str:
    """Join the indexed and full sections in stable, recency order.

    Called once per candidate eviction, not just once at the end: the eviction
    loop below needs the TRUE rendered size (wrapper tags and the index lines
    included), and re-running the exact function that produces the final text
    is the only way to check that honestly rather than approximate it.
    """
    # Full section FIRST, index second. The full section grows by append in a
    # stable order; the index grows every pass. Emitting the index first mutated
    # the very front of the window text, so consecutive passes shared no byte
    # prefix and the provider could never match into it.
    sections: list[str] = []
    if full:
        ordered = sorted(full, key=lambda i: (i.round_no, _evidence_seq(i)))
        sections.append("\n\n".join(i.render(nonce=nonce) for i in ordered))
    if indexed:
        lines = "\n".join(i.index_line() for i in sorted(indexed, key=_evidence_seq))
        sections.append(
            "Evidence gathered earlier this wake (indexed — put an id in "
            f"\"recall\" to re-open it in full):\n{lines}"
        )
    if not sections:
        sections.append("(no tool evidence gathered yet)")
    return "\n\n".join(sections)


def _render_recalled_reasoning(state: WakeState, recall: set[str]) -> str:
    """Re-open the prose behind any rs-N ids named in recall.

    The reasoning ledger keeps a 600-char conclusion. Naming its id brings back
    the argument that produced it — the same affordance ev-N has for tool output.
    """
    wanted = [r for r in sorted(recall) if r.startswith("rs-")]
    blocks = [
        f"<reasoning id=\"{rid}\">\n{neutralize_markup(state.reasoning_by_id[rid])}\n</reasoning>"
        for rid in wanted
        if rid in state.reasoning_by_id
    ]
    if not blocks:
        return ""
    return "Earlier reasoning, re-opened in full:\n" + "\n\n".join(blocks)


def build_window(state: WakeState, *, recalled_ids: list[str] | None = None) -> tuple[str, dict[str, Any]]:
    """Assemble the evidence section of the prompt.

    Full text for this pass and the one before it, plus anything explicitly
    recalled. Everything older becomes a one-line index entry the agent can
    re-open by id. If the assembled window is still too large, the OLDEST
    items spill to index lines first — the only lossy path in the loop, and it
    is recorded.
    """
    recall = {str(r or "").strip().lower() for r in (recalled_ids or []) if str(r or "").strip()}
    inline_from = max(1, state.round_no - 1)

    full: list[EvidenceItem] = []
    indexed: list[EvidenceItem] = []
    for item in state.evidence.items:
        if item.round_no >= inline_from or item.evidence_id.lower() in recall:
            full.append(item)
        else:
            indexed.append(item)

    spilled: list[str] = []
    text = _render_sections(full, indexed, nonce=state.untrusted_nonce)
    # Checked against the ACTUAL rendered text, not the sum of raw payload
    # sizes: every full item pays for an <evidence> wrapper on top of its
    # payload, and the index section itself grows every pass as more evidence
    # ages into it — on a long wake that index alone can run to thousands of
    # characters. A check that only summed payload bytes let the true prompt
    # land ~7-10k characters over the nominal budget in practice.
    # A recalled item is BY CONSTRUCTION older than inline_from — that is the only
    # reason the recall clause above exists — so it always has the lowest sequence
    # and a plain oldest-first eviction drains every recalled item before touching
    # anything from this pass. Recall then silently did nothing while the audit
    # still reported it as recalled. Evict non-recalled items first; only fall
    # back to recalled ones when nothing else is left to give.
    pinned = "\n\n".join(
        block
        for block in (
            str(state.memory.memory_block or ""),
            str(state.memory.memory_probe_block or ""),
        )
        if block
    )
    defeated_recall: list[str] = []
    while len(text) > WINDOW_CHAR_BUDGET and len(full) > 1:
        pool = [i for i in full if i.evidence_id.lower() not in recall] or full
        victim = min(pool, key=_evidence_seq)
        full.remove(victim)
        indexed.append(victim)
        spilled.append(victim.evidence_id)
        if victim.evidence_id.lower() in recall:
            defeated_recall.append(victim.evidence_id)
        text = _render_sections(full, indexed, nonce=state.untrusted_nonce)

    if defeated_recall:
        logger.warning(
            "loop eviction defeated recall round=%s ids=%s",
            state.round_no,
            defeated_recall,
        )

    recalled_reasoning = _render_recalled_reasoning(state, recall)
    if recalled_reasoning:
        text = f"{recalled_reasoning}\n\n{text}"

    if spilled:
        state.window_spills.extend(spilled)
        logger.warning(
            "loop window spill round=%s ids=%s budget=%s",
            state.round_no,
            spilled,
            WINDOW_CHAR_BUDGET,
        )

    # Logged every pass, not only when something spills: a pass that never
    # spills but consistently lands at 90%+ of budget is one wide sweep away
    # from losing evidence, and that trend is invisible if only the eviction
    # itself is recorded.
    logger.info(
        "loop window round=%s, chars=%s/%s (%.0f%%) inline=%s indexed=%s spilled=%s",
        state.round_no,
        len(text),
        WINDOW_CHAR_BUDGET,
        100.0 * len(text) / WINDOW_CHAR_BUDGET,
        len(full),
        len(indexed),
        len(spilled),
    )

    audit = {
        "inline_ids": [i.evidence_id for i in sorted(full, key=lambda i: (i.round_no, _evidence_seq(i)))],
        "indexed_ids": [i.evidence_id for i in sorted(indexed, key=_evidence_seq)],
        "recalled_ids": sorted(recall),
        "spilled_ids": spilled,
        "eviction_defeated_recall": defeated_recall,
        "chars": len(text),
        "pinned_memory_chars": len(pinned),
        "budget": WINDOW_CHAR_BUDGET,
    }
    # The operator's memory is not evidence and never rides in the window:
    # evicting the memory search, always the oldest item, is how 26 of 34
    # audited wakes lost it. Every stage pins it in the shared cached prefix
    # instead (``prompts.shared_prefix_blocks``), and the per-wake probe as its
    # own block after the breakpoints (``memory_tail_blocks``). Leading the
    # window, it sat after the breakpoint and was never read back from cache.
    state.audit.window_audit = audit
    return text, audit


def memory_tail_blocks(state: WakeState) -> list[dict[str, Any]]:
    """The per-wake memory blocks, for after every breakpoint: temperature, probe, then scope."""
    blocks: list[dict[str, Any]] = []
    if state.memory.memory_scope_enforced:
        from orchestrator.loop import checks

        blocks.append(
            {
                "text": prompts.wrap_block(
                    "memory_temperature",
                    prompts.memory_temperature_text(
                        checks.memory_temperature(state),
                        floor=checks.memory_floor(state),
                        outside=bool(state.memory.memory_outside),
                    ),
                ),
                "role": "memory_temperature",
                "cache": False,
            }
        )
    probe = str(state.memory.memory_probe_block or "")
    if probe:
        blocks.append({"text": probe, "role": "memory_probe", "cache": False})
    scope = str(state.memory.memory_scope_block or "")
    if scope:
        blocks.append(
            {
                "text": prompts.wrap_block("memory_scope", scope),
                "role": "memory_scope",
                "cache": False,
            }
        )
    held = str(state.memory.held_scope_block or "")
    if held:
        blocks.append(
            {
                "text": prompts.wrap_block("held_scope", held),
                "role": "held_scope",
                "cache": False,
            }
        )
    return blocks


# ---------------------------------------------------------------------------
# Planning
# ---------------------------------------------------------------------------


def _planner_blocks(state: WakeState) -> list[dict[str, Any]]:
    static_catalog = str(
        state.static_tool_catalog or state.tool_catalog or ""
    ).strip()
    doctrine = [
        {
            "text": prompts.planner_system(state.wake_role),
            "role": "planner_doctrine",
        },
        # The planner is told to pull detail on the markets that "look genuinely
        # tradeable", and it is the step that decides which markets the whole
        # wake gets to see. Tradeability was defined only inside the market doctrine,
        # which reaches Reasoning and Decision but never reached here — so the
        # judgement was asked for and the criteria withheld.
        {
            "text": prompts.tradeability_doctrine_block(),
            "role": "tradeability_doctrine",
        },
        {
            "text": prompts.tool_catalog_block(static_catalog),
            "role": "tool_catalog",
        },
        # One contract for every step, so step 2 reads what step 1 cached.
        output_contract_block(
            prompts.planner_contract_format(
                memory_pinned=bool(state.memory.memory_block)
            ),
            role="planner_contract",
        ),
    ]
    # Identity and memory lead, as in Reasoning and Decision, so the planner's
    # first call writes the prefix both later stages read. Memory changes when
    # the operator teaches, not between calls.
    blocks = prompts.with_group_breakpoints(
        [prompts.shared_prefix_blocks(state), doctrine], enabled=True
    )
    # Per wake, so after the breakpoints and kept out of the user turn the
    # planner's later steps would replay: the probe, and once the seeds are
    # named, the scope every later step works inside.
    blocks += memory_tail_blocks(state)
    return blocks


def memory_verdict_requested(state: WakeState, *, step: int = 1) -> bool:
    """The opening planner step of a wake that pins its operator's memory.

    Only there does the planner name the memory entities the event is about,
    and only there can naming none end the wake before any research runs. A
    research wake always asks; a unified wake asks when the scope is enforced,
    since it can enter too. A book wake never asks: managing what it holds is
    never skipped for memory.
    """
    role = str(state.wake_role or "")
    return bool(
        step == 1
        and state.round_no == 1
        and (role == "research" or (role != "book" and state.memory.memory_scope_enforced))
        and str(state.memory.memory_block or "")
        and state.request is None
    )


def _planner_user_turn(state: WakeState, *, step: int = 1, steps: int = 1) -> str:
    from orchestrator.loop import memory_scope

    utc = getattr(state.time_cap, "iso", "") or _utc_iso_now()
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
            compact=state.wake_role == "research",
        ),
        "",
        prompts.graph_manifest_block(
            state.memory.graph_manifest, pinned=bool(state.memory.memory_block)
        ),
        "",
                "",
        prompts.wrap_block(
            "working_state",
            "What you have established so far:\n" + state.working.render(),
        ),
    ]
    book = prompts.discovered_markets_block(
        state.markets.rows,
        priced=state.markets.priced_ids,
    )
    if book:
        parts += ["", book]
    if steps > 1:
        parts += [
            "",
            f"Gathering step {step} of at most {steps} on this pass."
            + (
                " Nothing has been fetched yet on this pass — open the "
                "investigation."
                if step == 1
                else " The results of your last step are above. Follow up on "
                "them: pull detail on what looks worth trading, and stop as "
                "soon as another call would not change the decision. Return an "
                "empty \"calls\" list to move on to reasoning."
            ),
        ]
    index = state.evidence.index_lines()
    if index:
        parts += [
            "",
            prompts.wrap_block(
                "evidence_index",
                "Everything already fetched this wake (do not re-request these; "
                "\"recall\" an id to re-read one in full):\n" + "\n".join(index),
            ),
        ]
    if state.trails.pending_research:
        inflight = "; ".join(
            (item.query or "(query)") for item in state.trails.pending_research[:6]
        )
        parts += [
            "",
            "Web research is already in flight (do not re-request these; "
            f"results land when ready): {inflight}",
        ]
    if state.memory.memory_graph_empty:
        parts += [
            "",
            "The memory graph bound to you returned no nodes and no edges. It is "
            "empty, not merely unmatched — do not search it again this wake; the "
            "call slot is better spent elsewhere.",
        ]
    if state.trails.failures:
        failed = "; ".join(f"{tool}: {err}" for tool, err in list(state.trails.failures.items())[:10])
        parts += ["", f"Tools that failed earlier this wake: {failed}"]
    # "Never silently: the agent is told what was not run" was the stated
    # invariant, but skipped_calls reached only the audit — so a call dropped by a
    # ceiling was invisible to the very next planner step and could never be
    # re-requested. Ceiling drops are re-askable; grounding and duplicate drops
    # are not, and saying so stops the planner retrying them.
    dropped = [
        row
        for pass_record in state.passes
        for row in (pass_record.skipped_calls or [])
        if str(row.get("reason") or "").startswith(("over_wave_limit", "over_round_limit"))
    ]
    if dropped:
        listed = "; ".join(
            f"{row.get('tool')}({json.dumps(row.get('arguments') or {}, sort_keys=True)[:120]})"
            for row in dropped[:8]
        )
        parts += [
            "",
            "These calls were planned but never run — they hit a per-wave or "
            f"per-pass ceiling, not a rejection. Re-request the ones that still "
            f"matter: {listed}",
        ]
    if state.request is not None:
        who = "reasoning step" if state.request.origin == "reasoning" else "decision step"
        parts += [
            "",
            f"The {who} could not continue and asked for this. Treat it as your "
            "brief for this pass, not as background:",
            state.request.render(),
            "",
            "Fetch what closes it. Honour focus_market_ids and "
            "exclude_market_ids, and do not re-run anything under "
            "previous_attempts unchanged.",
        ]
    elif state.gap:
        parts += [
            "",
            "The decision step could not commit yet. It is missing this:",
            state.gap,
            "",
            "Fetch what closes that gap.",
        ]
    elif memory_verdict_requested(state, step=step):
        parts += [
            "",
            "This is the opening round — there is no gap yet. Your operator's "
            "memory is pinned above in full, and \"Memory entities this event's "
            "words match\" lists what a keyword search of it on this event's own "
            "words found.",
            "",
            "First name the memory entities this event is really about: put their "
            "[n-…] ids in \"seed_node_ids\" and the m-/f- ids your choice rests on "
            "in \"memory_ids\". Choose from the whole pinned memory, not only the "
            "keyword hints. An entity counts only if the event is about it, or "
            "directly acts on it — not because they share a word, a sizing rule "
            "or a general habit. "
            + (
                "If none is, give \"seed_node_ids\": [] and plan no calls: the "
                "event is then skipped without research."
                if memory_scope.confined(state)
                else "If none is, give \"seed_node_ids\": [] and plan the "
                "investigation anyway: your memory temperature lets you research "
                "and trade outside memory, and what you trade is flagged as "
                "outside it."
            ),
            "",
            "If you name seeds, open the investigation inside their scope: tag "
            "each discovery call with the \"scope_node\" it searches for — a seed, "
            "or an entity your operator's cause→effect links lead to from one. "
            + (
                "The loop also searches each scope entity itself, and drops a "
                "discovery call tagged outside the scope."
                if memory_scope.confined(state)
                else "The loop also searches each scope entity itself. A "
                "discovery call outside the scope still runs: leave its "
                "\"scope_node\" out."
            ),
        ]
    elif state.memory.memory_block:
        parts += [
            "",
            "This is the opening round — there is no gap yet. Your operator's "
            "memory is pinned above in full; let it decide what is worth "
            "fetching. Discover markets related to the entities in the wake "
            "above and what this evidence moves beyond them. "
            "search_memory_graph(query, depth) follows the facts connected to an "
            "entity when you need more than the pinned memory shows.",
        ]
    elif not state.memory.memory_enabled:
        # Telling the planner to load a graph when no memory tool is in the
        # allowlist costs it a call slot to a guaranteed not_in_allowlist
        # rejection, on the one pass where breadth matters most — and directly
        # contradicts the graph manifest block printed just above, which says no
        # graph is bound.
        parts += [
            "",
            "This is the opening round — there is no gap yet, and no memory graph "
            "is bound to you, so there is nothing to load. Open the "
            "investigation with discovery alone: go wide on markets related to "
            "the entities in the wake above, and on what this evidence moves "
            "beyond them.",
        ]
    else:
        parts += [
            "",
            "This is the opening round — there is no gap yet. Memory is available "
            "on demand, not preloaded. Decide whether the named entities or the "
            "channels this event moves need operator beliefs, prior conclusions, "
            "or mandate context. If they do, search_memory_graph with a short "
            "query you derive from those entities; do not load a full graph. "
            "You may make a focused memory search later in this pass or a later "
            "round when discovery exposes a more useful entity or gap. In "
            "parallel, discover markets related to the entities in the wake "
            "above and what this evidence moves beyond them.",
        ]
    appendix = prompts.runtime_prompt_appendix(
        state.config,
        active_rules=state.active_rules,
        bankroll=state.book.bankroll,
        extra_catalog=str(state.memory.memory_tool_catalog or ""),
    )
    if appendix:
        parts += ["", appendix]
    return "\n".join(parts)


def _open_memory_scope(state: WakeState) -> None:
    """Walk the causal scope from the planner's seeds; every later step reads it."""
    from orchestrator.loop import memory_scope

    memory = state.memory.operator_memory
    from orchestrator.loop import checks

    seeds, _rejected = memory_scope.resolve_seeds(
        memory, state.memory.memory_verdict.get("seed_node_ids"), temperature=checks.memory_temperature(state)
    )
    cached = state.memory.seed_fallback_scope
    if cached is not None and cached[0] == tuple(seeds):
        # The fallback already walked this exact scope for its verdict.
        state.memory.memory_scope = cached[1]
    else:
        state.memory.memory_scope = memory_scope.compute_scope(
            memory, seeds, max_hops=memory_scope.scope_hops(state.config)
        )
    state.memory.memory_scope.seed_source = str(state.memory.memory_verdict.get("seed_source") or "planner")
    state.memory.memory_scope_block = memory_scope.scope_block(memory, state.memory.memory_scope)


def _scoped_discovery(
    state: WakeState,
    record: PassRecord,
    raw_calls: list[dict[str, Any]],
    *,
    seed: bool,
) -> list[dict[str, Any]]:
    """Keep discovery inside the memory scope, and search every scope entity once.

    A discovery call must name the in-scope entity it is for (``scope_node``);
    one that does not, or names an entity outside the scope, is dropped and the
    planner is told why. On the opening step the loop adds a ``find_markets``
    for each in-scope entity the planner did not already search, nearest hop
    first: a second-order entity ("the Strait of Hormuz" for a Trump post) is
    searched even when the planner did not think of it. They run in the same
    concurrent wave, capped so the wave keeps its limit.
    """
    from orchestrator.loop import memory_scope

    scope = state.memory.memory_scope
    confined = memory_scope.confined(state)
    kept: list[dict[str, Any]] = []
    for call in raw_calls or []:
        if not isinstance(call, dict):
            continue
        tool = str(call.get("tool") or "")
        if tool in memory_scope.DISCOVERY_TOOLS:
            node = scope.by_short_id(call.get("scope_node")) if scope is not None else None
            if node is None and not confined:
                # Medium or high: discovery may leave the scope. It runs
                # untagged, so nothing it surfaces counts as in memory; the
                # executor counts it once it is actually dispatched.
                kept.append(
                    {**{k: v for k, v in call.items() if k != "scope_node"}, "outside_scope": True}
                )
                continue
            if node is None:
                record.skipped_calls.append(
                    {
                        "tool": tool,
                        "arguments": call.get("arguments") or {},
                        "reason": "out_of_memory_scope",
                    }
                )
                continue
            call = {**call, "scope_node": node.short_id}
        kept.append(call)
    if not seed or scope is None or not scope.active:
        return kept
    searched = {
        toolplan.normalize_query(str((c.get("arguments") or {}).get("query") or ""))
        for c in kept
        if str(c.get("tool") or "") == "find_markets"
    }
    room = max(0, MAX_CALLS_PER_WAVE - len(kept))
    probe = state.memory.memory_probe
    texts = list(getattr(probe, "queries", None) or [])
    nodes = memory_scope.seeded_discovery_nodes(
        state.memory.operator_memory,
        scope,
        texts,
        limit=min(memory_scope.SEEDED_DISCOVERY_CAP, room),
        skip_names=searched,
        normalize=toolplan.normalize_query,
    )
    scope.seeded = [node.short_id for node in nodes]
    for node in nodes:
        kept.append(
            {
                "tool": "find_markets",
                "arguments": {"query": node.name, "limit": 25},
                "scope_node": node.short_id,
            }
        )
    return kept


def _memory_verdict(state: WakeState, parsed: dict[str, Any]) -> dict[str, Any]:
    """Check the planner's seeds against the snapshot; the verdict the loop acts on.

    Enforced, the wake goes on only with at least one valid seed: no seeds, a
    missing field, an unusable reply or only unknown/hub ids all skip it (fails
    closed). The old yes/no failed open and said "yes" to 43 of 45 audited
    wakes. Not enforced, only an explicit ``memory_related: false`` or an
    explicitly empty seed list skips, as before.

    With no valid planner seed, the seed fallback (``memory_scope``) looks for
    memory entities the event names outright. In ``shadow`` mode it only
    records them and the scope they would open; in ``on`` mode they seed the
    wake (``seed_source = "auto"``) — but only when the planner tried and
    missed (it named seeds that were all invalid, or gave a usable reply with
    no seed field). An explicit "nothing in memory is about this" (an empty
    seed list or ``memory_related: false``) and an unusable reply still fail
    closed; the fallback records what it found and why it was not applied.
    """
    from orchestrator.loop import memory_scope

    cited = parsed.get("memory_ids")
    raw_seeds = parsed.get("seed_node_ids")
    legacy = parsed.get("memory_related")
    memory = state.memory.operator_memory
    from orchestrator.loop import checks

    temperature = checks.memory_temperature(state)
    valid, rejected = memory_scope.resolve_seeds(memory, raw_seeds, temperature=temperature)
    seed_source = "planner" if valid else "none"
    state.memory.seed_fallback_scope = None
    fallback: dict[str, Any] = {"mode": memory_scope.seed_fallback_mode()}
    if not valid and fallback["mode"] != "off" and memory is not None:
        probe = state.memory.memory_probe
        named = memory_scope.named_seeds(
            memory, list(getattr(probe, "queries", None) or []), temperature=temperature
        )
        fallback["named_seed_ids"] = [memory.node_ids.get(uuid, "") for uuid in named]
        if named:
            scope = memory_scope.compute_scope(
                memory, named, max_hops=memory_scope.scope_hops(state.config)
            )
            state.memory.seed_fallback_scope = (tuple(named), scope)
            fallback["scope_nodes_if_used"] = len(scope.nodes)
        blocked_by = ""
        if not str(parsed.get("plan") or "").strip():
            # complete_json's own test for a usable planner reply.
            blocked_by = "unusable_reply"
        elif isinstance(raw_seeds, list) and not raw_seeds:
            blocked_by = "planner_said_unrelated"
        elif legacy is False:
            blocked_by = "planner_said_unrelated"
        fallback["applied"] = bool(named) and fallback["mode"] == "on" and not blocked_by
        if named and fallback["mode"] == "on" and blocked_by:
            fallback["blocked_by"] = blocked_by
        if fallback["applied"]:
            valid = named
            seed_source = "auto"
    related: bool | None
    if state.memory.memory_scope_enforced:
        related = bool(valid)
    elif valid:
        related = True
    elif isinstance(raw_seeds, list) and not raw_seeds:
        related = False  # an explicit "nothing in memory is about this"
    else:
        related = legacy if isinstance(legacy, bool) else None
    return {
        "requested": True,
        "related": related,
        "seed_node_ids": [memory.node_ids.get(uuid, "") for uuid in valid] if memory else [],
        "seed_source": seed_source,
        "seed_fallback": fallback,
        "rejected_seed_ids": rejected,
        "seed_answer": "list" if isinstance(raw_seeds, list) else ("missing" if raw_seeds is None else "malformed"),
        "memory_ids": [
            str(x).strip().lower() for x in (cited if isinstance(cited, list) else [])
            if str(x or "").strip()
        ][:20],
    }


async def _plan(
    state: WakeState, *, step: int = 1, steps: int = 1
) -> tuple[str, list[dict[str, Any]], list[str]]:
    """Ask the model what to fetch. Returns (plan_text, calls, recall_ids)."""
    blocks = _planner_blocks(state)
    turn = [
        {"role": "user", "content": _planner_user_turn(state, step=step, steps=steps)}
    ]
    verdict_requested = memory_verdict_requested(state, step=step)
    parsed, raw, ok = await complete_json(
        state,
        system_blocks=blocks,
        messages=turn,
        max_tokens=_PLANNER_MAX_TOKENS,
        reasoning_max_tokens=4096,
        response_format=prompts.planner_response_format(memory_verdict=verdict_requested),
        required_key="plan",
        label="load_context",
    )
    if verdict_requested:
        state.memory.memory_verdict = _memory_verdict(state, parsed if isinstance(parsed, dict) else {})
    if not ok and not parsed.get("calls"):
        # A planner that cannot speak JSON gets no calls this pass; Reasoning
        # still runs over whatever is already in the store.
        logger.warning(
            "loop planner unusable agent_id=%s round=%s preview=%s",
            getattr(state.config, "agent_id", ""),
            state.round_no,
            (raw or "")[:200],
        )
        return "(planner returned no usable plan)", [], []

    calls = [c for c in (parsed.get("calls") or []) if isinstance(c, dict)]
    recall = [str(r) for r in (parsed.get("recall") or []) if str(r or "").strip()]
    return str(parsed.get("plan") or "").strip(), calls, recall


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------




def _grounded_count(state: WakeState) -> int:
    """How many identifiers the wake can legally pass to a detail tool."""
    return sum(len(v) for v in state.trails.id_registry.values())


def _gained_evidence(record: PassRecord, before: int) -> bool:
    """Whether the last wave actually added anything worth reasoning over.

    An empty find_markets answer is recorded but is not a gain: counting it
    kept a wave of empty searches re-planning more empty searches.
    """
    empty = set(record.empty_evidence_ids)
    return any(e not in empty for e in record.evidence_ids[before:])


def _window_changed_since_previous_pass(state: WakeState, record: PassRecord) -> bool:
    """Whether this pass exposed any evidence the preceding pass did not see."""
    if record.round_no <= 1 or len(state.passes) < 2:
        return True
    previous = state.passes[-2]
    previous_inline = {
        str(evidence_id or "").strip().lower()
        for evidence_id in (previous.window.get("inline_ids") or [])
        if str(evidence_id or "").strip()
    }
    current_inline = {
        str(evidence_id or "").strip().lower()
        for evidence_id in (record.window.get("inline_ids") or [])
        if str(evidence_id or "").strip()
    }
    # Subtract what is inline only BECAUSE it was recalled. _working_state_recall_ids
    # recomputes the recall set every pass from ledgers Decision rewrites, so a
    # newly-cited OLD id would otherwise read as new context — suppressing both
    # reasoning reuse and the forced commit, and buying a lap over identical facts.
    recalled = {
        str(evidence_id or "").strip().lower()
        for evidence_id in (record.window.get("recalled_ids") or [])
        if str(evidence_id or "").strip()
    }
    gained = [e for e in record.evidence_ids if e not in record.skipped_evidence_ids]
    return bool(gained or (current_inline - previous_inline) - recalled)


def _can_reuse_window_without_planning(state: WakeState) -> bool:
    """Skip a planner call when no new context has been requested.

    Normal loop passes carry a ``state.request`` after a gather decision or a
    Reasoning context request. This guard also covers callers that resume a wake
    to re-read its WorkingState without a new question: the cited evidence is
    re-opened deterministically.

    ``state.request`` is checked FIRST and is load-bearing. A stage that asks
    for context through the structured channel does not necessarily set the
    legacy ``gap`` string, and without this clause its request would sail past
    the planner entirely — the pass would re-render an unchanged window and the
    ask would read as a no-op to everyone downstream.
    """
    return bool(
        state.round_no > 1
        and state.request is None
        and not state.gap
        and not state.working.open_questions
        and not state.trails.pending_research
    )




def normal_tools_for(state: WakeState) -> set[str]:
    """Tools the planner may call on any pass, unprompted.

    Memory search is allowlisted whenever memory is enabled and the planner
    is told to use it, but it was in neither the normal set nor any unlock
    target, so every call to it was rejected ``not_unlocked``.
    """
    normal = set(NORMAL_TOOLS)
    if state.memory.memory_enabled:
        normal |= set(MEMORY_TOOL_NAMES)
    return normal


async def load_context(state: WakeState) -> PassRecord:
    """Run one Load Context step. Appends this round's record to the state."""
    # The round counter is internal: it scopes the evidence window and orders
    # audit rows. Every piece of evidence gathered below inherits this number.
    from orchestrator.loop import memory_scope as _memory_scope

    state.round_no += 1
    record = PassRecord(round_no=state.round_no)
    state.passes.append(record)
    grounded_at_entry = _grounded_count(state)
    await harvest_research(state, record)
    deterministic_recall = _working_state_recall_ids(state)
    # Consume the request: record who asked and what for, unlock whatever
    # on-demand tools its targets name, then CLEAR it. A request left set
    # outlives the pass it was made for — it would pin a stale brief into every
    # later planner turn and permanently defeat the planner-skip fast path.
    request = state.request
    if request is not None:
        record.requested_by = request.origin or "decision"
        record.context_request = request.to_dict()
        state.unlocked_tools = request.unlocked_tools(ON_DEMAND_BY_TARGET)

    if _can_reuse_window_without_planning(state):
        record.plan = (
            "No new question or pending research; reused WorkingState-cited "
            "evidence without invoking the context planner."
        )
        record.recalled_ids = deterministic_recall
        record.context_reused_reason = "no_new_context_requested"
        state.unlocked_tools = set()
        record.shortlist = list(state.markets.shortlist)
        record.rejected_markets = list(state.markets.rejected_markets)
        state.markets.focus_market_ids = []
        record.failures = dict(state.trails.failures)
        state.window_text, record.window = build_window(
            state, recalled_ids=record.recalled_ids
        )
        record.context_changed = _window_changed_since_previous_pass(state, record)
        return record

    # Gathering is a short loop, not a single shot. Discovery tools are what
    # introduce market identifiers, and a detail tool cannot name an identifier
    # it has not seen — so a plan written before anything ran can only guess,
    # and the guess is rejected as ungrounded. Re-planning after each wave lets
    # one pass do "find markets, then price the two worth pricing", which
    # previously took a whole extra pass and three more model calls.
    steps = max(1, MAX_CONTEXT_STEPS)
    plans: list[str] = []
    recall_all: list[str] = list(deterministic_recall)
    calls_run = 0

    for step in range(1, steps + 1):
        if step > 1 and not state.budget.can_afford(llm=2):
            # A re-plan is optional; the calls reserved for the forced
            # Decision are not. Stop gathering with what this pass has.
            record.skipped_calls.append(
                {"tool": "", "arguments": {}, "reason": "budget_deferred_replan"}
            )
            break
        verdict_requested = memory_verdict_requested(state, step=step)
        plan, raw_calls, recall = await _plan(state, step=step, steps=steps)
        plans.append(plan if step == 1 else f"[step {step}] {plan}")
        recall_all = _merge_recall_ids(recall_all, recall)

        if (
            verdict_requested
            and state.memory.memory_verdict.get("related") is False
            and not _memory_scope.confined(state)
        ):
            # Nothing in memory is about the event, but a medium or high memory
            # temperature lets the wake reason outside it. No scope opens; every
            # entry it makes is flagged outside memory.
            state.memory.memory_outside = True
            state.memory.memory_verdict["outside_memory"] = True
            plans.append(
                "Memory check: nothing in the operator's memory relates to this "
                "event; the memory temperature lets the wake go on outside memory."
            )
        elif verdict_requested and state.memory.memory_verdict.get("related") is False:
            # Nothing in the operator's memory relates to this event. Its calls
            # never run: the wake ends here, before any research is spent.
            state.memory.memory_unrelated = True
            record.context_reused_reason = "memory_unrelated"
            record.skipped_calls.extend(
                {
                    "tool": str(c.get("tool") or ""),
                    "arguments": c.get("arguments") or {},
                    "reason": "memory_unrelated",
                }
                for c in raw_calls
                if isinstance(c, dict)
            )
            plans.append(
                "Memory check: nothing in the operator's memory relates to this "
                "event, so it was skipped before research."
            )
            break
        if verdict_requested and state.memory.memory_verdict.get("related"):
            _open_memory_scope(state)
        if state.memory.memory_scope_enforced:
            raw_calls = _scoped_discovery(state, record, raw_calls, seed=verdict_requested)

        runnable, rejected = toolplan.normalize_calls(
            raw_calls,
            allowed=state.allowed_tools,
            # On-demand tools are not planned speculatively. They open only for
            # the pass whose request named a target for them, so a planner
            # reaching for one unprompted is rejected with a reason rather than
            # quietly answered.
            unlocked=state.unlocked_tools,
            normal=normal_tools_for(state),
        )
        record.skipped_calls.extend(rejected)
        if not runnable:
            # Either the planner is satisfied or it had nothing legal to ask
            # for. Another planning call would cost a round trip to be told the
            # same thing.
            break

        budget = MAX_CALLS_PER_ROUND - calls_run
        if budget <= 0:
            record.skipped_calls.extend(
                {
                    "tool": str(c.get("tool") or ""),
                    "arguments": c.get("arguments") or {},
                    "reason": f"over_round_limit_{MAX_CALLS_PER_ROUND}",
                }
                for c in runnable
            )
            break
        # Record the tail before dropping it. Every other drop path writes to
        # skipped_calls under the stated principle that the agent is told what
        # was not run; a partial-budget step was the one place that happened
        # silently, so a call could vanish between the plan and the audit.
        record.skipped_calls.extend(
            {
                "tool": str(c.get("tool") or ""),
                "arguments": c.get("arguments") or {},
                "reason": f"over_round_limit_{MAX_CALLS_PER_ROUND}",
            }
            for c in runnable[budget:]
        )
        runnable = runnable[:budget]

        before = len(record.evidence_ids)
        gained_before = _grounded_count(state)
        blocking, background = toolplan.partition_background_calls(runnable)
        launched = await _launch_research(state, record, background)
        discovery, followups = toolplan.split_waves(blocking)
        discovery_n = await _run_wave(state, record, discovery)
        followup_n = await _run_wave(state, record, followups)
        await harvest_research(state, record)
        # Count launches and dispatched blocking calls, not later harvests.
        calls_run += launched + discovery_n + followup_n

        if step == steps:
            break
        # Research launched in this step has not landed yet. Breaking out now
        # ends the pass with nothing to reason over and forces a whole extra lap
        # to collect it; one more short step is far cheaper. Never on the final
        # pass, where nothing can be launched anyway.
        if state.trails.pending_research and not _budget_exhausted(state):
            continue
        # Nothing new to reason about and no new identifier to follow up on:
        # another step would re-ask the same question against the same facts.
        if _grounded_count(state) == gained_before and not _gained_evidence(
            record, before
        ):
            break

    # The brief has now been planned against. Clear it so it cannot leak into
    # the next pass's prompt or keep the planner-skip suppressed forever.
    #
    # ``state.gap`` is deliberately NOT cleared here. It is the human-readable
    # "what the last decision was missing", which Reasoning shows back to the
    # model ("you asked for this — did it arrive?") and which the exhaustion
    # counter keys on. Only ``decide`` clears it, when it commits to something
    # other than another gather.
    state.request = None
    state.unlocked_tools = set()
    # Remove dead markets. There is deliberately NO cap on how many live
    # markets go forward — harness contract: Load Context passes every live
    # market to Reasoning; the narrowing happens at the Reasoning -> Decision
    # edge. Discovery is wide and most of what it returns cannot be traded at
    # any price; the dead-filter removes exactly those, and keeps the rest.
    state.markets.shortlist, state.markets.rejected_markets = shortlist.build(
        state,
        focus_ids=request.focus_market_ids if request else None,
        exclude_ids=request.exclude_market_ids if request else None,
    )
    state.markets.focus_market_ids = [
        str(i or "").strip().lower()
        for i in (request.focus_market_ids if request else []) or []
        if str(i or "").strip()
    ]
    record.shortlist = list(state.markets.shortlist)
    record.rejected_markets = list(state.markets.rejected_markets)
    if state.markets.rejected_markets:
        logger.info(
            "loop shortlist round=%s kept=%s dropped=%s",
            state.round_no,
            len(state.markets.shortlist),
            len(state.markets.rejected_markets),
        )
    record.plan = "\n\n".join(p for p in plans if p)
    record.recalled_ids = recall_all
    record.failures = dict(state.trails.failures)
    await harvest_research(state, record)
    # Built once here; Reasoning and Decision both read state.window_text.
    state.window_text, record.window = build_window(state, recalled_ids=recall_all)
    record.context_changed = _window_changed_since_previous_pass(state, record)
    # Literally nothing acquired: no calls, no evidence, no recall, no new
    # grounded identifier. A planner that emitted duplicates is NOT empty — those
    # rejections are recorded deliberately and cost the planner a decision.
    record.did_nothing = not (
        record.evidence_ids
        or record.recalled_ids
        or record.calls
        or _grounded_count(state) != grounded_at_entry
    )
    if state.trails.pending_research:
        inflight = "; ".join(
            (item.query or "(query)") for item in state.trails.pending_research[:6]
        )
        state.window_text = (
            f"{state.window_text}\n\n<research_pending>\n"
            "Web research is still running and is not in the evidence above yet: "
            f"{inflight}. A later gather round will see it if it finishes.\n"
            "</research_pending>"
        )
    return record


async def bootstrap_book_context(state: WakeState) -> PassRecord:
    """Open a book wake without a planner: reason straight from the open book.

    The reserved worker's machine entry state is REASONING (run.py). Its
    subject — the open book — is already on the page: the book check ran before
    the loop and seeded ``state.marks``, so every held position carries a
    fresh price. This round record only assembles the window the reasoner
    reads; no planner call, no discovery, no tool round. If the reasoner
    wants more it emits a ``context_request`` and the machine routes to
    Load Context like any other wake.
    """
    record = PassRecord(round_no=state.round_no)
    state.passes.append(record)
    await harvest_research(state, record)
    deterministic_recall = _working_state_recall_ids(state)
    record.plan = (
        "Book bootstrap — the reserved worker reasons from the open book; "
        "nothing was gathered."
    )
    record.context_reused_reason = "book_bootstrap"
    record.recalled_ids = deterministic_recall
    record.shortlist = list(state.markets.shortlist)
    record.rejected_markets = list(state.markets.rejected_markets)
    record.failures = dict(state.trails.failures)
    # A boot round acquires nothing by design, but it is not a stuck planner:
    # there was no planner at all.
    record.did_nothing = False
    state.window_text, record.window = build_window(
        state, recalled_ids=record.recalled_ids
    )
    record.context_changed = True
    return record
