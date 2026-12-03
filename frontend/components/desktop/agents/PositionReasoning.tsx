"use client";

import { useEffect, useState } from "react";
import { StageReasoningPanel } from "@/components/reasoning";
import { exitThreshold } from "@/components/desktop/agents/PositionProgressChart";
import { AgentRunNotFoundError } from "@/lib/api";
import type { RejectedMarket, ThesisRevision } from "@/lib/types";
import { cn } from "@/lib/utils";

/** "missing": the run is not stored. "failed": the request did not work, so try again. */
type RunState = RejectedMarket | "missing" | "failed" | undefined;

function cents(value: number | null): string | null {
  return value == null ? null : `${Math.round(value * 100)}¢`;
}

function VersionBody({
  version,
  run,
  agentObjective,
  onRetry,
}: {
  version: ThesisRevision;
  run: RunState;
  agentObjective?: string | null;
  onRetry: () => void;
}) {
  const target = cents(exitThreshold(version.exit_plan, "take_profit"));
  const stop = cents(exitThreshold(version.exit_plan, "stop_loss"));
  const thesis = String(version.thesis || "").trim();
  const loaded = run && run !== "missing" && run !== "failed" ? run : null;
  const reasoning = loaded ? String(loaded.rejection_reason || "").trim() : "";
  return (
    <div className="space-y-2 pb-1 pl-5 text-[13px] leading-relaxed">
      {thesis ? (
        <p className="whitespace-pre-wrap text-foreground/85">{thesis}</p>
      ) : null}
      {version.conviction != null || target || stop ? (
        <p className="font-mono text-[11px] tabular-nums text-muted-foreground">
          {[
            version.conviction != null
              ? `conviction ${Math.round(Number(version.conviction) * 100)}%`
              : null,
            target ? `target ${target}` : null,
            stop ? `stop ${stop}` : null,
          ]
            .filter(Boolean)
            .join(" · ")}
        </p>
      ) : null}
      {run === undefined && version.run_id ? (
        <p className="text-muted-foreground">Loading the run…</p>
      ) : null}
      {run === "missing" ? (
        <p className="text-muted-foreground">
          This run is no longer stored, so its trace cannot be shown.
        </p>
      ) : null}
      {run === "failed" ? (
        <p className="text-muted-foreground">
          The run could not be loaded.{" "}
          <button type="button" onClick={onRetry} className="underline">
            Try again
          </button>
        </p>
      ) : null}
      {reasoning && reasoning !== thesis ? (
        <p className="whitespace-pre-wrap text-foreground/70">{reasoning}</p>
      ) : null}
      {loaded && loaded.stage_trace?.length ? (
        <StageReasoningPanel
          stages={loaded.stage_trace}
          toolCalls={loaded.tool_calls || []}
          agentObjective={agentObjective}
          eventDetails={loaded.event_details}
          researchAudit={loaded.research_audit}
          className="mt-0 border-t-0 pt-0"
        />
      ) : null}
    </div>
  );
}

/**
 * The position's reasoning, newest first. v1 is the run that opened it; every
 * later version is a book-worker revision that changed the thesis, conviction
 * or exit plan, linked to the run that made it. Book runs that changed nothing
 * are not versions, so they never show up here or in Skipped.
 */
export function PositionReasoning({
  versions,
  loadRun,
  formatWhen,
  agentObjective,
  className,
}: {
  versions: ThesisRevision[];
  loadRun: (runId: string) => Promise<RejectedMarket | null>;
  formatWhen: (ts: unknown) => string;
  agentObjective?: string | null;
  className?: string;
}) {
  const ordered = [...versions].sort(
    (a, b) => Number(b.version) - Number(a.version),
  );
  const latest = ordered[0]?.version;
  // The newest version is open until the viewer flips it; every other one is
  // closed until flipped. So a revision that arrives while the position is on
  // screen opens by itself, and the one it replaces folds away.
  const [flipped, setFlipped] = useState<ReadonlySet<number>>(() => new Set());
  const [runs, setRuns] = useState<Record<string, RunState>>({});
  // Bumped to read the runs again after a failure the viewer chose to retry.
  const [attempt, setAttempt] = useState(0);
  const isOpen = (version: number) =>
    (version === latest) !== flipped.has(version);

  const wanted = ordered
    .filter((v) => isOpen(v.version) && v.run_id)
    .map((v) => String(v.run_id));
  const wantedKey = wanted.join("|");
  useEffect(() => {
    let cancelled = false;
    for (const runId of wantedKey ? wantedKey.split("|") : []) {
      // Loaded or missing is final. A failed request is tried again whenever
      // this runs: when the version is reopened, or on a retry.
      if (runs[runId] !== undefined && runs[runId] !== "failed") continue;
      void loadRun(runId)
        .then((row) => {
          if (!cancelled) {
            setRuns((prev) => ({ ...prev, [runId]: row ?? "missing" }));
          }
        })
        .catch((error: unknown) => {
          if (cancelled) return;
          // Only a run the server says is gone is missing for good. A network
          // or server failure is temporary: shown as such, and retried.
          const state = error instanceof AgentRunNotFoundError ? "missing" : "failed";
          setRuns((prev) => ({ ...prev, [runId]: state }));
        });
    }
    return () => {
      cancelled = true;
    };
    // `runs` is read only to skip runs already loaded.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [wantedKey, loadRun, attempt]);

  if (ordered.length < 2) return null;
  return (
    <section className={cn("min-w-0", className)}>
      <p className="text-[10px] font-bold tracking-[0.12em] text-[var(--amber)] uppercase">
        Reasoning
      </p>
      <ul className="mt-2 divide-y divide-border/40 border-y border-border/40">
        {ordered.map((v) => {
          const expanded = isOpen(v.version);
          return (
            <li key={v.version} className="py-2.5">
              <button
                type="button"
                aria-expanded={expanded}
                onClick={() =>
                  setFlipped((prev) => {
                    const next = new Set(prev);
                    if (next.has(v.version)) next.delete(v.version);
                    else next.add(v.version);
                    return next;
                  })
                }
                className="flex w-full items-center gap-2 text-left"
              >
                <span aria-hidden className="w-3 text-[11px] text-muted-foreground">
                  {expanded ? "▾" : "▸"}
                </span>
                <span className="text-[13px] font-semibold">v{v.version}</span>
                <span className="text-[11px] text-muted-foreground">
                  {[
                    v.label ?? (v.version === 1 ? "entry" : "revision"),
                    v.version === latest ? "latest" : null,
                  ]
                    .filter(Boolean)
                    .join(" · ")}
                </span>
                <span className="ml-auto font-mono text-[11px] tabular-nums text-muted-foreground">
                  {formatWhen(v.at)}
                </span>
              </button>
              {expanded ? (
                <div className="mt-1.5">
                  <VersionBody
                    version={v}
                    run={v.run_id ? runs[String(v.run_id)] : undefined}
                    agentObjective={agentObjective}
                    onRetry={() => setAttempt((n) => n + 1)}
                  />
                </div>
              ) : null}
            </li>
          );
        })}
      </ul>
    </section>
  );
}
