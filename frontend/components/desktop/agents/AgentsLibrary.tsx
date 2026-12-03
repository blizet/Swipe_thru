"use client";

import { useEffect, useMemo, useState } from "react";
import { createPortal } from "react-dom";
import { useRouter } from "next/navigation";
import dynamic from "next/dynamic";
import { Pencil, Plus, Search, X } from "lucide-react";
import {
  createTrigger,
  deleteTrigger,
  fetchAgentSchema,
  fetchTriggers,
  patchTriggerLifecycle,
  updateTrigger,
} from "@/lib/api";
import {
  peekCatalogSchema,
  peekCatalogTriggers,
  readCatalogSchema,
  readCatalogTriggers,
  setAgentsCacheScope,
  subscribeAgentsCache,
  writeCatalogSchema,
  writeCatalogTriggers,
} from "@/lib/agents/agentsCache";
import { useAuth } from "@/lib/auth";
import { DEFAULT_TRIGGERS, defaultTriggerId, type DefaultTrigger } from "@/lib/agents/defaultTriggers";
import type { AgentDeploySchema, AgentTrigger } from "@/lib/types";
import { Button } from "@/components/ui/button";
import { ScrollArea } from "@/components/ui/scroll-area";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import type { defaultDocForTool } from "@/lib/mcpToolDocs";
import {
  capabilityLabel,
  compareCapabilities,
  toolBlurb,
  toolLabel,
} from "@/lib/agents/toolLabels";
import { cn } from "@/lib/utils";

const TriggerCreatePanel = dynamic(
  () => import("@/components/desktop/agents/TriggerCreatePanel").then((module) => module.TriggerCreatePanel),
  { ssr: false, loading: () => <p className="p-6 text-sm text-muted-foreground" role="status">Opening trigger editor…</p> },
);
const TriggerDetailPanel = dynamic(
  () => import("@/components/desktop/agents/TriggerDetailPanel").then((module) => module.TriggerDetailPanel),
  { ssr: false, loading: () => <p className="p-6 text-sm text-muted-foreground" role="status">Loading trigger details…</p> },
);

export type LibraryKind = "tools" | "triggers";

type AgentsLibraryProps = {
  kind?: LibraryKind;
  initialSelectedTriggerId?: string | null;
  initialCreating?: boolean;
  selection?: {
    tools: string[];
    triggers: string[];
    onToggleTool: (id: string) => void;
    onToggleTrigger: (id: string) => void;
  };
};

type ToolListItem = {
  /** Primary docs id (or tool name) — e.g. find_markets */
  listId: string;
  /** Backend tool name — same id as agent creation catalog */
  toolName: string;
  title: string;
  summary: string;
  capability: string;
  meta: string;
  /** Base CP cost per call; shown on the card. */
  cp: number;
  cpHint?: string;
  /** Never billed; the card reads "Free" instead of a price. */
  free: boolean;
};

function toMs(value?: number | string): number | null {
  if (value == null || value === "") return null;
  if (typeof value === "number") {
    return value < 1e12 ? value * 1000 : value;
  }
  const ms = Date.parse(String(value));
  return Number.isFinite(ms) ? ms : null;
}

const TRIGGER_TYPES = [
  { value: "news", label: "News" },
  { value: "market", label: "Market" },
  { value: "twitter", label: "Twitter" },
  { value: "wallet", label: "Wallet" },
] as const;

function triggerTypeKey(row: AgentTrigger): string {
  return String(row.source_type || "").trim().toLowerCase();
}

function triggerTypeLabel(row: AgentTrigger): string {
  const key = triggerTypeKey(row);
  return TRIGGER_TYPES.find((type) => type.value === key)?.label || key || "—";
}

/** Filled dot when the trigger is both enabled and in the active lifecycle. */
function triggerIsLive(row: AgentTrigger): boolean {
  if (row.enabled === false) return false;
  const life = String(row.lifecycle || "active").trim().toLowerCase();
  return life === "active";
}

/** Catalog row shown before the user resumes it onto their account. */
function previewTrigger(template: DefaultTrigger, telegramNotify = true): AgentTrigger {
  return {
    trigger_id: "",
    name: template.name,
    source_type: template.sourceType,
    enabled: false,
    lifecycle: "ready",
    telegram_notify: telegramNotify,
    thesis_text: template.description,
    raw_config: {
      form: {
        ...template.form,
        description: template.description,
        sourceType: template.sourceType,
        telegram_notify: telegramNotify,
      },
    },
  };
}

function savedTriggerForm(row: AgentTrigger): Record<string, unknown> {
  const outer = (row.raw_config || {}) as Record<string, unknown>;
  const form = outer.form;
  if (form && typeof form === "object") return { ...(form as Record<string, unknown>) };
  return { ...outer };
}

function withTelegramNotify(row: AgentTrigger, next: boolean): AgentTrigger {
  const outer = { ...((row.raw_config || {}) as Record<string, unknown>) };
  const nested = outer.form && typeof outer.form === "object";
  const form = {
    ...(nested ? (outer.form as Record<string, unknown>) : outer),
    telegram_notify: next,
  };
  return {
    ...row,
    telegram_notify: next,
    raw_config: nested ? { ...outer, form } : form,
  };
}

export function AgentsLibrary({
  kind = "tools",
  initialSelectedTriggerId = null,
  initialCreating = false,
  selection,
}: AgentsLibraryProps) {
  const router = useRouter();
  const { signedIn, session, openTrial } = useAuth();
  const cacheScope = session?.user?.id || "anon";

  const [boot] = useState(() => {
    setAgentsCacheScope(cacheScope);
    return {
      schema: kind === "tools" ? peekCatalogSchema() : null,
      triggers: kind === "triggers" ? peekCatalogTriggers() || [] : [],
    };
  });

  const [schema, setSchema] = useState<AgentDeploySchema | null>(boot.schema);
  const [toolDocLookup, setToolDocLookup] = useState<typeof defaultDocForTool | null>(null);
  const [triggers, setTriggers] = useState<AgentTrigger[]>(boot.triggers);
  const [loading, setLoading] = useState(() =>
    kind === "tools" ? !boot.schema : !boot.triggers.length,
  );
  const [query, setQuery] = useState("");
  const [triggerTypeFilter, setTriggerTypeFilter] = useState<string | null>(null);
  const [activeCapability, setActiveCapability] = useState<string | null>(null);
  const [creatingTrigger, setCreatingTrigger] = useState(
    () => kind === "triggers" && initialCreating,
  );
  const [editingTrigger, setEditingTrigger] = useState<AgentTrigger | null>(
    null,
  );
  const [deletingTriggerId, setDeletingTriggerId] = useState<string | null>(
    null,
  );
  const [triggerDeleteError, setTriggerDeleteError] = useState<string | null>(
    null,
  );
  const [deleteConfirmName, setDeleteConfirmName] = useState("");
  const [deletePromptOpen, setDeletePromptOpen] = useState(false);
  const [resumingDefaultId, setResumingDefaultId] = useState<string | null>(null);
  const [resumeError, setResumeError] = useState<string | null>(null);
  const [triggerLoadError, setTriggerLoadError] = useState(false);
  const [starterTelegram, setStarterTelegram] = useState<Record<string, boolean>>({});
  const [telegramBusy, setTelegramBusy] = useState(false);
  const [telegramError, setTelegramError] = useState<string | null>(null);

  useEffect(() => {
    if (kind !== "tools") return;
    let active = true;
    void import("@/lib/mcpToolDocs")
      .then((module) => {
        if (active) setToolDocLookup(() => module.defaultDocForTool);
      })
      .catch(() => {});
    return () => {
      active = false;
    };
  }, [kind]);

  useEffect(() => {
    return subscribeAgentsCache(() => {
      if (kind === "tools") {
        const nextSchema = peekCatalogSchema();
        if (nextSchema) setSchema(nextSchema);
      } else {
        const nextTriggers = peekCatalogTriggers();
        if (nextTriggers) setTriggers(nextTriggers);
      }
    });
  }, [kind]);

  useEffect(() => {
    let cancelled = false;
    (async () => {
      setAgentsCacheScope(cacheScope);
      if (kind === "triggers" && !signedIn) {
        setTriggers([]);
        setLoading(false);
        setTriggerLoadError(false);
        return;
      }

      const warmSchema = kind === "tools" ? peekCatalogSchema() : null;
      const warmTriggers = kind === "triggers" ? peekCatalogTriggers() : null;
      if (warmSchema) setSchema(warmSchema);
      if (warmTriggers) setTriggers(warmTriggers);

      const [cachedSchema, cachedTriggers] = await Promise.all([
        kind !== "tools" ? Promise.resolve(null) : warmSchema
          ? Promise.resolve(warmSchema)
          : readCatalogSchema().catch(() => null),
        kind !== "triggers" ? Promise.resolve(null) : warmTriggers
          ? Promise.resolve(warmTriggers)
          : readCatalogTriggers().catch(() => null),
      ]);
      if (cancelled) return;

      if (cachedSchema) {
        setSchema(cachedSchema);
        setLoading(false);
      }
      if (cachedTriggers) {
        setTriggers(cachedTriggers);
        setLoading(false);
      }
      if (!cachedSchema && !cachedTriggers?.length) {
        setLoading(true);
      }

      try {
        const [schemaRes, triggerRows] = await Promise.all([
          kind === "tools" ? fetchAgentSchema().catch(() => null) : Promise.resolve(null),
          kind === "triggers" ? fetchTriggers().catch(() => null) : Promise.resolve(null),
        ]);
        if (cancelled) return;
        if (schemaRes) {
          setSchema(schemaRes);
          void writeCatalogSchema(schemaRes);
        }
        if (triggerRows) {
          setTriggers(triggerRows);
          void writeCatalogTriggers(triggerRows);
          setTriggerLoadError(false);
        } else if (kind === "triggers") {
          setTriggerLoadError(true);
        }
        if (!schemaRes && !triggerRows && !cachedSchema && !cachedTriggers?.length) {
          setSchema(null);
          setTriggers([]);
        }
      } catch {
        if (!cancelled && !cachedSchema && !cachedTriggers?.length) {
          setSchema(null);
          setTriggers([]);
        }
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [cacheScope, kind, signedIn]);

  const toolRows = useMemo(() => schema?.catalog?.tools || [], [schema]);

  /** Same tools as agent creation (one row per catalog tool; modes stay in docs panel). */
  const expandedCatalog = useMemo(() => {
    const items: ToolListItem[] = [];
    for (const row of toolRows) {
      const cap = row.capability || "other";
      const primary = toolDocLookup?.(row.name);
      items.push({
        listId: primary?.id || row.name,
        toolName: row.name,
        title: toolLabel(row.name),
        summary: primary?.agentHelp || primary?.summary || toolBlurb(row.name),
        capability: primary?.capability || cap,
        meta: capabilityLabel(primary?.capability || cap),
        cp: primary?.cp ?? 0,
        cpHint: primary?.cpHint,
        free: primary?.free ?? false,
      });
    }
    return items;
  }, [toolRows, toolDocLookup]);

  const q = query.trim().toLowerCase();

  const toolList = useMemo(() => {
    return expandedCatalog.filter((item) => {
      if (!q) return true;
      const haystack =
        `${item.title} ${item.summary} ${item.toolName} ${item.listId} ${item.meta}`.toLowerCase();
      return haystack.includes(q);
    });
  }, [expandedCatalog, q]);

  const sortedToolList = useMemo(() => {
    return [...toolList].sort((a, b) => {
      const byCap = compareCapabilities(a.capability, b.capability);
      if (byCap !== 0) return byCap;
      return a.title.localeCompare(b.title);
    });
  }, [toolList]);

  const capGroups = useMemo(() => {
    const byCap = new Map<string, ToolListItem[]>();
    for (const row of toolList) {
      const list = byCap.get(row.capability) || [];
      list.push(row);
      byCap.set(row.capability, list);
    }
    return [...byCap.keys()]
      .sort(compareCapabilities)
      .map((capability) => ({
        capability,
        label: capabilityLabel(capability),
        count: byCap.get(capability)!.length,
      }));
  }, [toolList]);

  const visibleTools = useMemo(
    () =>
      activeCapability
        ? sortedToolList.filter((row) => row.capability === activeCapability)
        : sortedToolList,
    [sortedToolList, activeCapability],
  );

  const defaultRows = useMemo(
    () => DEFAULT_TRIGGERS.map((template) => ({
      template,
      owned: triggers.find((row) => defaultTriggerId(row.raw_config) === template.id) || null,
    })),
    [triggers],
  );

  const visibleDefaults = useMemo(() => defaultRows.filter(({ template }) => {
    if (triggerTypeFilter && template.sourceType !== triggerTypeFilter) return false;
    if (!q) return true;
    return `${template.name} ${template.sourceType} ${template.description}`.toLowerCase().includes(q);
  }), [defaultRows, q, triggerTypeFilter]);

  const triggerList = useMemo(() => {
    const rows = triggers.filter((row) => {
      if (defaultTriggerId(row.raw_config)) return false;
      if (triggerTypeFilter && triggerTypeKey(row) !== triggerTypeFilter) {
        return false;
      }
      if (!q) return true;
      const haystack =
        `${row.name || ""} ${row.trigger_id} ${row.source_type || ""} ${triggerTypeLabel(row)}`.toLowerCase();
      return haystack.includes(q);
    });
    return [...rows].sort((a, b) => {
      const aMs = toMs(a.updated_at) || toMs(a.created_at) || 0;
      const bMs = toMs(b.updated_at) || toMs(b.created_at) || 0;
      return bMs - aMs;
    });
  }, [triggers, q, triggerTypeFilter]);

  const requestedTriggerId =
    kind === "triggers" ? initialSelectedTriggerId || null : null;
  const selectedDefault =
    kind !== "triggers" || creatingTrigger
      ? null
      : requestedTriggerId
        ? defaultRows.find(({ template, owned }) =>
            template.id === requestedTriggerId || owned?.trigger_id === requestedTriggerId,
          ) || null
        : visibleDefaults[0] || null;
  const selectedTriggerId =
    kind !== "triggers"
      ? null
      : requestedTriggerId ||
        (creatingTrigger ? null : selectedDefault?.template.id || triggerList[0]?.trigger_id || null);

  const selectedTrigger = useMemo(
    () =>
      selectedDefault?.owned ||
      triggers.find((row) => row.trigger_id === selectedTriggerId) || null,
    [triggers, selectedTriggerId, selectedDefault],
  );
  const detailTrigger =
    selectedTrigger ??
    (selectedDefault
      ? previewTrigger(
          selectedDefault.template,
          starterTelegram[selectedDefault.template.id] ?? true,
        )
      : null);

  useEffect(() => {
    if (!deletePromptOpen) return;
    function onKey(event: KeyboardEvent) {
      if (event.key !== "Escape" || deletingTriggerId) return;
      setDeletePromptOpen(false);
      setDeleteConfirmName("");
      setTriggerDeleteError(null);
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [deletePromptOpen, deletingTriggerId]);

  function isSelected(toolName: string): boolean {
    if (!selection) return false;
    if (kind === "tools") return selection.tools.includes(toolName);
    return selection.triggers.includes(toolName);
  }

  function toggleSelected(toolName: string) {
    if (!selection) return;
    if (kind === "tools") selection.onToggleTool(toolName);
    else selection.onToggleTrigger(toolName);
  }

  function selectTrigger(id: string) {
    setDeleteConfirmName("");
    setTriggerDeleteError(null);
    setDeletePromptOpen(false);
    setResumeError(null);
    setTelegramError(null);
    router.push(`/triggers?id=${encodeURIComponent(id)}`);
  }

  async function resumeDefault(templateId: string) {
    if (!signedIn) {
      openTrial();
      return;
    }
    if (triggerLoadError || loading || resumingDefaultId) return;
    const row = defaultRows.find(({ template }) => template.id === templateId);
    if (!row || (row.owned && triggerIsLive(row.owned))) return;
    setResumingDefaultId(templateId);
    setResumeError(null);
    try {
      const trigger = row.owned
        ? await patchTriggerLifecycle(row.owned.trigger_id, "active")
        : (await createTrigger({
            ...row.template.form,
            name: row.template.name,
            sourceType: row.template.sourceType,
            description: row.template.description,
            default_trigger_id: row.template.id,
            telegram_notify: starterTelegram[row.template.id] ?? true,
            enabled: true,
          })).trigger;
      setTriggers((prev) => {
        const next = [trigger, ...prev.filter((item) => item.trigger_id !== trigger.trigger_id)];
        void writeCatalogTriggers(next);
        return next;
      });
    } catch (error) {
      setResumeError(error instanceof Error ? error.message : "Could not resume this trigger.");
    } finally {
      setResumingDefaultId(null);
    }
  }

  async function resumeOwned(row: AgentTrigger) {
    if (triggerIsLive(row) || resumingDefaultId) return;
    setResumingDefaultId(row.trigger_id);
    setResumeError(null);
    try {
      const trigger = await patchTriggerLifecycle(row.trigger_id, "active");
      setTriggers((prev) => {
        const next = prev.map((item) =>
          item.trigger_id === trigger.trigger_id ? trigger : item,
        );
        void writeCatalogTriggers(next);
        return next;
      });
    } catch (error) {
      setResumeError(error instanceof Error ? error.message : "Could not resume this trigger.");
    } finally {
      setResumingDefaultId(null);
    }
  }

  async function pauseOwned(row: AgentTrigger) {
    if (!triggerIsLive(row) || resumingDefaultId) return;
    setResumingDefaultId(row.trigger_id);
    setResumeError(null);
    try {
      const trigger = await patchTriggerLifecycle(row.trigger_id, "paused");
      setTriggers((prev) => {
        const next = prev.map((item) =>
          item.trigger_id === trigger.trigger_id ? trigger : item,
        );
        void writeCatalogTriggers(next);
        return next;
      });
    } catch (error) {
      setResumeError(error instanceof Error ? error.message : "Could not pause this trigger.");
    } finally {
      setResumingDefaultId(null);
    }
  }

  function setStatus(active: boolean) {
    if (active) {
      if (selectedDefault) void resumeDefault(selectedDefault.template.id);
      else if (selectedTrigger) void resumeOwned(selectedTrigger);
      return;
    }
    if (selectedTrigger) void pauseOwned(selectedTrigger);
  }

  async function setTelegram(next: boolean) {
    setTelegramError(null);
    if (selectedDefault && !selectedTrigger) {
      setStarterTelegram((prev) => ({ ...prev, [selectedDefault.template.id]: next }));
      return;
    }
    if (!selectedTrigger?.trigger_id) return;
    const previous = selectedTrigger;
    const form = savedTriggerForm(previous);
    const name = String(previous.name || form.name || "").trim();
    if (!name) {
      setTelegramError("Could not update Telegram for this trigger.");
      return;
    }
    setTelegramBusy(true);
    setTriggers((prev) => {
      const updated = prev.map((item) =>
        item.trigger_id === previous.trigger_id ? withTelegramNotify(item, next) : item,
      );
      void writeCatalogTriggers(updated);
      return updated;
    });
    try {
      const { trigger } = await updateTrigger(previous.trigger_id, {
        ...form,
        name,
        sourceType: form.sourceType || form.source_type || previous.source_type,
        enabled: previous.enabled !== false,
        telegram_notify: next,
      });
      setTriggers((prev) => {
        const updated = prev.map((item) =>
          item.trigger_id === trigger.trigger_id ? trigger : item,
        );
        void writeCatalogTriggers(updated);
        return updated;
      });
    } catch (error) {
      setTriggers((prev) => {
        const updated = prev.map((item) =>
          item.trigger_id === previous.trigger_id ? previous : item,
        );
        void writeCatalogTriggers(updated);
        return updated;
      });
      setTelegramError(
        error instanceof Error ? error.message : "Could not update Telegram for this trigger.",
      );
    } finally {
      setTelegramBusy(false);
    }
  }

  async function removeTrigger(trigger: AgentTrigger) {
    const label = trigger.name || trigger.trigger_id;
    if (deleteConfirmName.trim() !== label) return;

    setDeletingTriggerId(trigger.trigger_id);
    setTriggerDeleteError(null);
    try {
      await deleteTrigger(trigger.trigger_id);
      setTriggers((prev) => {
        const next = prev.filter((row) => row.trigger_id !== trigger.trigger_id);
        void writeCatalogTriggers(next);
        return next;
      });
      setDeletePromptOpen(false);
      setDeleteConfirmName("");
      router.push("/triggers");
    } catch (error) {
      setTriggerDeleteError(
        error instanceof Error ? error.message : "Failed to delete trigger.",
      );
    } finally {
      setDeletingTriggerId(null);
    }
  }

  return (
    <div className="box-border flex min-h-0 flex-1 flex-col overflow-hidden bg-[var(--bg)] py-0 pr-0 pl-3">
    <section className="library-shell relative flex min-h-0 w-full flex-1 flex-col overflow-hidden rounded-l-[2rem] rounded-r-none border border-r-0 border-black/15 bg-white">
      {kind === "tools" ? (
        <div className="flex h-14 shrink-0 items-center gap-3 border-b border-border/80 px-4">
          <div className="relative min-w-0 max-w-md flex-1">
            <Search className="pointer-events-none absolute top-1/2 left-3 size-3.5 -translate-y-1/2 text-muted-foreground" />
            <input
              type="search"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="Search tools…"
              className="h-8 w-full rounded-lg border border-border bg-[var(--black)]/50 pr-3 pl-9 text-sm outline-none placeholder:text-muted-foreground focus:border-[var(--amber)]/40"
              aria-label="Search tools"
            />
          </div>
        </div>
      ) : null}

      {kind === "triggers" ? (
        <div className="flex min-h-0 flex-1">
          <aside className="flex w-[28rem] shrink-0 flex-col border-r border-[#E5E5E5]">
            <div className="flex shrink-0 flex-col gap-2 border-b border-[#E5E5E5] px-5 pt-6 pb-4">
              <div className="flex items-center gap-2">
                <div className="relative min-w-0 flex-1">
                  <Search className="pointer-events-none absolute top-1/2 left-2.5 size-3.5 -translate-y-1/2 text-muted-foreground" />
                  <input
                    type="search"
                    value={query}
                    onChange={(e) => setQuery(e.target.value)}
                    placeholder="Search triggers…"
                    className="h-8 w-full rounded-lg border border-border bg-[var(--black)]/50 pr-3 pl-8 text-sm outline-none placeholder:text-muted-foreground focus:border-[var(--amber)]/40"
                    aria-label="Search triggers"
                  />
                </div>
                <Button
                  type="button"
                  variant="outline"
                  // Guests fill the form too; its footer asks them to sign in.
                  onClick={() => setCreatingTrigger(true)}
                  className="h-8 shrink-0 rounded-lg border-[2px] border-solid border-[#0B0B0C] bg-[#48A8D0] px-2.5 text-[13px] text-[#0B0B0C] shadow-none hover:bg-[#3A96BC] hover:text-[#0B0B0C]"
                >
                  <Plus className="size-3.5" />
                  New trigger
                </Button>
              </div>
              <Select
                value={triggerTypeFilter ?? "all"}
                onValueChange={(value) =>
                  setTriggerTypeFilter(value === "all" ? null : value)
                }
              >
                <SelectTrigger
                  size="sm"
                  aria-label="Filter by trigger type"
                  className="h-8 w-full border-border bg-[var(--black)]/50 text-[13px]"
                >
                  <SelectValue />
                </SelectTrigger>
                <SelectContent position="popper" align="start">
                  <SelectItem value="all">All</SelectItem>
                  {TRIGGER_TYPES.map((type) => (
                    <SelectItem key={type.value} value={type.value}>
                      {type.label}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
            <ScrollArea className="library-scroll min-h-0 flex-1">
              <div className="px-4 pt-5 pb-2">
                {visibleDefaults.length ? (
                  <p className="px-2 pb-2 text-[15px] font-bold tracking-wide text-[#274B92] uppercase">
                    Starter triggers
                  </p>
                ) : null}
                {visibleDefaults.map(({ template }) => {
                  const active = selectedDefault?.template.id === template.id;
                  return (
                    <button
                      key={template.id}
                      type="button"
                      aria-current={active ? "true" : undefined}
                      aria-label={template.name}
                      onClick={() => selectTrigger(template.id)}
                      className={cn(
                        "flex w-full items-center gap-2 rounded-lg px-2 py-1.5 text-left transition-colors",
                        active ? "font-medium text-[#0B0B0C]" : "text-[#0B0B0C] hover:bg-[#F5F5F5]",
                      )}
                    >
                      <span className={cn(
                        "min-w-0 flex-1 truncate border-l-2 pl-2 text-[13.5px] uppercase",
                        active ? "border-[#48A8D0]" : "border-transparent",
                      )}>
                        {template.name}
                      </span>
                    </button>
                  );
                })}
                {triggerList.length ? (
                  <p className="px-2 pt-5 pb-2 text-[15px] font-bold tracking-wide text-[#274B92] uppercase">
                    Custom triggers
                  </p>
                ) : null}
                {triggerList.map((row) => {
                  const active = row.trigger_id === selectedTriggerId;
                  const name = row.name || row.trigger_id;
                  return (
                    <button
                      key={row.trigger_id}
                      type="button"
                      aria-current={active ? "true" : undefined}
                      aria-label={name}
                      onClick={() => selectTrigger(row.trigger_id)}
                      className={cn(
                        "flex w-full items-center gap-2 rounded-lg px-2 py-1.5 text-left transition-colors",
                        active ? "font-medium text-[#0B0B0C]" : "text-[#0B0B0C] hover:bg-[#F5F5F5]",
                      )}
                    >
                      <span className={cn(
                        "min-w-0 flex-1 truncate border-l-2 pl-2 text-[13.5px] uppercase",
                        active ? "border-[#48A8D0]" : "border-transparent",
                      )}>
                        {name}
                      </span>
                    </button>
                  );
                })}
                {!visibleDefaults.length && !triggerList.length && !loading ? (
                  <p className="px-2 py-6 text-sm text-muted-foreground">
                    {triggerTypeFilter ? "No triggers in this category." : "No triggers match this filter."}
                  </p>
                ) : null}
              </div>
            </ScrollArea>
          </aside>

          <div className="flex min-h-0 min-w-0 flex-1 flex-col">
            {detailTrigger ? (
              <div className="flex min-h-0 flex-1 flex-col overflow-hidden px-6 py-5">
                  {triggerLoadError && !selectedTrigger ? (
                    <p className="mb-3 text-sm text-red-700" role="alert">
                      Your triggers could not be loaded. Refresh this page before resuming.
                    </p>
                  ) : null}
                  {resumeError ? <p className="mb-3 text-sm text-red-700" role="alert">{resumeError}</p> : null}
                  {telegramError ? <p className="mb-3 text-sm text-red-700" role="alert">{telegramError}</p> : null}
                  <TriggerDetailPanel
                    trigger={detailTrigger}
                    onTelegramChange={(next) => void setTelegram(next)}
                    telegramBusy={telegramBusy}
                    statusLive={selectedTrigger ? triggerIsLive(selectedTrigger) : false}
                    statusBusy={
                      Boolean(resumingDefaultId) ||
                      loading ||
                      (Boolean(triggerLoadError) && !selectedTrigger)
                    }
                    onStatusChange={setStatus}
                    actions={
                      selectedTrigger ? (
                      <div className="flex items-center gap-2">
                        <Button
                          type="button"
                          variant="low"
                          className="h-8 px-2.5 text-[13px]"
                          onClick={() => setEditingTrigger(selectedTrigger)}
                        >
                          <Pencil className="size-3.5" />
                          Edit
                        </Button>
                      </div>
                      ) : undefined
                    }
                    footer={
                      selectedTrigger ? (
                        selection ? (
                        <Button
                          type="button"
                          className={cn(
                            "h-9 w-full rounded-lg text-sm",
                            isSelected(selectedTrigger.trigger_id)
                              ? "border border-[var(--amber)]/35 bg-transparent text-[var(--amber)]/90 hover:bg-black/[0.04]"
                              : "border border-[var(--amber)]/45 bg-transparent text-[var(--amber)]/90 hover:bg-black/[0.04]",
                          )}
                          onClick={() =>
                            toggleSelected(selectedTrigger.trigger_id)
                          }
                        >
                          {isSelected(selectedTrigger.trigger_id)
                            ? "Remove from agent"
                            : "Add to agent"}
                        </Button>
                        ) : (
                        <div className="flex justify-end">
                          <Button
                            type="button"
                            variant="destructive"
                            className="h-9 w-fit rounded-lg border-[var(--red)] bg-white px-4 text-[var(--red)] hover:bg-[var(--red)]/10 hover:text-[var(--red)]"
                            onClick={() => {
                              setDeleteConfirmName("");
                              setTriggerDeleteError(null);
                              setDeletePromptOpen(true);
                            }}
                          >
                            Delete trigger
                          </Button>
                        </div>
                        )
                      ) : undefined
                    }
                  />
              </div>
            ) : (
              <div className="relative flex min-h-0 flex-1 flex-col overflow-hidden">
                <div
                  className="pointer-events-none absolute inset-0 scale-110 opacity-70 blur-md"
                  style={{
                    backgroundImage:
                      "radial-gradient(circle, rgba(11, 11, 12, 0.09) 1px, transparent 1px)",
                    backgroundSize: "22px 22px",
                  }}
                  aria-hidden="true"
                />
                <div
                  className="pointer-events-none absolute inset-0 bg-white/55 backdrop-blur-xl"
                  aria-hidden="true"
                />
                <div className="relative z-[1] flex min-h-0 flex-1 items-center justify-center px-8 text-center">
                  {loading ? (
                    <p className="text-lg font-semibold tracking-tight text-black/45">
                      Loading trigger…
                    </p>
                  ) : requestedTriggerId ? (
                    <p className="text-lg font-semibold tracking-tight text-black/70">
                      Trigger not found
                    </p>
                  ) : triggers.length ? (
                    <p className="text-lg font-semibold tracking-tight text-black/70">
                      {triggerTypeFilter
                        ? "No triggers in this category."
                        : "No triggers match this filter."}
                    </p>
                  ) : (
                    <div className="flex w-full flex-col items-center">
                      <h2 className="whitespace-nowrap text-[2rem] leading-tight font-bold tracking-tight text-black sm:text-[2.5rem]">
                        Catch the move as it happens.
                      </h2>
                      <p className="mt-3 max-w-[34ch] text-sm leading-relaxed text-black/55">
                        Create a trigger and the alert lands the moment the market moves.
                      </p>
                      <Button
                        type="button"
                        onClick={() => setCreatingTrigger(true)}
                        className="mt-6 h-9 rounded-lg px-4 text-sm"
                      >
                        <Plus className="size-3.5" />
                        New trigger
                      </Button>
                    </div>
                  )}
                </div>
              </div>
            )}
          </div>
        </div>
      ) : null}

      {kind === "tools" ? (
        <div className="flex min-h-0 flex-1">
          {/* Left — capability groups selector */}
          <aside className="flex w-64 shrink-0 flex-col border-r border-border">
            <ScrollArea className="library-scroll min-h-0 flex-1">
              <div className="px-3 py-4">
                <button
                  type="button"
                  onClick={() => setActiveCapability(null)}
                  className={cn(
                    "flex w-full items-center justify-between rounded-md px-2 py-2 text-left text-[15px] transition-colors",
                    activeCapability === null
                      ? "font-medium text-[#0B0B0C]"
                      : "text-[#0B0B0C] hover:bg-[#F5F5F5]",
                  )}
                >
                  <span
                    className={cn(
                      "min-w-0 truncate border-l-2 pl-2",
                      activeCapability === null
                        ? "border-[#48A8D0]"
                        : "border-transparent",
                    )}
                  >
                    All tools
                  </span>
                  <span className="ml-2 shrink-0 text-[11px] tabular-nums text-muted-foreground">
                    {toolList.length}
                  </span>
                </button>
                <p className="px-2.5 pt-4 pb-1.5 text-[10px] font-medium tracking-[0.1em] text-muted-foreground uppercase">
                  Categories
                </p>
                {capGroups.map((group) => {
                  const active = activeCapability === group.capability;
                  return (
                    <button
                      key={group.capability}
                      type="button"
                      onClick={() => setActiveCapability(group.capability)}
                      className={cn(
                        "flex w-full items-center justify-between rounded-md px-2 py-2 text-left text-[15px] transition-colors",
                        active
                          ? "font-medium text-[#0B0B0C]"
                          : "text-[#0B0B0C] hover:bg-[#F5F5F5]",
                      )}
                    >
                      <span
                        className={cn(
                          "min-w-0 truncate border-l-2 pl-2",
                          active ? "border-[#48A8D0]" : "border-transparent",
                        )}
                      >
                        {group.label}
                      </span>
                      <span className="ml-2 shrink-0 text-[11px] tabular-nums text-muted-foreground">
                        {group.count}
                      </span>
                    </button>
                  );
                })}
              </div>
            </ScrollArea>
          </aside>

          {/* Right — three tools per row */}
          <div className="flex min-h-0 flex-1 flex-col">
            <ScrollArea className="library-scroll min-h-0 flex-1">
              <div className="px-5 py-6">
                {loading ? (
                  <p className="py-12 text-sm text-muted-foreground">
                    Loading tools…
                  </p>
                ) : !visibleTools.length ? (
                  <p className="py-12 text-center text-sm text-muted-foreground">
                    Nothing matches.
                  </p>
                ) : (
                  <div className="grid grid-cols-1 gap-3.5 sm:grid-cols-2 xl:grid-cols-3">
                    {visibleTools.map((row) => {
                      const selected = isSelected(row.toolName);
                      return (
                        <button
                          key={row.listId}
                          type="button"
                          onClick={() => {
                            if (selection) toggleSelected(row.toolName);
                          }}
                          className={cn(
                            "group flex flex-col gap-2 rounded-xl border border-black/[0.08] bg-white p-3.5 text-left transition-colors",
                            selection ? "cursor-pointer" : "cursor-default",
                            selection && selected
                              ? "border-[var(--amber)]/50 bg-[var(--amber)]/[0.04]"
                              : "hover:border-black/[0.16] hover:bg-[var(--surface-1)]/60",
                          )}
                        >
                          {selection ? (
                            <div className="flex items-center justify-end">
                              <span
                                className={cn(
                                  "rounded-full border px-2 py-0.5 text-[10px] font-medium",
                                  selected
                                    ? "border-[var(--amber)]/40 bg-[var(--amber)]/10 text-[var(--amber)]"
                                    : "border-black/[0.12] text-muted-foreground",
                                )}
                              >
                                {selected ? "Added" : "Add"}
                              </span>
                            </div>
                          ) : null}
                          <h3 className="text-[14.5px] font-semibold tracking-tight text-[var(--ink-heading)]">
                            {row.title}
                          </h3>
                          <p className="line-clamp-3 text-[12.5px] leading-relaxed text-[var(--ink-muted)]">
                            {row.summary}
                          </p>
                          <div className="mt-auto flex items-baseline gap-1.5 border-t border-black/[0.06] pt-2.5">
                            {row.free ? (
                              <span className="font-mono text-[12.5px] font-medium text-[var(--ink-heading)]">
                                Free
                              </span>
                            ) : (
                              <span className="text-[11px] text-muted-foreground">
                                Usage-based CP · varies with provider and compute
                              </span>
                            )}
                          </div>
                        </button>
                      );
                    })}
                  </div>
                )}
              </div>
            </ScrollArea>
          </div>
        </div>
      ) : null}

      {(creatingTrigger || editingTrigger) && typeof document !== "undefined"
        ? createPortal(
            <div
              className="fixed inset-0 z-[80] flex items-center justify-center p-4 sm:p-6"
              role="dialog"
              aria-modal="true"
              aria-label={editingTrigger ? "Edit trigger" : "Create trigger"}
            >
              <button
                type="button"
                aria-label="Dismiss"
                className="absolute inset-0 bg-black/45 backdrop-blur-[6px] supports-[backdrop-filter]:bg-black/35"
                onClick={() => {
                  setCreatingTrigger(false);
                  setEditingTrigger(null);
                }}
              />
              <div className="relative flex max-h-[min(860px,90dvh)] min-h-0 w-full max-w-2xl flex-col overflow-hidden rounded-2xl border border-black/[0.12] bg-[#FFFFFF] shadow-[0_28px_90px_rgba(0,0,0,0.55)]">
                <div className="h-0.5 w-full shrink-0 bg-[var(--amber)]/55" />
                <header className="grid shrink-0 grid-cols-[2.25rem_minmax(0,1fr)_2.25rem] items-center border-b border-black/[0.08] px-5 py-4">
                  <span aria-hidden className="size-9" />
                  <h2 className="truncate text-center text-[1.1rem] font-semibold tracking-tight">
                    {editingTrigger ? "Edit trigger" : "Create trigger"}
                  </h2>
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon"
                    aria-label={
                      editingTrigger ? "Close edit trigger" : "Close create trigger"
                    }
                    onClick={() => {
                      setCreatingTrigger(false);
                      setEditingTrigger(null);
                    }}
                    className="size-9 shrink-0 justify-self-end rounded-full"
                  >
                    <X className="size-4" />
                  </Button>
                </header>
                <div className="flex min-h-0 flex-1 flex-col overflow-hidden">
                  <TriggerCreatePanel
                    key={editingTrigger?.trigger_id || "new"}
                    embedded
                    trigger={editingTrigger}
                    // `new=1` reopens this builder after a guest signs in.
                    signInReturnPath="/triggers?new=1"
                    onUpdated={(next) => {
                      setTriggers((prev) => {
                        const rows = prev.map((row) =>
                          row.trigger_id === next.trigger_id ? next : row,
                        );
                        void writeCatalogTriggers(rows);
                        return rows;
                      });
                      setEditingTrigger(next);
                    }}
                    onCancel={() => {
                      setCreatingTrigger(false);
                      setEditingTrigger(null);
                    }}
                    onCreated={(trigger) => {
                      setTriggers((prev) => {
                        const next = [
                          trigger,
                          ...prev.filter(
                            (s) => s.trigger_id !== trigger.trigger_id,
                          ),
                        ];
                        void writeCatalogTriggers(next);
                        return next;
                      });
                      setCreatingTrigger(false);
                      setEditingTrigger(null);
                      router.push(
                        `/triggers?id=${encodeURIComponent(trigger.trigger_id)}`,
                      );
                    }}
                  />
                </div>
              </div>
            </div>,
            document.body,
          )
        : null}

      {deletePromptOpen && selectedTrigger && typeof document !== "undefined"
        ? createPortal(
            <div
              className="fixed inset-0 z-[90] flex items-center justify-center p-4"
              role="dialog"
              aria-modal="true"
              aria-labelledby="delete-trigger-title"
            >
              <button
                type="button"
                aria-label="Dismiss"
                className="absolute inset-0 bg-black/45 backdrop-blur-[6px] supports-[backdrop-filter]:bg-black/35"
                disabled={deletingTriggerId === selectedTrigger.trigger_id}
                onClick={() => {
                  if (deletingTriggerId === selectedTrigger.trigger_id) return;
                  setDeletePromptOpen(false);
                  setDeleteConfirmName("");
                  setTriggerDeleteError(null);
                }}
              />
              <form
                className="relative w-full max-w-md overflow-hidden rounded-2xl border border-black/[0.12] bg-white shadow-[0_28px_90px_rgba(0,0,0,0.55)]"
                onSubmit={(event) => {
                  event.preventDefault();
                  void removeTrigger(selectedTrigger);
                }}
              >
                <div className="h-0.5 w-full bg-[var(--amber)]/55" />
                <div className="px-5 py-5">
                  <h2
                    id="delete-trigger-title"
                    className="text-base font-semibold tracking-tight text-black"
                  >
                    Delete trigger
                  </h2>
                  <p className="mt-2 text-[13px] leading-relaxed text-black/70">
                    Type{" "}
                    <span className="font-medium text-black">
                      {selectedTrigger.name || selectedTrigger.trigger_id}
                    </span>{" "}
                    to delete this trigger.
                  </p>
                  {triggerDeleteError ? (
                    <p className="mt-3 text-xs text-destructive">
                      {triggerDeleteError}
                    </p>
                  ) : null}
                  <input
                    type="text"
                    value={deleteConfirmName}
                    onChange={(event) => setDeleteConfirmName(event.target.value)}
                    placeholder={
                      selectedTrigger.name || selectedTrigger.trigger_id
                    }
                    autoComplete="off"
                    autoFocus
                    className="mt-4 h-9 w-full rounded-lg border border-border bg-white px-3 text-sm outline-none placeholder:text-muted-foreground/60 focus:border-[var(--amber)]"
                    aria-label="Type the trigger name to confirm delete"
                  />
                  <div className="mt-4 flex justify-end gap-2">
                    <Button
                      type="button"
                      variant="low"
                      className="h-9 px-3"
                      disabled={deletingTriggerId === selectedTrigger.trigger_id}
                      onClick={() => {
                        setDeletePromptOpen(false);
                        setDeleteConfirmName("");
                        setTriggerDeleteError(null);
                      }}
                    >
                      Cancel
                    </Button>
                    <Button
                      type="submit"
                      variant="destructive"
                      className="h-9 rounded-lg px-3"
                      disabled={
                        deletingTriggerId === selectedTrigger.trigger_id ||
                        deleteConfirmName.trim() !==
                          (selectedTrigger.name || selectedTrigger.trigger_id)
                      }
                    >
                      {deletingTriggerId === selectedTrigger.trigger_id
                        ? "Deleting…"
                        : "Delete trigger"}
                    </Button>
                  </div>
                </div>
              </form>
            </div>,
            document.body,
          )
        : null}
    </section>
    </div>
  );
}
