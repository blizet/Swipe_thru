"use client";

import { useMemo, useState, type ReactNode } from "react";
import { ChevronRight } from "lucide-react";
import { cn } from "@/lib/utils";
import type {
  OrchestratorRun,
  OrchestratorToolCall,
  ResearchAudit,
  ResearchAuditCall,
  ResearchAuditFinal,
  ResearchAuditRound,
  StageTraceEntry,
  StageTraceRound,
} from "@/lib/types";
import { toolLabel } from "@/lib/agents/toolLabels";
import {
  traderToolInputs,
  toolResultPreview,
} from "@/lib/agents/toolCallDetail";

const STAGE_LABELS: Record<string, string> = {
  validate: "Validate",
  book_review: "Book review",
  load_context: "Load context",
  reasoning: "Reasoning",
  research: "Research",
  await_research: "Await research",
  decision: "Decision",
  decide: "Decide",
  execute: "Execute",
  synthesize: "Synthesize",
  commit: "Commit",
};

/** Strip trailing "(pass N)" from persisted stage ids. */
function stageBaseKey(stage: string | undefined): string {
  return String(stage || "")
    .trim()
    .replace(/\s*\(pass\s+\d+\)\s*$/i, "");
}

function parseStagePass(stage: string | undefined): number | null {
  const match = String(stage || "")
    .trim()
    .match(/\(pass\s+(\d+)\)\s*$/i);
  if (!match) return null;
  const n = Number(match[1]);
  return Number.isFinite(n) ? n : null;
}

function stageLabel(stage: string | undefined): string {
  const key = stageBaseKey(stage);
  return STAGE_LABELS[key] || humanizeKey(key) || "Stage";
}

/** The trade trace shows only the two model stages. */
const VISIBLE_TRACE_STAGES = new Set(["reasoning", "decision"]);

type StagePassGroup = {
  pass: number | null;
  entries: StageTraceEntry[];
};

/** Club loop steps that share a pass number; leave commit/etc. ungrouped. */
function groupStagesByPass(rows: StageTraceEntry[]): StagePassGroup[] {
  const groups: StagePassGroup[] = [];
  for (const entry of rows) {
    const pass = parseStagePass(entry.stage);
    const last = groups[groups.length - 1];
    if (pass != null && last && last.pass === pass) {
      last.entries.push(entry);
      continue;
    }
    groups.push({ pass, entries: [entry] });
  }
  return groups;
}

function humanizeKey(key: string): string {
  return key
    .replace(/_/g, " ")
    .replace(/\bn\b/gi, "count")
    .replace(/\bid\b/gi, "ID")
    .replace(/\bids\b/gi, "IDs")
    .replace(/\bms\b/gi, "ms")
    .replace(/\b\w/g, (ch) => ch.toUpperCase());
}

function formatPrimitive(value: unknown): string {
  if (value == null) return "";
  if (typeof value === "boolean") return value ? "Yes" : "No";
  if (typeof value === "number") {
    return Number.isFinite(value) ? String(value) : "";
  }
  return String(value);
}

function looksTruncated(text: string): boolean {
  const t = text.trim();
  return /…$|\.\.\.$/.test(t) || /[…\u2026]/.test(t);
}

function eventTextFromDetails(
  eventDetails?: OrchestratorRun["event_details"] | null,
): string {
  const details = (eventDetails || {}) as Record<string, unknown>;
  for (const key of [
    "headline",
    "summary",
    "source_text",
    "message",
    "title",
  ]) {
    const text = String(details[key] || "").trim();
    if (text) return text;
  }
  return "";
}

/** Rebuild the research goal from agent mandate + wake event (full text). */
function reconstructGoal(
  agentObjective?: string | null,
  eventDetails?: OrchestratorRun["event_details"] | null,
): string | null {
  const mandate = String(agentObjective || "").trim();
  if (!mandate) return null;
  const eventText = eventTextFromDetails(eventDetails);
  if (!eventText) return `Agent objective:\n${mandate}`;
  const details = (eventDetails || {}) as Record<string, unknown>;
  const kind = String(details.kind || details.event_kind || "event").trim() || "event";
  return `Agent objective:\n${mandate}\n\nIncoming event (${kind}):\n${eventText}`;
}

function resolveConsideredGoal(
  stored: unknown,
  agentObjective?: string | null,
  eventDetails?: OrchestratorRun["event_details"] | null,
): string | null {
  const storedStr = typeof stored === "string" ? stored.trim() : "";
  const reconstructed = reconstructGoal(agentObjective, eventDetails);
  if (reconstructed) {
    if (
      !storedStr ||
      looksTruncated(storedStr) ||
      reconstructed.length > storedStr.length
    ) {
      return reconstructed;
    }
  }
  return storedStr || null;
}

function SectionLabel({ children }: { children: ReactNode }) {
  return (
    <p className="text-[10px] font-medium tracking-[0.1em] text-muted-foreground uppercase">
      {children}
    </p>
  );
}

function ProseBlock({ text }: { text: string }) {
  return (
    <p className="mt-1 whitespace-pre-wrap leading-relaxed text-foreground/85">
      {text}
    </p>
  );
}

const REASONING_PREVIEW_CHARS = 320;

/** Collapsed preview of long reasoning with Show more / Show less. */
function ExpandableReasoning({ text }: { text: string }) {
  const full = String(text || "").trim();
  const needsToggle = full.length > REASONING_PREVIEW_CHARS;
  const [expanded, setExpanded] = useState(false);
  const preview = needsToggle
    ? full.slice(0, REASONING_PREVIEW_CHARS).replace(/\s+\S*$/, "") + "…"
    : full;

  return (
    <div className="mt-1">
      <p className="whitespace-pre-wrap leading-relaxed text-foreground/85">
        {expanded || !needsToggle ? full : preview}
      </p>
      {needsToggle ? (
        <button
          type="button"
          className="mt-1.5 text-[12px] font-medium text-[var(--amber)] hover:text-[var(--amber)]/80"
          onClick={() => setExpanded((v) => !v)}
        >
          {expanded ? "Show less" : "Show more"}
        </button>
      ) : null}
    </div>
  );
}

function BulletList({ items }: { items: string[] }) {
  if (!items.length) return null;
  return (
    <ul className="mt-1 list-disc space-y-1 pl-4 text-foreground/85">
      {items.map((item, i) => (
        <li key={`${item.slice(0, 24)}-${i}`} className="leading-relaxed">
          {item}
        </li>
      ))}
    </ul>
  );
}

/** Detailed research conclusion from research_audit.final (not the clipped stage thesis). */
function ResearchFinalDetails({ final }: { final: ResearchAuditFinal }) {
  const thesis = String(final.thesis || "").trim();
  const reply = String(final.reply || "").trim();
  const reasoning = String(final.reasoning || "").trim();
  const probabilityRationale = String(
    final.probability_rationale || final.edge_rationale || "",
  ).trim();
  const abstain = String(final.abstain_reason || "").trim();
  const supporting = (final.supporting || [])
    .map((s) => String(s || "").trim())
    .filter(Boolean);
  const contradicting = (final.contradicting || [])
    .map((s) => String(s || "").trim())
    .filter(Boolean);
  const showReply = reply && reply !== thesis && reply !== reasoning;

  const evidenceReview = String(final.evidence_review || "").trim();
  const decisionAction = String(final.decision_action || "").trim();
  const side = String(final.side || "").trim();
  const stake =
    final.stake_usd != null && Number.isFinite(Number(final.stake_usd))
      ? Number(final.stake_usd)
      : null;
  const finalizedVia = String(final.finalized_via || "").trim();

  const hasBody =
    reasoning ||
    evidenceReview ||
    probabilityRationale ||
    showReply ||
    abstain ||
    supporting.length ||
    contradicting.length ||
    decisionAction ||
    side ||
    stake != null ||
    finalizedVia ||
    final.estimated_probability != null ||
    final.market_implied_probability != null ||
    final.confidence != null;

  if (!hasBody) return null;

  return (
    <div className="space-y-3">
      {evidenceReview ? (
        <div>
          <SectionLabel>Evidence review</SectionLabel>
          <ProseBlock text={evidenceReview} />
        </div>
      ) : null}
      {reasoning ? (
        <div>
          <SectionLabel>Reasoning</SectionLabel>
          <ProseBlock text={reasoning} />
        </div>
      ) : null}
      {probabilityRationale ? (
        <div>
          <SectionLabel>Probability rationale</SectionLabel>
          <ProseBlock text={probabilityRationale} />
        </div>
      ) : null}
      {showReply ? (
        <div>
          <SectionLabel>Reply</SectionLabel>
          <ProseBlock text={reply} />
        </div>
      ) : null}
      {abstain ? (
        <div>
          <SectionLabel>Abstain reason</SectionLabel>
          <ProseBlock text={abstain} />
        </div>
      ) : null}
      {supporting.length ? (
        <div>
          <SectionLabel>Supporting</SectionLabel>
          <BulletList items={supporting} />
        </div>
      ) : null}
      {contradicting.length ? (
        <div>
          <SectionLabel>Contradicting</SectionLabel>
          <BulletList items={contradicting} />
        </div>
      ) : null}
      {decisionAction || side || stake != null || finalizedVia ? (
        <div className="flex flex-wrap gap-x-4 gap-y-1 text-foreground/80">
          {decisionAction ? (
            <span>
              <span className="text-[10px] tracking-[0.08em] text-muted-foreground uppercase">
                Decision{" "}
              </span>
              {decisionAction}
            </span>
          ) : null}
          {side ? (
            <span>
              <span className="text-[10px] tracking-[0.08em] text-muted-foreground uppercase">
                Side{" "}
              </span>
              {side}
            </span>
          ) : null}
          {stake != null ? (
            <span>
              <span className="text-[10px] tracking-[0.08em] text-muted-foreground uppercase">
                Stake{" "}
              </span>
              ${stake.toFixed(2)}
            </span>
          ) : null}
          {finalizedVia ? (
            <span>
              <span className="text-[10px] tracking-[0.08em] text-muted-foreground uppercase">
                Finalized{" "}
              </span>
              {finalizedVia}
            </span>
          ) : null}
        </div>
      ) : null}
      {final.estimated_probability != null ||
      final.market_implied_probability != null ||
      final.confidence != null ? (
        <div className="flex flex-wrap gap-x-4 gap-y-1 text-foreground/80">
          {final.estimated_probability != null ? (
            <span>
              <span className="text-[10px] tracking-[0.08em] text-muted-foreground uppercase">
                Est. P{" "}
              </span>
              {(Number(final.estimated_probability) * 100).toFixed(1)}%
            </span>
          ) : null}
          {final.market_implied_probability != null ? (
            <span>
              <span className="text-[10px] tracking-[0.08em] text-muted-foreground uppercase">
                Market P{" "}
              </span>
              {(Number(final.market_implied_probability) * 100).toFixed(1)}%
            </span>
          ) : null}
          {final.confidence != null ? (
            <span>
              <span className="text-[10px] tracking-[0.08em] text-muted-foreground uppercase">
                Confidence{" "}
              </span>
              {(Number(final.confidence) * 100).toFixed(0)}%
            </span>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}

/** Readable, non-truncated rendering of stage "considered" payloads. */
function ConsideredDetails({
  value,
}: {
  value: Record<string, unknown>;
}) {
  const entries = Object.entries(value).filter(
    ([, v]) => v != null && v !== "" && !(Array.isArray(v) && v.length === 0),
  );
  if (!entries.length) return null;

  return (
    <div className="mt-1 space-y-2.5">
      {entries.map(([key, raw]) => {
        const label = humanizeKey(key);

        if (typeof raw === "string") {
          return (
            <div key={key}>
              <p className="text-[10px] font-medium tracking-[0.08em] text-muted-foreground uppercase">
                {label}
              </p>
              <p className="mt-0.5 whitespace-pre-wrap leading-relaxed text-foreground/85">
                {raw}
              </p>
            </div>
          );
        }

        if (typeof raw === "number" || typeof raw === "boolean") {
          return (
            <div key={key} className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5">
              <span className="text-[10px] font-medium tracking-[0.08em] text-muted-foreground uppercase">
                {label}
              </span>
              <span className="text-foreground/85">{formatPrimitive(raw)}</span>
            </div>
          );
        }

        if (Array.isArray(raw)) {
          const items = raw
            .map((item) =>
              typeof item === "string" ||
              typeof item === "number" ||
              typeof item === "boolean"
                ? formatPrimitive(item)
                : JSON.stringify(item),
            )
            .filter(Boolean);
          return (
            <div key={key}>
              <p className="text-[10px] font-medium tracking-[0.08em] text-muted-foreground uppercase">
                {label}
              </p>
              {items.length ? (
                <ul className="mt-0.5 list-disc space-y-0.5 pl-4 text-foreground/85">
                  {items.map((item, i) => (
                    <li key={`${key}-${i}`} className="leading-relaxed">
                      {item}
                    </li>
                  ))}
                </ul>
              ) : (
                <p className="mt-0.5 text-muted-foreground">None</p>
              )}
            </div>
          );
        }

        if (typeof raw === "object") {
          const nested = Object.entries(raw as Record<string, unknown>).filter(
            ([, v]) =>
              v != null && v !== "" && !(Array.isArray(v) && v.length === 0),
          );
          return (
            <div key={key}>
              <p className="text-[10px] font-medium tracking-[0.08em] text-muted-foreground uppercase">
                {label}
              </p>
              <div className="mt-1 space-y-1.5 rounded-md border border-border/40 bg-white px-2.5 py-2">
                {nested.map(([nestedKey, nestedVal]) => {
                  const nestedLabel = humanizeKey(nestedKey);
                  if (Array.isArray(nestedVal)) {
                    const items = nestedVal
                      .map((item) =>
                        typeof item === "string" ||
                        typeof item === "number" ||
                        typeof item === "boolean"
                          ? formatPrimitive(item)
                          : JSON.stringify(item),
                      )
                      .filter(Boolean);
                    return (
                      <div key={nestedKey}>
                        <p className="text-[10px] text-muted-foreground">
                          {nestedLabel}
                        </p>
                        <ul className="mt-0.5 list-disc space-y-0.5 pl-4 text-foreground/80">
                          {items.map((item, i) => (
                            <li key={`${nestedKey}-${i}`}>{item}</li>
                          ))}
                        </ul>
                      </div>
                    );
                  }
                  if (
                    typeof nestedVal === "string" ||
                    typeof nestedVal === "number" ||
                    typeof nestedVal === "boolean"
                  ) {
                    return (
                      <div
                        key={nestedKey}
                        className="flex flex-wrap items-baseline gap-x-2"
                      >
                        <span className="text-[10px] text-muted-foreground">
                          {nestedLabel}
                        </span>
                        <span className="whitespace-pre-wrap text-foreground/80">
                          {formatPrimitive(nestedVal)}
                        </span>
                      </div>
                    );
                  }
                  return (
                    <div key={nestedKey}>
                      <p className="text-[10px] text-muted-foreground">
                        {nestedLabel}
                      </p>
                      <pre className="mt-0.5 whitespace-pre-wrap break-words font-mono text-[11px] text-foreground/70">
                        {JSON.stringify(nestedVal, null, 2)}
                      </pre>
                    </div>
                  );
                })}
              </div>
            </div>
          );
        }

        return (
          <div key={key}>
            <p className="text-[10px] font-medium tracking-[0.08em] text-muted-foreground uppercase">
              {label}
            </p>
            <pre className="mt-0.5 whitespace-pre-wrap break-words font-mono text-[11px] text-foreground/70">
              {JSON.stringify(raw, null, 2)}
            </pre>
          </div>
        );
      })}
    </div>
  );
}

function planReasoningText(plan: Record<string, unknown> | undefined): string {
  if (!plan) return "";
  return String(
    plan.notes || plan.reasoning || plan.reply || plan.thesis || "",
  ).trim();
}

function isPlaceholderRoundReasoning(text: string): boolean {
  const t = text.trim().toLowerCase();
  return (
    !t ||
    t === "call_tools" ||
    t === "final" ||
    t === "plan" ||
    /^\{.*"action"\s*:/.test(t)
  );
}

function describeToolCall(call: ResearchAuditCall): string {
  const name = toolLabel(String(call.tool || "tool"));
  const inputs = traderToolInputs(
    call.arguments && typeof call.arguments === "object"
      ? call.arguments
      : null,
  );
  const primary =
    inputs.find((row) =>
      ["Query", "Title", "Market ID", "Market slug", "URL", "Topic"].includes(
        row.label,
      ),
    ) || inputs[0];
  if (!primary || primary.value === "(empty)") return name;
  const value =
    primary.value.length > 120
      ? `${primary.value.slice(0, 119)}…`
      : primary.value;
  return `${name} (${primary.label}: ${value})`;
}

function stableToolArgs(value: unknown): string {
  if (Array.isArray(value)) return `[${value.map(stableToolArgs).join(",")}]`;
  if (value && typeof value === "object") {
    return `{${Object.entries(value as Record<string, unknown>)
      .sort(([a], [b]) => a.localeCompare(b))
      .map(([key, item]) => `${key}:${stableToolArgs(item)}`)
      .join(",")}}`;
  }
  return JSON.stringify(value);
}

function toolCallKey(tool: unknown, arguments_: unknown): string {
  return `${String(tool || "").trim()}:${stableToolArgs(arguments_ || {})}`;
}

function timestampMs(value: unknown): number | null {
  if (value == null || value === "") return null;
  if (typeof value === "number") {
    if (!Number.isFinite(value)) return null;
    return value < 1e12 ? value * 1000 : value;
  }
  const parsed = Date.parse(String(value));
  return Number.isFinite(parsed) ? parsed : null;
}

function formatToolTimestamp(value: number | null): string | null {
  if (value == null) return null;
  return new Date(value).toLocaleTimeString(undefined, {
    hour: "numeric",
    minute: "2-digit",
    second: "2-digit",
  });
}

/**
 * Stage traces store planned tool names/arguments, while the tool trail stores
 * their real created_at timestamps. Match each planned call once, in stage
 * order, so timestamps can show actual parallel waves without changing agent
 * execution or persistence.
 */
function attachToolTimestamps(
  stages: StageTraceEntry[],
  toolCalls?: OrchestratorToolCall[],
): StageTraceEntry[] {
  if (!toolCalls?.length) return stages;
  const pool = [...toolCalls];

  const attachCalls = (
    calls: ResearchAuditCall[] | undefined,
  ): ResearchAuditCall[] | undefined => {
    if (!calls?.length) return calls;
    return calls.map((call) => {
      const key = toolCallKey(call.tool, call.arguments);
      let index = pool.findIndex(
        (item) => toolCallKey(item.tool_name, item.arguments) === key,
      );
      // Legacy traces can lose optional planner arguments; preserve sequence
      // with a tool-name fallback rather than dropping a known timestamp.
      if (index < 0) {
        index = pool.findIndex(
          (item) =>
            String(item.tool_name || "").trim() ===
            String(call.tool || "").trim(),
        );
      }
      if (index < 0) return call;
      const [match] = pool.splice(index, 1);
      return { ...call, created_at: match.created_at };
    });
  };

  return stages.map((stage) => {
    const plannedTools = attachCalls(stage.planned_tools);
    const rounds = stage.rounds?.map((round) => {
      const calls = round.planned_tools || round.plan?.calls;
      const timestamped = attachCalls(calls);
      if (!timestamped) return round;
      return {
        ...round,
        planned_tools: timestamped,
        plan: round.plan
          ? { ...round.plan, calls: timestamped }
          : round.plan,
      };
    });
    return {
      ...stage,
      planned_tools: plannedTools,
      rounds,
    };
  });
}

type ToolWave = {
  timestamp: number | null;
  timestampLabel: string | null;
  calls: ResearchAuditCall[];
};

/** Calls with the same visible timestamp started in one parallel wave. */
function toolWaves(calls: ResearchAuditCall[]): ToolWave[] {
  const chronological = calls
    // The stored value has milliseconds, but the trace presents seconds. Calls
    // started in the same recorded second are one parallel wave.
    .map((call, index) => {
      const createdAt = timestampMs(call.created_at);
      return {
        call,
        index,
        timestamp:
          createdAt == null ? null : Math.floor(createdAt / 1000) * 1000,
      };
    })
    .sort((a, b) => {
      if (a.timestamp == null && b.timestamp == null) return a.index - b.index;
      if (a.timestamp == null) return 1;
      if (b.timestamp == null) return -1;
      return a.timestamp - b.timestamp || a.index - b.index;
    });
  const waves: ToolWave[] = [];
  for (const item of chronological) {
    const previous = waves[waves.length - 1];
    const timestampLabel = formatToolTimestamp(item.timestamp);
    if (
      timestampLabel &&
      previous?.timestampLabel &&
      previous.timestampLabel === timestampLabel
    ) {
      previous.calls.push(item.call);
      continue;
    }
    waves.push({
      timestamp: item.timestamp,
      timestampLabel,
      calls: [item.call],
    });
  }
  return waves;
}

/** Prefer planner reasoning; otherwise narrate what tools this round is calling. */
function roundReasoningText(round: StageTraceRound): string {
  const tools = round.planned_tools || round.plan?.calls || [];
  const existing = String(round.reasoning || "").trim();
  const action = String(round.plan?.action || "").trim();

  if (!isPlaceholderRoundReasoning(existing) && !looksTruncated(existing)) {
    return existing;
  }
  if (
    !isPlaceholderRoundReasoning(existing) &&
    looksTruncated(existing) &&
    existing.length > 40
  ) {
    return existing;
  }

  if (action === "final" || (!tools.length && existing)) {
    return existing || "Finalizing research with a thesis and probability.";
  }

  if (!tools.length) {
    return existing || "Planning the next research step.";
  }

  const lines = tools.map((call) => describeToolCall(call));
  if (lines.length === 1) {
    return `This round calls ${lines[0]}.`;
  }
  return (
    `This round calls ${lines.length} tools in parallel:\n` +
    lines.map((line) => `• ${line}`).join("\n")
  );
}

function enrichRound(
  round: StageTraceRound,
  auditRounds?: ResearchAuditRound[] | null,
): StageTraceRound {
  if (!auditRounds?.length) return round;
  const match = auditRounds.find(
    (r) => Number(r.round || 0) === Number(round.round || 0),
  );
  const plan = match?.assistant_plan_json;
  if (!plan || typeof plan !== "object") {
    // Still prefer audit calls when stage trail omitted arguments.
    if (match?.calls?.length && !(round.planned_tools || []).length) {
      return {
        ...round,
        planned_tools: match.calls,
        plan: {
          ...(round.plan || {}),
          action: round.plan?.action || "call_tools",
          calls: match.calls,
        },
      };
    }
    return round;
  }

  const full = planReasoningText(plan);
  const clipped = String(round.reasoning || "").trim();
  const planCalls = Array.isArray(plan.calls)
    ? (plan.calls.filter((c) => c && typeof c === "object") as ResearchAuditCall[])
    : [];
  const calls =
    planCalls.length > 0
      ? planCalls
      : match?.calls?.length
        ? match.calls
        : round.planned_tools || round.plan?.calls || [];

  const next: StageTraceRound = {
    ...round,
    plan: {
      ...(round.plan || {}),
      action: String(plan.action || round.plan?.action || "").trim() || undefined,
      calls,
      forced: Boolean(plan.forced ?? round.plan?.forced),
    },
    planned_tools: calls.length ? calls : round.planned_tools,
  };

  const planReview = String(plan.evidence_review || "").trim();
  if (planReview && !String(round.evidence_review || "").trim()) {
    next.evidence_review = planReview;
  } else if (planReview && planReview.length > String(round.evidence_review || "").length) {
    next.evidence_review = planReview;
  }

  const planFinalized = String(plan.finalized_via || "").trim();
  if (planFinalized) {
    next.finalized_via = planFinalized;
  } else if (match && typeof (match as { finalized_via?: unknown }).finalized_via === "string") {
    next.finalized_via = String((match as { finalized_via?: string }).finalized_via);
  }

  if (
    full &&
    (isPlaceholderRoundReasoning(clipped) ||
      looksTruncated(clipped) ||
      full.length > clipped.length)
  ) {
    next.reasoning = full;
  }
  return next;
}

function RoundBlock({ round }: { round: StageTraceRound }) {
  const [open, setOpen] = useState(true);
  const n = Number(round.round || 0);
  const tools = round.planned_tools || round.plan?.calls || [];
  const reasoning = roundReasoningText(round);
  const evidenceReview = String(round.evidence_review || "").trim();
  const action = String(round.plan?.action || "").trim();
  const forced = Boolean(round.plan?.forced);
  const finalizedVia = String(round.finalized_via || "").trim();
  const actionLabel =
    action === "final"
      ? "Final"
      : action === "call_tools"
        ? tools.length > 1
          ? `${tools.length} tools · parallel`
          : tools.length === 1
            ? "1 tool"
            : "Tools"
        : tools.length
          ? `${tools.length} tool${tools.length === 1 ? "" : "s"}`
          : "Plan";

  return (
    <div className="rounded-md border border-border/40 bg-white">
      <button
        type="button"
        className="flex w-full items-center gap-2 px-3 py-2 text-left"
        onClick={() => setOpen((v) => !v)}
      >
        <ChevronRight
          className={cn(
            "size-3.5 shrink-0 text-muted-foreground transition-transform",
            open && "rotate-90",
          )}
        />
        <span className="text-[12px] font-medium text-foreground/90">
          Round {n || "?"}
        </span>
        <span className="shrink-0 text-[11px] text-muted-foreground">
          {actionLabel}
        </span>
        {forced ? (
          <span className="shrink-0 rounded border border-[var(--amber)]/30 bg-[var(--amber)]/10 px-1.5 py-0.5 text-[10px] font-medium tracking-wide text-[var(--amber)] uppercase">
            Forced
          </span>
        ) : null}
        {finalizedVia === "forced" || finalizedVia === "failed_closed" ? (
          <span className="shrink-0 rounded border border-[var(--blue)]/30 bg-[var(--blue)]/10 px-1.5 py-0.5 text-[10px] font-medium tracking-wide text-blue-700 uppercase">
            {finalizedVia === "failed_closed" ? "Fail-closed" : "Forced final"}
          </span>
        ) : null}
        {!open ? (
          <span className="truncate text-[11px] text-muted-foreground">
            {(evidenceReview || reasoning).split("\n")[0]}
          </span>
        ) : null}
      </button>
      {open ? (
        <div className="space-y-3 border-t border-border/40 px-3 py-2.5 text-[12px]">
          {evidenceReview ? (
            <div>
              <SectionLabel>Evidence review</SectionLabel>
              <ProseBlock text={evidenceReview} />
            </div>
          ) : null}
          <div>
            <SectionLabel>Reasoning</SectionLabel>
            <ProseBlock text={reasoning} />
          </div>

          {tools.length ? (
            <div>
              <SectionLabel>
                Tool calls
                {tools.length > 1 ? " · parallel" : ""}
              </SectionLabel>
              <ul className="mt-1.5 space-y-2">
                {tools.map((call, i) => {
                  const inputs = traderToolInputs(
                    call.arguments && typeof call.arguments === "object"
                      ? call.arguments
                      : null,
                  );
                  return (
                    <li
                      key={`${call.tool}-${i}`}
                      className="rounded border border-border/40 px-2.5 py-2"
                    >
                      <p className="font-medium text-foreground/90">
                        {toolLabel(String(call.tool || "tool"))}
                      </p>
                      {inputs.length ? (
                        <dl className="mt-1.5 space-y-1">
                          {inputs.map((row) => (
                            <div
                              key={row.key}
                              className="grid grid-cols-[auto_1fr] gap-x-2 gap-y-0.5"
                            >
                              <dt className="text-[10px] tracking-[0.06em] text-muted-foreground uppercase">
                                {row.label}
                              </dt>
                              <dd className="whitespace-pre-wrap break-words text-foreground/80">
                                {row.value}
                              </dd>
                            </div>
                          ))}
                        </dl>
                      ) : (
                        <p className="mt-1 text-[11px] text-muted-foreground">
                          No arguments
                        </p>
                      )}
                    </li>
                  );
                })}
              </ul>
            </div>
          ) : null}

          {(round.results || []).length ? (
            <div>
              <SectionLabel>Results</SectionLabel>
              <ul className="mt-1.5 space-y-1.5">
                {(round.results || []).map((result, i) => (
                  <li
                    key={`${result.tool}-${i}`}
                    className="rounded border border-border/40 px-2.5 py-2"
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="font-medium text-foreground/85">
                        {toolLabel(String(result.tool || "tool"))}
                      </span>
                      <span
                        className={cn(
                          "text-[11px]",
                          result.success === false
                            ? "text-[var(--red)]"
                            : "text-muted-foreground",
                        )}
                      >
                        {result.success === false
                          ? "failed"
                          : result.skip_reason
                            ? "skipped"
                            : "ok"}
                        {result.latency_ms != null
                          ? ` · ${Math.round(Number(result.latency_ms))}ms`
                          : ""}
                      </span>
                    </div>
                    {result.error ? (
                      <p className="mt-0.5 text-[11px] text-[var(--red)]/90">
                        {result.error}
                      </p>
                    ) : null}
                    {result.result_preview ? (
                      <p className="mt-1 whitespace-pre-wrap text-[11px] leading-relaxed text-muted-foreground">
                        {toolResultPreview(result.result_preview, 420)}
                      </p>
                    ) : null}
                  </li>
                ))}
              </ul>
            </div>
          ) : null}

          {(round.skipped_calls || []).length ? (
            <div>
              <SectionLabel>Skipped</SectionLabel>
              <ul className="mt-1 space-y-1 text-muted-foreground">
                {(round.skipped_calls || []).map((skip, i) => (
                  <li key={`skip-${skip.tool}-${i}`}>
                    {toolLabel(String(skip.tool || "tool"))}
                    {skip.reason ? ` — ${skip.reason}` : ""}
                  </li>
                ))}
              </ul>
            </div>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}

function PassGroupBlock({
  pass,
  entries,
  agentObjective,
  eventDetails,
  researchAudit,
}: {
  pass: number;
  entries: StageTraceEntry[];
  agentObjective?: string | null;
  eventDetails?: OrchestratorRun["event_details"] | null;
  researchAudit?: ResearchAudit | null;
}) {
  const [open, setOpen] = useState(false);
  const stepSummary = entries.map((entry) => stageLabel(entry.stage)).join(" · ");
  const totalMs = entries.reduce((sum, entry) => {
    const ms = Number(entry.duration_ms);
    return Number.isFinite(ms) ? sum + ms : sum;
  }, 0);

  return (
    <div className="rounded-lg border border-black/15 bg-white">
      <button
        type="button"
        className="flex w-full items-center gap-2 px-3 py-2.5 text-left"
        onClick={() => setOpen((v) => !v)}
      >
        <ChevronRight
          className={cn(
            "size-3.5 shrink-0 text-muted-foreground transition-transform",
            open && "rotate-90",
          )}
        />
        <div className="flex min-w-0 flex-1 flex-wrap items-center gap-2">
          <span className="text-[13px] font-medium text-foreground/90">
            Pass {pass}
          </span>
          <span className="min-w-0 truncate text-[11px] text-muted-foreground">
            {stepSummary}
          </span>
          {totalMs > 0 ? (
            <span className="text-[11px] text-muted-foreground">
              {Math.round(totalMs)}ms
            </span>
          ) : null}
        </div>
      </button>
      {open ? (
        <div className="space-y-2 border-t border-black/10 px-2.5 py-2.5">
          {entries.map((entry, index) => (
            <StageBlock
              key={`${entry.stage}-${entry.completed_at || index}`}
              entry={entry}
              agentObjective={agentObjective}
              eventDetails={eventDetails}
              researchAudit={researchAudit}
              nested
            />
          ))}
        </div>
      ) : null}
    </div>
  );
}

function StageBlock({
  entry,
  agentObjective,
  eventDetails,
  researchAudit,
  nested = false,
}: {
  entry: StageTraceEntry;
  agentObjective?: string | null;
  eventDetails?: OrchestratorRun["event_details"] | null;
  researchAudit?: ResearchAudit | null;
  nested?: boolean;
}) {
  const baseKey = stageBaseKey(entry.stage);
  const [open, setOpen] = useState(entry.status === "error");
  const isResearch = baseKey === "research";
  const tools = entry.planned_tools || [];
  const plannedWaves = toolWaves(tools);
  const researchFinal = isResearch ? researchAudit?.final : undefined;

  const considered = useMemo(() => {
    const base = { ...(entry.considered || {}) };
    if (!isResearch) return base;
    const fullGoal = resolveConsideredGoal(
      base.goal,
      agentObjective,
      eventDetails,
    );
    if (fullGoal) base.goal = fullGoal;
    return base;
  }, [entry.considered, isResearch, agentObjective, eventDetails]);

  const rounds = useMemo(
    () =>
      (entry.rounds || []).map((round) =>
        enrichRound(round, researchAudit?.rounds),
      ),
    [entry.rounds, researchAudit?.rounds],
  );

  /** Prefer full pass text from research_audit when stage_trace was clipped. */
  const reasoningText = useMemo(() => {
    const clipped = String(entry.reasoning || "").trim();
    const pass = parseStagePass(entry.stage);
    if (pass == null || !researchAudit?.rounds?.length) return clipped;
    const round = researchAudit.rounds.find(
      (row) => Number(row.round) === pass,
    );
    const plan =
      round?.assistant_plan_json &&
      typeof round.assistant_plan_json === "object"
        ? round.assistant_plan_json
        : null;
    // Compat mapping: plan → assistant_plan_json.reasoning,
    // pass reasoning → assistant_plan_json.evidence_review.
    const fromAudit =
      baseKey === "load_context"
        ? String(plan?.reasoning || plan?.notes || "").trim()
        : baseKey === "reasoning"
          ? String(
              plan?.evidence_review || plan?.reasoning || plan?.notes || "",
            ).trim()
          : "";
    if (
      fromAudit &&
      (looksTruncated(clipped) ||
        !clipped ||
        fromAudit.length > clipped.length)
    ) {
      return fromAudit;
    }
    return clipped;
  }, [entry.reasoning, entry.stage, baseKey, researchAudit?.rounds]);

  const showStageReasoning =
    Boolean(reasoningText) &&
    (!isResearch ||
      !researchFinal ||
      !(
        String(researchFinal.thesis || "").trim() ||
        String(researchFinal.reasoning || "").trim() ||
        String(researchFinal.reply || "").trim()
      ));

  return (
    <div
      className={cn(
        nested
          ? "bg-transparent"
          : "rounded-lg border border-black/15 bg-white",
      )}
    >
      <button
        type="button"
        className={cn(
          "flex w-full items-center gap-2 py-2 text-left",
          nested ? "px-1" : "px-3 py-2.5",
        )}
        onClick={() => setOpen((v) => !v)}
      >
        <ChevronRight
          className={cn(
            "size-3.5 shrink-0 text-muted-foreground transition-transform",
            open && "rotate-90",
          )}
        />
        <div className="flex min-w-0 flex-1 flex-wrap items-center gap-2">
          <span className="text-[13px] font-medium text-foreground/90">
            {stageLabel(entry.stage)}
          </span>
          {entry.duration_ms != null ? (
            <span className="text-[11px] text-muted-foreground">
              {Math.round(Number(entry.duration_ms))}ms
            </span>
          ) : null}
        </div>
      </button>
      {open ? (
        <div
          className={cn(
            "space-y-3 text-[12px]",
            nested
              ? "border-0 px-1 pb-2 pl-6 pt-0"
              : "border-t border-black/10 px-3 py-3",
          )}
        >
          {isResearch && researchFinal ? (
            <ResearchFinalDetails final={researchFinal} />
          ) : null}
          {showStageReasoning ? (
            <div>
              {nested &&
              (baseKey === "reasoning" ||
                baseKey === "load_context" ||
                baseKey === "decision") ? null : (
                <SectionLabel>Reasoning</SectionLabel>
              )}
              {baseKey === "reasoning" ? (
                <ExpandableReasoning text={reasoningText} />
              ) : (
                <ProseBlock text={reasoningText} />
              )}
            </div>
          ) : null}
          {Object.keys(considered).length ? (
            <div>
              <SectionLabel>Considered</SectionLabel>
              <ConsideredDetails value={considered} />
            </div>
          ) : null}
          {tools.length ? (
            <div>
              <SectionLabel>
                Tool calls
                {plannedWaves.length > 1
                  ? ` · ${plannedWaves.length} waves`
                  : ""}
              </SectionLabel>
              <div className="mt-1.5 space-y-2">
                {plannedWaves.map((wave, waveIndex) => {
                  const parallel = wave.calls.length > 1;
                  return (
                    <div
                      key={`${wave.timestamp ?? "unknown"}-${waveIndex}`}
                      className="border-l border-border/50 pl-2.5"
                    >
                      <div className="flex flex-wrap items-center justify-between gap-x-2 gap-y-0.5">
                        <p className="text-[10px] font-medium tracking-[0.1em] text-muted-foreground uppercase">
                          {parallel
                            ? `Parallel wave ${waveIndex + 1}`
                            : `Tool call ${waveIndex + 1}`}
                        </p>
                        {wave.timestampLabel ? (
                          <span className="font-mono text-[10px] tabular-nums text-muted-foreground">
                            {wave.timestampLabel}
                          </span>
                        ) : null}
                      </div>
                      <ul className="mt-1 flex flex-wrap items-center gap-x-1.5 gap-y-0.5 text-[11px] text-foreground/80">
                        {wave.calls.map((call, callIndex) => (
                          <li key={`${call.tool}-${callIndex}`}>
                            {toolLabel(String(call.tool || "tool"))}
                            {callIndex < wave.calls.length - 1 ? (
                              <span className="ml-1.5 text-muted-foreground">·</span>
                            ) : null}
                          </li>
                        ))}
                      </ul>
                    </div>
                  );
                })}
              </div>
            </div>
          ) : null}
          {rounds.length ? (
            <div className="space-y-2">
              <SectionLabel>Research rounds</SectionLabel>
              {rounds.map((round, i) => (
                <RoundBlock key={`round-${round.round ?? i}`} round={round} />
              ))}
            </div>
          ) : null}
          {entry.results && Object.keys(entry.results).length ? (
            <div>
              <SectionLabel>Results</SectionLabel>
              <ConsideredDetails value={entry.results} />
            </div>
          ) : null}
          {entry.error ? (
            <p className="text-[12px] text-[var(--red)]/90">{entry.error}</p>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}

type StageReasoningPanelProps = {
  stages?: StageTraceEntry[] | null;
  /** Persisted tool trail, used to identify timestamp-based parallel waves. */
  toolCalls?: OrchestratorToolCall[];
  className?: string;
  /** Agent mandate (user_prompt) — used to restore full Considered goal. */
  agentObjective?: string | null;
  eventDetails?: OrchestratorRun["event_details"] | null;
  /** Full research audit — thesis, reasoning, supporting/contradicting, planner notes. */
  researchAudit?: ResearchAudit | null;
};

/**
 * Separate run-detail section for pipeline stage reasoning (not Trace rows).
 */
export function StageReasoningPanel({
  stages,
  toolCalls,
  className,
  agentObjective,
  eventDetails,
  researchAudit,
}: StageReasoningPanelProps) {
  const rows = useMemo(
    () =>
      attachToolTimestamps(
        (stages || []).filter(
          (s) => s && VISIBLE_TRACE_STAGES.has(stageBaseKey(s.stage)),
        ),
        toolCalls,
      ),
    [stages, toolCalls],
  );
  const groups = useMemo(() => groupStagesByPass(rows), [rows]);
  if (!rows.length) return null;
  return (
    <section className={cn("mt-4 space-y-2 border-t border-border/40 pt-4", className)}>
      {groups.map((group, index) =>
        group.pass != null && group.entries.length > 1 ? (
          <PassGroupBlock
            key={`pass-${group.pass}`}
            pass={group.pass}
            entries={group.entries}
            agentObjective={agentObjective}
            eventDetails={eventDetails}
            researchAudit={researchAudit}
          />
        ) : (
          group.entries.map((entry, entryIndex) => (
            <StageBlock
              key={`${entry.stage}-${entry.completed_at || index}-${entryIndex}`}
              entry={entry}
              agentObjective={agentObjective}
              eventDetails={eventDetails}
              researchAudit={researchAudit}
            />
          ))
        ),
      )}
    </section>
  );
}
