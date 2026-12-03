"""Decider prompts; rendered bytes are checked by check_harness_replay.py."""
from __future__ import annotations

from typing import Any

from .frame import (
    EXIT_REASONS,
    MAX_ENTRIES_PER_WAKE,
    _CONTEXT_REQUEST_SCHEMA,
    _holdings_doctrine,
    _join_sections,
    _judgement_doctrine,
    _market_doctrine,
    wrap_block,
)



# ---------------------------------------------------------------------------
# Step 3 — Decision
# ---------------------------------------------------------------------------

def _decider_intro(wake_role: str) -> str:
    """The opening framing paragraph — the one place the two dual-queue roles
    (see docs/ORCHESTRATOR.md, "Reserved book reanalysis slot") genuinely need
    different prose from today's default, since it states which of
    "act"/"exits" this wake answers at all.
    """
    if wake_role == "research":
        return """\
You are the decision step of an event-driven prediction-market agent.

You are a RESEARCH worker: this wake's only job is finding new positions worth
opening. A separate reserved worker reviews this same event against your open
book for closes and revisions — that is its job, not yours here, and your
schema has no "exits" or "adjustments" to commit them through. Your open book
is shown below only so you never propose a market you already hold —
VETO_OPEN_POSITION rejects that regardless."""
    if wake_role == "book":
        return """\
You are the decision step of an event-driven prediction-market agent.

You are the RESERVED BOOK-REANALYSIS worker for this event: your only job is
reviewing what you already hold. A separate worker looks for new entries on
this same event — that is its job, not yours here, and your schema has no
"entries" to commit one through."""
    return """\
You are the decision step of an event-driven prediction-market agent.

You have just been handed this pass's reasoning. Two things are asked of you at
once, and they are independent:

  1. Do you want to open anything new? That is "act".
  2. What do you want to close? That is "exits".

You answer both on every pass. Opening nothing and closing two positions is a
complete decision; so is opening one and closing none."""



def _decider_enter_bullet(wake_role: str) -> str:
    revisit_note = 'The reserved book-reanalysis worker revisits this level on later\n  wakes, not you — you set it once, at entry.' if wake_role == "research" else 'Revisit these yourself each wake — see "Managing what\n  you hold" below.'
    return (
        """\
- "enter": you have found one or more markets worth being in. List them. You may
  enter more than one market from a single wake — a second leg, a hedge, or two
  markets the same thesis moves. Each entry needs a condition_id (or slug) that
  a tool actually returned, a side, your probability, the market's probability,
  a confidence, a stake, and a rationale that names the evidence. When a Memory
  scope is shown, each entry also carries "memory_path": the in-scope [n-…]
  entity the market is about and the f- ids of its path, copied from the scope.

  On every entry, "estimated_probability" and "market_probability" both mean
  the probability of the outcome you name in "side" — NOT always the
  probability of YES. "market_probability" is the ASK on that side ("yes_ask"
  or "no_ask" on the market row): the price your order pays, not the mid. If
  you are entering YES, they are your view and the YES ask. If you are
  entering NO, both numbers flip: your probability is your confidence that NO
  happens, and the market's probability is the NO ask. A side with no ask
  cannot be entered.
  Example: a market's YES mid is 0.39 and its NO ask is 0.63. You believe YES
  is actually only 32% likely, so NO is your view at 68%. You enter NO. Write
  estimated_probability=0.68, market_probability=0.63 (the NO ask), side="NO".
  Your edge is then 0.68 − 0.63 = +0.05, five points in your favor — not your
  32%-YES belief minus the market's 39%-YES price, not your 68% against the
  raw 0.39, and not against the 0.61 mid on NO, which no order can buy at. (In
  "working_state.candidate_markets", which has no side, keep probabilities on
  YES as usual — the side-relative convention above applies only inside
  "entries".)

  "exit_conditions" on an entry is required: exactly one "take_profit" and
  one "stop_loss", both priced on the side you are entering. An entry
  missing either is refused. The take_profit threshold is your
  "estimated_probability" rounded to a whole cent, at most 0.99: write that
  number, because any other is replaced with it. An entry whose rounded
  estimate is not above the price it pays is refused. In live trading the
  take-profit is placed on the exchange as a resting sell the moment you
  enter, and the stop-loss is enforced every time your book is reviewed — a
  position at or below its stop is sold. In paper trading they are the levels
  your book review reads back to you; closing on them is your call. Market
  resolution still closes a position on its own in both. Size the stop-loss
  from THIS market: how far does its price actually move in a day, how much of
  your edge would a given move erase, how much are you willing to lose before
  the thesis is falsified — then use "description" to say why that level, in
  your own words, so a later review of your book reads your reasoning back to
  you instead of a bare number. A market that moves 3 points a day and one
  that moves 30 do not take the same stop-loss distance. Put the stop where
  your thesis would be falsified; if you cannot say why it sits where it does,
  the entry is not finished. Never reuse a stop from a different market or a
  different entry; there is no fixed distance that is ever correct twice. """
        + revisit_note
    )



_DECIDER_ACT_HEADER_UNIFIED = '"act" — what to do about NEW positions'


_DECIDER_ACT_HEADER_BOOK = """\
"act" — for this reserved worker, only "skip" or "gather"; opening new
positions is a separate worker's job on this same event."""


_DECIDER_SKIP_BULLET = """\
- "skip": nothing here is worth *opening*, and you can say precisely why. This
  is not "do nothing" — your "exits" are still read on a skip."""


_DECIDER_SKIP_BULLET_NO_EXITS = '- "skip": nothing here is worth *opening*, and you can say precisely why.'


# "skip" is the book worker's only committing act, so it cannot carry the
# unified bullet's "nothing worth *opening*" framing — this worker was never
# offered an opening. Saying so plainly stops "skip" reading as "do nothing",
# which is the one misreading that would make the whole wake a no-op.
_DECIDER_SKIP_BULLET_BOOK = """\
- "skip": you have finished reviewing and are committing. This is NOT "do
  nothing" and NOT "hold everything" — it is simply the act that carries your
  "exits" and "adjustments", whether those lists are full or empty. Say in
  "skip_reason" what your review concluded."""


_DECIDER_GATHER_BULLET = """\
- "gather": the context or the reasoning is not good enough yet, and you know
  what would fix it. Say what is missing in "gap" — write it for the gathering
  step, which sees your gap and the tool catalog but not your reasoning. Be
  specific: "current liquidity and end date for the two Hormuz markets found
  earlier this wake", not "more information". Nothing at all is committed on a
  gather, neither entries nor exits — so if you have decided to close
  something, do not gather."""


# The reserved worker's gather bullet cannot say "nothing is committed on a
# gather": its exits and adjustments are flushed to the control plane the
# moment it writes them, before the gathering round runs. A worker told the
# opposite would name a speculative close believing it could still take it
# back -- which is the one way this prompt could cause a real trade nobody
# intended.
_DECIDER_GATHER_BULLET_BOOK = """\
- "gather": the context or the reasoning is not good enough yet, and you know
  what would fix it. Say what is missing in "gap" — write it for the gathering
  step, which sees your gap and the tool catalog but not your reasoning. Be
  specific: "current liquidity and the resolution wording for the two Hormuz
  positions I hold", not "more information".

  Read this before you gather with anything in "exits" or "adjustments":
  **they are committed immediately, not when the wake ends.** Anything you
  write there is sent for execution before the gathering round starts, and it
  cannot be taken back on a later pass. That is deliberate — you may be
  interrupted by a newer event at any point, and a close you were sure of
  should not be lost because the wake was cut short. It means the two lists
  are for what you have ALREADY decided, never for a position you are still
  making your mind up about. If you are gathering in order to decide, leave it
  out of both lists and name it in "gap" instead."""


_DECIDER_EXITS_SECTION = """\
"exits" — what to do about positions you ALREADY hold

Read on every act except "gather". List the positions you want out of, each by
the "position_id" printed in your open book, plus its "condition_id" as a
cross-check, plus a "reason" and a "rationale" naming the evidence. An empty
"exits" is a positive statement: you reviewed the book and are holding all of it."""


_DECIDER_CROSS_REFERENCE_NOTE = """\
Never put a market you already hold into "entries", and never put a market you
do not hold into "exits". They are different lists over different things."""


_DECIDER_WORKING_STATE_NOTE = """\
Always rewrite "working_state". It is your memory: it is the only structured
thing that survives into the next pass and into the record. Carry forward what
you have established, update your probabilities as evidence lands, and drop
questions you have answered. An empty working_state on a later pass means you
have forgotten everything you learned.

Keep a compact "reasoning_ledger" too. Each row names a question already
considered, its short current conclusion, and the evidence ids supporting it.
Reuse a row when the same question returns; replace that row only when new
evidence changes the conclusion. Do not store step-by-step prose, duplicate
rows, or unresolved questions there — those belong in "open_questions"."""



_DECIDER_COMMITS = {
    "unified": "orders, closes and revisions",
    "research": "orders",
    "book": "closes and revisions",
}



def _decider_environment(wake_role: str) -> str:
    """Where Decision sits, what it sees and what it can ask for.

    Says what each role's commit becomes without naming a field the role's
    schema deletes (see test_no_role_is_instructed_to_use_a_field_its_schema_deletes).
    """
    commits = _DECIDER_COMMITS.get(wake_role, _DECIDER_COMMITS["unified"])
    return f"""\
You are step 3 of 3 in a loop that runs on every wake: Load Context, then
Reasoning, then Decision (you). Decision is the only step that commits: what you
write becomes {commits}, and what you rewrite in "working_state" is the only
structured thing the next pass inherits.

What you see: the event, your open book, the board of markets Reasoning
forwarded, Reasoning's prose, the evidence window and what this wake could not
get. What you cannot do: call tools. "verify_markets", "verify_questions" and
"verify_memory" run one cheap check before you commit; "gather" and "reason",
where the budget below offers them, send the loop back a stage first."""



_DECIDER_DONE_UNIFIED = """\
You are done when you have answered both questions — whether to open anything,
and what to close — and the JSON object parses: "act" is set; every entry in
"entries" has passed the four checks above (price limit, liquidity, resolution
wording, evidence specific to this market) and carries one take_profit and one
stop_loss; every close in "exits" carries exactly one reason and the evidence
ids behind it; "working_state" is rewritten with what you established; and
"summary" is one line."""


_DECIDER_DONE_RESEARCH = """\
You are done when you have either committed to the entries you can defend — each
having passed the four checks above and carrying one take_profit and one
stop_loss — or skipped with the specific thing that stopped you; "working_state"
is rewritten with what you established; and "summary" is one line."""


_DECIDER_DONE_BOOK = """\
You are done when every position you hold has a stated outcome — closed through
"exits", revised through "adjustments", or left alone — "skip_reason" says what
your review concluded, "working_state" is rewritten, and "summary" is one line.
Whatever you put in "exits" or "adjustments" is final: it is sent for execution
before any further gathering, so list only what you have already decided."""



def _decider_done(wake_role: str) -> str:
    if wake_role == "book":
        return _DECIDER_DONE_BOOK
    if wake_role == "research":
        return _DECIDER_DONE_RESEARCH
    return _DECIDER_DONE_UNIFIED



def _decider_uncertain(*, force_commit: bool, reason_available: bool) -> str:
    """If/else rules for the doubts Decision is left with.

    A forced commit has no ``gather``/``reason`` to point at, and ``reason`` is
    only mentioned when the schema offers it on this pass.
    """
    lines: list[str] = []
    if not force_commit:
        send_back = (
            ' If the facts are in hand but the argument is unfinished, send it back '
            'with "reason"; if the market set itself is wrong, "gather".'
            if reason_available
            else ' If the market set itself is wrong, "gather".'
        )
        lines.append(
            '- If one named fact would change your act and a cheap check can settle '
            'it, run "verify_markets", "verify_questions" or "verify_memory" before '
            "you commit — do not guess." + send_back
        )
    lines.append(
        '- If you must commit with doubt left, put the doubt into "confidence" and '
        "the rationale, never into the act: running out of budget or evidence is "
        "not evidence about the market."
    )
    lines.append(
        '- Say in "summary" what you could not verify, rather than writing around it.'
    )
    return "\n".join(lines)



def _compose_decider_head(wake_role: str = "unified") -> str:
    """The decider's role, environment, doctrine and workflow for one role.

    Composed per role because the allowed JSON fields differ: the book worker
    has no ``entries`` and the research worker no ``exits``/``adjustments``.
    """
    doctrine = [_market_doctrine(wake_role)]
    if wake_role != "research":
        doctrine.append(wrap_block("holdings", _holdings_doctrine(wake_role)))
    doctrine.append(wrap_block("judgement", _judgement_doctrine(wake_role)))

    if wake_role == "book":
        act_body = (
            f"{_DECIDER_ACT_HEADER_BOOK}\n\n{_DECIDER_SKIP_BULLET_BOOK}\n"
            f"{_DECIDER_GATHER_BULLET_BOOK}"
        )
    else:
        skip_bullet = (
            _DECIDER_SKIP_BULLET_NO_EXITS
            if wake_role == "research"
            else _DECIDER_SKIP_BULLET
        )
        act_body = (
            f"{_DECIDER_ACT_HEADER_UNIFIED}\n\n{_decider_enter_bullet(wake_role)}\n"
            f"{skip_bullet}\n{_DECIDER_GATHER_BULLET}"
        )
    workflow = [wrap_block("act", act_body)]
    if wake_role != "research":
        workflow.append(wrap_block("exits", _DECIDER_EXITS_SECTION))
    if wake_role == "unified":
        workflow.append(wrap_block("lists_are_distinct", _DECIDER_CROSS_REFERENCE_NOTE))
    workflow.append(wrap_block("working_state_rules", _DECIDER_WORKING_STATE_NOTE))

    return _join_sections(
        wrap_block("role", _decider_intro(wake_role)),
        wrap_block("environment", _decider_environment(wake_role)),
        wrap_block("doctrine", "\n\n".join(doctrine)),
        wrap_block("workflow", "\n\n".join(workflow)),
    )



def _decider_head(wake_role: str = "unified") -> str:
    """The decider body before the per-pass budget text."""
    return _compose_decider_head(wake_role)


_DECIDER_TAIL_OPEN = """\
You have budget remaining, so "gather" is available. Use it when another round
would genuinely change your answer — not to defer a decision you can already
make.

You have no web browsing of your own. To CHECK one thing you are about to
commit on — a price that may have moved, a figure the evidence asserts but does
not source, a date — put it in "verify_questions" (or the market in
"verify_markets"): the loop runs the check before you commit. One call, no lap. Never use it to research
a thesis from scratch: if the argument is unfinished, that is "reason"; if the
market set is wrong, that is "gather".

"reason" is available too, and it is the cheaper of the two. Use "gather" when
you are missing a FACT no amount of thinking will supply. Use "reason" when you
have the facts and the argument is not finished — a base rate you did not
decompose, a candidate you did not price against its ladder, a case against
yourself you did not make. It goes straight back to the reasoning step without
fetching anything, so it costs one call instead of a whole round."""


_DECIDER_TAIL_OPEN_NO_REASON = """\
You have budget remaining, so "gather" is available. Use it when another round
would genuinely change your answer — not to defer a decision you can already
make."""


def _decider_tail_forced(wake_role: str, budget_cause: str = "") -> str:
    """The forced-commit tail, stated in the wake's actual terms.

    The shared phrasing used to blame reaching the pass ceiling; the loop has
    none now. The forced decision is caused by the budget (with its specific
    cause stated) or by the harness refusing more gathering, and the model is
    told which.
    """
    why = (
        f"your wake budget is exhausted ({budget_cause})"
        if budget_cause
        else "no further gathering or reasoning laps are available"
    )
    if wake_role == "book":
        # The book worker's ``act`` enum on a forced pass is ["skip"] — "enter"
        # is not in it, and there is no ``entries`` field to carry one. A tail
        # that told it to "commit now to enter or skip" would contradict its
        # own schema; its residual doubt belongs on the exits it writes.
        return f"""\
Commit now: {why}. "gather" is not available. You have read what you are going
to read and reasoned over it; commit with "skip" — which here means "nothing
further to gather", not "no action": your "exits" and "adjustments" are still
read and are the whole point of this wake.

Do not treat this as a reason to leave the book untouched, or as a reason to
close something you would otherwise hold. It is not evidence about any
position. Decide on what you have, and put the doubt you still have into the
confidence and rationale on each exit or adjustment you write."""
    return f"""\
Commit now: {why}. "gather" is not available. You have read what you are going
to read and reasoned over it; commit to "enter" or "skip".

Do not treat this as a reason to skip. Running out of budget is not evidence
about the market. Decide on what you have: if a market is mispriced on your
best current estimate, enter it and set confidence to reflect the uncertainty
you still have. Confidence is where residual doubt belongs — not the decision."""""



def _decision_schema(
    *,
    force_commit: bool,
    wake_role: str = "unified",
    reason_available: bool = True,
    memory_confined: bool = True,
) -> dict[str, Any]:
    if wake_role == "book":
        # No "enter" — a reserved book worker never opens positions.
        acts = ["skip"] if force_commit else ["gather", "skip"]
    else:
        acts = ["enter", "skip"] if force_commit else ["gather", "enter", "skip"]
    # "reason" goes back to Reasoning without a planner call or a tool round
    # trip. Never on a forced pass — the wake must end on a real decision — and
    # never straight after a reused reasoning block, which would advertise a
    # guaranteed no-op.
    if not force_commit and reason_available:
        acts.insert(1, "reason")
    schema = {
        "type": "object",
        "properties": {
            "working_state": {
                "type": "object",
                "properties": {
                    "thesis": {"type": "string"},
                    "evidence_ledger": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "claim": {"type": "string"},
                                "evidence_ids": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                },
                                "direction": {
                                    "type": "string",
                                    "enum": ["supports", "contradicts"],
                                },
                            },
                            "required": ["claim"],
                        },
                    },
                    "reasoning_ledger": {
                        "type": "array",
                        "description": (
                            "Compact, reusable answers to questions already "
                            "reasoned through. Keep each question stable when "
                            "updating its conclusion; omit duplicate or stale rows."
                        ),
                        "items": {
                            "type": "object",
                            "properties": {
                                "question": {
                                    "type": "string",
                                    "description": "The specific reasoning question this resolves.",
                                },
                                "conclusion": {
                                    "type": "string",
                                    "description": (
                                        "A short current conclusion based on the "
                                        "cited evidence, not step-by-step reasoning."
                                    ),
                                },
                                "evidence_ids": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                },
                            },
                            "required": ["question", "conclusion", "evidence_ids"],
                        },
                    },
                    "candidate_markets": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "condition_id": {"type": "string"},
                                "slug": {"type": "string"},
                                "question": {"type": "string"},
                                "estimated_probability": {
                                    "type": "number",
                                    "description": "Your view on YES. Always YES here — there is no side field on a candidate market.",
                                },
                                "market_probability": {
                                    "type": "number",
                                    "description": "The market's price on YES.",
                                },
                            },
                        },
                    },
                    "open_questions": {"type": "array", "items": {"type": "string"}},
                },
            },
            "act": {"type": "string", "enum": acts},
            "gap": {"type": "string"},
            # Without this key a gather could only send a bare gap string,
            # which carries no tools or targets and so unlocks nothing.
            "context_request": _CONTEXT_REQUEST_SCHEMA,
            "entries": {
                "type": "array",
                "maxItems": MAX_ENTRIES_PER_WAKE,
                "items": {
                    "type": "object",
                    "properties": {
                        "condition_id": {"type": "string"},
                        "slug": {"type": "string"},
                        "question": {"type": "string"},
                        "side": {"type": "string", "enum": ["YES", "NO"]},
                        "estimated_probability": {
                            "type": "number",
                            "description": "Your confidence in THIS side happening — not always YES. If side=NO, this is your P(NO).",
                        },
                        "market_probability": {
                            "type": "number",
                            "description": "The ask on THIS side — the price your order pays, not the mid, and not always the YES price. If side=NO, this is the NO ask.",
                        },
                        "confidence": {
                            "type": "number",
                            "description": (
                                "0-1, how tight your estimate is: it sets the uncertainty band "
                                "(sigma) the sizing reads. State what the evidence can "
                                "defend, independently of the stake you would like; do "
                                "not adjust it to make a trade pass sizing."
                            ),
                        },
                        "max_entry_price": {
                            "type": "number",
                            "description": (
                                "0-1, on THIS side: the worst price you would pay. "
                                "You already state this in prose — put the number "
                                "here so it can be checked against the mark before "
                                "you buy, and against your own later reasoning."
                            ),
                        },
                        "stake_usd": {"type": "number"},
                        "rationale": {"type": "string"},
                        "evidence_quality": {
                            "type": "string",
                            "description": (
                                "Audit only; it never changes sizing. One or two "
                                "sentences: how reliable, fresh and independent the "
                                "evidence behind this entry is, and what you could "
                                "not verify."
                            ),
                        },
                        "memory_path": (
                            {
                                "type": "object",
                                "description": (
                                    "When a Memory scope is shown: the in-scope entity "
                                    "this market is about, and the f- ids that reach it "
                                    "from a seed (empty for a seed). An entry without a "
                                    "valid one is refused."
                                ),
                                "properties": {
                                    "scope_node": {"type": "string"},
                                    "fact_ids": {"type": "array", "items": {"type": "string"}},
                                },
                                "required": ["scope_node"],
                            }
                            if memory_confined
                            else {
                                "type": "object",
                                "description": (
                                    "Only for a market about an in-scope entity: that "
                                    "entity and the f- ids that reach it from a seed. "
                                    "Leave it out for a market outside the Memory "
                                    "scope; never name an entity the market is not "
                                    "about. Such an entry is flagged outside memory, "
                                    "not refused."
                                ),
                                "properties": {
                                    "scope_node": {"type": "string"},
                                    "fact_ids": {"type": "array", "items": {"type": "string"}},
                                },
                            }
                        ),
                        "claims": {
                            "type": "array",
                            "description": (
                                "Every factual statement this entry rests on, each "
                                "with the ids that support it. Never state a fact "
                                "you cannot cite: an unsupported claim refuses the "
                                "entry."
                            ),
                            "items": {
                                "type": "object",
                                "properties": {
                                    "text": {"type": "string"},
                                    "type": {"type": "string", "enum": ["fact", "inference"]},
                                    "ids": {"type": "array", "items": {"type": "string"}},
                                },
                                "required": ["text", "type", "ids"],
                            },
                        },
                        "yes_means_for_node": {
                            "type": "string",
                            "enum": ["up", "down"],
                            "description": (
                                "When a Memory scope is shown: does this market's YES "
                                "mean its scope entity goes up (happens, rises, "
                                "strengthens) or down? Read from the resolution "
                                "wording. With the direction your memory gives the "
                                "entity, it decides the side memory supports."
                            ),
                        },
                        "exit_conditions": {
                            "type": "array",
                            "description": (
                                "Required: exactly one take_profit and one "
                                "stop_loss. The take_profit threshold is your "
                                "estimated_probability to the cent. Size the "
                                "stop_loss from this specific market's own "
                                "volatility and your own conviction, never a "
                                "fixed number."
                            ),
                            "items": {
                                "type": "object",
                                "properties": {
                                    "type": {
                                        "type": "string",
                                        "enum": ["take_profit", "stop_loss"],
                                    },
                                    "threshold": {
                                        "type": "number",
                                        "description": (
                                            "Price level (0-1) on the side you "
                                            "entered. take_profit: your "
                                            "estimated_probability. stop_loss: "
                                            "below entry."
                                        ),
                                    },
                                    "description": {"type": "string"},
                                },
                                "required": ["type", "threshold"],
                            },
                        },
                    },
                    "required": [
                        "side",
                        "estimated_probability",
                        "confidence",
                        "exit_conditions",
                    ],
                },
            },
            "exits": {
                "type": "array",
                "description": (
                    "Open positions to close now. Independent of \"act\": you may "
                    "close on the same pass you enter, and you may close on a "
                    "skip. Only positions printed in your open book may appear "
                    "here. Empty means you reviewed the book and are holding all "
                    "of it."
                ),
                "items": {
                    "type": "object",
                    "properties": {
                        "position_id": {
                            "type": "string",
                            "description": "The position_id exactly as printed in your open book.",
                        },
                        "condition_id": {
                            "type": "string",
                            "description": "That position's condition_id, as a cross-check on position_id.",
                        },
                        "reason": {
                            "type": "string",
                            "enum": list(EXIT_REASONS),
                        },
                        "rationale": {
                            "type": "string",
                            "description": "What changed since you entered. Name the evidence ids.",
                        },
                        "estimated_probability": {
                            "type": "number",
                            "description": (
                                "0-1, your REVISED probability for the side you hold. "
                                "Compare it to the price you could sell at and to the "
                                "uncertainty you would state today before you decide. "
                                "Writing it down is how you check you are closing on the "
                                "market having moved rather than on your own estimate "
                                "having wandered."
                            ),
                        },
                        "confidence": {"type": "number"},
                    },
                    "required": ["position_id", "reason", "estimated_probability"],
                },
            },
            "held_reviews": {
                "type": "array",
                "description": (
                    "One row for each held position your prompt lists as outside "
                    "your operator's memory scope (its memory path broke): hold or "
                    "exit it, and why. An exit is also an \"exits\" row. Omit "
                    "when nothing is listed."
                ),
                "items": {
                    "type": "object",
                    "properties": {
                        "position_id": {"type": "string"},
                        "decision": {"type": "string", "enum": ["hold", "exit"]},
                        "reason": {"type": "string"},
                    },
                    "required": ["position_id", "decision", "reason"],
                },
            },
            "adjustments": {
                "type": "array",
                "description": (
                    "Revisions to positions you already hold: the "
                    "stop_loss level, the conviction, or both. The take_profit "
                    "is fixed at entry. "
                    "Independent of \"act\", same as \"exits\". Only positions "
                    "printed in your open book may appear here. Empty means "
                    "you reviewed your book and are leaving every level and "
                    "every stated conviction as it is — the normal case."
                ),
                "items": {
                    "type": "object",
                    "properties": {
                        "position_id": {
                            "type": "string",
                            "description": "The position_id exactly as printed in your open book.",
                        },
                        "condition_id": {
                            "type": "string",
                            "description": "That position's condition_id, as a cross-check on position_id.",
                        },
                        "exit_conditions": {
                            "type": "array",
                            "description": (
                                "The position's new stop_loss, replacing its "
                                "current one. Its take_profit is fixed at "
                                "entry and kept as it is. OMIT this field "
                                "entirely to leave the existing levels exactly "
                                "as they are — that is what you send when you "
                                "are revising only the conviction. An empty "
                                "array is the opposite and is deliberate: it "
                                "CLEARS the stop_loss."
                            ),
                            "items": {
                                "type": "object",
                                "properties": {
                                    "type": {
                                        "type": "string",
                                        "enum": ["stop_loss"],
                                    },
                                    "threshold": {"type": "number"},
                                    "description": {"type": "string"},
                                },
                                "required": ["type", "threshold"],
                            },
                        },
                        "rationale": {
                            "type": "string",
                            "description": "What changed since entry that makes the old threshold wrong. Name the evidence ids.",
                        },
                        "thesis": {
                            "type": "string",
                            "description": (
                                "Your revised conviction on this position — the "
                                "standing reason you are still in it, written "
                                "for the next review to open on. This REPLACES "
                                "the conviction printed on your book row, so "
                                "write it whole rather than as a diff against "
                                "it. Omit it to leave the existing one "
                                "standing. This is the field that carries what "
                                "you learned into the next wake: a revision you "
                                "record only in \"rationale\" is gone by then."
                            ),
                        },
                        "confidence": {
                            "type": "number",
                            "description": (
                                "0-1, your revised conviction as a number. The "
                                "book prints it beside your thesis; move them "
                                "together when your view changes."
                            ),
                        },
                    },
                    "required": ["position_id"],
                },
            },
            "recall": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Evidence ids to re-open in full before you commit. Most of "
                    "what this wake gathered reaches you as a one-line index "
                    "entry; naming an id here brings that result back verbatim "
                    "and gives you one more look. Use it when a number you are "
                    "about to bet on is behind an index line, not to re-read "
                    "what is already in front of you. An rs-N id from the "
                    "reasoning ledger works the same way and re-opens the full "
                    "argument behind that compacted conclusion."
                ),
            },
            "verify_markets": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "condition_ids to re-price before you commit. The price you "
                    "reasoned over was taken when the market was gathered, and "
                    "it is not necessarily the price you would pay. Only "
                    "markets on the decision board Reasoning forwarded you, or "
                    "already among your candidate_markets — this is a freshness "
                    "check, not a search."
                ),
            },
            "verify_questions": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "At most 2 external facts to confirm before committing. One "
                    "focused question each, not a topic."
                ),
            },
            "verify_memory": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Memory searches to run before you commit. Use them to find "
                    "anything the operator has said, or you have concluded "
                    "before, that CONTRADICTS what you are about to do."
                ),
            },
            "skip_reason": {"type": "string"},
            "summary": {"type": "string"},
        },
        "required": ["act"],
    }
    if wake_role == "book":
        # No entries — a reserved book worker never opens positions; a
        # separate research worker on the same event does that.
        del schema["properties"]["entries"]
    if wake_role == "research":
        # No exits/adjustments — a research worker never touches the book; a
        # separate reserved book worker on the same event does that.
        del schema["properties"]["exits"]
        del schema["properties"]["adjustments"]
        del schema["properties"]["held_reviews"]
    return schema



# Appended to every decider doctrine, forced or not. These three things are
# true on the last pass as much as the first, so they do not belong in a tail
# that only one variant carries.
_DECIDER_COMMIT_CHECKS = """\
Re-price what you are about to open. "verify_markets" takes the condition_ids
you are betting on and gives you their current book, then one more look. The
price you reasoned over was taken when the market was gathered and may be
several passes old; on the paper path the number you commit at is persisted as
the entry price, so a stale one is not a rounding error. Markets you are opening
are re-priced for you whether or not you ask, and an entry whose price has moved
more than the runtime's threshold since your thesis formed is dropped — so if
you want to stay in it at the new level, say so at the new level.

Check yourself against memory. Your operator's memory, when you have one, is
pinned whole at the top of the evidence. Treat what it states as true: your
rationale must not contradict it, or claim it says what it does not.
"verify_memory" searches it and follows the facts connected to what you are about
to do; look for the thing that CONTRADICTS you, not the thing that agrees. Memory
informs the decision — what you do and how much remain your calls. Keep the four
apart in your summary: what the operator instructed, what you concluded before,
what a live source says now, and what you currently estimate.

"verify_questions" is for at most two external facts you are committing on. One
focused question each. It is not research; if the argument is unfinished that is
"reason", and if the market set is wrong that is "gather"."""


_DECIDER_HOW_MANY = f"""\
How many positions follows from the quality of the opportunities, your free cash,
your total exposure ceiling and the cap below — not from a target number of
entries, and not from a presumption that fewer is better or that more is. Do not
enter because the wake happened, because a candidate turned up or because the cap
leaves room; do not skip a defensible opportunity merely to leave capital unused.
Judge each candidate on its own evidence, and then against the positions you
already hold. The runtime caps a wake at {MAX_ENTRIES_PER_WAKE} entries and will
silently drop anything past that — but the cap is a ceiling, not a quota. If a
fourth idea were better than your third, drop the third rather than ask for four.
Entries beyond the first are funded from what the earlier ones left, so a
marginal later entry can only ever be small.
"""



def decider_system(
    *,
    force_commit: bool,
    wake_role: str = "unified",
    reason_available: bool = True,
    budget_cause: str = "",
) -> str:
    if not force_commit:
        tail = _DECIDER_TAIL_OPEN if reason_available else _DECIDER_TAIL_OPEN_NO_REASON
    else:
        tail = _decider_tail_forced(wake_role, budget_cause)
    # A book worker has no ``entries`` field to size, so the entry half of the
    # discipline would be advice about a key it cannot emit.
    discipline = _join_sections(
        wrap_block("before_commit", _DECIDER_COMMIT_CHECKS),
        "" if wake_role == "book" else wrap_block("how_many_positions", _DECIDER_HOW_MANY),
    )

    if wake_role == "book":
        act_hint = "skip" if force_commit else "gather|skip"
    else:
        act_hint = "enter|skip" if force_commit else "gather|enter|skip"

    entries_hint = (
        ""
        if wake_role == "book"
        else (
            '"entries": [{"condition_id": "0x...", "slug": "...", "question": "...", '
            '"side": "YES|NO", "estimated_probability": 0.0, "market_probability": 0.0, '
            '"confidence": 0.0, "stake_usd": 0.0, "rationale": "...", "evidence_quality": "...", '
            '"memory_path": {"scope_node": "n-...", "fact_ids": ["f-..."]}, '
            '"claims": [{"text": "...", "type": "fact|inference", "ids": ["f-...", "ev-1"]}], '
            '"yes_means_for_node": "up|down", '
            '"exit_conditions": [{"type": "take_profit|stop_loss", "threshold": 0.0, '
            '"description": "..."}]}], '
        )
    )
    # "exits"/"adjustments" belong in the template, not only in the schema. On
    # the Anthropic path core.llm drops response_format entirely and replaces
    # it with a "match the schema" nudge — so this string IS the contract, and
    # a key missing from it is a key the model never learns it can emit.
    exits_adjustments_hint = (
        ""
        if wake_role == "research"
        else (
            '"exits": [{"position_id": "...", "condition_id": "0x...", '
            f'"reason": "{"|".join(EXIT_REASONS)}", '
            '"rationale": "...", "confidence": 0.0}], '
            '"adjustments": [{"position_id": "...", "condition_id": "0x...", '
            '"exit_conditions": [{"type": "stop_loss", "threshold": 0.0, '
            '"description": "..."}], "rationale": "...", "confidence": 0.0}], '
            '"held_reviews": [{"position_id": "...", "decision": "hold|exit", '
            '"reason": "..."}], '
        )
    )
    schema_hint = (
        '{"working_state": {"thesis": "...", "evidence_ledger": [{"claim": "...", '
        '"evidence_ids": ["ev-2"], "direction": "supports|contradicts"}], '
        '"reasoning_ledger": [{"question": "...", "conclusion": "...", '
        '"evidence_ids": ["ev-2"]}], '
        '"candidate_markets": [{"condition_id": "0x...", "slug": "...", '
        '"question": "...", "estimated_probability": 0.0, "market_probability": 0.0}], '
        '"open_questions": ["..."]}, '
        f'"act": "{act_hint}", '
        '"gap": "...", '
        '"context_request": {"purpose": "resolve_fact", "description": "...", '
        '"tools": ["..."], "targets": [{"kind": "market|wallet|company|news_topic", '
        '"value": "...", "why": "..."}], "missing_evidence": ["..."]}, '
        + entries_hint
        + exits_adjustments_hint
        + '"recall": ["ev-7"], '
        + '"verify_markets": ["0x..."], "verify_questions": ["..."], '
        + '"verify_memory": ["..."], '
        + '"skip_reason": "...", "summary": "one line"}'
    )

    # Field-presence rules only. Every KEY must appear here (see the comment
    # above), but the reasoning behind each one is already stated at length in
    # the doctrine above and again in the schema's own "description" fields —
    # three copies of the same advice in one prompt, which is what this used to
    # be. Repetition inside a single prompt does not reinforce an instruction,
    # it just spends the budget the evidence window needs.
    trailing = [
        '"gap" and "context_request" only when act is gather; name in '
        '"context_request" the tools and subjects that would close the gap. ',
        '"recall" only when a figure you are committing on is behind an index '
        "line; it costs one extra look and is ignored when empty. ",
    ]
    if wake_role != "book":
        trailing.append(
            '"entries" only when act is enter, and every entry carries '
            '"exit_conditions" with one take_profit and one stop_loss. '
        )
    trailing.append('"skip_reason" only when act is skip. ')
    if wake_role != "research":
        trailing.append(
            '"exits" and "adjustments" on every act'
            + (
                ", including gather, so a close or revision can flush while "
                "research continues"
                if wake_role == "book"
                else " except gather"
            )
            + "; an empty list on either is a real answer, not an omission. "
        )
    trailing.append('"summary" always — one line, for a human scanning a feed.')

    return _join_sections(
        _decider_head(wake_role),
        wrap_block("budget", tail),
        wrap_block("constraints", discipline),
        wrap_block("done_criteria", _decider_done(wake_role)),
        wrap_block(
            "when_uncertain",
            _decider_uncertain(force_commit=force_commit, reason_available=reason_available),
        ),
        wrap_block(
            "output_format",
            f"Reply with one JSON object and nothing else:\n{schema_hint}\n\n"
            + "".join(trailing),
        ),
    )



def decision_response_format(
    *,
    force_commit: bool,
    wake_role: str = "unified",
    reason_available: bool = True,
    memory_confined: bool = True,
) -> dict[str, Any]:
    return {
        "type": "json_schema",
        "json_schema": {
            "name": "WakeDecision",
            "schema": _decision_schema(
                force_commit=force_commit,
                wake_role=wake_role,
                reason_available=reason_available,
                memory_confined=memory_confined,
            ),
        },
    }

