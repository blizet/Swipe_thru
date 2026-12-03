"use client";

import { useCallback, useEffect, useMemo, useState } from "react";
import { useRouter, useSearchParams } from "next/navigation";
import dynamic from "next/dynamic";
import { ArrowDownUp, Pencil, Plus, Search } from "lucide-react";
import {
  fetchAgent,
  fetchAgents,
} from "@/lib/api";
import {
  peekAgentsList,
  readAgentsList,
  setAgentsCacheScope,
  subscribeAgentsCache,
  writeAgent,
  writeAgentsList,
} from "@/lib/agents/agentsCache";
import { useAuth } from "@/lib/auth";
import type { Agent } from "@/lib/types";
import { ChatWorkspace } from "@/components/desktop/ChatWorkspace";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";

const AgentCreatePanel = dynamic(
  () => import("@/components/desktop/agents/AgentCreatePanel").then((module) => module.AgentCreatePanel),
  { ssr: false, loading: () => <p className="p-8 text-sm text-muted-foreground" role="status">Opening agent creator…</p> },
);
const AgentEditPanel = dynamic(
  () => import("@/components/desktop/agents/AgentEditPanel").then((module) => module.AgentEditPanel),
  { ssr: false, loading: () => <p className="p-8 text-sm text-muted-foreground" role="status">Opening agent editor…</p> },
);

type SortKey =
  "name" | "created_at" | "updated_at" | "tools" | "triggers" | "memory";

function toolCount(agent: Agent): number {
  const access = agent.tool_catalog;
  if (Array.isArray(access)) return access.filter(Boolean).length;
  return 0;
}

function triggerCount(agent: Agent): number {
  return (agent.enabled_triggers || []).filter(Boolean).length;
}

function memoryCount(agent: Agent): number {
  const graphs =
    (agent.graphs?.length || 0) > 0
      ? agent.graphs!.length
      : agent.graph_id
        ? 1
        : 0;
  const userGraph = agent.user_graph_priority != null ? 1 : 0;
  return graphs + userGraph;
}

function isProvisioning(agent: Agent | null | undefined): boolean {
  if (!agent) return false;
  const status = String(agent.status || "").toLowerCase();
  return status === "testing";
}

function statusLabel(agent: Agent): string {
  if (isProvisioning(agent)) return "provisioning";
  const status = String(agent.status || "")
    .trim()
    .toLowerCase();
  if (status === "active") return "active";
  if (status === "paused") return "pause";
  if (status === "disabled") return "disabled";
  if (status === "testing") return "testing";
  return status || "unknown";
}

function statusPillClass(label: string): string {
  switch (label) {
    case "active":
      return "border-[var(--green)]/40 bg-[var(--green)]/10 text-[var(--green)]";
    case "provisioning":
    case "testing":
      return "border-[var(--amber)]/40 bg-[var(--amber)]/10 text-[var(--amber)]";
    case "unhealthy":
    case "disabled":
      return "border-[var(--red)]/40 bg-[var(--red)]/10 text-[var(--red)]";
    case "pause":
    default:
      return "border-[var(--amber)]/40 bg-[var(--amber)]/10 text-[var(--amber)]";
  }
}

function toMs(value?: number | string): number | null {
  if (value == null || value === "") return null;
  if (typeof value === "number") {
    return value < 1e12 ? value * 1000 : value;
  }
  const ms = Date.parse(String(value));
  return Number.isFinite(ms) ? ms : null;
}

function formatTimestamp(value?: number | string): string {
  const ms = toMs(value);
  if (ms == null) return "—";
  const d = new Date(ms);
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

function timezoneLabel(): string {
  const offsetMin = -new Date().getTimezoneOffset();
  const sign = offsetMin >= 0 ? "+" : "-";
  const abs = Math.abs(offsetMin);
  const h = Math.floor(abs / 60);
  const m = abs % 60;
  return `UTC${sign}${h}${m ? `:${String(m).padStart(2, "0")}` : ""}`;
}

function SortHeader({
  label,
  active,
  onClick,
}: {
  label: string;
  active?: boolean;
  onClick?: () => void;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      className={cn(
        "inline-flex items-center gap-1.5 text-left text-xs font-medium text-muted-foreground transition-colors hover:text-foreground",
        active && "text-foreground",
      )}
    >
      {label}
      <ArrowDownUp className="size-3 opacity-50" />
    </button>
  );
}

export function AgentsConsole() {
  const router = useRouter();
  const searchParams = useSearchParams();
  const { ready, signedIn, enabled, session, openTrial } = useAuth();
  const cacheScope = session?.user?.id || "anon";
  const [agents, setAgents] = useState<Agent[]>([]);
  const [view, setView] = useState<"browse" | "create-agent" | "edit-agent">(
    "browse",
  );
  const [editingAgentId, setEditingAgentId] = useState<string | null>(null);
  const [query, setQuery] = useState("");
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [sortKey, setSortKey] = useState<SortKey>("updated_at");
  const [sortAsc, setSortAsc] = useState(false);
  const tz = useMemo(() => timezoneLabel(), []);

  // Deep link from the global sidebar's "+ New agent" — auto-open the
  // create-agent view, then drop the param so it doesn't linger in history.
  // Guests only see the trial when they ask to create (not on bare /agents).
  useEffect(() => {
    if (searchParams.get("new") !== "1") return;
    if (enabled && !signedIn) {
      openTrial();
      router.replace("/agents");
      return;
    }
    setView("create-agent");
    router.replace("/agents");
  }, [router, searchParams, enabled, signedIn, openTrial]);

  // Deep link /agents?edit=<id>
  useEffect(() => {
    const editId = searchParams.get("edit");
    if (!editId) return;
    if (enabled && !signedIn) {
      openTrial();
      router.replace("/agents");
      return;
    }
    setEditingAgentId(editId);
    setView("edit-agent");
    router.replace("/agents");
  }, [router, searchParams, enabled, signedIn, openTrial]);

  function openAgentDetail(agentId: string) {
    router.push(`/agents/${encodeURIComponent(agentId)}`);
  }

  function openAgentEdit(agentId: string) {
    setEditingAgentId(agentId);
    setView("edit-agent");
  }

  const reload = useCallback(async () => {
    setError(null);
    setAgentsCacheScope(cacheScope);
    const warm = peekAgentsList();
    if (warm) {
      setAgents(warm);
      setLoading(false);
    } else {
      setLoading(true);
      const cached = await readAgentsList();
      if (cached) {
        setAgents(cached);
        setLoading(false);
      }
    }
    try {
      const agentRows = await fetchAgents();
      setAgents(agentRows);
      void writeAgentsList(agentRows);
    } catch (err) {
      if (!peekAgentsList()) {
        setAgents([]);
        setError(err instanceof Error ? err.message : "Failed to load agents");
      }
    } finally {
      setLoading(false);
    }
  }, [cacheScope]);

  useEffect(() => {
    if (!ready) return;
    if (enabled && !signedIn) {
      setLoading(false);
      setAgents([]);
      setError(null);
      return;
    }
    void reload();
  }, [ready, enabled, signedIn, reload]);

  useEffect(() => {
    return subscribeAgentsCache(() => {
      const next = peekAgentsList();
      if (next) setAgents(next);
    });
  }, []);

  function mergeAgentUpdate(updated: Agent) {
    setAgents((prev) =>
      prev.map((a) =>
        a.agent_id === updated.agent_id ? { ...a, ...updated } : a,
      ),
    );
    void writeAgent(updated);
  }

  const provisioningIds = useMemo(
    () =>
      agents
        .filter(isProvisioning)
        .map((a) => a.agent_id)
        .join(","),
    [agents],
  );

  useEffect(() => {
    if (!provisioningIds) return;
    const ids = provisioningIds.split(",").filter(Boolean);
    let cancelled = false;
    const started = Date.now();
    const maxMs = 180_000;

    const tick = () => {
      if (cancelled || Date.now() - started > maxMs) return;
      void Promise.all(
        ids.map((id) =>
          fetchAgent(id)
            .then((detail) => {
              if (!cancelled) mergeAgentUpdate(detail);
            })
            .catch(() => {
              /* keep last known state */
            }),
        ),
      );
    };

    const timer = window.setInterval(tick, 2500);
    tick();
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [provisioningIds]);

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    const rows = agents.filter((agent) => {
      if (!q) return true;
      const hay = [
        agent.name,
        agent.role,
        agent.status,
        agent.trading_mode,
        agent.user_prompt,
        agent.agent_id,
      ]
        .filter(Boolean)
        .join(" ")
        .toLowerCase();
      return hay.includes(q);
    });

    const dir = sortAsc ? 1 : -1;
    return [...rows].sort((a, b) => {
      switch (sortKey) {
        case "name":
          return (
            dir *
            String(a.name || a.agent_id).localeCompare(
              String(b.name || b.agent_id),
            )
          );
        case "created_at":
          return dir * ((toMs(a.created_at) || 0) - (toMs(b.created_at) || 0));
        case "tools":
          return dir * (toolCount(a) - toolCount(b));
        case "triggers":
          return dir * (triggerCount(a) - triggerCount(b));
        case "memory":
          return dir * (memoryCount(a) - memoryCount(b));
        case "updated_at":
        default:
          return dir * ((toMs(a.updated_at) || 0) - (toMs(b.updated_at) || 0));
      }
    });
  }, [agents, query, sortKey, sortAsc]);

  function toggleSort(key: SortKey) {
    if (sortKey === key) {
      setSortAsc((v) => !v);
    } else {
      setSortKey(key);
      setSortAsc(key === "name");
    }
  }

  if (view === "create-agent") {
    return (
      <div className="box-border flex min-h-0 flex-1 flex-col overflow-hidden bg-[var(--bg)] py-0 pr-0 pl-3">
        <AgentCreatePanel
          embedded={false}
          onCancel={() => setView("browse")}
          onCreated={(agent) => {
            setAgents((prev) => [
              agent,
              ...prev.filter((a) => a.agent_id !== agent.agent_id),
            ]);
            void writeAgent(agent);
            setView("browse");
            openAgentDetail(agent.agent_id);
          }}
        />
      </div>
    );
  }

  if (view === "edit-agent" && editingAgentId) {
    return (
      <div className="box-border flex min-h-0 flex-1 flex-col overflow-hidden bg-[var(--bg)] py-0 pr-0 pl-3">
        <AgentEditPanel
          agentId={editingAgentId}
          embedded={false}
          onCancel={() => {
            setEditingAgentId(null);
            setView("browse");
          }}
          onSaved={(agent) => {
            setAgents((prev) =>
              prev.map((a) => (a.agent_id === agent.agent_id ? agent : a)),
            );
            void writeAgent(agent);
            setEditingAgentId(null);
            setView("browse");
          }}
          onDeleted={(deletedId) => {
            setAgents((prev) => prev.filter((a) => a.agent_id !== deletedId));
            setEditingAgentId(null);
            setView("browse");
          }}
        />
      </div>
    );
  }

  return (
    <div className="box-border flex min-h-0 flex-1 flex-col overflow-hidden bg-[var(--bg)] py-0 pr-0 pl-3">
      <ChatWorkspace
        hideChatPane
        rightPanelLabel="Agents"
        rightPanel={
          <section
            className="flex h-full min-h-0 flex-1 flex-col"
            aria-label="Agents"
          >
            <header className="flex h-14 shrink-0 items-center gap-3 border-b border-border/80 px-4">
              <div className="relative min-w-0 flex-1">
                <Search className="pointer-events-none absolute top-1/2 left-3 size-3.5 -translate-y-1/2 text-muted-foreground" />
                <input
                  type="search"
                  value={query}
                  onChange={(e) => setQuery(e.target.value)}
                  placeholder="Search agents…"
                  className="h-8 w-full max-w-md rounded-lg border border-border bg-[var(--black)]/50 pr-3 pl-9 text-sm outline-none placeholder:text-muted-foreground focus:border-[var(--amber)]/40"
                  aria-label="Search agents"
                />
              </div>
              <Button
                type="button"
                data-tour="agents-new-button"
                size="sm"
                variant="default"
                className="h-8 rounded-lg"
                onClick={() => {
                  if (enabled && !signedIn) {
                    openTrial();
                    return;
                  }
                  setView("create-agent");
                }}
              >
                <Plus className="size-4" />
                New agent
              </Button>
            </header>

            {error ? (
              <p className="border-b border-border px-4 py-2 text-sm text-destructive">
                {error}
              </p>
            ) : null}

            <div className="min-h-0 min-w-0 flex-1 overflow-auto">
              <table className="w-full min-w-[720px] border-collapse text-sm">
                <thead className="sticky top-0 z-[1] bg-[var(--surface-1)]/95 backdrop-blur">
                  <tr className="border-b border-border/70">
                    <th className="px-4 py-3 text-left font-normal">
                      <SortHeader
                        label="Name"
                        active={sortKey === "name"}
                        onClick={() => toggleSort("name")}
                      />
                    </th>
                    <th className="hidden px-3 py-3 text-left font-normal 2xl:table-cell">
                      <SortHeader
                        label={`Created at (${tz})`}
                        active={sortKey === "created_at"}
                        onClick={() => toggleSort("created_at")}
                      />
                    </th>
                    <th className="px-3 py-3 text-left font-normal">
                      <SortHeader
                        label="Last updated"
                        active={sortKey === "updated_at"}
                        onClick={() => toggleSort("updated_at")}
                      />
                    </th>
                    <th className="px-3 py-3 text-left font-normal">
                      <SortHeader
                        label="Tools"
                        active={sortKey === "tools"}
                        onClick={() => toggleSort("tools")}
                      />
                    </th>
                    <th className="px-3 py-3 text-left font-normal">
                      <SortHeader
                        label="Triggers"
                        active={sortKey === "triggers"}
                        onClick={() => toggleSort("triggers")}
                      />
                    </th>
                    <th className="px-3 py-3 text-left font-normal">
                      <SortHeader
                        label="Memory"
                        active={sortKey === "memory"}
                        onClick={() => toggleSort("memory")}
                      />
                    </th>
                    <th className="px-3 py-3 text-left font-normal">
                      <span className="text-[12px] text-muted-foreground">
                        Status
                      </span>
                    </th>
                    <th className="px-3 py-3 text-right font-normal">
                      <span className="sr-only">Actions</span>
                    </th>
                  </tr>
                </thead>
                <tbody>
                  {loading ? (
                    <tr>
                      <td
                        colSpan={8}
                        className="px-4 py-16 text-center text-muted-foreground"
                      >
                        Loading agents…
                      </td>
                    </tr>
                  ) : !filtered.length ? (
                    <tr>
                      <td
                        colSpan={8}
                        className="px-4 py-16 text-center text-muted-foreground"
                      >
                        {agents.length
                          ? "No agents match this filter."
                          : "No agents yet. Launch one to get started."}
                      </td>
                    </tr>
                  ) : (
                    filtered.map((agent) => {
                      const label = statusLabel(agent);
                      return (
                        <tr
                          key={agent.agent_id}
                          role="row"
                          aria-label={`Open ${agent.name || agent.agent_id}`}
                          tabIndex={0}
                          onClick={() => openAgentDetail(agent.agent_id)}
                          onKeyDown={(e) => {
                            if (e.key === "Enter" || e.key === " ") {
                              e.preventDefault();
                              openAgentDetail(agent.agent_id);
                            }
                          }}
                          className="cursor-pointer border-b border-border/50 transition-colors hover:bg-[var(--surface-1)]/60"
                        >
                          <td className="max-w-[220px] truncate px-4 py-3.5 font-mono text-[13px] tracking-tight">
                            {agent.name || agent.agent_id}
                          </td>
                          <td className="hidden px-3 py-3.5 font-mono text-[12px] tabular-nums text-muted-foreground 2xl:table-cell">
                            {formatTimestamp(agent.created_at)}
                          </td>
                          <td className="px-3 py-3.5 font-mono text-[12px] tabular-nums text-muted-foreground">
                            {formatTimestamp(
                              agent.updated_at || agent.created_at,
                            )}
                          </td>
                          <td className="px-3 py-3.5 font-mono text-[12px] tabular-nums text-muted-foreground">
                            {toolCount(agent)}
                          </td>
                          <td className="px-3 py-3.5 font-mono text-[12px] tabular-nums text-muted-foreground">
                            {triggerCount(agent)}
                          </td>
                          <td className="px-3 py-3.5 font-mono text-[12px] tabular-nums text-muted-foreground">
                            {memoryCount(agent)}
                          </td>
                          <td className="px-3 py-3.5">
                            <span
                              className={cn(
                                "inline-flex items-center rounded-full border px-2 py-0.5 text-[11px] font-medium tracking-wide",
                                statusPillClass(label),
                              )}
                            >
                              {label}
                            </span>
                          </td>
                          <td className="px-3 py-3.5 text-right">
                            <Button
                              type="button"
                              variant="ghost"
                              size="icon"
                              aria-label={`Edit ${agent.name || agent.agent_id}`}
                              title="Edit config"
                              className="size-8 rounded-full text-muted-foreground hover:text-foreground"
                              onClick={(e) => {
                                e.stopPropagation();
                                openAgentEdit(agent.agent_id);
                              }}
                            >
                              <Pencil className="size-3.5" />
                            </Button>
                          </td>
                        </tr>
                      );
                    })
                  )}
                </tbody>
              </table>
            </div>
          </section>
        }
      ></ChatWorkspace>
    </div>
  );
}
