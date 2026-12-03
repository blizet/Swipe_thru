"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import dynamic from "next/dynamic";
import {
  ArrowUpRight,
  Compass,
  Maximize2,
  Minimize2,
  Pencil,
  TrendingUp,
} from "lucide-react";
import {
  peekAgent,
  peekAgentOpenMarkets,
  peekAgentState,
  readAgent,
  readAgentOpenMarkets,
  readAgentState,
  writeAgentOpenMarkets,
} from "@/lib/agents/agentsCache";
import {
  positionPayout,
  positionTag,
  positionTagLabel,
  sidePrice,
} from "@/lib/agents/positionStatus";
import { formatUsd } from "@/lib/format";
import { AgentPerformanceView } from "@/components/desktop/agents/AgentPerformanceView";
import { marketMarkPrice } from "@/components/desktop/agents/LiveMarketMeta";
import {
  exitThreshold,
  ExitSummary,
  PositionOverview,
} from "@/components/desktop/agents/PositionProgressChart";
import { PositionReasoning } from "@/components/desktop/agents/PositionReasoning";
import { LazyMarketDetailModal as MarketDetailModal } from "@/components/market/LazyMarketDetailModal";
import type { MarketCard } from "@/components/chat/ChatMessage";
import {
  closeAgentPosition,
  fetchAgentOpenMarkets,
  fetchAgentState,
} from "@/lib/api";
import { subscribeAgentEvents } from "@/lib/agents/agentEventsStream";
import { invalidateAgentRun, loadAgentRun } from "@/lib/agents/runCache";
import type {
  Agent,
  AgentBankroll,
  ClosedTrade,
  EvidenceItem,
  ExploredMarket,
  MemorySearch,
  OpenMarket,
  OpenMarketsByAgent,
  OrchestratorState,
  OrchestratorRun,
  OrchestratorToolCall,
  PaperPosition,
  PositionStatistics,
  RejectedMarket,
  Simulation,
  ThesisRevision,
} from "@/lib/types";
import {
  DecisionCard,
  DecisionMetrics,
  EvidenceTraceTable,
  TraceHeaderStats,
  resolveDecisionMetrics,
  StageReasoningPanel,
  TwoSidedFormulaPanel,
} from "@/components/reasoning";
import {
  evidencePolarityCounts,
  extractSourceUrl,
  sourceHostLabel,
} from "@/lib/agents/evidenceFormat";
import { ScrollArea } from "@/components/ui/scroll-area";
import { cn } from "@/lib/utils";
import { capitalLimitUsd } from "@/lib/agents/capital";
import { polymarketMarketUrl } from "@/lib/markets/polymarketUrl";

const AgentEditPanel = dynamic(
  () => import("@/components/desktop/agents/AgentEditPanel").then((module) => module.AgentEditPanel),
  { ssr: false, loading: () => <p className="p-8 text-sm text-muted-foreground" role="status">Opening agent editor…</p> },
);

const REJECT_ACTIONS = new Set(["ignore_event", "avoid_market"]);
const ENTER_ACTIONS = new Set(["enter_position"]);
/** A close is neither an entry nor a rejection; without this it matched no
 *  filter and disappeared from every tab. */
const EXIT_ACTIONS = new Set(["exit_position", "reduce_position"]);

/** A reserved book-worker wake. Its reasoning belongs to the position it
 *  reviewed (Open / Closed, as a linked version), never to the Skipped list. */
function isBookRun(row: Pick<RejectedMarket, "event_id">): boolean {
  return String(row.event_id || "").trim().endsWith(":book");
}

function humanizeRejectReason(raw: string): string {
  const text = String(raw || "").trim();
  if (!text) return "";
  const lower = text.toLowerCase();
  if (
    lower.includes("evidence too weak") ||
    lower.includes("signal too weak")
  ) {
    return "Signal looked too weak to trade.";
  }
  if (
    lower.includes("thresholds not met") ||
    lower.includes("threshold") ||
    lower.includes("below min") ||
    lower.includes("below threshold")
  ) {
    return "Entry rules were not met yet.";
  }
  if (lower.includes("missing_market_snapshot")) {
    return "A current market price was unavailable.";
  }
  if (lower.includes("shadow_mode_would_enter")) {
    return "Paper entry (legacy shadow gate — position was not opened).";
  }
  return text;
}

function marketUrlOf(row: {
  market_url?: string | null;
  url?: string | null;
  link?: string | null;
  slug?: string | null;
  market_slug?: string | null;
  event_slug?: string | null;
  eventSlug?: string | null;
  condition_id?: string | null;
  conditionId?: string | null;
  title?: string | null;
  question?: string | null;
  market_ref?: string | null;
}): string | null {
  const direct = String(row.market_url || row.url || row.link || "").trim();
  // No title-only Polymarket search links — news headlines are not markets.
  return (
    polymarketMarketUrl({
      url: direct.toLowerCase().includes("polymarket.com") ? direct : "",
      slug: row.slug || row.market_slug,
      eventSlug: row.event_slug || row.eventSlug,
      conditionId: row.condition_id || row.conditionId,
    }) || null
  );
}

function MarketTitleLink({
  title,
  href,
  className,
}: {
  title: string;
  href: string | null;
  className?: string;
}) {
  if (!href) {
    return <span className={className}>{title}</span>;
  }
  return (
    <span className={cn("inline-flex w-full items-center gap-2", className)}>
      <span className="min-w-0 flex-1 text-balance">{title}</span>
      <a
        href={href}
        target="_blank"
        rel="noopener noreferrer"
        aria-label="Open market on Polymarket"
        title="Open on Polymarket"
        className="inline-flex size-6 shrink-0 items-center justify-center text-[var(--amber)] opacity-85 transition-opacity hover:opacity-100"
        onClick={(e) => e.stopPropagation()}
      >
        <svg
          viewBox="0 0 24 24"
          width="16"
          height="16"
          fill="none"
          stroke="currentColor"
          strokeWidth="2"
          strokeLinecap="round"
          strokeLinejoin="round"
          aria-hidden="true"
        >
          <path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6" />
          <polyline points="15 3 21 3 21 9" />
          <line x1="10" y1="14" x2="21" y2="3" />
        </svg>
      </a>
    </span>
  );
}

function toMarketCard(
  conditionId: string,
  title: string,
  slug: string,
  url: string,
): MarketCard {
  return {
    condition_id: conditionId,
    conditionId,
    question: title || undefined,
    title: title || undefined,
    slug: slug || undefined,
    url: url || undefined,
  };
}

function asRecord(value: unknown): Record<string, unknown> | null {
  return value && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

function mapRunEvidence(
  evidence: OrchestratorRun["evidence"] | undefined,
): EvidenceItem[] {
  if (!Array.isArray(evidence)) return [];
  const out: EvidenceItem[] = [];
  for (const raw of evidence) {
    const item = asRecord(raw);
    if (!item) continue;
    const summary = String(item.summary || "").trim();
    if (!summary) continue;
    const reliabilityRaw = item.reliability;
    const reliability =
      reliabilityRaw == null || reliabilityRaw === ""
        ? undefined
        : Number(reliabilityRaw);
    out.push({
      evidence_id: String(item.evidence_id || "").trim() || undefined,
      run_id: String(item.run_id || "").trim() || undefined,
      event_id: String(item.event_id || "").trim() || undefined,
      polarity: String(item.polarity || "").trim() || undefined,
      source: String(item.source || "").trim() || undefined,
      tool_name: String(item.tool_name || "").trim() || undefined,
      summary,
      market_ref: String(item.market_ref || "").trim() || undefined,
      entity_ref: String(item.entity_ref || "").trim() || undefined,
      reliability: Number.isFinite(reliability) ? reliability : undefined,
      payload: asRecord(item.payload) || undefined,
      observed_at: String(item.observed_at || "").trim() || undefined,
      created_at: String(item.created_at || "").trim() || undefined,
    });
  }
  return out;
}

function mapRunToolCalls(
  toolCalls: OrchestratorRun["tool_calls"] | undefined,
): OrchestratorToolCall[] {
  if (!Array.isArray(toolCalls)) return [];
  const out: OrchestratorToolCall[] = [];
  for (const raw of toolCalls) {
    const item = asRecord(raw);
    if (!item) continue;
    const toolName = String(item.tool_name || "").trim();
    if (!toolName) continue;
    // Prefer latency_ms; fall back to duration aliases seen in older trails.
    const latencyRaw =
      item.latency_ms ??
      item.duration_ms ??
      item._latency_ms ??
      item.elapsed_ms;
    const latency =
      latencyRaw == null || latencyRaw === "" ? null : Number(latencyRaw);
    out.push({
      tool_call_id: String(item.tool_call_id || "").trim() || undefined,
      tool_name: toolName,
      capability: String(item.capability || "").trim() || undefined,
      arguments: asRecord(item.arguments) || undefined,
      success: Boolean(item.success),
      error: String(item.error || "").trim() || undefined,
      latency_ms: Number.isFinite(latency) ? latency : null,
      result_preview: previewText(item.result_preview),
      // Memory tools: the Zep query and hits, rendered like Brainstorm's panel.
      memory_search:
        (asRecord(item.memory_search) as MemorySearch | null) || undefined,
      resource_usage:
        (asRecord(item.resource_usage) as OrchestratorToolCall["resource_usage"]) ||
        undefined,
      created_at: String(item.created_at || "").trim() || undefined,
    });
  }
  return out;
}

function mapAlignedMarkets(raw: unknown): ExploredMarket[] {
  if (!Array.isArray(raw)) return [];
  const out: ExploredMarket[] = [];
  const seen = new Set<string>();
  for (const item of raw) {
    const row = asRecord(item);
    if (!row) continue;
    const title = String(
      row.title || row.question || row.market_ref || "",
    ).trim();
    const conditionId = String(row.condition_id || "")
      .trim()
      .toLowerCase();
    const slug = String(row.slug || "").trim();
    const eventSlug = String(row.event_slug || row.eventSlug || "").trim();
    // Polymarket identity only — drop news/title-only rows.
    if (!conditionId && !slug && !eventSlug) continue;
    const key = conditionId || slug || eventSlug;
    if (!key || seen.has(key)) continue;
    seen.add(key);
    const rawUrl =
      row.market_url == null || row.market_url === ""
        ? null
        : String(row.market_url);
    const mapped: ExploredMarket = {
      title: title || conditionId || slug || "Market",
      question: title,
      market_ref: title,
      condition_id: conditionId,
      slug,
      event_slug: eventSlug,
      market_url:
        rawUrl && rawUrl.toLowerCase().includes("polymarket.com")
          ? rawUrl
          : null,
      platform: "Polymarket",
    };
    if (!mapped.market_url) {
      mapped.market_url = marketUrlOf(mapped);
    }
    out.push(mapped);
  }
  return out;
}

function alignedMarketsFromRun(run: OrchestratorRun): ExploredMarket[] {
  const snapshot = asRecord(run.context_snapshot);
  const fromSnapshot = mapAlignedMarkets(snapshot?.aligned_markets);
  const marketRef = String(run.market_ref || "").trim();
  const conditionId = String(run.condition_id || "")
    .trim()
    .toLowerCase();
  const slug = String(run.slug || "").trim();
  const eventSlug = String(run.event_slug || "").trim();
  // Only inject the run's market when it has Polymarket identity.
  if (!marketRef || (!conditionId && !slug && !eventSlug)) return fromSnapshot;
  const key = conditionId || slug || eventSlug;
  if (
    fromSnapshot.some((m) => {
      const mk =
        String(m.condition_id || "").toLowerCase() ||
        String(m.slug || "") ||
        String(m.event_slug || "");
      return mk === key;
    })
  ) {
    return fromSnapshot;
  }
  const rawUrl = run.market_url ?? null;
  const marketUrl =
    rawUrl && String(rawUrl).toLowerCase().includes("polymarket.com")
      ? String(rawUrl)
      : marketUrlOf({
          title: marketRef,
          condition_id: conditionId,
          slug,
          event_slug: eventSlug,
        });
  return [
    {
      title: marketRef,
      question: marketRef,
      market_ref: marketRef,
      condition_id: conditionId,
      slug,
      event_slug: eventSlug,
      market_url: marketUrl,
      platform: "Polymarket",
    },
    ...fromSnapshot,
  ];
}

/** Drop wake boilerplate like `Trigger 'foo' triggered: …` from display titles. */
function cleanEventTitle(raw: string): string {
  const text = String(raw || "").trim();
  if (!text) return "";
  const stripped = text
    .replace(/^Trigger\s+['"][^'"]+['"]\s+triggered:\s*/i, "")
    .replace(/^Trigger\s+['"][^'"]+['"]\s+triggered\s*$/i, "")
    .trim();
  return stripped || text;
}

function eventTitleOf(
  row: Pick<
    RejectedMarket,
    "event_id" | "event_details" | "title" | "market_ref"
  >,
): string {
  const details = row.event_details || {};
  // Only use event copy after control-plane English formatting.
  if (details.formatted === true) {
    const fromEvent = cleanEventTitle(
      String(
        details.headline || details.summary || details.heading || "",
      ).trim(),
    );
    if (fromEvent) return fromEvent;
  }
  const marketRef = String(row.market_ref || "").trim();
  if (marketRef) return marketRef;
  const eventId = String(row.event_id || "").trim();
  if (eventId) return `Event ${eventId}`;
  return "Skipped event";
}

function runToEventRow(
  run: OrchestratorRun,
  opts: { mode: "rejected" | "entered" },
): RejectedMarket {
  const mode = opts.mode;
  const action = String(run.final_action || run.action || "")
    .trim()
    .toLowerCase();
  const status = String(run.status || "")
    .trim()
    .toLowerCase();
  const outcome = run.execution_outcome;
  const executionRejected = outcome?.status === "rejected";
  const executionError = executionRejected ? outcome?.error : undefined;
  const partialError = outcome?.status === "partially_rejected" ? outcome?.error : undefined;
  const baseReason = executionError
    ? `Execution rejected: ${executionError}`
    : run.reasoning_summary || run.error || "";
  const rawReason = String(
    partialError ? `${baseReason} (partly executed: ${partialError})` : baseReason,
  ).trim();
  const reason =
    mode === "rejected" ? humanizeRejectReason(rawReason) : rawReason;
  const marketRef = String(run.market_ref || "").trim();
  const eventId = String(run.event_id || "").trim();
  const details = run.event_details || {};
  const eventTitle =
    details.formatted === true
      ? cleanEventTitle(
          String(
            details.headline || details.summary || details.heading || "",
          ).trim(),
        )
      : "";
  return {
    run_id: run.run_id,
    event_id: eventId,
    action: action || (mode === "entered" ? "enter_position" : "ignore_event"),
    status: executionRejected ? "execution_rejected" : status || (mode === "entered" ? "completed" : "ignored"),
    kind: run.kind,
    source: run.source,
    condition_id: String(run.condition_id || "")
      .trim()
      .toLowerCase(),
    market_id: String(run.market_id || "").trim(),
    title:
      eventTitle ||
      marketRef ||
      (eventId
        ? `Event ${eventId}`
        : mode === "entered"
          ? "Open event"
          : "Skipped event"),
    market_ref: marketRef,
    slug: run.slug,
    market_url: run.market_url ?? null,
    aligned_markets: alignedMarketsFromRun(run),
    platform: "Polymarket",
    rejected_at: run.created_at || run.completed_at || run.utc_now,
    started_at: run.created_at || run.utc_now,
    completed_at: run.completed_at ?? null,
    rejection_reason: rawReason || reason,
    error: String(run.error || "").trim(),
    thesis_snapshot: String(run.thesis_snapshot || "").trim(),
    trigger_id: run.trigger_id,
    estimated_prob: run.estimated_prob,
    market_implied_prob: run.market_implied_prob,
    edge: run.edge,
    confidence: run.confidence,
    expected_value: run.expected_value,
    ev_per_dollar: run.ev_per_dollar,
    stake_usd: run.stake_usd,
    conviction_before: run.conviction_before,
    conviction_after: run.conviction_after,
    active_rule_ids: run.active_rule_ids,
    rule_refs: run.rule_refs,
    evidence: mapRunEvidence(run.evidence),
    tool_calls: mapRunToolCalls(run.tool_calls),
    research_audit: run.context_snapshot?.research_audit,
    research_mode:
      String(run.context_snapshot?.research_mode || "").trim() ||
      String(
        run.context_snapshot?.research_audit?.research_mode || "",
      ).trim() ||
      undefined,
    stage_trace: Array.isArray(run.context_snapshot?.stage_trace)
      ? run.context_snapshot?.stage_trace
      : undefined,
    resource_usage: run.resource_usage,
    event_details: run.event_details,
    source_goal: rawReason || reason,
    simulation: {
      status: mode === "entered" ? "open" : "rejected",
      entry_thesis: rawReason || reason,
    },
  };
}

function runsToRejected(runs: OrchestratorRun[] | undefined): RejectedMarket[] {
  const out: RejectedMarket[] = [];
  for (const run of runs || []) {
    const action = String(run.final_action || run.action || "")
      .trim()
      .toLowerCase();
    const status = String(run.status || "")
      .trim()
      .toLowerCase();
    if (!REJECT_ACTIONS.has(action) && status !== "ignored" && run.execution_outcome?.status !== "rejected") continue;
    out.push(runToEventRow(run, { mode: "rejected" }));
  }
  return out;
}

function runsToEntered(runs: OrchestratorRun[] | undefined): RejectedMarket[] {
  const out: RejectedMarket[] = [];
  for (const run of runs || []) {
    const action = String(run.final_action || run.action || "")
      .trim()
      .toLowerCase();
    if (!ENTER_ACTIONS.has(action)) continue;
    if (run.execution_outcome?.status === "rejected") continue;
    out.push(runToEventRow(run, { mode: "entered" }));
  }
  return out;
}

function enrichRejectedFromOpenMarkets(row: RejectedMarket): RejectedMarket {
  return {
    ...row,
    rejection_reason: humanizeRejectReason(
      row.rejection_reason || row.source_goal || "",
    ),
    evidence: mapRunEvidence(row.evidence as OrchestratorRun["evidence"]),
    tool_calls: mapRunToolCalls(row.tool_calls),
    aligned_markets: mapAlignedMarkets(row.aligned_markets),
  };
}

type TradingEventGroup = {
  key: string;
  event_id: string;
  title: string;
  at: RejectedMarket["rejected_at"] | OpenMarket["added_at"];
  /** Primary run used for the decision / evidence trace. */
  primary: RejectedMarket | null;
  markets: ExploredMarket[];
  /** Open positions linked to this event (Open tab only). */
  openMarkets: OpenMarket[];
};

function exploredMarketsFromRuns(runs: RejectedMarket[]): ExploredMarket[] {
  const seen = new Set<string>();
  const out: ExploredMarket[] = [];
  const add = (market: ExploredMarket) => {
    const title = String(
      market.title || market.question || market.market_ref || "",
    ).trim();
    const conditionId = String(market.condition_id || "")
      .trim()
      .toLowerCase();
    const slug = String(market.slug || "").trim();
    const key = conditionId || slug || title.toLowerCase();
    if (!key || seen.has(key)) return;
    seen.add(key);
    out.push({
      ...market,
      title: title || conditionId || slug || "Market",
    });
  };

  for (const run of runs) {
    for (const market of run.aligned_markets || []) add(market);
    const marketRef = String(run.market_ref || "").trim();
    if (marketRef) {
      add({
        title: marketRef,
        question: marketRef,
        market_ref: marketRef,
        condition_id: run.condition_id,
        slug: run.slug,
        market_url: run.market_url,
        platform: run.platform || "Polymarket",
      });
    }
    for (const item of run.evidence || []) {
      const summary = String((item as EvidenceItem).summary || "").trim();
      if (summary.toLowerCase().startsWith("aligned markets:")) {
        const parts = summary.slice(summary.indexOf(":") + 1).split(";");
        for (const part of parts) {
          const title = part.trim();
          if (title) add({ title, market_ref: title });
        }
      }
      const ref = String((item as EvidenceItem).market_ref || "").trim();
      if (ref) add({ title: ref, market_ref: ref });
    }
  }
  return out;
}

function marketMatchesRun(market: OpenMarket, run: RejectedMarket): boolean {
  const cid = String(market.condition_id || "")
    .trim()
    .toLowerCase();
  const runCid = String(run.condition_id || "")
    .trim()
    .toLowerCase();
  if (cid && runCid && cid === runCid) return true;
  const slug = String(market.slug || "")
    .trim()
    .toLowerCase();
  const runSlug = String(run.slug || "")
    .trim()
    .toLowerCase();
  if (slug && runSlug && slug === runSlug) return true;
  const title = String(market.title || market.question || "")
    .trim()
    .toLowerCase();
  const marketRef = String(run.market_ref || "")
    .trim()
    .toLowerCase();
  if (title && marketRef && title === marketRef) return true;
  for (const explored of run.aligned_markets || []) {
    const ecid = String(explored.condition_id || "")
      .trim()
      .toLowerCase();
    if (cid && ecid && cid === ecid) return true;
    const eslug = String(explored.slug || "")
      .trim()
      .toLowerCase();
    if (slug && eslug && slug === eslug) return true;
    const etitle = String(
      explored.title || explored.question || explored.market_ref || "",
    )
      .trim()
      .toLowerCase();
    if (title && etitle && title === etitle) return true;
  }
  return false;
}

function groupRejectedByEvent(rows: RejectedMarket[]): TradingEventGroup[] {
  const sorted = sortRejectedNewestFirst(rows);
  const groups = new Map<string, RejectedMarket[]>();
  for (const row of sorted) {
    const eventId = String(row.event_id || "").trim();
    const runId = String(row.run_id || "").trim();
    const key = eventId
      ? `event:${eventId}`
      : runId
        ? `run:${runId}`
        : `solo:${groups.size}`;
    const list = groups.get(key);
    if (list) list.push(row);
    else groups.set(key, [row]);
  }
  const out: TradingEventGroup[] = [];
  for (const [key, runs] of groups) {
    const primary = runs[0];
    const markets = exploredMarketsFromRuns(runs);
    out.push({
      key,
      event_id: String(primary.event_id || "").trim(),
      title: eventTitleOf(primary),
      at: primary.rejected_at,
      primary,
      markets,
      openMarkets: [],
    });
  }
  return out;
}

function polarityCounts(evidence: EvidenceItem[] | undefined) {
  return evidencePolarityCounts(evidence);
}

function RejectedRunDetail({
  row,
  hideTriggerEvent,
  hideDecision,
  hideMetrics,
  hideRules,
  hideTrace,
  hideStageReasoning,
  agentObjective,
}: {
  row: RejectedMarket;
  hideTriggerEvent?: boolean;
  /** Position detail renders the decision above the chart instead. */
  hideDecision?: boolean;
  /** Open tab renders DecisionMetrics next to the live report control. */
  hideMetrics?: boolean;
  hideRules?: boolean;
  /** Open tab renders the evidence table after chart. */
  hideTrace?: boolean;
  /** Open tab renders Stage reasoning in OpenRunTrace (below Position vs target). */
  hideStageReasoning?: boolean;
  agentObjective?: string | null;
}) {
  const evidence = (row.evidence || []) as EvidenceItem[];
  const toolCalls = row.tool_calls || [];
  const reason = String(row.rejection_reason || "").trim();
  const audit = row.research_audit;
  const { supporting, contradicting } = polarityCounts(evidence);
  const rules = [
    ...(row.active_rule_ids || []),
    ...(row.rule_refs || []),
  ].filter((id, i, arr) => id && arr.indexOf(id) === i);
  const decisionPayload = {
    action: decisionActionForRun(row.action),
    reasoning_summary: reason || "No reasoning summary recorded for this run.",
    estimated_prob: row.estimated_prob,
    market_implied_prob: row.market_implied_prob,
    edge: row.edge,
    confidence: row.confidence,
    expected_value: row.expected_value,
    ev_per_dollar: row.ev_per_dollar,
    market_url: row.market_url,
    conviction_before: row.conviction_before,
    conviction_after: row.conviction_after,
    market_ref: row.market_ref,
    event_id: row.event_id,
    trigger_id: row.trigger_id,
    run_id: row.run_id,
    created_at:
      typeof row.rejected_at === "string" ? row.rejected_at : undefined,
  };
  const hasTrace =
    evidence.length > 0 ||
    toolCalls.length > 0 ||
    Boolean(audit?.rounds?.length);

  return (
    <>
      {!hideDecision ? (
        <DecisionCard
          className="mt-4"
          decision={decisionPayload}
          supportingCount={supporting}
          contradictingCount={contradicting}
          hideMetrics
        />
      ) : null}

      {!hideDecision && row.error && row.error !== reason ? (
        <p className="mt-3 text-xs leading-relaxed text-destructive/90">
          {row.error}
        </p>
      ) : null}

      {!hideDecision && !hideMetrics ? (
        <DecisionMetrics
          className="mt-4"
          decision={decisionPayload}
          supportingCount={supporting}
          contradictingCount={contradicting}
        />
      ) : null}

      <TwoSidedFormulaPanel
        scoring={audit?.two_sided_scoring}
        candidates={audit?.scored_candidates}
      />

      {!hideTriggerEvent ? (
        <TriggerEventBlock
          row={row}
          className="mt-4 border-t border-border/40 pt-4"
        />
      ) : null}

      {!hideTrace && hasTrace ? (
        <section className="mt-4 border-t border-border/40 pt-4">
          <EvidenceTraceTable
            evidence={evidence}
            toolCalls={toolCalls}
            researchAudit={audit}
            supportingCount={supporting}
            contradictingCount={contradicting}
            startedAt={row.started_at ?? row.rejected_at}
            completedAt={row.completed_at}
            eventDetails={row.event_details}
            sandboxUsage={row.resource_usage}
            prepend={
              !hideStageReasoning ? (
                <StageReasoningPanel
                  stages={row.stage_trace}
                  toolCalls={toolCalls}
                  agentObjective={agentObjective}
                  eventDetails={row.event_details}
                  researchAudit={audit}
                  className="mt-0 border-t-0 pt-0"
                />
              ) : null
            }
          />
        </section>
      ) : !hideStageReasoning ? (
        <StageReasoningPanel
          stages={row.stage_trace}
          toolCalls={toolCalls}
          agentObjective={agentObjective}
          eventDetails={row.event_details}
          researchAudit={audit}
        />
      ) : null}

      {!hideRules && rules.length ? (
        <section className="mt-4 border-t border-border/40 pt-4">
          <p className="text-[10px] font-medium tracking-[0.1em] text-muted-foreground uppercase">
            Rules evaluated
          </p>
          <div className="mt-2 flex flex-wrap gap-1.5">
            {rules.map((id) => (
              <span
                key={id}
                className="rounded-md border border-black/[0.08] px-2 py-0.5 font-mono text-[11px] text-foreground/70"
              >
                {id}
              </span>
            ))}
          </div>
        </section>
      ) : null}
    </>
  );
}

function OpenRunTrace({
  row,
  agentObjective,
}: {
  row: RejectedMarket;
  agentObjective?: string | null;
}) {
  const evidence = (row.evidence || []) as EvidenceItem[];
  const toolCalls = row.tool_calls || [];
  const audit = row.research_audit;
  const { supporting, contradicting } = polarityCounts(evidence);
  const hasTrace =
    evidence.length > 0 ||
    toolCalls.length > 0 ||
    Boolean(audit?.rounds?.length);
  const hasStages = Boolean(row.stage_trace?.length);
  if (!hasTrace && !hasStages) return null;
  const stagePanel = (
    <StageReasoningPanel
      stages={row.stage_trace}
      toolCalls={toolCalls}
      agentObjective={agentObjective}
      eventDetails={row.event_details}
      researchAudit={audit}
      className="mt-0 border-t-0 pt-0"
    />
  );
  return (
    <section className="mt-6 border-t border-border/40 pt-5">
      {hasTrace ? (
        <EvidenceTraceTable
          evidence={evidence}
          toolCalls={toolCalls}
          researchAudit={audit}
          supportingCount={supporting}
          contradictingCount={contradicting}
          startedAt={row.started_at ?? row.rejected_at}
          completedAt={row.completed_at}
          eventDetails={row.event_details}
          sandboxUsage={row.resource_usage}
          prepend={stagePanel}
        />
      ) : (
        <div className="min-w-0">
          <div className="mb-3 flex items-start justify-between gap-4">
            <h3 className="text-base font-semibold tracking-tight text-foreground">
              Trace
            </h3>
            <TraceHeaderStats usage={row.resource_usage} />
          </div>
          {stagePanel}
        </div>
      )}
    </section>
  );
}

// "closed" reuses the whole position path with a different data source —
// a third parallel branch would double this file's largest section.
type SectionId = "open" | "rejected" | "closed";
export type AgentWorkspaceView = "overview" | "markets" | "editor";

type MarketRow = OpenMarket | RejectedMarket;

function isRejectedMarket(row: MarketRow): row is RejectedMarket {
  return (
    Boolean((row as RejectedMarket).run_id) ||
    Boolean((row as RejectedMarket).event_id) ||
    Boolean((row as RejectedMarket).rejection_reason) ||
    String(row.simulation?.status || "").toLowerCase() === "rejected" ||
    (row as RejectedMarket).rejected_at != null
  );
}

type AgentTradingPanelProps = {
  agentId: string;
  agentTriggers?: string[];
  agentMemory?: string[];
  workspaceView: AgentWorkspaceView;
  onWorkspaceViewChange?: (view: AgentWorkspaceView) => void;
  /** Overview/Markets/Editor fills the workspace (chat hidden). */
  panelExpanded?: boolean;
  onTogglePanelExpand?: () => void;
  /** Called after editor saves so the parent can refresh agent chrome. */
  onAgentSaved?: (agent: Agent) => void;
  /** Called after editor deletes the agent. */
  onAgentDeleted?: (agentId: string) => void;
};

/**
 * Whether a position row traded real money. An agent switched from paper to
 * live keeps its paper history, so one market can show a paper close next to
 * a live position; without a label the two read as the same trade. A live row
 * carries its venue order state; a paper row never does.
 */
function positionVenue(row: MarketRow): "live" | "paper" | null {
  if (isRejectedMarket(row)) return null;
  const sim = row.simulation;
  if (!sim) return null;
  return sim.exchange_order_id || sim.live_order_status ? "live" : "paper";
}

function marketKey(row: MarketRow, index: number): string {
  if (isRejectedMarket(row)) {
    const runId = String(row.run_id || "").trim();
    if (runId) return `run:${runId}`;
    const eventId = String(row.event_id || "").trim();
    if (eventId) return `event:${eventId}`;
  }
  // A position row is keyed by the position, not the market: one market holds
  // several positions over time (a paper close, then a live entry, then a
  // manual close). Keyed by condition_id, two closes of one market collided
  // (clicking the second showed the first, duplicate React keys), and an open
  // position's key also selected its market's old close on the Closed tab.
  const positionId = String(row.simulation?.position_id || "").trim();
  if (positionId) return `pos:${positionId}`;
  const cid = String(row.condition_id || "").trim();
  if (cid) return cid;
  const title = String(row.title || row.question || "")
    .trim()
    .toLowerCase();
  if (title) return `title:${title}`;
  return `idx:${index}`;
}

function marketTitle(row: MarketRow): string {
  if (isRejectedMarket(row)) {
    return eventTitleOf(row);
  }
  return String(row.title || row.question || "Untitled market").trim();
}

/** A run's clock may trail the position's by a little; never by more. */
const ENTRY_RUN_SLACK_MS = 60_000;

/**
 * The run that opened this position, or null while it is not loaded.
 *
 * A position names that run (entry_run_id), and only that run is used: one
 * market can hold several positions over time, and the newest run on the
 * market belongs to the newest of them. A row without the id (written before
 * live entries stored it) takes the newest run on its market that started
 * before it was opened.
 */
function findEnteredRunForMarket(
  market: OpenMarket,
  enteredRuns: RejectedMarket[],
  fullRuns: Record<string, RejectedMarket>,
): RejectedMarket | null {
  const entryRunId = String(market.simulation?.entry_run_id || "").trim();
  if (entryRunId) {
    return (
      enteredRuns.find((run) => String(run.run_id || "").trim() === entryRunId) ||
      fullRuns[entryRunId] ||
      null
    );
  }
  const enteredAt = rejectTimestamp(market.simulation?.entry_at);
  for (const run of sortRejectedNewestFirst(enteredRuns)) {
    if (!marketMatchesRun(market, run)) continue;
    const startedAt = rejectTimestamp(run.rejected_at);
    if (!enteredAt || (startedAt && startedAt <= enteredAt + ENTRY_RUN_SLACK_MS)) {
      return run;
    }
  }
  return null;
}

function previewText(value: unknown): string | undefined {
  if (value == null || value === "") return undefined;
  if (typeof value === "string") {
    const text = value.trim();
    return text && text !== "[object Object]" ? text : undefined;
  }
  if (typeof value === "number" || typeof value === "boolean") {
    return String(value);
  }
  try {
    return JSON.stringify(value);
  } catch {
    return undefined;
  }
}

function TriggerEventBlock({
  row,
  className,
}: {
  row: Pick<
    RejectedMarket,
    "event_details" | "title" | "market_ref" | "event_id"
  >;
  className?: string;
}) {
  const details = row.event_details || {};
  const eventSummary = cleanEventTitle(String(details.summary || "").trim());
  const eventHeadline = cleanEventTitle(
    String(details.headline || details.heading || "").trim(),
  );
  const sourceUrl = extractSourceUrl(details);
  if (!eventHeadline && !eventSummary && !sourceUrl) return null;
  const headingTitle = eventTitleOf(row);
  return (
    <section className={cn("mt-3", className)}>
      {sourceUrl ? (
        <a
          href={sourceUrl}
          target="_blank"
          rel="noopener noreferrer"
          className="group inline-flex max-w-full items-center gap-1.5 text-[12px] text-[var(--amber)] transition-colors hover:text-[var(--amber)]"
        >
          <span className="text-[10px] font-semibold tracking-[0.08em] text-[var(--ink-heading)] uppercase">
            Source
          </span>
          <span className="min-w-0 truncate underline-offset-2 group-hover:underline">
            {sourceHostLabel(sourceUrl)}
          </span>
          <ArrowUpRight className="size-3 shrink-0 text-[var(--amber)]" />
        </a>
      ) : null}
      {eventHeadline && eventHeadline !== headingTitle ? (
        <p
          className={cn(
            "text-sm font-medium text-foreground/90",
            sourceUrl && "mt-1.5",
          )}
        >
          {eventHeadline}
        </p>
      ) : null}
      {eventSummary ? (
        <p
          className={cn(
            "text-sm leading-relaxed text-foreground/80",
            (sourceUrl || (eventHeadline && eventHeadline !== headingTitle)) &&
              "mt-1.5",
          )}
        >
          {eventSummary}
        </p>
      ) : null}
    </section>
  );
}

function decisionActionForRun(action?: string): string {
  const key = String(action || "")
    .trim()
    .toLowerCase();
  if (key === "enter_position") return "enter";
  if (EXIT_ACTIONS.has(key)) return "exit";
  if (REJECT_ACTIONS.has(key) || key === "ignored") return "blocked";
  return key || "blocked";
}

function rejectTimestamp(ts: unknown): number {
  if (ts == null || ts === "") return 0;
  if (typeof ts === "string" && Number.isNaN(Number(ts))) {
    const ms = Date.parse(ts);
    return Number.isFinite(ms) ? ms : 0;
  }
  const n = Number(ts);
  if (!Number.isFinite(n) || n <= 0) return 0;
  return n < 1e12 ? n * 1000 : n;
}

function formatWhenShort(ts: unknown): string {
  const ms = rejectTimestamp(ts);
  if (!ms) return "—";
  const d = new Date(ms);
  // Always include date + time (e.g. "3 Aug, 20:30") — same for Open and Skipped.
  const day = d.getDate();
  const month = d.toLocaleString(undefined, { month: "short" });
  const time = d.toLocaleTimeString(undefined, {
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });
  return `${day} ${month}, ${time}`;
}

/** Open time for a position: prefer simulation.entry_at (DB), ignore added_at=0. */
function marketOpenedAt(row: OpenMarket | RejectedMarket): unknown {
  const simEntry =
    "simulation" in row ? (row as OpenMarket).simulation?.entry_at : undefined;
  const added = "added_at" in row ? (row as OpenMarket).added_at : undefined;
  const lastChecked =
    "last_checked_at" in row ? (row as OpenMarket).last_checked_at : undefined;
  const rejected =
    "rejected_at" in row ? (row as RejectedMarket).rejected_at : undefined;
  for (const candidate of [simEntry, added, lastChecked, rejected]) {
    if (rejectTimestamp(candidate)) return candidate;
  }
  return null;
}

function sortRejectedNewestFirst(rows: RejectedMarket[]): RejectedMarket[] {
  return [...rows].sort(
    (a, b) => rejectTimestamp(b.rejected_at) - rejectTimestamp(a.rejected_at),
  );
}

/**
 * Derive a bankroll from whatever the state endpoint gave us.
 *
 * The IndexedDB cache holds OrchestratorState for 24h, so for a day after this
 * ships a warm paint will hand us a state object with no `bankroll` key. Rather
 * than version-bump the cache and throw away every user's warm data, synthesize
 * it from the fields that were always there.
 */
function deriveBankroll(
  state: OrchestratorState | null | undefined,
  agent: Agent | null | undefined,
): AgentBankroll | null {
  if (state?.bankroll) return state.bankroll;
  if (!state) return null;
  const starting =
    state.agent?.scoring_policy?.starting_capital_usd ??
    agent?.scoring_policy?.starting_capital_usd ??
    10_000;
  const realized = state.statistics?.realized_pnl_usd ?? 0;
  const unrealized = state.statistics?.unrealized_pnl_usd ?? 0;
  const deployed = (state.positions?.open || []).reduce(
    (sum, p) => sum + (p.simulation?.stake_usd ?? 0),
    0,
  );
  const limit = capitalLimitUsd(starting, realized);
  return {
    starting_capital_usd: starting,
    realized_pnl_usd: realized,
    unrealized_pnl_usd: unrealized,
    deployed_capital_usd: deployed,
    free_cash_usd: Math.max(0, limit - deployed),
    total_equity_usd: limit,
  };
}

function paperPositionToOpenMarket(row: PaperPosition): OpenMarket {
  return {
    condition_id: row.condition_id,
    title: row.title,
    slug: row.slug,
    market_url: row.market_url ?? null,
    platform: row.platform,
    last_price: row.last_price == null ? undefined : Number(row.last_price),
    last_checked_at:
      row.last_checked_at == null ? undefined : Number(row.last_checked_at),
    added_at: row.added_at,
    source_goal: row.source_goal,
    simulation: row.simulation as Simulation | undefined,
  };
}

/** Open tab rows from agent-state positions (same shape as open-markets API). */
function positionsToOpenMarkets(
  positions: OrchestratorState["positions"] | undefined,
): OpenMarket[] {
  const open = positions?.open;
  if (!Array.isArray(open) || !open.length) return [];
  return open.map(paperPositionToOpenMarket);
}

function mergeOpenMarkets(
  fromPayload: OpenMarket[],
  fromPositions: OpenMarket[],
): OpenMarket[] {
  if (!fromPayload.length) return fromPositions;
  if (!fromPositions.length) return fromPayload;
  const seen = new Set<string>();
  const out: OpenMarket[] = [];
  for (const row of fromPayload) {
    const key = String(row.condition_id || row.title || "")
      .trim()
      .toLowerCase();
    if (key) seen.add(key);
    out.push(row);
  }
  for (const row of fromPositions) {
    const key = String(row.condition_id || row.title || "")
      .trim()
      .toLowerCase();
    if (key && seen.has(key)) continue;
    if (key) seen.add(key);
    out.push(row);
  }
  return out;
}

function rejectedMarketKey(row: RejectedMarket): string {
  return String(
    row.run_id || row.event_id || row.condition_id || row.title || "",
  )
    .trim()
    .toLowerCase();
}

/**
 * `state.runs` is capped to the agent's most recent N runs of any action
 * (entered/executed/etc, not just skipped), so it can under-represent the
 * skip list once an agent has more than N total runs. `payload.rejected_markets`
 * is the dedicated, uncapped source. Union both instead of letting a
 * non-empty-but-partial `fromRuns` list shadow the complete one.
 */
function mergeRejectedMarkets(
  fromRuns: RejectedMarket[],
  fromPayload: RejectedMarket[],
): RejectedMarket[] {
  const seen = new Set<string>();
  const out: RejectedMarket[] = [];
  for (const row of fromRuns) {
    const key = rejectedMarketKey(row);
    if (key) seen.add(key);
    out.push(row);
  }
  for (const row of fromPayload) {
    const key = rejectedMarketKey(row);
    if (key && seen.has(key)) continue;
    if (key) seen.add(key);
    out.push(row);
  }
  return out;
}

function resolveTradingMarkets(
  payload: OpenMarketsByAgent | null | undefined,
  state: OrchestratorState | null | undefined,
): {
  markets: OpenMarket[];
  rejected: RejectedMarket[];
  entered: RejectedMarket[];
} {
  const fromPayload = Array.isArray(payload?.markets) ? payload.markets : [];
  const fromPositions = positionsToOpenMarkets(state?.positions);
  const markets = mergeOpenMarkets(fromPayload, fromPositions);

  const fromRuns = runsToRejected(state?.runs);
  const fromPayloadRejected = (payload?.rejected_markets || []).map(
    enrichRejectedFromOpenMarkets,
  );
  const rejected = mergeRejectedMarkets(fromRuns, fromPayloadRejected);
  const entered = runsToEntered(state?.runs);

  return { markets, rejected, entered };
}

function applyOpenMarketsCache(
  payload: OpenMarketsByAgent | null | undefined,
  state: OrchestratorState | null | undefined,
  setters: {
    setMarkets: (rows: OpenMarket[]) => void;
    setRejectedMarkets: (rows: RejectedMarket[]) => void;
    setEnteredRuns: (rows: RejectedMarket[]) => void;
  },
) {
  const { markets, rejected, entered } = resolveTradingMarkets(payload, state);
  if (payload || state) {
    setters.setMarkets(markets);
    setters.setRejectedMarkets(rejected);
    setters.setEnteredRuns(entered);
  }
}

function persistTradingMarketsCache(
  agentId: string,
  payload: OpenMarketsByAgent | null | undefined,
  state: OrchestratorState | null | undefined,
) {
  const { markets, rejected } = resolveTradingMarkets(payload, state);
  if (!markets.length && !rejected.length && !payload) return;
  void writeAgentOpenMarkets(
    agentId,
    {
      agent: payload?.agent || { agent_id: agentId },
      markets,
      closed_trades: Array.isArray(payload?.closed_trades)
        ? payload.closed_trades
        : Array.isArray(state?.positions?.closed)
          ? state.positions.closed.map(paperPositionToOpenMarket)
          : [],
      rejected_markets: rejected,
    },
    { merge: true },
  );
}

export function AgentTradingPanel({
  agentId,
  agentTriggers,
  agentMemory,
  workspaceView,
  onWorkspaceViewChange,
  panelExpanded = false,
  onTogglePanelExpand,
  onAgentSaved,
  onAgentDeleted,
}: AgentTradingPanelProps) {
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [markets, setMarkets] = useState<OpenMarket[]>([]);
  const [rejectedMarkets, setRejectedMarkets] = useState<RejectedMarket[]>([]);
  const [enteredRuns, setEnteredRuns] = useState<RejectedMarket[]>([]);
  const [agentObjective, setAgentObjective] = useState<string>("");
  const [bankroll, setBankroll] = useState<AgentBankroll | null>(null);
  const [tradingMode, setTradingMode] = useState<string>("paper");
  const [positionStats, setPositionStats] = useState<PositionStatistics | null>(
    null,
  );
  const [closedTrades, setClosedTrades] = useState<ClosedTrade[]>([]);
  const [closingPosition, setClosingPosition] = useState<string | null>(null);
  const [confirmClose, setConfirmClose] = useState(false);
  const [closeNotice, setCloseNotice] = useState<string | null>(null);
  const hydratedRunIdsRef = useRef(new Set<string>());
  const hydratedRunsRef = useRef(new Map<string, RejectedMarket>());
  // Complete runs by id. The run lists only carry recent runs, so an older
  // position's entry run is found here once fetched (or read from IndexedDB).
  const [fullRuns, setFullRuns] = useState<Record<string, RejectedMarket>>({});
  const [unavailableRunIds, setUnavailableRunIds] = useState<
    ReadonlySet<string>
  >(() => new Set());

  const mergeHydratedTrace = useCallback(
    (row: RejectedMarket): RejectedMarket => {
      const hydrated = hydratedRunsRef.current.get(String(row.run_id || ""));
      if (!hydrated) return row;
      // The trace adds detail. What execution decided comes from the list row,
      // the newer read: an order can be refused after the trace was loaded.
      return {
        ...row,
        ...hydrated,
        status: row.status || hydrated.status,
        rejection_reason: row.rejection_reason || hydrated.rejection_reason,
        source_goal: row.source_goal || hydrated.source_goal,
        simulation: {
          ...row.simulation,
          ...hydrated.simulation,
          entry_thesis:
            row.simulation?.entry_thesis || hydrated.simulation?.entry_thesis,
        },
      };
    },
    [],
  );

  const hydrateRun = useCallback(
    async (runId: string | null | undefined) => {
      const id = String(runId || "").trim();
      if (!id || hydratedRunIdsRef.current.has(id)) return;
      hydratedRunIdsRef.current.add(id);
      const apply = (run: OrchestratorRun) => {
        const action = String(run.final_action || run.action || "")
          .trim()
          .toLowerCase();
        const hydrated = runToEventRow(run, {
          mode: ENTER_ACTIONS.has(action) ? "entered" : "rejected",
        });
        hydratedRunsRef.current.set(id, hydrated);
        setFullRuns((prev) => ({ ...prev, [id]: hydrated }));
        setRejectedMarkets((rows) => rows.map(mergeHydratedTrace));
        setEnteredRuns((rows) => rows.map(mergeHydratedTrace));
      };
      try {
        apply(await loadAgentRun(agentId, id, { onCached: apply }));
      } catch {
        // The slim list remains usable if a historical run was pruned; a
        // position whose own run is gone says so instead of borrowing one.
        setUnavailableRunIds((prev) => new Set(prev).add(id));
      }
    },
    [agentId, mergeHydratedTrace],
  );

  // Parallel to hydrateRun above, but for the run that CLOSED a position
  // rather than the one that opened it. Kept separate rather than folded into
  // hydratedRunsRef/mergeHydratedTrace: those merge onto rejectedMarkets /
  // enteredRuns, and a closing run belongs to neither list.
  const [closeRunsByRunId, setCloseRunsByRunId] = useState<
    Record<string, RejectedMarket>
  >({});
  const hydratedCloseRunIdsRef = useRef(new Set<string>());

  const hydrateCloseRun = useCallback(
    async (runId: string | null | undefined) => {
      const id = String(runId || "").trim();
      if (!id || hydratedCloseRunIdsRef.current.has(id)) return;
      hydratedCloseRunIdsRef.current.add(id);
      const apply = (run: OrchestratorRun) => {
        const hydrated = runToEventRow(run, { mode: "entered" });
        setCloseRunsByRunId((prev) => ({ ...prev, [id]: hydrated }));
      };
      try {
        apply(
          await loadAgentRun(agentId, id, {
            onCached: apply,
            mayStillChange: true,
          }),
        );
      } catch {
        // No linked run — the plain-text exit_reason fallback still renders.
      }
    },
    [agentId],
  );

  // A position's linked reasoning versions each name the run that made them;
  // those runs (book-worker revisions) are read on demand, cached by runCache.
  const loadVersionRun = useCallback(
    async (runId: string): Promise<RejectedMarket | null> =>
      runToEventRow(await loadAgentRun(agentId, runId), { mode: "entered" }),
    [agentId],
  );

  // Execution finished on a run: drop the stored copy, and re-read it if loaded.
  const refreshRun = useCallback(
    async (runId: string) => {
      if (!runId) return;
      await invalidateAgentRun(agentId, runId);
      if (hydratedRunIdsRef.current.delete(runId)) void hydrateRun(runId);
      if (hydratedCloseRunIdsRef.current.delete(runId)) {
        void hydrateCloseRun(runId);
      }
    },
    [agentId, hydrateRun, hydrateCloseRun],
  );

  const applyBankroll = useCallback(
    (
      state: OrchestratorState | null | undefined,
      agent: Agent | null | undefined,
    ) => {
      if (!state) return;
      setBankroll(deriveBankroll(state, agent));
      setPositionStats(state.statistics ?? null);
      setTradingMode(
        String(state.agent?.trading_mode || agent?.trading_mode || "paper"),
      );
      const closed = state.positions?.closed;
      if (Array.isArray(closed) && closed.length) {
        setClosedTrades(closed.map(paperPositionToOpenMarket));
      }
    },
    [],
  );
  const [section, setSection] = useState<SectionId>("open");
  const [selectedKey, setSelectedKey] = useState<string | null>(null);
  const syncFromServerRef = useRef<(opts?: { silent?: boolean }) => void>(
    () => {},
  );

  useEffect(() => {
    if (!agentId) return;
    hydratedRunIdsRef.current.clear();
    hydratedRunsRef.current.clear();
    let cancelled = false;
    setError(null);

    const warmState = peekAgentState(agentId);
    const warmMarkets = peekAgentOpenMarkets(agentId);
    const warmAgent = peekAgent(agentId);
    const hasWarm = Boolean(warmState || warmMarkets);
    if (hasWarm) {
      applyOpenMarketsCache(warmMarkets, warmState, {
        setMarkets,
        setRejectedMarkets: (rows) =>
          setRejectedMarkets(rows.map(mergeHydratedTrace)),
        setEnteredRuns: (rows) => setEnteredRuns(rows.map(mergeHydratedTrace)),
      });
      applyBankroll(warmState, warmAgent);
      const warmPrompt = String(
        warmState?.agent?.user_prompt || warmAgent?.user_prompt || "",
      ).trim();
      if (warmPrompt) setAgentObjective(warmPrompt);
      setLoading(false);
    } else {
      setLoading(true);
    }

    // Re-run on mount and again the instant the backend signals this agent's
    // DB state changed (via SSE), instead of only on the next page reload.
    const syncFromServer = async (opts?: { silent?: boolean }) => {
      const silent = opts?.silent ?? false;
      try {
        const [marketsPayload, state] = await Promise.all([
          fetchAgentOpenMarkets(agentId),
          fetchAgentState(agentId),
        ]);
        if (cancelled) return;
        applyOpenMarketsCache(marketsPayload, state, {
          setMarkets,
          setRejectedMarkets: (rows) =>
            setRejectedMarkets(rows.map(mergeHydratedTrace)),
          setEnteredRuns: (rows) =>
            setEnteredRuns(rows.map(mergeHydratedTrace)),
        });
        applyBankroll(state, null);
        const prompt = String(state?.agent?.user_prompt || "").trim();
        if (prompt) setAgentObjective(prompt);
        // Persist Open + Skip together so Open tab survives the same way Skip does.
        persistTradingMarketsCache(agentId, marketsPayload, state);
        if (!silent) setError(null);
      } catch (err: unknown) {
        if (cancelled || silent) return; // a live-refresh miss keeps showing last-known data
        const hasCache =
          Boolean(peekAgentState(agentId)) ||
          Boolean(peekAgentOpenMarkets(agentId));
        if (!hasCache) {
          setMarkets([]);
          setRejectedMarkets([]);
          setEnteredRuns([]);
          setError(
            err instanceof Error ? err.message : "Failed to load markets.",
          );
        }
      } finally {
        if (!cancelled) setLoading(false);
      }
    };
    syncFromServerRef.current = syncFromServer;

    (async () => {
      if (!hasWarm) {
        const [cachedState, cachedMarkets, cachedAgent] = await Promise.all([
          readAgentState(agentId),
          readAgentOpenMarkets(agentId),
          readAgent(agentId),
        ]);
        if (cancelled) return;
        if (cachedState || cachedMarkets) {
          applyOpenMarketsCache(cachedMarkets, cachedState, {
            setMarkets,
            setRejectedMarkets: (rows) =>
              setRejectedMarkets(rows.map(mergeHydratedTrace)),
            setEnteredRuns: (rows) =>
              setEnteredRuns(rows.map(mergeHydratedTrace)),
          });
          applyBankroll(cachedState, cachedAgent);
          const cachedPrompt = String(
            cachedState?.agent?.user_prompt || cachedAgent?.user_prompt || "",
          ).trim();
          if (cachedPrompt) setAgentObjective(cachedPrompt);
          setLoading(false);
        }
      }

      await syncFromServer();
    })();

    const unsubscribe = subscribeAgentEvents(agentId, (event) => {
      if (event.type === "execution_outcome") {
        void refreshRun(String(event.run_id || ""));
      }
      void syncFromServer({ silent: true });
    });

    return () => {
      cancelled = true;
      unsubscribe();
      syncFromServerRef.current = () => {};
    };
  }, [agentId, applyBankroll, mergeHydratedTrace, refreshRun]);

  // Live Predexon marks: poll every 15s while Markets/Overview is focused;
  // skip ticks when the tab is hidden. IndexedDB write rides on syncFromServer.
  useEffect(() => {
    if (!agentId) return;
    if (workspaceView !== "markets" && workspaceView !== "overview") return;
    const tick = () => {
      if (
        typeof document !== "undefined" &&
        document.visibilityState === "hidden"
      ) {
        return;
      }
      void syncFromServerRef.current({ silent: true });
    };
    const intervalId = window.setInterval(tick, 15_000);
    return () => window.clearInterval(intervalId);
  }, [agentId, workspaceView]);

  const skippedEvents = useMemo(
    () => groupRejectedByEvent(rejectedMarkets.filter((row) => !isBookRun(row))),
    [rejectedMarkets],
  );
  const eventGroups = skippedEvents;

  useEffect(() => {
    if (workspaceView === "overview" || workspaceView === "editor") return;
    if (section === "rejected") {
      if (!eventGroups.length) {
        setSelectedKey(null);
        return;
      }
      setSelectedKey((prev) => {
        if (prev && eventGroups.some((g) => g.key === prev)) return prev;
        return eventGroups[0].key;
      });
      return;
    }
    // Validate against the list this tab actually shows. Checking the Open
    // list while the Closed tab was up reset the selection to the first OPEN
    // market, which then highlighted (and opened) that market's closed row.
    const rows = section === "closed" ? closedTrades : markets;
    if (!rows.length) {
      setSelectedKey(null);
      return;
    }
    setSelectedKey((prev) => {
      if (prev && rows.some((row, i) => marketKey(row, i) === prev)) {
        return prev;
      }
      return marketKey(rows[0], 0);
    });
  }, [workspaceView, section, markets, closedTrades, eventGroups]);

  const selectedEvent = useMemo(() => {
    if (section !== "rejected" || !eventGroups.length) return null;
    if (!selectedKey) return eventGroups[0];
    return eventGroups.find((g) => g.key === selectedKey) || eventGroups[0];
  }, [section, eventGroups, selectedKey]);

  /** Open and Closed are both position lists; only the source differs. */
  const positionRows = useMemo(
    () => (section === "closed" ? closedTrades : markets),
    [section, closedTrades, markets],
  );

  const selectedOpenMarket = useMemo(() => {
    if (section === "rejected" || !positionRows.length) return null;
    if (!selectedKey) return positionRows[0];
    const idx = positionRows.findIndex(
      (row, i) => marketKey(row, i) === selectedKey,
    );
    return idx >= 0 ? positionRows[idx] : positionRows[0];
  }, [section, positionRows, selectedKey]);

  const openRun = useMemo(() => {
    if (!selectedOpenMarket) return null;
    return findEnteredRunForMarket(selectedOpenMarket, enteredRuns, fullRuns);
  }, [selectedOpenMarket, enteredRuns, fullRuns]);
  // Built from the market's own fields so it keeps its identity across the
  // 15s mark refresh. A new object each render restarted the market panel's
  // fetches every refresh, and it never got past "Fetching…".
  const cardConditionId = String(selectedOpenMarket?.condition_id || "");
  const cardTitle = String(
    selectedOpenMarket?.title || selectedOpenMarket?.question || "",
  );
  const cardSlug = String(selectedOpenMarket?.slug || "");
  const cardUrl = String(selectedOpenMarket?.market_url || "");
  const selectedMarketCard = useMemo(
    () => toMarketCard(cardConditionId, cardTitle, cardSlug, cardUrl),
    [cardConditionId, cardTitle, cardSlug, cardUrl],
  );
  const selectedEntryRunId = String(
    selectedOpenMarket?.simulation?.entry_run_id || "",
  ).trim();
  // Set while the position's named run is still being read.
  const openRunState: "found" | "loading" | "unavailable" | "none" = openRun
    ? "found"
    : !selectedEntryRunId
      ? "none"
      : unavailableRunIds.has(selectedEntryRunId)
        ? "unavailable"
        : "loading";

  const eventSection = section === "rejected";

  // List endpoints deliberately return slim runs. Restore the complete,
  // potentially large trace only for the detail the user is viewing: the
  // skipped event, or the run that opened the selected position (by its id
  // when the recent-runs list does not hold it).
  const openRunId = openRun?.run_id || selectedEntryRunId;
  useEffect(() => {
    if (workspaceView !== "markets") return;
    const timeoutId = window.setTimeout(() => {
      void hydrateRun(eventSection ? selectedEvent?.primary?.run_id : openRunId);
    }, 0);
    return () => window.clearTimeout(timeoutId);
  }, [
    workspaceView,
    eventSection,
    selectedEvent?.primary?.run_id,
    openRunId,
    hydrateRun,
  ]);

  // A closed position's exit_run_id points at the wake that closed it — only
  // set when the close went through the decision loop, not a mechanical exit.
  useEffect(() => {
    if (workspaceView !== "markets") return;
    const closedSim = selectedOpenMarket?.simulation;
    if (closedSim?.status !== "closed") return;
    void hydrateCloseRun(closedSim.exit_run_id);
  }, [workspaceView, selectedOpenMarket, hydrateCloseRun]);

  const activeKey = selectedKey;
  const sim = selectedOpenMarket?.simulation;
  // The wake that closed this position, when the close went through the
  // decision loop. Out-of-wake mechanical settlement never creates a run, so
  // this is legitimately absent — render falls back to exit_reason /
  // exit_criteria_met in that case (see the closing-event block below).
  const closeRun =
    sim?.status === "closed" && sim.exit_run_id
      ? closeRunsByRunId[sim.exit_run_id] || null
      : null;
  // v1 = entry run, then each book-worker revision. A closed position adds the
  // run that closed it, so the latest reasoning is always first.
  const reasoningVersions = useMemo<ThesisRevision[]>(() => {
    const revisions = sim?.thesis_revisions || [];
    if (revisions.length < 2) return [];
    if (sim?.status !== "closed" || !sim.exit_run_id) return revisions;
    return [
      ...revisions,
      {
        version: Math.max(...revisions.map((r) => Number(r.version))) + 1,
        run_id: sim.exit_run_id,
        at: sim.exit_at,
        thesis: String(
          sim.exit_criteria_met?.[0]?.summary || sim.exit_reason || "",
        ),
        label: "exit",
      },
    ];
  }, [sim]);
  const selectedMarketHref = selectedOpenMarket
    ? marketUrlOf(selectedOpenMarket)
    : null;
  const detailTitle = eventSection
    ? selectedEvent?.title || ""
    : selectedOpenMarket
      ? marketTitle(selectedOpenMarket)
      : "";

  const openDecisionReasonText = openRun
    ? String(openRun.rejection_reason || "").trim()
    : "";
  const openDecisionMetrics = openRun
    ? {
          decision: {
            action: decisionActionForRun(openRun.action),
            reasoning_summary:
              openDecisionReasonText ||
              "No reasoning summary recorded for this run.",
            estimated_prob: openRun.estimated_prob,
            market_implied_prob: openRun.market_implied_prob,
            edge: openRun.edge,
            confidence: openRun.confidence,
            expected_value: openRun.expected_value,
            ev_per_dollar: openRun.ev_per_dollar,
            market_url: openRun.market_url,
            conviction_before: openRun.conviction_before,
            conviction_after: openRun.conviction_after,
            market_ref: openRun.market_ref,
            event_id: openRun.event_id,
            trigger_id: openRun.trigger_id,
            run_id: openRun.run_id,
            created_at:
              typeof openRun.rejected_at === "string"
                ? openRun.rejected_at
                : undefined,
          },
          supportingCount: polarityCounts(
            (openRun.evidence || []) as EvidenceItem[],
          ).supporting,
          contradictingCount: polarityCounts(
            (openRun.evidence || []) as EvidenceItem[],
          ).contradicting,
        }
      : null;
  const openPositionDecisionStats = (() => {
    const fromRun = openDecisionMetrics
      ? resolveDecisionMetrics(
          openDecisionMetrics.decision,
          openDecisionMetrics.supportingCount,
          openDecisionMetrics.contradictingCount,
        )
      : null;
    // The position stores the side-relative estimate it was opened on, which
    // its take-profit is set from. It also shows Estimated and Edge when the
    // entry run is not loaded.
    const stored = Number(sim?.entry_estimated_probability);
    const storedPct =
      sim?.entry_estimated_probability != null && Number.isFinite(stored)
        ? Math.round(stored * 100)
        : null;
    const entry = sidePrice(sim?.entry_price, sim?.side);
    const estimatedPct = storedPct ?? fromRun?.estimated;
    // Edge comes from the same estimate: a run's own edge can describe another
    // market of a multi-entry run, or the ask it was sized against.
    const edgePct =
      storedPct != null && entry != null
        ? storedPct - Math.round(entry * 100)
        : fromRun?.edgePct;
    if (estimatedPct == null && edgePct == null) return null;
    return { estimatedPct, edgePct };
  })();

  // Owner-commanded market close. Sent to the control plane, which cancels the
  // resting take-profit sell and FAK-sells the holding at whatever the venue
  // offers — the sandbox is only refreshed (never woken) when the agent's
  // lifecycle is active.
  const closeSelectedPosition = useCallback(async () => {
    const positionId = String(sim?.position_id || "").trim();
    if (!positionId) return;
    setCloseNotice(null);
    setClosingPosition(positionId);
    try {
      const result = await closeAgentPosition(agentId, positionId);
      setConfirmClose(false);
      if (result.reason) setCloseNotice(result.reason);
      await syncFromServerRef.current({ silent: true });
    } catch (err: unknown) {
      setConfirmClose(false);
      setCloseNotice(
        err instanceof Error ? err.message : "Failed to close the position.",
      );
    } finally {
      setClosingPosition(null);
    }
  }, [agentId, sim?.position_id]);

  return (
    <div
      className={cn(
        "flex h-full min-h-0 min-w-0 flex-1 flex-col overflow-hidden",
        // Outer ChatWorkspace stays flush; this inset gives the overview
        // card top/bottom/right breathing room next to chat.
        panelExpanded ? "bg-white p-0" : "box-border bg-white py-2 pr-2 pl-0",
      )}
    >
      <div
        className={cn(
          "box-border flex min-h-0 min-w-0 w-full max-w-full flex-1 flex-col overflow-hidden bg-white",
          panelExpanded
            ? "rounded-none border-0 border-l border-black/10"
            : "rounded-[2rem] border border-black/15",
        )}
        style={{ backgroundColor: "#FFFFFF" }}
      >
        {/* Overview / Markets / Editor — header of this panel box */}
        <div className="flex shrink-0 items-center gap-1 border-b border-black/10 px-4 pt-2.5 pr-3 pb-0.5">
          <div
            className="flex min-w-0 flex-1 items-center gap-1"
            role="tablist"
            aria-label="Agent workspace view"
          >
            {(
              [
                ["overview", "Overview", Compass],
                ["markets", "Markets", TrendingUp],
                ["editor", "Editor", Pencil],
              ] as const
            ).map(([view, label, Icon]) => {
              const selected = workspaceView === view;
              return (
                <button
                  key={view}
                  type="button"
                  role="tab"
                  aria-selected={selected}
                  onClick={() => onWorkspaceViewChange?.(view)}
                  className={cn(
                    "inline-flex items-center gap-2 px-3 py-2.5 text-[13.5px] font-semibold transition-colors",
                    selected
                      ? "text-[var(--ink-heading)]"
                      : "text-[var(--ink-muted)] hover:text-[var(--ink-heading)]",
                  )}
                >
                  <Icon className="size-4" aria-hidden="true" />
                  {label}
                </button>
              );
            })}
          </div>
          {onTogglePanelExpand ? (
            <button
              type="button"
              onClick={onTogglePanelExpand}
              aria-label={
                panelExpanded
                  ? "Restore chat and panel"
                  : "Expand panel to full width"
              }
              title={
                panelExpanded
                  ? "Restore chat and panel"
                  : "Expand panel to full width"
              }
              aria-pressed={panelExpanded}
              className="inline-flex size-8 shrink-0 -translate-y-1 items-center justify-center bg-transparent text-[var(--muted)] transition-colors hover:text-foreground"
            >
              {panelExpanded ? (
                <Minimize2 className="size-4" aria-hidden="true" />
              ) : (
                <Maximize2 className="size-4" aria-hidden="true" />
              )}
            </button>
          ) : null}
        </div>

        {workspaceView === "markets" ? (
          <div className="flex shrink-0 border-b border-border/60 px-4 py-3 sm:px-5">
            <div
              className="inline-flex h-9 gap-1 rounded-full bg-transparent p-0"
              role="tablist"
              aria-label="Market sections"
            >
              {(
                [
                  ["open", "Open"],
                  ["closed", "Closed"],
                  ["rejected", "Skipped"],
                ] as const
              ).map(([id, label]) => {
                const active = section === id;
                return (
                  <button
                    key={id}
                    type="button"
                    role="tab"
                    aria-selected={active}
                    onClick={() => setSection(id)}
                    className={cn(
                      "px-3.5 py-1 text-sm font-semibold transition-colors",
                      active
                        ? "text-[var(--ink-heading)]"
                        : "text-[var(--ink-muted)] hover:text-[var(--ink-heading)]",
                    )}
                  >
                    {label}
                  </button>
                );
              })}
            </div>
          </div>
        ) : null}

        {workspaceView === "overview" ? (
          <AgentPerformanceView
            open={markets}
            closed={closedTrades}
            bankroll={bankroll}
            stats={positionStats}
            agentTriggers={agentTriggers}
            agentMemory={agentMemory}
          />
        ) : workspaceView === "editor" ? (
          <AgentEditPanel
            agentId={agentId}
            embedded
            panelExpanded={panelExpanded}
            onCancel={() => onWorkspaceViewChange?.("overview")}
            onSaved={(updated) => {
              onAgentSaved?.(updated);
            }}
            onDeleted={(deletedId) => {
              onAgentDeleted?.(deletedId);
            }}
          />
        ) : (
          <div className="grid min-h-0 flex-1 grid-cols-1 bg-white md:grid-cols-[minmax(0,1fr)_minmax(0,3fr)]">
            {/* Left — markets (Open) or events (Skip) */}
            <div className="flex min-h-0 flex-col border-b border-border/40 bg-white md:border-r md:border-b-0">
              <ScrollArea className="min-h-0 flex-1 bg-white">
                <div className="bg-white px-1 py-1">
                  {loading ? (
                    <p className="px-4 py-12 text-sm text-muted-foreground">
                      Loading markets…
                    </p>
                  ) : error ? (
                    <p className="px-4 py-12 text-sm text-destructive">
                      {error}
                    </p>
                  ) : eventSection ? (
                    !eventGroups.length ? (
                      <p className="px-4 py-12 text-center text-sm text-muted-foreground">
                        No skipped events yet.
                      </p>
                    ) : (
                      eventGroups.map((group, index) => {
                        const active = group.key === activeKey;
                        return (
                          <div key={group.key}>
                            {index === 0 ? (
                              <p className="px-4 pt-2.5 pb-1 text-[11px] text-muted-foreground">
                                total markets ={" "}
                                <span className="font-mono tabular-nums">
                                  {eventGroups.length}
                                </span>
                              </p>
                            ) : null}
                            <button
                              type="button"
                              onClick={() => setSelectedKey(group.key)}
                              className={cn(
                                "relative flex w-full items-start gap-3 border-b border-border/40 px-4 py-3.5 text-left transition-colors",
                                active
                                  ? "bg-white before:absolute before:top-1/2 before:left-0 before:h-[55%] before:w-[2px] before:-translate-y-1/2 before:rounded-full before:bg-[var(--amber)]"
                                  : "bg-white hover:bg-[var(--surface-2)]",
                              )}
                            >
                              <div className="min-w-0 flex-1">
                                <div className="flex items-center justify-between gap-2">
                                  <p className="font-mono text-[11px] tabular-nums text-muted-foreground">
                                    {formatWhenShort(group.at)}
                                  </p>
                                </div>
                                <p
                                  className={cn(
                                    "mt-1.5 line-clamp-2 text-[13px] leading-snug",
                                    active
                                      ? "font-medium text-foreground/90"
                                      : "text-foreground/85",
                                  )}
                                >
                                  {group.title}
                                </p>
                              </div>
                            </button>
                          </div>
                        );
                      })
                    )
                  ) : !positionRows.length ? (
                    <p className="px-4 py-12 text-center text-sm text-muted-foreground">
                      {section === "closed"
                        ? "No closed positions yet."
                        : "No open markets on this agent yet."}
                    </p>
                  ) : (
                    positionRows.map((row, i) => {
                      const key = marketKey(row, i);
                      const active = key === activeKey;
                      const when = marketOpenedAt(row);
                      const venue = positionVenue(row);
                      const payout = venue
                        ? positionPayout(row.simulation)
                        : null;
                      return (
                        <div key={key}>
                          {i === 0 ? (
                            <p className="px-4 pt-2.5 pb-1 text-[11px] text-muted-foreground">
                              total markets ={" "}
                              <span className="font-mono tabular-nums">
                                {positionRows.length}
                              </span>
                            </p>
                          ) : null}
                          <button
                            type="button"
                            onClick={() => setSelectedKey(key)}
                            className={cn(
                              "relative flex w-full items-start gap-3 border-b border-border/40 px-4 py-3.5 text-left transition-colors",
                              active
                                ? "bg-white before:absolute before:top-1/2 before:left-0 before:h-[55%] before:w-[2px] before:-translate-y-1/2 before:rounded-full before:bg-[var(--amber)]"
                                : "bg-white hover:bg-[var(--surface-2)]",
                            )}
                          >
                            <div className="min-w-0 flex-1">
                              <p className="font-mono text-[11px] tabular-nums text-muted-foreground">
                                {formatWhenShort(when)}
                                {venue ? (
                                  <span
                                    className={cn(
                                      "ml-2 rounded px-1 py-px text-[10px] uppercase tracking-wide",
                                      venue === "live"
                                        ? "bg-[var(--surface-2)] text-foreground/80"
                                        : "text-muted-foreground",
                                    )}
                                  >
                                    {venue}
                                  </span>
                                ) : null}
                                {payout ? (
                                  <span
                                    className="ml-2 text-foreground/70"
                                    title="Paid if the position's side wins ($1 a share)"
                                  >
                                    to win {formatUsd(payout.payoutUsd)}
                                  </span>
                                ) : null}
                              </p>
                              <p
                                className={cn(
                                  "mt-1.5 line-clamp-2 text-[13px] leading-snug",
                                  active
                                    ? "font-medium text-foreground/90"
                                    : "text-foreground/85",
                                )}
                              >
                                {marketTitle(row)}
                              </p>
                            </div>
                          </button>
                        </div>
                      );
                    })
                  )}
                </div>
              </ScrollArea>
            </div>

            {/* Right — detail (Skip: event; Open: market with Skip-like sections) */}
            <aside className="relative flex min-h-0 flex-col overflow-hidden bg-white">
              <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain bg-white [scrollbar-width:none] [-ms-overflow-style:none] [&::-webkit-scrollbar]:hidden">
                <div className="bg-white px-5 py-2.5 sm:px-6">
                  {eventSection ? (
                    !selectedEvent ? (
                      <div className="flex min-h-[220px] flex-col justify-center">
                        <p className="text-sm font-medium">
                          Select a skipped event
                        </p>
                        <p className="mt-2 max-w-sm text-xs leading-relaxed text-muted-foreground">
                          Choose an event on the left to see why the agent
                          skipped it.
                        </p>
                      </div>
                    ) : (
                      <>
                        <div className="min-w-0">
                          <h2 className="text-base font-semibold tracking-tight text-balance sm:text-[17px]">
                            {detailTitle}
                          </h2>
                          {selectedEvent.primary ? (
                            <TriggerEventBlock row={selectedEvent.primary} />
                          ) : null}
                        </div>
                        {selectedEvent.primary ? (
                          <RejectedRunDetail
                            row={selectedEvent.primary}
                            hideTriggerEvent
                            agentObjective={agentObjective}
                          />
                        ) : null}
                      </>
                    )
                  ) : !selectedOpenMarket ? (
                    <div className="flex min-h-[220px] flex-col justify-center">
                      <p className="text-sm font-medium">Select a market</p>
                      <p className="mt-2 max-w-sm text-xs leading-relaxed text-muted-foreground">
                        Choose a market on the left to see position and trace.
                      </p>
                    </div>
                  ) : (
                    <>
                      <div className="min-w-0">
                        <h2 className="text-[17px] font-semibold leading-snug tracking-tight sm:text-lg">
                          <MarketTitleLink
                            title={detailTitle}
                            href={selectedMarketHref}
                          />
                        </h2>
                        {reasoningVersions.length > 1 ? (
                          <PositionReasoning
                            className="mt-3"
                            versions={reasoningVersions}
                            loadRun={loadVersionRun}
                            formatWhen={formatWhenShort}
                            agentObjective={agentObjective}
                          />
                        ) : null}
                        {openRun ? (
                          <div className="mt-2 space-y-3">
                            <TriggerEventBlock
                              row={openRun}
                              className="mt-0"
                            />
                            {openDecisionMetrics ? (
                              <DecisionCard
                                decision={openDecisionMetrics.decision}
                                supportingCount={
                                  openDecisionMetrics.supportingCount
                                }
                                contradictingCount={
                                  openDecisionMetrics.contradictingCount
                                }
                                hideMetrics
                              />
                            ) : null}
                          </div>
                        ) : openRunState === "loading" ? (
                          <p className="mt-2 text-[13px] text-muted-foreground">
                            Loading the run that opened this position…
                          </p>
                        ) : (
                          <p className="mt-2 text-[13px] text-muted-foreground">
                            {openRunState === "unavailable"
                              ? "The run that opened this position is no longer stored, so its reasoning cannot be shown."
                              : "No run is linked to this position, so its reasoning cannot be shown."}
                          </p>
                        )}
                      </div>
                      {sim?.status === "open" &&
                      tradingMode === "live" &&
                      sim?.position_id ? (
                        <div className="mt-3 rounded-xl border border-black/10 bg-black/[0.02] p-3">
                          {confirmClose ? (
                            <div className="flex items-center gap-2">
                              <p className="min-w-0 flex-1 text-[12px] leading-snug text-foreground/80">
                                Sell the whole position now at market? This is
                                immediate and final.
                              </p>
                              <button
                                type="button"
                                disabled={closingPosition === sim.position_id}
                                onClick={() => void closeSelectedPosition()}
                                className="inline-flex shrink-0 items-center rounded-none border-[2px] border-solid border-[#0B0B0C] bg-[#48A8D0] px-3.5 py-1.5 text-[12px] font-semibold text-[#0B0B0C] shadow-none transition-colors hover:bg-[#3A96BC] disabled:opacity-50"
                              >
                                {closingPosition === sim.position_id
                                  ? "Selling…"
                                  : "Confirm sell"}
                              </button>
                              <button
                                type="button"
                                disabled={closingPosition === sim.position_id}
                                onClick={() => {
                                  setConfirmClose(false);
                                  setCloseNotice(null);
                                }}
                                className="inline-flex shrink-0 items-center rounded-none border border-[#0B0B0C] bg-white px-3.5 py-1.5 text-[12px] font-semibold text-[#0B0B0C] shadow-none transition-colors hover:bg-[#F7F7F8] disabled:opacity-50"
                              >
                                Cancel
                              </button>
                            </div>
                          ) : (
                            <div className="flex items-center gap-2">
                              <p className="min-w-0 flex-1 text-[12px] leading-snug text-foreground/70">
                                Take profit or loss now — the whole position
                                sells immediately at the best price Polymarket
                                offers.
                              </p>
                              <button
                                type="button"
                                disabled={Boolean(closingPosition)}
                                onClick={() => {
                                  setConfirmClose(true);
                                  setCloseNotice(null);
                                }}
                                className="inline-flex shrink-0 items-center rounded-none border-[2px] border-solid border-[#0B0B0C] bg-[#48A8D0] px-3.5 py-1.5 text-[12px] font-semibold text-[#0B0B0C] shadow-none transition-colors hover:bg-[#3A96BC] disabled:opacity-50"
                              >
                                Close position
                              </button>
                            </div>
                          )}
                          {closeNotice ? (
                            <p className="mt-2 text-[12px] leading-snug text-[var(--red)]">
                              {closeNotice}
                            </p>
                          ) : null}
                        </div>
                      ) : null}
                      <div className="min-w-0">
                        {/* Prices are side-converted here because exit_plan
                        thresholds already are. Mixed, a NO position charted its
                        entry at 4c against a 95c take-profit line. */}
                        {selectedOpenMarket.condition_id ? (
                          <div className="mt-3">
                            <MarketDetailModal
                              market={selectedMarketCard}
                              variant="embedded"
                              frozen={sim?.status === "closed"}
                              afterSummary={
                                <>
                                  <PositionOverview
                                    simulation={sim}
                                    decisionStats={openPositionDecisionStats}
                                    entryPrice={sidePrice(
                                      sim?.entry_price,
                                      sim?.side,
                                    )}
                                    currentPrice={sidePrice(
                                      sim?.status === "closed"
                                        ? sim.exit_price
                                        : (marketMarkPrice(
                                            selectedOpenMarket,
                                          ) ??
                                            selectedOpenMarket.last_price ??
                                            sim?.entry_price),
                                      sim?.side,
                                    )}
                                    targetPrice={exitThreshold(
                                      sim?.exit_plan,
                                      "take_profit",
                                    )}
                                    stopPrice={exitThreshold(
                                      sim?.exit_plan,
                                      "stop_loss",
                                    )}
                                    entryAt={sim?.entry_at}
                                    checkedAt={
                                      sim?.status === "closed"
                                        ? sim.exit_at
                                        : (selectedOpenMarket.live?.as_of ??
                                          selectedOpenMarket.last_checked_at ??
                                          sim?.entry_at)
                                    }
                                  />
                                  <ExitSummary
                                    simulation={sim}
                                    className="mt-3"
                                  />
                                </>
                              }
                            />
                          </div>
                        ) : (
                          <>
                            <PositionOverview
                              className="mt-3"
                              simulation={sim}
                              decisionStats={openPositionDecisionStats}
                              entryPrice={sidePrice(
                                sim?.entry_price,
                                sim?.side,
                              )}
                              currentPrice={sidePrice(
                                sim?.status === "closed"
                                  ? sim.exit_price
                                  : (marketMarkPrice(selectedOpenMarket) ??
                                      selectedOpenMarket.last_price ??
                                      sim?.entry_price),
                                sim?.side,
                              )}
                              targetPrice={exitThreshold(
                                sim?.exit_plan,
                                "take_profit",
                              )}
                              stopPrice={exitThreshold(
                                sim?.exit_plan,
                                "stop_loss",
                              )}
                              entryAt={sim?.entry_at}
                              checkedAt={
                                sim?.status === "closed"
                                  ? sim.exit_at
                                  : (selectedOpenMarket.live?.as_of ??
                                    selectedOpenMarket.last_checked_at ??
                                    sim?.entry_at)
                              }
                            />
                            <ExitSummary simulation={sim} className="mt-3" />
                          </>
                        )}
                      </div>

                      {sim?.status === "closed" ? (
                        closeRun ? (
                          <div className="mt-3 space-y-2">
                            <p className="text-[10px] font-bold tracking-[0.12em] text-[var(--amber)] uppercase">
                              {positionTagLabel(positionTag(sim))}
                            </p>
                            <TriggerEventBlock
                              row={closeRun}
                              className="mt-0"
                            />
                          </div>
                        ) : sim.exit_criteria_met?.[0]?.summary ||
                          sim.exit_reason ? (
                          <div className="mt-3 space-y-1">
                            <p className="text-[10px] font-bold tracking-[0.12em] text-[var(--amber)] uppercase">
                              {positionTagLabel(positionTag(sim))}
                            </p>
                            <p className="text-[13px] leading-relaxed text-muted-foreground">
                              {String(
                                sim.exit_criteria_met?.[0]?.summary ||
                                  sim.exit_reason,
                              )}
                            </p>
                          </div>
                        ) : null
                      ) : null}

                      {openRun ? (
                        <RejectedRunDetail
                          row={openRun}
                          hideTriggerEvent
                          hideDecision
                          hideMetrics
                          hideTrace
                          hideStageReasoning
                          agentObjective={agentObjective}
                        />
                      ) : null}

                      {openRun ? (
                        <OpenRunTrace
                          row={openRun}
                          agentObjective={agentObjective}
                        />
                      ) : null}
                    </>
                  )}
                </div>
              </div>
            </aside>
          </div>
        )}
      </div>
    </div>
  );
}
