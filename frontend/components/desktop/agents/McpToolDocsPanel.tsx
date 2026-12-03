"use client";

import { useEffect, useMemo, useState } from "react";
import { ScrollArea } from "@/components/ui/scroll-area";
import {
  defaultDocForTool,
  docsForTool,
  findDocById,
  type McpToolParam,
} from "@/lib/mcpToolDocs";
import { toolBlurb, toolLabel } from "@/lib/agents/toolLabels";
import { paramHint, paramLabel } from "@/lib/agents/toolPlaygroundLabels";
import { cn } from "@/lib/utils";

type McpToolDocsPanelProps = {
  toolName: string;
  /** When set, pin this mode/doc and hide the mode switcher. */
  docId?: string;
  footer?: React.ReactNode;
};

function ParamGroup({
  label,
  params,
}: {
  label: string;
  params: McpToolParam[];
}) {
  if (!params.length) return null;
  return (
    <div className="mt-4 first:mt-3">
      <p className="mb-2.5 text-[12px] font-medium tracking-[0.08em] text-[var(--amber)]/85 uppercase">
        {label}
      </p>
      <ul className="m-0 list-none space-y-4 p-0">
        {params.map((p) => {
          const detail =
            p.description?.trim() ||
            p.hint?.trim() ||
            paramHint(p.name, "Used when your agent calls this tool.");
          return (
            <li
              key={p.name}
              className="grid grid-cols-1 gap-1 sm:grid-cols-[10.5rem_minmax(0,1fr)] sm:gap-x-5"
            >
              <span className="text-[14px] font-medium text-foreground sm:pt-0.5">
                {paramLabel(p.name)}
              </span>
              <div className="flex items-baseline gap-x-3 gap-y-1">
                <p className="min-w-0 flex-1 text-[13px] leading-relaxed text-foreground/70">
                  {detail}
                </p>
                {p.example != null && p.example !== "" ? (
                  <p className="shrink-0 font-mono text-[12px] text-muted-foreground/55">
                    e.g. {String(p.example)}
                  </p>
                ) : p.default != null && p.default !== "" ? (
                  <p className="shrink-0 text-[12px] text-muted-foreground/55">
                    Default: {String(p.default)}
                  </p>
                ) : null}
              </div>
            </li>
          );
        })}
      </ul>
    </div>
  );
}

function AgentCanSet({ params }: { params: McpToolParam[] }) {
  const required = params.filter((p) => p.required);
  const optional = params.filter((p) => !p.required);

  return (
    <section className="mt-6">
      <h3 className="text-[12px] font-medium tracking-[0.1em] text-muted-foreground uppercase">
        What you can set
      </h3>
      {!params.length ? (
        <p className="mt-2 text-[14px] leading-relaxed text-foreground/70">
          Nothing to set. Your agent can use this as-is.
        </p>
      ) : (
        <>
          <ParamGroup label="Required" params={required} />
          <ParamGroup label="Optional" params={optional} />
        </>
      )}
    </section>
  );
}

function AgentGetsBack({ text }: { text: string }) {
  return (
    <section className="mt-6 border-t border-border/40 pt-6">
      <h3 className="text-[12px] font-medium tracking-[0.1em] text-muted-foreground uppercase">
        What you get back
      </h3>
      <p className="mt-2 text-[14px] leading-relaxed text-foreground/70">
        {text}
      </p>
    </section>
  );
}

export function McpToolDocsPanel({
  toolName,
  docId: pinnedDocId,
  footer,
}: McpToolDocsPanelProps) {
  const modes = useMemo(() => docsForTool(toolName), [toolName]);
  const [docId, setDocId] = useState(
    () => pinnedDocId || defaultDocForTool(toolName)?.id || "",
  );

  useEffect(() => {
    setDocId(pinnedDocId || defaultDocForTool(toolName)?.id || "");
  }, [toolName, pinnedDocId]);

  const selected = useMemo(() => {
    if (pinnedDocId) {
      return (
        findDocById(pinnedDocId) ||
        modes.find((m) => m.id === pinnedDocId) ||
        modes[0] ||
        null
      );
    }
    return modes.find((m) => m.id === docId) || modes[0] || null;
  }, [modes, docId, pinnedDocId]);

  if (!selected) {
    return (
      <div className="flex flex-1 flex-col justify-center">
        <p className="text-sm font-medium">No details yet</p>
        <p className="mt-2 text-xs text-muted-foreground">
          Details for this tool are not available yet.
        </p>
      </div>
    );
  }

  const inputParams = selected.parameters.filter((p) => p.name !== "mode");
  const heading = selected.title || toolLabel(toolName);
  const agentHelp =
    selected.agentHelp || selected.summary || toolBlurb(toolName);
  // Prefer trader-facing blurb; fall back to shape notes if missing.
  const resultHelp = selected.resultHelp || selected.resultShape || "";
  const showModeSwitcher = !pinnedDocId && modes.length > 1;

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <h2 className="text-[17px] font-semibold tracking-tight">{heading}</h2>

      <div className="mt-4 rounded-xl border border-[var(--amber)]/20 bg-[var(--amber)]/[0.04] px-3.5 py-3">
        <p className="text-[10px] font-medium tracking-[0.12em] text-[var(--amber)]/80 uppercase">
          When to use this
        </p>
        <p className="mt-1.5 text-[13px] leading-relaxed text-foreground/85">
          {agentHelp}
        </p>
      </div>

      {showModeSwitcher ? (
        <div className="mt-3 flex flex-wrap gap-1.5">
          {modes.map((m) => (
            <button
              key={m.id}
              type="button"
              onClick={() => setDocId(m.id)}
              className={cn(
                "rounded-md px-2.5 py-1 text-[11px] font-medium transition-colors",
                selected.id === m.id
                  ? "bg-[var(--surface-1)] text-foreground"
                  : "text-muted-foreground hover:text-foreground",
              )}
            >
              {m.title || m.mode}
            </button>
          ))}
        </div>
      ) : null}

      <ScrollArea className="library-scroll mt-2 min-h-0 flex-1">
        <div className="pr-3 pb-2">
          <AgentCanSet params={inputParams} />
          <AgentGetsBack text={resultHelp} />
        </div>
      </ScrollArea>

      {footer ? <div className="mt-3 shrink-0 pt-1">{footer}</div> : null}
    </div>
  );
}
