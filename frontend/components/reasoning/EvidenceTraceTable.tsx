"use client";

import { Fragment, useMemo, useState, type ReactNode } from "react";
import { ArrowUpRight, Ban, ChevronRight } from "lucide-react";
import {
  displayStanceForEvidence,
  evidenceEventType,
  evidenceSourceLinks,
  evidenceStepLabel,
  extractSourceUrl,
  formatEvidenceClaim,
  isReasoningEvidence,
  sourceHostLabel,
  stripUrlsFromText,
  type EvidenceSourceLink,
} from "@/lib/agents/evidenceFormat";
import { toolLabel } from "@/lib/agents/toolLabels";
import type {
  EvidenceItem,
  ResearchAudit,
  OrchestratorRun,
  OrchestratorToolCall,
  ResourceUsage,
} from "@/lib/types";
import { ToolCallDetailView } from "@/components/reasoning/ToolCallDetailView";
import { cn } from "@/lib/utils";

type EvidenceTraceTableProps = {
  evidence: EvidenceItem[];
  toolCalls?: OrchestratorToolCall[];
  className?: string;
  supportingCount?: number;
  contradictingCount?: number;
  /** Run wall-clock start / end (ISO or epoch ms). */
  startedAt?: string | number | null;
  completedAt?: string | number | null;
  /** Wake/trigger event details — used to surface source URLs on Event rows. */
  eventDetails?: OrchestratorRun["event_details"] | null;
  /** Persisted research planner rounds, used to retain skipped lookup context. */
  researchAudit?: ResearchAudit;
  /** Content rendered under the Trace heading, above the tool-call table. */
  prepend?: ReactNode;
  /** Trader-facing empty-table copy when this run never gathered tools. */
  emptyHint?: string;
  /** Wake sandbox CPU, shown beside the run total. */
  sandboxUsage?: ResourceUsage | null;
};

function coerceLatencyMs(value: unknown): number | null {
  if (value == null || value === "") return null;
  const n = typeof value === "number" ? value : Number(value);
  if (!Number.isFinite(n) || n < 0) return null;
  return n;
}

function formatLatency(ms: number | null | undefined): string {
  const n = coerceLatencyMs(ms);
  if (n == null) return "—";
  if (n >= 1000) return `${(n / 1000).toFixed(n >= 10000 ? 0 : 1)}s`;
  if (n > 0 && n < 1) return "<1ms";
  return `${Math.round(n)}ms`;
}

function formatCp(millicp: unknown): string {
  const value = coerceLatencyMs(millicp);
  if (value == null) return "—";
  const cp = Math.round(value) / 1000;
  return `${Number(cp.toFixed(2))} CP`;
}

function formatCpuDuration(ms: number | null | undefined): string | null {
  const value = Number(ms);
  if (!Number.isFinite(value) || value < 0) return null;
  if (value >= 1000) {
    return `${(value / 1000).toFixed(value >= 10_000 ? 0 : 1)}s`;
  }
  return `${Math.round(value)}ms`;
}

export function TraceHeaderStats({
  totalMs,
  usage,
}: {
  totalMs?: number | null;
  usage?: ResourceUsage | null;
}) {
  const total = formatCpuDuration(usage?.cpu_total_ms);
  const allocated = usage?.allocation_method === "equal_concurrent";
  if (totalMs == null && !total) return null;
  return (
    <div className="flex shrink-0 items-start gap-6 text-right">
      {total ? (
        <div>
          <p className="text-[10px] font-medium tracking-[0.1em] text-muted-foreground uppercase">
            Sandbox CPU
          </p>
          <p className="mt-0.5 font-mono text-sm font-semibold tabular-nums text-foreground/90">
            {allocated ? "≈" : ""}
            {total}
          </p>
        </div>
      ) : null}
      {totalMs != null ? (
        <div>
          <p className="text-[10px] font-medium tracking-[0.1em] text-muted-foreground uppercase">
            Total
          </p>
          <p className="mt-0.5 font-mono text-sm font-semibold tabular-nums text-foreground/90">
            {formatLatency(totalMs)}
          </p>
        </div>
      ) : null}
    </div>
  );
}

function toolCallCp(toolCall?: OrchestratorToolCall | null): string {
  return formatCp(toolCall?.resource_usage?.cp_millicp);
}

/** Time only. The event date already sits on the left list. */
function formatCallClock(value?: string | number | null): string | null {
  const ms = parseTimestampMs(value);
  if (ms == null) return null;
  return new Date(ms).toLocaleTimeString(undefined, {
    hour: "numeric",
    minute: "2-digit",
    second: "2-digit",
  });
}

function toolCallDurationMs(toolCall?: OrchestratorToolCall | null): number | null {
  if (!toolCall) return null;
  const row = toolCall as OrchestratorToolCall & {
    duration_ms?: number | null;
    _latency_ms?: number | null;
    elapsed_ms?: number | null;
  };
  return (
    coerceLatencyMs(row.latency_ms) ??
    coerceLatencyMs(row.duration_ms) ??
    coerceLatencyMs(row._latency_ms) ??
    coerceLatencyMs(row.elapsed_ms)
  );
}

function parseTimestampMs(value: string | number | null | undefined): number | null {
  if (value == null || value === "") return null;
  if (typeof value === "number") {
    if (!Number.isFinite(value)) return null;
    return value < 1e12 ? value * 1000 : value;
  }
  const t = Date.parse(String(value));
  return Number.isFinite(t) ? t : null;
}

/** Prefer wall-clock run duration; fall back to overlap-aware tool span. */
function totalTraceDurationMs(
  toolCalls: OrchestratorToolCall[] | undefined,
  startedAt?: string | number | null,
  completedAt?: string | number | null,
): number | null {
  const start = parseTimestampMs(startedAt);
  const end = parseTimestampMs(completedAt);
  if (start != null && end != null && end > start) {
    return end - start;
  }

  let minStart: number | null = null;
  let maxEnd: number | null = null;
  let maxLatency: number | null = null;
  for (const call of toolCalls || []) {
    const latency = toolCallDurationMs(call);
    if (latency != null) {
      maxLatency = maxLatency == null ? latency : Math.max(maxLatency, latency);
    }
    const calledAt = parseTimestampMs(call.created_at);
    if (calledAt == null || latency == null) continue;
    minStart = minStart == null ? calledAt : Math.min(minStart, calledAt);
    maxEnd =
      maxEnd == null ? calledAt + latency : Math.max(maxEnd, calledAt + latency);
  }
  if (minStart != null && maxEnd != null && maxEnd > minStart) {
    return maxEnd - minStart;
  }
  return maxLatency;
}

function humanizeArgValue(value: unknown): string {
  if (value == null) return "";
  if (typeof value === "string") {
    const text = value.trim();
    return text === "[object Object]" ? "" : text;
  }
  if (typeof value === "number" || typeof value === "boolean") {
    return String(value);
  }
  if (Array.isArray(value)) {
    return value
      .map((item) => humanizeArgValue(item))
      .filter(Boolean)
      .join(", ");
  }
  if (typeof value === "object") {
    const row = value as Record<string, unknown>;
    for (const key of [
      "question",
      "title",
      "name",
      "query",
      "summary",
      "slug",
      "condition_id",
      "market_id",
      "url",
      "tweet_id",
    ]) {
      const text = humanizeArgValue(row[key]);
      if (text) return text;
    }
  }
  return "";
}

/** Pick a few trader-facing fields from tool arguments (never raw JSON). */
function humanizeLookupContext(
  toolCall?: OrchestratorToolCall | null,
  evidence?: EvidenceItem,
): string[] {
  const args =
    (toolCall?.arguments && typeof toolCall.arguments === "object"
      ? toolCall.arguments
      : null) ||
    (evidence?.payload && typeof evidence.payload === "object"
      ? evidence.payload
      : null);
  if (!args) return [];

  const preferred = [
    "query",
    "q",
    "topic",
    "keyword",
    "keywords",
    "market",
    "question",
    "title",
    "slug",
    "condition_id",
    "market_id",
    "event_slug",
    "url",
    "urls",
    "tweet_id",
    "ticker",
    "symbol",
    "coin",
    "entity",
    "wallet",
    "address",
    "summary",
  ];
  const lines: string[] = [];
  const seen = new Set<string>();
  for (const key of preferred) {
    if (!(key in args)) continue;
    const text = humanizeArgValue(args[key]);
    if (!text || seen.has(text.toLowerCase())) continue;
    seen.add(text.toLowerCase());
    lines.push(text);
    if (lines.length >= 3) break;
  }
  return lines;
}

function coercePreviewText(value: unknown): string {
  if (value == null || value === "") return "";
  if (typeof value === "string") {
    const text = value.trim();
    return text === "[object Object]" ? "" : text;
  }
  if (typeof value === "number" || typeof value === "boolean") {
    return String(value);
  }
  try {
    return JSON.stringify(value);
  } catch {
    return "";
  }
}

function ClaimView({
  claim,
  mutedEmpty,
}: {
  claim: ReturnType<typeof formatEvidenceClaim>;
  mutedEmpty?: boolean;
}) {
  if (claim.kind === "empty") {
    return (
      <p
        className={cn(
          "text-xs leading-relaxed",
          mutedEmpty ? "text-muted-foreground" : "text-foreground/80",
        )}
      >
        {claim.text}
      </p>
    );
  }

  if (claim.kind === "list") {
    return (
      <div className="space-y-2.5">
        {claim.note ? (
          <p className="text-[11px] text-muted-foreground">{claim.note}</p>
        ) : null}
        <ul className="space-y-2.5">
          {claim.items.map((item, i) => (
            <li
              key={`${i}-${item.slice(0, 24)}`}
              className="whitespace-pre-wrap break-words text-xs leading-relaxed text-foreground/85"
            >
              {item}
            </li>
          ))}
        </ul>
      </div>
    );
  }

  return (
    <p className="whitespace-pre-wrap break-words text-xs leading-relaxed text-foreground/85">
      {claim.text}
    </p>
  );
}

function SourceLink({
  url,
  label,
  compact,
}: {
  url: string;
  label?: string;
  compact?: boolean;
}) {
  return (
    <a
      href={url}
      target="_blank"
      rel="noopener noreferrer"
      onClick={(e) => e.stopPropagation()}
      className={cn(
        "group inline-flex max-w-full items-center gap-1 text-foreground/85 transition-colors hover:text-[var(--amber)]",
        compact ? "text-[11px]" : "text-xs",
      )}
      title={url}
    >
      <span className="min-w-0 truncate underline-offset-2 group-hover:underline">
        {label || sourceHostLabel(url)}
      </span>
      <ArrowUpRight className="size-3 shrink-0 text-muted-foreground transition-colors group-hover:text-[var(--amber)]" />
    </a>
  );
}

function SourceChips({ sources }: { sources: EvidenceSourceLink[] }) {
  if (!sources.length) return null;
  return (
    <div className="mt-1 flex max-w-[320px] flex-wrap items-center gap-x-2 gap-y-0.5">
      {sources.slice(0, 3).map((source) => (
        <SourceLink
          key={source.url}
          url={source.url}
          label={source.label}
          compact
        />
      ))}
      {sources.length > 3 ? (
        <span className="text-[10px] text-muted-foreground">
          +{sources.length - 3} more
        </span>
      ) : null}
    </div>
  );
}

function ReasoningTraceDetail({ evidence }: { evidence: EvidenceItem }) {
  const stance = displayStanceForEvidence(evidence);
  const finding = formatEvidenceClaim(
    evidence.summary || evidence.market_ref || evidence.entity_ref,
  );
  // Prefer URLs attached to the finding itself — never the wake article.
  const payload =
    evidence.payload && typeof evidence.payload === "object"
      ? (evidence.payload as Record<string, unknown>)
      : null;
  const payloadUrl = extractSourceUrl(undefined, payload, evidence.summary);
  const sources = payloadUrl
    ? [{ url: payloadUrl, label: sourceHostLabel(payloadUrl) }]
    : [];

  return (
    <div className="space-y-3">
      <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 sm:gap-6">
        <div className="min-w-0">
          <p className="text-[10px] font-medium tracking-[0.1em] text-muted-foreground uppercase">
            Finding
          </p>
          <div className="mt-1.5">
            <ClaimView claim={finding} mutedEmpty />
          </div>
        </div>
        <div className="min-w-0">
          <p className="text-[10px] font-medium tracking-[0.1em] text-muted-foreground uppercase">
            Stance
          </p>
          <p className="mt-1.5 text-xs leading-relaxed text-foreground/85">
            {stance.label}
            {stance.relevance !== "aligned" && stance.relevance !== "neutral" ? (
              <span className="text-muted-foreground">
                {" "}
                · {stance.relevanceLabel}
              </span>
            ) : null}
          </p>
        </div>
      </div>
      {sources.length ? (
        <div>
          <p className="text-[10px] font-medium tracking-[0.1em] text-muted-foreground uppercase">
            Source
          </p>
          <div className="mt-1.5 flex flex-col gap-1.5">
            {sources.map((source) => (
              <SourceLink
                key={source.url}
                url={source.url}
                label={source.label}
              />
            ))}
          </div>
        </div>
      ) : null}
    </div>
  );
}

function TraceDetail({
  evidence,
  toolCall,
  eventDetails,
}: {
  evidence: EvidenceItem;
  toolCall?: OrchestratorToolCall | null;
  eventDetails?: OrchestratorRun["event_details"] | null;
}) {
  if (isReasoningEvidence(evidence)) {
    return <ReasoningTraceDetail evidence={evidence} />;
  }

  const contextLines = humanizeLookupContext(toolCall, evidence);
  const stepName = evidenceStepLabel(evidence);
  const toolName = String(toolCall?.tool_name || evidence.tool_name || "").trim();
  const errorText = String(toolCall?.error || "").trim();
  const isError = Boolean(errorText && toolCall?.success === false);
  const resultPreview = coercePreviewText(toolCall?.result_preview);
  const isToolEvidence = Boolean(toolCall && toolName);
  const isWakeEvent = evidenceEventType(evidence).key === "event";
  const sources = isWakeEvent
    ? evidenceSourceLinks(evidence, eventDetails)
    : (() => {
        const payload =
          evidence.payload && typeof evidence.payload === "object"
            ? (evidence.payload as Record<string, unknown>)
            : null;
        const url = extractSourceUrl(eventDetails, payload, evidence.summary);
        return url ? [{ url, label: sourceHostLabel(url) }] : [];
      })();
  const wakeHeadline =
    stripUrlsFromText(evidence.summary) ||
    String(evidence.summary || "").trim();

  return (
    <div className="space-y-3">
      <p className="text-[12px] text-muted-foreground">
        {isError
          ? `${stepName} couldn’t finish.`
          : toolCall?.success === false
            ? `${stepName} didn’t return a usable result.`
            : toolName
              ? `${toolLabel(toolName)} completed.`
              : `${stepName} recorded.`}
      </p>

      <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 sm:gap-6">
        <div className="min-w-0">
          <p className="text-[10px] font-medium tracking-[0.1em] text-muted-foreground uppercase">
            {isWakeEvent ? "Incoming event" : "Looked up"}
          </p>
          {contextLines.length ? (
            <ul className="mt-1.5 space-y-1">
              {contextLines.map((line) => (
                <li
                  key={line}
                  className="text-xs leading-relaxed text-foreground/85"
                >
                  {line}
                </li>
              ))}
            </ul>
          ) : isWakeEvent && wakeHeadline ? (
            <p className="mt-1.5 text-xs leading-relaxed text-foreground/85">
              {wakeHeadline}
            </p>
          ) : (
            <p className="mt-1.5 text-xs text-muted-foreground">
              No query recorded.
            </p>
          )}
        </div>

        <div className="min-w-0">
          <p className="text-[10px] font-medium tracking-[0.1em] text-muted-foreground uppercase">
            {isError
              ? "What went wrong"
              : isWakeEvent
                ? "Sources"
                : "What came back"}
          </p>
          <div className="mt-1.5">
            {isError ? (
              <p className="text-xs leading-relaxed text-destructive/90">
                {errorText}
              </p>
            ) : isWakeEvent ? (
              sources.length ? (
                <div className="flex flex-col gap-1.5">
                  {sources.map((source) => (
                    <SourceLink
                      key={source.url}
                      url={source.url}
                      label={source.label}
                    />
                  ))}
                </div>
              ) : (
                <p className="text-xs text-muted-foreground">
                  No source URL on this event.
                </p>
              )
            ) : isToolEvidence ? (
              <ClaimView
                claim={formatEvidenceClaim(
                  resultPreview ||
                    evidence.summary ||
                    evidence.market_ref ||
                    evidence.entity_ref,
                )}
                mutedEmpty
              />
            ) : (
              <ClaimView
                claim={formatEvidenceClaim(
                  resultPreview ||
                    evidence.summary ||
                    evidence.market_ref ||
                    evidence.entity_ref,
                )}
                mutedEmpty
              />
            )}
          </div>
        </div>
      </div>

      {!isWakeEvent && sources.length ? (
        <div>
          <p className="text-[10px] font-medium tracking-[0.1em] text-muted-foreground uppercase">
            Source
          </p>
          <div className="mt-1.5 flex flex-col gap-1.5">
            {sources.map((source) => (
              <SourceLink
                key={source.url}
                url={source.url}
                label={source.label}
              />
            ))}
          </div>
        </div>
      ) : null}
    </div>
  );
}

function ToolTraceDetail({
  toolCall,
  skipReason,
  auditFailures,
}: {
  toolCall: OrchestratorToolCall;
  skipReason?: string;
  auditFailures?: Record<string, string>;
}) {
  return (
    <ToolCallDetailView
      toolCall={toolCall}
      skipReason={skipReason}
      auditFailures={auditFailures}
    />
  );
}

type TraceRow =
  | { id: string; kind: "evidence"; evidence: EvidenceItem }
  | {
      id: string;
      kind: "tool";
      toolCall: OrchestratorToolCall;
      skipReason?: string;
      auditFailures?: Record<string, string>;
    }
  | {
      id: string;
      kind: "section";
      title: string;
      subtitle: string;
    };

/**
 * Resolve per-tool call times keyed by trace row id.
 * Parallel tools often share the same created_at — show that shared start.
 * Only stagger when created_at is missing (legacy rows).
 */
function resolveToolCalledAtMs(
  rows: TraceRow[],
  startedAt?: string | number | null,
): Map<string, number> {
  const map = new Map<string, number>();
  const toolRows = rows.filter(
    (row): row is Extract<TraceRow, { kind: "tool" }> => row.kind === "tool",
  );
  if (!toolRows.length) return map;

  const stamps = toolRows.map((row) =>
    parseTimestampMs(row.toolCall.created_at),
  );
  const missingCount = stamps.filter((ms) => ms == null).length;

  // Prefer real per-tool stamps (including identical parallel starts).
  if (missingCount === 0) {
    toolRows.forEach((row, index) => {
      map.set(row.id, stamps[index]!);
    });
    return map;
  }

  // Legacy: fill missing created_at from startedAt + offsets; keep known stamps.
  const base = parseTimestampMs(startedAt);
  let offset = 0;
  toolRows.forEach((row, index) => {
    const ms = stamps[index];
    if (ms != null) {
      map.set(row.id, ms);
      return;
    }
    if (base != null) {
      map.set(row.id, base + offset);
      offset += toolCallDurationMs(row.toolCall) ?? 0;
    }
  });
  return map;
}

function stableArgs(value: unknown): string {
  if (Array.isArray(value)) return `[${value.map(stableArgs).join(",")}]`;
  if (value && typeof value === "object") {
    return `{${Object.entries(value as Record<string, unknown>)
      .sort(([a], [b]) => a.localeCompare(b))
      .map(([key, item]) => `${key}:${stableArgs(item)}`)
      .join(",")}}`;
  }
  return JSON.stringify(value);
}

function toolCallKey(tool: string, arguments_: unknown): string {
  return `${tool}:${stableArgs(arguments_ || {})}`;
}

function isWakeEvidence(item: EvidenceItem): boolean {
  return (
    evidenceEventType(item).key === "event" ||
    String(item.tool_name || "").trim() === "_wake"
  );
}

function buildTraceRows(
  evidence: EvidenceItem[],
  toolCalls: OrchestratorToolCall[] | undefined,
  audit?: ResearchAudit,
): TraceRow[] {
  const eventRows = evidence.filter(isWakeEvidence);
  const finalRows = evidence.filter(
    (item) => !isWakeEvidence(item) && !item.tool_name,
  );
  const pool = [...(toolCalls || [])];
  const rows: TraceRow[] = eventRows.map((item, index) => ({
    id: item.evidence_id || `evidence-event-${index}`,
    kind: "evidence",
    evidence: item,
  }));

  let rowIndex = 0;
  for (const round of audit?.rounds || []) {
    for (const planned of round.calls || []) {
      const tool = String(planned.tool || "").trim();
      if (!tool) continue;
      const key = toolCallKey(tool, planned.arguments);
      const callIndex = pool.findIndex(
        (call) =>
          toolCallKey(String(call.tool_name || "").trim(), call.arguments) === key,
      );
      if (callIndex < 0) continue;
      const [toolCall] = pool.splice(callIndex, 1);
      const skipped = (round.skipped_calls || []).find(
        (item) => toolCallKey(String(item.tool || "").trim(), item.arguments) === key,
      );
      rows.push({
        id: toolCall.tool_call_id || `tool-audit-${rowIndex++}`,
        kind: "tool",
        toolCall,
        skipReason: skipped?.reason,
        auditFailures: round.failures,
      });
    }
  }

  for (const toolCall of pool) {
    rows.push({
      id: toolCall.tool_call_id || `tool-unmatched-${rowIndex++}`,
      kind: "tool",
      toolCall,
    });
  }
  if (finalRows.length) {
    rows.push({
      id: "section-reasoning",
      kind: "section",
      title: "Reasoning",
      subtitle: "Synthesis after tool results",
    });
  }
  for (const [index, item] of finalRows.entries()) {
    rows.push({
      id: item.evidence_id || `evidence-final-${index}`,
      kind: "evidence",
      evidence: item,
    });
  }
  return rows;
}

/**
 * Trigger-style traces table for orchestrator evidence steps.
 * Trader-facing: no trace IDs or raw JSON — plain labels and readable results.
 */
export function EvidenceTraceTable({
  evidence,
  toolCalls,
  className,
  supportingCount = 0,
  contradictingCount = 0,
  startedAt,
  completedAt,
  eventDetails,
  researchAudit,
  prepend,
  emptyHint,
  sandboxUsage,
}: EvidenceTraceTableProps) {
  const [openId, setOpenId] = useState<string | null>(null);
  const rows = useMemo(
    () => buildTraceRows(evidence, toolCalls, researchAudit),
    [evidence, toolCalls, researchAudit],
  );
  const totalMs = useMemo(
    () => totalTraceDurationMs(toolCalls, startedAt, completedAt),
    [toolCalls, startedAt, completedAt],
  );
  const calledAtByTool = useMemo(
    () => resolveToolCalledAtMs(rows, startedAt),
    [rows, startedAt],
  );

  const toolCallCount = rows.filter((row) => row.kind === "tool").length;
  const reasoningCount = rows.filter(
    (row) =>
      row.kind === "evidence" && isReasoningEvidence(row.evidence),
  ).length;
  const interactiveCount = rows.filter((row) => row.kind !== "section").length;
  const subtitleParts = [
    `${interactiveCount} step${interactiveCount === 1 ? "" : "s"} in this run`,
  ];
  if (!toolCallCount) subtitleParts.push("no tool calls");
  else {
    subtitleParts.push(
      `${toolCallCount} tool call${toolCallCount === 1 ? "" : "s"}`,
    );
  }
  if (reasoningCount) {
    subtitleParts.push(
      `${reasoningCount} reasoning finding${reasoningCount === 1 ? "" : "s"}`,
    );
  }
  if (supportingCount || contradictingCount) {
    subtitleParts.push(
      `${supportingCount} trade-relevant supporting · ${contradictingCount} contradicting`,
    );
  }

  return (
    <section className={cn("min-w-0", className)}>
      <div className="mb-3 flex items-start justify-between gap-4">
        <div className="min-w-0">
          <h3 className="text-base font-semibold tracking-tight text-foreground">
            Trace
          </h3>
          <p className="mt-1 text-[12px] leading-relaxed text-muted-foreground">
            {subtitleParts.join(", ")}. Expand a row for what was checked.
          </p>
        </div>
        <TraceHeaderStats totalMs={totalMs} usage={sandboxUsage} />
      </div>

      {prepend ? <div className="mb-4 min-w-0">{prepend}</div> : null}

      <div className="trace-table-shell overflow-x-auto rounded-lg border border-border bg-white">
        <table className="w-full min-w-[520px] border-collapse bg-white text-sm">
          <thead className="bg-white">
            <tr className="border-b border-border/40">
              <th className="w-8 px-2 py-2.5" aria-hidden="true" />
              <th className="px-3 py-2.5 text-left font-mono text-[11px] font-normal tracking-wide text-muted-foreground">
                Step
              </th>
              <th className="px-3 py-2.5 text-left font-mono text-[11px] font-normal tracking-wide text-muted-foreground">
                Duration
              </th>
              <th className="px-3 py-2.5 text-left font-mono text-[11px] font-normal tracking-wide text-muted-foreground">
                CP
              </th>
              <th className="px-3 py-2.5 text-left font-mono text-[11px] font-normal tracking-wide text-muted-foreground">
                Called
              </th>
            </tr>
          </thead>
          <tbody>
            {!rows.length ? (
              <tr>
                <td colSpan={5} className="px-4 py-14 text-center">
                  <div className="inline-flex flex-col items-center gap-2 text-muted-foreground">
                    <Ban className="size-5 opacity-60" aria-hidden="true" />
                    <p className="text-sm">
                      {emptyHint ||
                        (prepend
                          ? "No tool lookups this run — only the stages above ran."
                          : "No research steps recorded for this run")}
                    </p>
                  </div>
                </td>
              </tr>
            ) : (
              rows.map((row) => {
                if (row.kind === "section") {
                  return (
                    <tr
                      key={row.id}
                      className="border-b border-border/40 bg-white"
                    >
                      <td colSpan={5} className="px-3 py-2.5">
                        <p className="text-[11px] font-medium tracking-[0.12em] text-[var(--amber)] uppercase">
                          {row.title}
                        </p>
                        <p className="mt-0.5 text-[11px] text-muted-foreground">
                          {row.subtitle}
                        </p>
                      </td>
                    </tr>
                  );
                }

                const open = openId === row.id;
                const isTool = row.kind === "tool";
                const item = isTool ? null : row.evidence;
                const toolCall = isTool ? row.toolCall : null;
                const skipReason = row.kind === "tool" ? row.skipReason : undefined;
                const isWakeEvent = Boolean(
                  item && evidenceEventType(item).key === "event",
                );
                const wakeSources =
                  item && isWakeEvent
                    ? evidenceSourceLinks(item, eventDetails)
                    : [];
                const label = isTool
                  ? toolLabel(String(toolCall?.tool_name || ""))
                  : evidenceStepLabel(item!);

                return (
                  <Fragment key={row.id}>
                    <tr
                      className={cn(
                        "cursor-pointer border-b border-border/40 bg-white transition-colors hover:bg-black/[0.025]",
                        open && "bg-white",
                      )}
                      onClick={() =>
                        setOpenId((prev) => (prev === row.id ? null : row.id))
                      }
                    >
                      <td className="px-2 py-3 align-middle">
                        <ChevronRight
                          className={cn(
                            "size-3.5 text-muted-foreground transition-transform",
                            open && "rotate-90",
                          )}
                        />
                      </td>
                      <td className="px-3 py-3">
                        <p className="text-[13px] font-medium text-foreground/90">
                          {label}
                        </p>
                        {open && wakeSources.length ? (
                          <SourceChips sources={wakeSources} />
                        ) : null}
                      </td>
                      <td className="whitespace-nowrap px-3 py-3 font-mono text-[12px] tabular-nums text-muted-foreground">
                        {isTool ? (
                          <span className="text-foreground/75">
                            {formatLatency(toolCallDurationMs(toolCall))}
                          </span>
                        ) : null}
                      </td>
                      <td className="whitespace-nowrap px-3 py-3 font-mono text-[12px] tabular-nums text-muted-foreground">
                        {isTool
                          ? toolCallCp(toolCall)
                          : isWakeEvent
                            ? formatCp(eventDetails?.cp_millicp)
                            : null}
                      </td>
                      <td className="whitespace-nowrap px-3 py-3 font-mono text-[12px] tabular-nums text-muted-foreground">
                        {isTool
                          ? formatCallClock(
                              calledAtByTool.get(row.id) ??
                                toolCall?.created_at,
                            ) || "—"
                          : null}
                      </td>
                    </tr>
                    {open ? (
                      <tr className="border-b border-border/40 bg-white">
                        <td colSpan={5} className="px-4 py-3 pl-10">
                          {isTool ? (
                            <ToolTraceDetail
                              toolCall={toolCall!}
                              skipReason={skipReason}
                              auditFailures={
                                row.kind === "tool" ? row.auditFailures : undefined
                              }
                            />
                          ) : (
                            <TraceDetail
                              evidence={item!}
                              toolCall={null}
                              eventDetails={eventDetails}
                            />
                          )}
                        </td>
                      </tr>
                    ) : null}
                  </Fragment>
                );
              })
            )}
          </tbody>
        </table>
      </div>
    </section>
  );
}
