"use client";

import { memo, useEffect, useState } from "react";
import type { BrainstormToolEvent } from "@/lib/chat/brainstormStream";

/**
 * What the turn has done so far. Built by ChatApp from the SSE events and
 * rendered live, so the wait is legible instead of a spinner with a random
 * word on it: which sources were chosen, which have landed, how many rows each
 * returned, and which failed.
 */
export type BrainstormTrace = {
  stage: string;
  stageLabel: string;
  /** Source families the planner picked, before any of them have resolved. */
  planned: string[];
  tools: BrainstormToolEvent[];
  graph: { nodes: number; edges: number } | null;
  startedAt: number;
};

export function emptyTrace(startedAt: number): BrainstormTrace {
  return {
    stage: "checking",
    stageLabel: "Reading your message",
    planned: [],
    tools: [],
    graph: null,
    startedAt,
  };
}

const FAMILY_LABELS: Record<string, string> = {
  opennews: "News",
  opentwitter: "X / Twitter",
  web: "Web",
  markets: "Markets",
  smart_money: "Smart money",
  companies: "Companies",
  holdings: "Holdings",
  wallets: "Wallets",
};

function familyLabel(family: string): string {
  return FAMILY_LABELS[family] || family;
}

/** Seconds since `startedAt`, ticking once a second. */
function useElapsed(startedAt: number): number {
  const [elapsed, setElapsed] = useState(() =>
    Math.max(0, Math.floor((Date.now() - startedAt) / 1000)),
  );
  useEffect(() => {
    const id = setInterval(() => {
      setElapsed(Math.max(0, Math.floor((Date.now() - startedAt) / 1000)));
    }, 1000);
    return () => clearInterval(id);
  }, [startedAt]);
  return elapsed;
}

function ToolChip({ tool }: { tool: BrainstormToolEvent }) {
  const failed = tool.status !== "ok";
  const detail = failed
    ? "unavailable"
    : tool.count > 0
      ? `${tool.count}`
      : "nothing new";
  return (
    <span
      className={`bs-progress__chip${failed ? " bs-progress__chip--failed" : ""}`}
      title={failed ? tool.error || "unavailable" : `${tool.count} results`}
    >
      <span className="bs-progress__chip-label">{tool.label}</span>
      <span className="bs-progress__chip-count">{detail}</span>
      {tool.cached ? (
        <span className="bs-progress__chip-cached" title="Reused a recent fetch">
          cached
        </span>
      ) : null}
    </span>
  );
}

/** Planned-but-not-yet-resolved source, shown as a pending placeholder. */
function PendingChip({ family }: { family: string }) {
  return (
    <span className="bs-progress__chip bs-progress__chip--pending">
      <span className="bs-progress__chip-label">{familyLabel(family)}</span>
      <span className="bs-progress__chip-dots" aria-hidden="true">
        <i />
        <i />
        <i />
      </span>
    </span>
  );
}

export const BrainstormProgress = memo(function BrainstormProgress({
  trace,
}: {
  trace: BrainstormTrace;
}) {
  const elapsed = useElapsed(trace.startedAt);
  const resolved = new Set(trace.tools.map((t) => t.tool));
  const pending = trace.planned.filter((family) => !resolved.has(family));
  const hasDetail =
    trace.tools.length > 0 || pending.length > 0 || trace.graph !== null;

  return (
    <div className="bs-progress" role="status" aria-live="polite">
      <div className="bs-progress__head">
        <span className="bs-progress__glyph" aria-hidden="true">
          ✳
        </span>
        <span className="bs-progress__stage">{trace.stageLabel}…</span>
        <span className="bs-progress__time">{elapsed}s</span>
      </div>

      {hasDetail ? (
        <div className="bs-progress__chips">
          {trace.tools.map((tool) => (
            <ToolChip key={tool.tool} tool={tool} />
          ))}
          {pending.map((family) => (
            <PendingChip key={family} family={family} />
          ))}
          {trace.graph ? (
            <span className="bs-progress__chip bs-progress__chip--graph">
              <span className="bs-progress__chip-label">Memory</span>
              <span className="bs-progress__chip-count">
                {trace.graph.nodes + trace.graph.edges > 0
                  ? `${trace.graph.nodes + trace.graph.edges}`
                  : "nothing stored"}
              </span>
            </span>
          ) : null}
        </div>
      ) : null}
    </div>
  );
});

/**
 * Collapsed one-line receipt shown above a finished answer, so the evidence
 * the turn actually used stays visible after the trace disappears.
 */
export const BrainstormTraceSummary = memo(function BrainstormTraceSummary({
  tools,
}: {
  tools: BrainstormToolEvent[];
}) {
  const used = tools.filter((t) => t.status === "ok" && t.count > 0);
  if (!used.length) return null;
  return (
    <div className="bs-progress__summary">
      {used.map((tool) => (
        <span key={tool.tool} className="bs-progress__summary-item">
          {tool.label} <b>{tool.count}</b>
        </span>
      ))}
    </div>
  );
});

export default BrainstormProgress;
