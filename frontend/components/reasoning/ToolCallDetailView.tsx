"use client";

import type { ReactNode } from "react";
import {
  MemorySearchPanel,
  hasMemorySearch,
} from "@/components/chat/MemorySearchPanel";
import type { FormattedClaim } from "@/lib/agents/evidenceFormat";
import {
  traderToolInputs,
  traderToolResult,
} from "@/lib/agents/toolCallDetail";
import type { OrchestratorToolCall } from "@/lib/types";
import { cn } from "@/lib/utils";

type ToolCallDetailViewProps = {
  toolCall: OrchestratorToolCall;
  skipReason?: string;
  auditFailures?: Record<string, string>;
  className?: string;
};

function isEmptyParamValue(value: string): boolean {
  return (
    !value ||
    value === "(empty)" ||
    value === "(empty list)" ||
    value === "—"
  );
}

function ProseResult({ claim }: { claim: FormattedClaim }) {
  if (claim.kind === "empty") {
    return <p className="text-xs text-muted-foreground">{claim.text}</p>;
  }
  if (claim.kind === "list") {
    return (
      <div className="space-y-1.5">
        {claim.note ? (
          <p className="text-[11px] text-muted-foreground">{claim.note}</p>
        ) : null}
        <ol className="divide-y divide-black/[0.08]">
          {claim.items.map((item, i) => (
            <li
              key={`${i}-${item.slice(0, 24)}`}
              className="flex gap-2.5 py-1.5 first:pt-0 last:pb-0"
            >
              <span className="mt-0.5 w-4 shrink-0 font-mono text-[10px] tabular-nums text-muted-foreground">
                {i + 1}
              </span>
              <span className="min-w-0 whitespace-pre-wrap break-words text-xs leading-relaxed text-foreground/90">
                {item}
              </span>
            </li>
          ))}
        </ol>
      </div>
    );
  }
  return (
    <p className="whitespace-pre-wrap break-words text-xs leading-relaxed text-foreground/90">
      {claim.text}
    </p>
  );
}

function Pane({
  label,
  empty,
  children,
  className,
}: {
  label: string;
  empty?: string;
  children?: ReactNode;
  className?: string;
}) {
  return (
    <section className={cn("min-w-0", className)}>
      <p className="text-[10px] font-semibold tracking-[0.1em] text-muted-foreground uppercase">
        {label}
      </p>
      <div className="mt-1.5">
        {children ?? (
          <p className="text-xs text-muted-foreground">{empty}</p>
        )}
      </div>
    </section>
  );
}

/** Trader-facing tool call detail: compact request/response inspector. */
export function ToolCallDetailView({
  toolCall,
  skipReason,
  auditFailures,
  className,
}: ToolCallDetailViewProps) {
  const toolName = String(toolCall.tool_name || "").trim();
  const errorText = String(toolCall.error || "").trim();
  const isError = Boolean(errorText && toolCall.success === false);
  const preview = String(toolCall.result_preview || "").trim();
  const inputs = traderToolInputs(toolCall.arguments).filter(
    (row) => !isEmptyParamValue(row.value),
  );
  const result = isError
    ? ({ kind: "text", text: errorText } satisfies FormattedClaim)
    : traderToolResult(preview);
  // A memory tool's result is the trader's own memory: show what Zep returned.
  const memorySearch =
    !isError && hasMemorySearch(toolCall.memory_search)
      ? toolCall.memory_search
      : null;
  const auditError = toolName ? auditFailures?.[toolName] : undefined;

  return (
    <div className={cn("space-y-2.5", className)}>
      {skipReason ? (
        <p className="rounded-lg border border-[var(--amber)]/30 bg-[var(--yellow-wash)] px-3 py-2 text-xs text-[var(--amber)]">
          Skipped: {skipReason.replace(/_/g, " ")}
        </p>
      ) : null}

      {auditError && auditError !== errorText ? (
        <p className="rounded-lg border border-destructive/20 bg-destructive/5 px-3 py-2 text-xs text-destructive">
          {auditError}
        </p>
      ) : null}

      <div className="grid min-w-0 grid-cols-1 items-stretch gap-2.5">
        <Pane label="Input" empty="No input parameters recorded.">
          {inputs.length ? (
            <dl className="space-y-2">
              {inputs.map(({ key, label, value }) => (
                <div key={key} className="min-w-0">
                  <dt className="text-[10px] font-semibold tracking-[0.06em] text-muted-foreground uppercase">
                    {label}
                  </dt>
                  <dd className="mt-0.5 min-w-0 whitespace-pre-wrap break-words font-mono text-[11.5px] leading-relaxed text-foreground/90">
                    {value}
                  </dd>
                </div>
              ))}
            </dl>
          ) : null}
        </Pane>

        <Pane
          label={memorySearch ? "Result · trader memory (Zep)" : "Result"}
          empty="No result recorded."
        >
          {memorySearch ? (
            <MemorySearchPanel search={memorySearch} variant="inline" />
          ) : result.kind === "empty" && !isError ? null : (
            <ProseResult claim={result} />
          )}
        </Pane>
      </div>
    </div>
  );
}
