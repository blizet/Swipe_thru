"use client";

import {
  MEMORY_TEMPERATURE_HINT,
  normalizeMemoryTemperature,
  type MemoryTemperature,
} from "@/lib/agentMemory";
import { MemoryTemperatureSelect } from "@/components/desktop/agents/MemoryTemperatureSelect";

import { useEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import Link from "next/link";
import dynamic from "next/dynamic";
import { ArrowLeft, X } from "lucide-react";
import {
  createAgent,
  fetchAgentSchema,
  fetchGraphs,
  fetchTriggers,
  CpTopupRequiredError,
  WalletBalanceUnverifiedError,
  WalletRequiredError,
  WalletTopupRequiredError,
} from "@/lib/api";
import type {
  Agent,
  AgentDeploySchema,
  AgentGraph,
  AgentTrigger,
  ScoringPolicy,
} from "@/lib/types";
import { graphDisplayName } from "@/lib/types";

/** Prefilled values for a new agent. Every field is sent on create and the
 *  backend requires each one (ScoringPolicy.from_user_input) — it has no
 *  fallback of its own for these, so this is the only place they come from. */
const DEFAULT_SCORING_POLICY: ScoringPolicy = {
  mode: "probability_gap",
  min_score: 0.05,
  min_confidence: 0.55,
  min_conviction: 0.03,
  kelly_fraction: 0.25,
  max_stake_fraction: 0.25,
};

/** Prefilled value; mirrors PAPER_BANKROLL_USD. The trader may enter any amount above 0. */
const DEFAULT_STARTING_CAPITAL_USD = 10_000;

/** Mirrors DEFAULT_AGENT_MAX_SLOTS / MAX_AGENT_MAX_SLOTS in the backend. The
 *  value is this agent's own concurrency — per-agent, not shared across the
 *  account any more — so there is no account-level capacity setting left. */
const DEFAULT_MAX_SLOTS = 5;
const MAX_MAX_SLOTS = 64;

const SCORING_MODE_OPTIONS: Array<{
  value: ScoringPolicy["mode"];
  label: string;
  hint: string;
}> = [
  {
    value: "probability_gap",
    label: "Probability gap (P minus market)",
    hint: "Score = your estimated probability minus the market's price. Simple absolute mispricing.",
  },
  {
    value: "gap_over_price",
    label: "Gap over price (relative mispricing)",
    hint: "Score = (P minus market) divided by market price. Rewards the same gap more on cheaper markets.",
  },
];
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Textarea } from "@/components/ui/textarea";
import {
  AGENT_EFFORT_HINT,
  AGENT_MODEL_OPTIONS,
  type AgentEffort,
  agentModelHint,
  effectiveAgentEffort,
  normalizeAgentEffort,
  normalizeAgentModel,
} from "@/lib/agentModel";
import { ReasoningEffortSelect } from "./ReasoningEffortSelect";
import { FieldLabel } from "@/components/desktop/agents/FieldLabel";
import {
  clearAgentCreateDraft,
  peekAgentCreateDraft,
  peekCatalogGraphs,
  peekCatalogSchema,
  peekCatalogTriggers,
  readAgentCreateDraft,
  readCatalogGraphs,
  readCatalogSchema,
  readCatalogTriggers,
  setAgentsCacheScope,
  subscribeAgentsCache,
  writeAgent,
  writeAgentCreateDraft,
  writeCatalogGraphs,
  writeCatalogSchema,
  writeCatalogTriggers,
  type AgentCreateDraft,
} from "@/lib/agents/agentsCache";
import {
  capabilityLabel,
  compareCapabilities,
  toolLabel,
} from "@/lib/agents/toolLabels";
import { formatUsd } from "@/lib/format";
import { useAuth } from "@/lib/auth";
import { cn } from "@/lib/utils";

const GraphCreatePanel = dynamic(
  () => import("@/components/desktop/agents/GraphCreatePanel").then((module) => module.GraphCreatePanel),
  { ssr: false, loading: () => <p className="p-6 text-sm text-muted-foreground" role="status">Opening memory editor…</p> },
);
const TriggerCreatePanel = dynamic(
  () => import("@/components/desktop/agents/TriggerCreatePanel").then((module) => module.TriggerCreatePanel),
  { ssr: false, loading: () => <p className="p-6 text-sm text-muted-foreground" role="status">Opening trigger editor…</p> },
);
const WalletFundingCard = dynamic(
  () => import("@/components/desktop/agents/WalletFundingCard"),
  { ssr: false, loading: () => <p className="p-6 text-sm text-muted-foreground" role="status">Loading wallet…</p> },
);

type AgentCreatePanelProps = {
  onCreated: (agent: Agent) => void;
  onCancel: () => void;
  /** Compact layout when true. Full page when false. */
  embedded?: boolean;
  /** Show the real empty form beneath the access overlay without I/O or draft writes. */
  lockedPreview?: boolean;
};

type CatalogTab = "tools" | "triggers" | "graphs";

/** Always on — the backend prepends it to every catalog (normalize_tool_catalog). */
const REQUIRED_TOOL = "find_markets";

/** Empty means never customised (drafts saved while the picker was hidden). */
function draftToolSelection(
  tools: string[] | undefined | null,
): string[] | null {
  const next = (tools || []).map(String).filter(Boolean);
  return next.length ? next : null;
}

function toggleValue(list: string[], value: string): string[] {
  return list.includes(value)
    ? list.filter((v) => v !== value)
    : [...list, value];
}

/** Shared accent for tools, triggers, and graphs (light-theme readable). */
const ACCENT = {
  tab: "border border-[var(--amber)]/55 bg-white text-[var(--amber)] shadow-sm",
  chip: "border-[var(--amber)]/55 bg-[var(--yellow-wash)] text-foreground/90",
} as const;

/** White field surfaces with greyish-black borders (light theme). */
const FIELD =
  "border-black/20 bg-white focus-visible:border-black/35 focus-visible:ring-0";
const FIELD_CHIP_IDLE =
  "border-black/20 bg-white text-foreground/90 hover:bg-[#FAFAFA]";

const DOT_GRID_STYLE = {
  backgroundImage:
    "radial-gradient(circle, rgba(11, 11, 12,0.09) 1px, transparent 1px)",
  backgroundSize: "22px 22px",
} as const;

function catalogLabel(value: string): string {
  return String(value || "")
    .replace(/[._]+/g, " ")
    .trim()
    .split(/\s+/)
    .map((word) => (word ? word[0].toUpperCase() + word.slice(1) : word))
    .join(" ");
}

/** Shared catalog row — same height/type for tools, triggers, and graphs. */
function NameChip({
  label,
  selected,
  onToggle,
  disabled = false,
  busy = false,
}: {
  label: string;
  selected: boolean;
  onToggle: () => void;
  disabled?: boolean;
  /** Disabled while something is in flight (e.g. a memory being created). */
  busy?: boolean;
}) {
  return (
    <button
      type="button"
      onClick={onToggle}
      disabled={disabled || busy}
      className={cn(
        "flex h-10 w-full items-center rounded-xl border px-3 text-left font-sans text-sm font-medium leading-none tracking-tight transition-colors",
        selected ? ACCENT.chip : FIELD_CHIP_IDLE,
        busy
          ? "cursor-wait opacity-65"
          : disabled && "cursor-not-allowed opacity-70",
      )}
    >
      <span className="truncate">{label}</span>
    </button>
  );
}

/** Selected item in the middle overview — display only, no remove control. */
function OverviewItem({ label }: { label: string }) {
  return (
    <li className="py-1.5">
      <span className="min-w-0 truncate text-sm text-foreground/85">
        {label}
      </span>
    </li>
  );
}

function libraryGraphsOnly(rows: AgentGraph[]) {
  return rows.filter((g) => g.kind !== "user" && g.graph_id !== "user");
}

export function AgentCreatePanel({
  onCreated,
  onCancel,
  embedded = false,
  lockedPreview = false,
}: AgentCreatePanelProps) {
  const { session, signedIn } = useAuth();
  const cacheScope = session?.user?.id || "anon";

  // One-time sync hydrate from a previous creator or library visit.
  const [boot] = useState(() => {
    if (lockedPreview) return { schema: null, triggers: [], graphs: [], draft: null };
    setAgentsCacheScope(cacheScope);
    const schema = peekCatalogSchema();
    const triggers = peekCatalogTriggers() || [];
    const graphsCache = peekCatalogGraphs();
    const graphs = libraryGraphsOnly(graphsCache?.graphs || []);
    const draft = peekAgentCreateDraft();
    return { schema, triggers, graphs, draft };
  });

  const [schema, setSchema] = useState<AgentDeploySchema | null>(boot.schema);
  const [triggers, setTriggers] = useState<AgentTrigger[]>(boot.triggers);
  const [graphs, setGraphs] = useState<AgentGraph[]>(boot.graphs);
  // Only block on cold start — never wait on the network when cache/draft exists.
  const [loading, setLoading] = useState(() => !lockedPreview && !(boot.schema || boot.draft));
  const [saving, setSaving] = useState(false);
  const [subscriptionRequired, setSubscriptionRequired] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [showNewTrigger, setShowNewTrigger] = useState(false);
  const [showNewGraph, setShowNewGraph] = useState(false);
  const [catalogTab, setCatalogTab] = useState<CatalogTab>(
    boot.draft?.catalogTab || "tools",
  );
  const [pendingGraphs, setPendingGraphs] = useState<AgentGraph[]>([]);
  const createdGraphsRef = useRef(new Map<string, AgentGraph>());
  const draftReadyRef = useRef(Boolean(boot.schema || boot.draft));
  const defaultsAppliedRef = useRef(Boolean(boot.draft));
  const draftTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  const [name, setName] = useState(boot.draft?.name || "");
  const [userPrompt, setUserPrompt] = useState(boot.draft?.userPrompt || "");
  const [tradingMode, setTradingMode] = useState<"paper" | "live">(
    boot.draft?.tradingMode === "live" ? "live" : "paper",
  );
  const [liveConfirmed, setLiveConfirmed] = useState(false);
  const [walletReady, setWalletReady] = useState(false);
  const [walletNonce, setWalletNonce] = useState(0);
  const [scoringPolicy, setScoringPolicy] = useState<ScoringPolicy>(
    DEFAULT_SCORING_POLICY,
  );
  const [startingCapital, setStartingCapital] = useState<string>(
    boot.draft?.startingCapital || String(DEFAULT_STARTING_CAPITAL_USD),
  );
  const [maxSlots, setMaxSlots] = useState<string>(
    boot.draft?.maxSlots || String(DEFAULT_MAX_SLOTS),
  );
  const [model, setModel] = useState(
    normalizeAgentModel(boot.draft?.model),
  );
  // Off by default: it adds a few cheap judge calls per wake.
  const [reasoningGuard, setReasoningGuard] = useState<boolean>(
    boot.draft?.reasoningGuard === true,
  );
  const [memoryTemperature, setMemoryTemperature] = useState<MemoryTemperature>(
    normalizeMemoryTemperature(boot.draft?.memoryTemperature),
  );
  // What the user picked; a level the model does not offer runs as Default.
  const [reasoningEffort, setReasoningEffort] = useState<AgentEffort>(
    normalizeAgentEffort(boot.draft?.reasoningEffort),
  );
  // null = untouched: every catalog tool, which is also what the backend
  // gives a new agent when tool_catalog is omitted.
  const [toolSelection, setToolSelection] = useState<string[] | null>(() =>
    draftToolSelection(boot.draft?.tools),
  );
  const [enabledTriggers, setEnabledTriggers] = useState<string[]>(
    boot.draft?.enabledTriggers || [],
  );
  const [selectedGraphIds, setSelectedGraphIds] = useState<string[]>(() => {
    const draft = boot.draft;
    const base = draft?.selectedGraphIds?.length
      ? [...draft.selectedGraphIds]
      : draft?.selectedGraphId
        ? [draft.selectedGraphId]
        : [];
    return base.filter((id) => id !== "user");
  });
  const [catalogQuery, setCatalogQuery] = useState("");

  function mergeCreatedGraphs(rows: AgentGraph[]): AgentGraph[] {
    const created = [...createdGraphsRef.current.values()];
    const createdIds = new Set(created.map((graph) => graph.graph_id));
    return [...created, ...rows.filter((graph) => !createdIds.has(graph.graph_id))];
  }

  useEffect(() => {
    if (lockedPreview) return;
    let cancelled = false;
    setAgentsCacheScope(cacheScope);

    const applyDraft = (
      draft: AgentCreateDraft,
      schemaRes: AgentDeploySchema | null,
      libraryOnly: AgentGraph[],
    ) => {
      setName(draft.name);
      setUserPrompt(draft.userPrompt);
      // The mode restores, but the signing key and its confirmation never do.
      setTradingMode(draft.tradingMode === "live" ? "live" : "paper");
      if (draft.startingCapital) setStartingCapital(draft.startingCapital);
      if (draft.maxSlots) setMaxSlots(draft.maxSlots);
      setModel(normalizeAgentModel(draft.model));
      setReasoningGuard(draft.reasoningGuard === true);
      setMemoryTemperature(normalizeMemoryTemperature(draft.memoryTemperature));
      setReasoningEffort(normalizeAgentEffort(draft.reasoningEffort));
      setToolSelection(draftToolSelection(draft.tools));
      setEnabledTriggers(draft.enabledTriggers);
      const draftIds = draft.selectedGraphIds?.length
        ? draft.selectedGraphIds
        : draft.selectedGraphId
          ? [draft.selectedGraphId]
          : [];
      const nextIds = draftIds.filter((id) =>
        libraryOnly.some((g) => g.graph_id === id),
      );
      setSelectedGraphIds(nextIds);
      if (draft.catalogTab) setCatalogTab(draft.catalogTab);
    };

    const applySchemaDefaults = (
      schemaRes: AgentDeploySchema,
      activeGraphId: string | null,
      libraryOnly: AgentGraph[],
    ) => {
      if (
        activeGraphId &&
        libraryOnly.some((g) => g.graph_id === activeGraphId)
      ) {
        setSelectedGraphIds((prev) =>
          prev.includes(activeGraphId) ? prev : [activeGraphId, ...prev],
        );
      }
      setModel("gpt-6-sol");
      setReasoningGuard(false);
      setMemoryTemperature("low");
      setReasoningEffort("default");
    };

    (async () => {
      // 1) Instant paint from memory / IndexedDB (stale-while-revalidate).
      const warmSchema = peekCatalogSchema();
      const warmTriggers = peekCatalogTriggers();
      const warmGraphs = peekCatalogGraphs();
      const warmDraft = peekAgentCreateDraft();

      if (warmSchema) setSchema(warmSchema);
      if (warmTriggers) setTriggers(warmTriggers);
      if (warmGraphs) setGraphs(libraryGraphsOnly(warmGraphs.graphs));

      const cached = await Promise.all([
        warmDraft
          ? Promise.resolve(warmDraft)
          : readAgentCreateDraft().catch(() => null),
        warmSchema
          ? Promise.resolve(warmSchema)
          : readCatalogSchema().catch(() => null),
        warmTriggers
          ? Promise.resolve(warmTriggers)
          : readCatalogTriggers().catch(() => null),
        warmGraphs
          ? Promise.resolve(warmGraphs)
          : readCatalogGraphs().catch(() => null),
      ]);
      if (cancelled) return;
      setError(null);

      const [draft, cachedSchema, cachedTriggers, cachedGraphs] = cached;
      const schemaRes = cachedSchema || warmSchema;
      const triggerRows = cachedTriggers || warmTriggers || [];
      const graphPayload = cachedGraphs || warmGraphs;
      const libraryOnly = libraryGraphsOnly(graphPayload?.graphs || []);

      if (schemaRes) setSchema(schemaRes);
      if (triggerRows.length) setTriggers(triggerRows);
      if (libraryOnly.length) setGraphs(libraryOnly);

      if (draft) {
        applyDraft(draft, schemaRes, libraryOnly);
        defaultsAppliedRef.current = true;
      } else if (schemaRes && !defaultsAppliedRef.current) {
        applySchemaDefaults(
          schemaRes,
          graphPayload?.activeGraphId || null,
          libraryOnly,
        );
        defaultsAppliedRef.current = true;
      }

      const canPaint = Boolean(draft || schemaRes);
      if (canPaint) {
        draftReadyRef.current = true;
        setLoading(false);
      }

      // 2) Network refresh — update catalogs; keep form fields if draft exists.
      try {
        const [schemaFresh, triggerFresh, graphFresh] = await Promise.all([
          fetchAgentSchema().catch(() => null),
          fetchTriggers().catch(() => null),
          fetchGraphs().catch(() => null),
        ]);
        if (cancelled) return;

        if (schemaFresh) {
          void writeCatalogSchema(schemaFresh);
          setSchema(schemaFresh);
        }
        if (triggerFresh) {
          void writeCatalogTriggers(triggerFresh);
          setTriggers(triggerFresh);
        }
        if (graphFresh) {
          const mergedGraphRows = mergeCreatedGraphs(graphFresh.graphs);
          void writeCatalogGraphs({
            graphs: mergedGraphRows,
            activeGraphId: graphFresh.activeGraphId,
          });
          const freshLibrary = mergeCreatedGraphs(
            libraryGraphsOnly(mergedGraphRows),
          );
          setGraphs(freshLibrary);

          if (draft) {
            const draftIds = draft.selectedGraphIds?.length
              ? draft.selectedGraphIds
              : draft.selectedGraphId
                ? [draft.selectedGraphId]
                : [];
            const createdIds = [...createdGraphsRef.current.keys()];
            setSelectedGraphIds([
              ...draftIds.filter((id) =>
                freshLibrary.some((g) => g.graph_id === id),
              ),
              ...createdIds.filter((id) => !draftIds.includes(id)),
            ]);
          } else if (!defaultsAppliedRef.current && schemaFresh) {
            applySchemaDefaults(
              schemaFresh,
              graphFresh.activeGraphId,
              freshLibrary,
            );
            defaultsAppliedRef.current = true;
          }
        } else if (schemaFresh && !defaultsAppliedRef.current && !draft) {
          applySchemaDefaults(schemaFresh, null, []);
          defaultsAppliedRef.current = true;
        }

        if (!schemaFresh && !triggerFresh && !graphFresh && !canPaint) {
          setError("Failed to load catalog");
        }
      } catch (err) {
        if (!cancelled && !canPaint) {
          setError(
            err instanceof Error ? err.message : "Failed to load catalog",
          );
        }
      } finally {
        if (!cancelled) {
          draftReadyRef.current = true;
          setLoading(false);
        }
      }
    })();

    return () => {
      cancelled = true;
    };
  }, [cacheScope, lockedPreview]);

  useEffect(() => {
    if (lockedPreview) return;
    return subscribeAgentsCache(() => {
      const nextSchema = peekCatalogSchema();
      const nextTriggers = peekCatalogTriggers();
      const nextGraphs = peekCatalogGraphs();
      if (nextSchema) setSchema(nextSchema);
      if (nextTriggers) setTriggers(nextTriggers);
      if (nextGraphs) {
        setGraphs(mergeCreatedGraphs(libraryGraphsOnly(nextGraphs.graphs)));
      }
    });
  }, [lockedPreview]);

  useEffect(() => {
    if (lockedPreview || !signedIn || !draftReadyRef.current || loading) return;
    if (draftTimerRef.current) clearTimeout(draftTimerRef.current);
    draftTimerRef.current = setTimeout(() => {
      void writeAgentCreateDraft({
        name,
        userPrompt,
        tradingMode,
        startingCapital,
        maxSlots,
        model,
        reasoningGuard,
        memoryTemperature,
        reasoningEffort,
        tools: toolSelection ?? [],
        enabledTriggers,
        selectedGraphIds,
        selectedGraphId: selectedGraphIds[0] || null,
        userGraphPriority: null,
        catalogTab,
      });
    }, 250);
    return () => {
      if (draftTimerRef.current) clearTimeout(draftTimerRef.current);
    };
  }, [
    lockedPreview,
    signedIn,
    name,
    userPrompt,
    tradingMode,
    startingCapital,
    maxSlots,
    model,
    reasoningGuard,
    memoryTemperature,
    reasoningEffort,
    toolSelection,
    enabledTriggers,
    selectedGraphIds,
    catalogTab,
    loading,
  ]);

  function handleCancel() {
    if (lockedPreview) return;
    void clearAgentCreateDraft();
    onCancel();
  }

  function selectCatalogTab(tab: CatalogTab) {
    setCatalogTab(tab);
    setCatalogQuery("");
    setShowNewTrigger(false);
    setShowNewGraph(false);
  }

  const toolCatalog = useMemo(() => schema?.catalog?.tools || [], [schema]);
  const allToolNames = useMemo(
    () => toolCatalog.map((tool) => tool.name),
    [toolCatalog],
  );

  const tools = useMemo(() => {
    if (!toolSelection) return allToolNames;
    // Drop names the catalog no longer lists — the backend rejects unknown tools.
    const picked = allToolNames.length
      ? toolSelection.filter((name) => allToolNames.includes(name))
      : toolSelection;
    return picked.includes(REQUIRED_TOOL) ? picked : [REQUIRED_TOOL, ...picked];
  }, [allToolNames, toolSelection]);

  function patchTools(next: (prev: string[]) => string[]) {
    setToolSelection(next(tools));
  }

  const q = catalogQuery.trim().toLowerCase();

  const toolGroups = useMemo(() => {
    const groups = new Map<string, Array<{ name: string }>>();
    for (const tool of toolCatalog) {
      if (q && !`${tool.name} ${tool.capability}`.toLowerCase().includes(q)) {
        continue;
      }
      const key = tool.capability || "other";
      const list = groups.get(key) || [];
      list.push({ name: tool.name });
      groups.set(key, list);
    }
    return [...groups.entries()].sort(([a], [b]) => compareCapabilities(a, b));
  }, [toolCatalog, q]);

  const triggerRows = useMemo(
    () =>
      triggers.filter((s) => {
        if (!q) return true;
        return `${s.name || ""} ${s.trigger_id}`.toLowerCase().includes(q);
      }),
    [triggers, q],
  );

  const graphRows = useMemo(
    () =>
      [...pendingGraphs, ...graphs].filter((g) => {
        if (!q) return true;
        return `${g.name || ""} ${g.graph_id} ${g.description || ""}`
          .toLowerCase()
          .includes(q);
      }),
    [graphs, pendingGraphs, q],
  );

  const selectedToolItems = useMemo(
    () => tools.map((id) => ({ id, label: toolLabel(id) })),
    [tools],
  );

  const selectedTriggerItems = useMemo(
    () =>
      enabledTriggers.map((id) => {
        const row = triggers.find((s) => s.trigger_id === id);
        return { id, label: row?.name || id };
      }),
    [enabledTriggers, triggers],
  );

  const selectedGraphs = useMemo(
    () =>
      selectedGraphIds
        .map((id) => graphs.find((g) => g.graph_id === id) || null)
        .filter((g): g is AgentGraph => Boolean(g)),
    [graphs, selectedGraphIds],
  );

  const libraryGraphSelectedCount = selectedGraphIds.length;

  const startingCapitalUsd = useMemo(() => {
    const n = Number(startingCapital.replace(/[$,\s]/g, ""));
    return Number.isFinite(n) ? n : NaN;
  }, [startingCapital]);

  const startingCapitalError = useMemo(() => {
    if (!startingCapital.trim()) return "Starting capital is required.";
    if (!Number.isFinite(startingCapitalUsd)) return "Enter a dollar amount.";
    if (startingCapitalUsd <= 0)
      return "Starting capital must be greater than 0.";
    return null;
  }, [startingCapital, startingCapitalUsd]);

  const liveModeError = useMemo(() => {
    // A guest has no wallet yet; it is set up after signing in.
    if (tradingMode !== "live" || !signedIn) return null;
    if (!liveConfirmed)
      return "Confirm that this agent will place real orders.";
    if (!walletReady) return "Create and fund your trading wallet above first.";
    return null;
  }, [tradingMode, liveConfirmed, walletReady, signedIn]);

  const leftPanelComplete = useMemo(() => {
    if (!name.trim() || !userPrompt.trim()) return false;
    if (!model) return false;
    if (startingCapitalError) return false;
    if (liveModeError) return false;
    return true;
  }, [name, userPrompt, model, startingCapitalError, liveModeError]);

  // Triggers and memories belong to an account.
  const canCreate =
    signedIn &&
    leftPanelComplete &&
    enabledTriggers.length > 0 &&
    libraryGraphSelectedCount > 0 &&
    !saving;

  const createDisabledReason = startingCapitalError
    ? startingCapitalError
    : liveModeError
      ? liveModeError
      : !leftPanelComplete
        ? "Fill name, brief, and model first"
        : enabledTriggers.length === 0
          ? "Select at least one trigger to create an agent"
          : libraryGraphSelectedCount === 0
            ? "Select or create a memory"
            : undefined;

  async function deploy() {
    if (lockedPreview) return;
    if (!name.trim() || !userPrompt.trim()) {
      setError("Name and trading brief are required.");
      return;
    }
    if (!enabledTriggers.length) {
      setError("Select at least one trigger to create an agent.");
      return;
    }
    const libraryOrdered = selectedGraphIds;
    if (!libraryOrdered.length) {
      setError("Select or create a memory before creating an agent.");
      return;
    }
    if (liveModeError) {
      setError(liveModeError);
      return;
    }
    setSaving(true);
    setError(null);
    setSubscriptionRequired(false);
    try {
      const graphsPayload = libraryOrdered.map((graph_id) => ({
        graph_id,
        priority: selectedGraphIds.indexOf(graph_id) + 1,
      }));
      const primary = graphsPayload.reduce((best, row) =>
        row.priority < best.priority ? row : best,
      );
      const payload: Record<string, unknown> = {
        name: name.trim(),
        role: "Orchestration",
        user_prompt: userPrompt.trim(),
        trading_mode: tradingMode,
        scoring_policy: {
          ...scoringPolicy,
          starting_capital_usd: startingCapitalUsd,
        },
        model,
        reasoning_guard: reasoningGuard ? "on" : "off",
        memory_temperature: memoryTemperature,
        reasoning_effort: effectiveAgentEffort(schema, model, reasoningEffort),
        max_slots: Math.min(
          MAX_MAX_SLOTS,
          Math.max(1, Number.parseInt(maxSlots, 10) || DEFAULT_MAX_SLOTS),
        ),
        enabled_triggers: enabledTriggers,
        graph_id: primary.graph_id,
        graphs: graphsPayload,
        user_graph_priority: null,
      };
      // Untouched: omit it so the backend applies its default (every tool).
      if (toolSelection) {
        payload.tool_catalog = tools;
      }
      if (tradingMode === "live") {
        payload.confirmed = true;
      }
      const { agent } = await createAgent(payload);
      void clearAgentCreateDraft();
      void writeAgent(agent);
      onCreated(agent);
    } catch (err) {
      if (err instanceof CpTopupRequiredError) {
        setSubscriptionRequired(true);
        setError(err.message);
        return;
      }
      if (
        err instanceof WalletRequiredError ||
        err instanceof WalletTopupRequiredError ||
        err instanceof WalletBalanceUnverifiedError
      ) {
        // The server refused the live boundary — rescan the wallet state so
        // the inline card shows exactly what is missing.
        setWalletNonce((nonce) => nonce + 1);
        setError(err.message);
        return;
      }
      setError(err instanceof Error ? err.message : "Deploy failed");
    } finally {
      setSaving(false);
    }
  }

  if (loading) {
    return (
      <div
        className={cn(
          "grid place-items-center text-sm text-muted-foreground",
          !embedded &&
            "min-h-0 flex-1 rounded-l-[2rem] rounded-r-none border border-r-0 border-black/15 bg-white",
          embedded && "py-16",
        )}
      >
        Loading workspace…
      </div>
    );
  }

  const selectClass =
    "mt-1.5 w-full rounded-xl border border-black/20 bg-white px-3 py-2.5 text-sm text-foreground outline-none focus:border-black/35";
  const selectTriggerClass = `mt-1.5 h-10 w-full rounded-xl ${FIELD} px-3 text-sm data-[size=default]:h-10`;
  const fieldLabelClass =
    "text-[10px] font-semibold tracking-[0.08em] text-muted-foreground uppercase";

  return (
    <section
      className={cn(
        "relative flex min-h-0 flex-col overflow-hidden bg-white",
        /* Flush top/bottom/right; parent supplies left gutter only. */
        !embedded &&
          "min-h-0 w-full flex-1 rounded-l-[2rem] rounded-r-none border border-r-0 border-black/15",
        embedded && "min-h-[560px] rounded-xl border border-border",
      )}
    >
      <header className="relative z-[2] flex shrink-0 items-center justify-between gap-3 border-b border-border bg-white/95 px-4 py-3 backdrop-blur">
        <div className="flex min-w-0 items-center gap-3">
          <Button
            type="button"
            variant="ghost"
            size="icon"
            className="size-9 shrink-0 rounded-full"
            aria-label="Back"
            onClick={handleCancel}
          >
            <ArrowLeft className="size-4" />
          </Button>
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-2">
              <h1 className="truncate text-sm font-semibold tracking-tight text-foreground sm:text-base">
                {name.trim() || "New orchestrator"}
              </h1>
            </div>
          </div>
        </div>

        <div className="flex shrink-0 items-center gap-2">
          <span className="hidden font-mono text-[11px] tabular-nums text-muted-foreground sm:inline">
            {tools.length} tools · {enabledTriggers.length} triggers ·{" "}
            {selectedGraphIds.length
              ? `${selectedGraphIds.length} memor${selectedGraphIds.length === 1 ? "y" : "ies"}`
              : "no memory"}
          </span>
          <Button
            type="button"
            variant="default"
            disabled={!canCreate}
            className="h-9 rounded-lg border border-transparent bg-[#0B0B0C] px-5 text-sm font-semibold text-white hover:bg-[#232326] disabled:border-black/15 disabled:bg-[#F0F0F2] disabled:text-black/40 disabled:opacity-100"
            title={createDisabledReason}
            onClick={() => void deploy()}
          >
            {saving ? "Creating…" : "Create Agent"}
          </Button>
        </div>
      </header>

      {error ? (
        <div className="relative z-[2] flex shrink-0 flex-wrap items-center justify-between gap-3 border-b border-border bg-white px-5 py-2">
          <p className="text-sm text-destructive">{error}</p>
          {subscriptionRequired ? (
            <Button type="button" size="sm" asChild>
              <Link href="/settings/billing">Top up CP (minimum $5)</Link>
            </Button>
          ) : null}
        </div>
      ) : null}

      <div className="relative z-[1] flex min-h-0 flex-1 flex-col xl:flex-row">
        <div
          className="pointer-events-none absolute inset-0"
          style={DOT_GRID_STYLE}
        />

        {/* Left — trading, capital, scoring, model (one continuous stack) */}
        <aside className="relative z-[1] flex max-h-[42vh] w-full shrink-0 flex-col border-b border-border xl:max-h-none xl:w-[300px] xl:border-r xl:border-b-0 2xl:w-[340px]">
          <div className="min-h-0 flex-1 space-y-4 overflow-y-auto px-4 py-4">
            <div>
              <FieldLabel
                className={fieldLabelClass}
                hint={
                  tradingMode === "live"
                    ? "Conduence gives you one trading wallet for all your agents — you fund it once, and never handle a private key."
                    : "Entries are simulated against live prices. No real funds move."
                }
              >
                Trading mode
              </FieldLabel>
              <Select
                value={tradingMode}
                onValueChange={(value) => {
                  const next = value === "live" ? "live" : "paper";
                  setTradingMode(next);
                  if (next === "paper") {
                    setLiveConfirmed(false);
                  }
                }}
              >
                <SelectTrigger className={selectTriggerClass}>
                  <SelectValue />
                </SelectTrigger>
                <SelectContent
                  position="popper"
                  align="start"
                  className="z-[120] border border-border bg-[var(--surface)]"
                >
                  <SelectItem value="paper">Paper (simulated)</SelectItem>
                  <SelectItem value="live">Live (real CLOB orders)</SelectItem>
                </SelectContent>
              </Select>
              {tradingMode === "live" && !signedIn ? (
                <p className="mt-3 rounded-xl border border-[var(--amber)]/45 bg-[var(--yellow-wash)] p-3 text-[12px] leading-relaxed text-foreground/80">
                  Sign in to set up and fund your trading wallet for live
                  orders.
                </p>
              ) : tradingMode === "live" ? (
                <div className="mt-3 space-y-3 rounded-xl border border-[var(--amber)]/45 bg-[var(--yellow-wash)] p-3">
                  <WalletFundingCard
                    key={walletNonce}
                    requiredUsd={startingCapitalUsd}
                    onStatusChange={(ready) => setWalletReady(ready)}
                  />
                  <label className="flex items-start gap-2 text-[12px] leading-relaxed text-foreground/80">
                    <input
                      type="checkbox"
                      className="mt-0.5"
                      checked={liveConfirmed}
                      onChange={(e) => setLiveConfirmed(e.target.checked)}
                    />
                    I understand this agent will place real orders on Polymarket
                    with real funds.
                  </label>
                </div>
              ) : null}
            </div>

            <div>
              <FieldLabel
                className={fieldLabelClass}
                hint={
                  tradingMode === "live"
                    ? "Bankroll this agent sizes against, and the cap its real orders are checked against."
                    : "Paper capital this agent sizes against. No real funds."
                }
              >
                Starting capital (USD)
              </FieldLabel>
              <input
                type="number"
                inputMode="decimal"
                min={0}
                step={1}
                value={startingCapital}
                onChange={(e) => setStartingCapital(e.target.value)}
                placeholder={String(DEFAULT_STARTING_CAPITAL_USD)}
                className={selectClass}
              />
              {startingCapitalError ? (
                <p className="mt-1 text-[11px] leading-relaxed text-destructive">
                  {startingCapitalError}
                </p>
              ) : null}
            </div>

            <div>
              <FieldLabel
                className={fieldLabelClass}
                hint="How many events this agent can work on at once. Any extra events wait in its own queue until a slot frees. Charged by slot-second, so a higher number costs more when both are busy."
              >
                Concurrent wakes
              </FieldLabel>
              <input
                type="number"
                inputMode="numeric"
                min={1}
                max={MAX_MAX_SLOTS}
                step={1}
                value={maxSlots}
                onChange={(e) => setMaxSlots(e.target.value)}
                placeholder={String(DEFAULT_MAX_SLOTS)}
                className={selectClass}
              />
            </div>

            <div>
              <FieldLabel
                className={fieldLabelClass}
                hint={
                  Number.isFinite(startingCapitalUsd)
                    ? `Up to ${formatUsd(
                        startingCapitalUsd * scoringPolicy.max_stake_fraction,
                      )} per position.`
                    : undefined
                }
              >
                Max stake (% of bankroll)
              </FieldLabel>
              <input
                type="number"
                min={0}
                max={1}
                step={0.01}
                value={scoringPolicy.max_stake_fraction}
                onChange={(e) =>
                  setScoringPolicy((prev) => ({
                    ...prev,
                    max_stake_fraction: Number(e.target.value),
                  }))
                }
                className={selectClass}
              />
            </div>

            <div>
              <FieldLabel
                className={fieldLabelClass}
                hint={
                  SCORING_MODE_OPTIONS.find(
                    (opt) => opt.value === scoringPolicy.mode,
                  )?.hint
                }
              >
                Formula
              </FieldLabel>
              <Select
                value={scoringPolicy.mode}
                onValueChange={(value) =>
                  setScoringPolicy((prev) => ({
                    ...prev,
                    mode: value as ScoringPolicy["mode"],
                  }))
                }
              >
                <SelectTrigger className={selectTriggerClass}>
                  <SelectValue />
                </SelectTrigger>
                <SelectContent
                  position="popper"
                  align="start"
                  className="z-[120] border border-border bg-[var(--surface)]"
                >
                  {SCORING_MODE_OPTIONS.map((opt) => (
                    <SelectItem key={opt.value} value={opt.value}>
                      {opt.label}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>

            <div className="grid grid-cols-2 gap-3">
              <div>
                <label className={fieldLabelClass}>Min score</label>
                <input
                  type="number"
                  min={0}
                  max={1}
                  step={0.01}
                  value={scoringPolicy.min_score}
                  onChange={(e) =>
                    setScoringPolicy((prev) => ({
                      ...prev,
                      min_score: Number(e.target.value),
                    }))
                  }
                  className={selectClass}
                />
              </div>
              <div>
                <label className={fieldLabelClass}>Min confidence</label>
                <input
                  type="number"
                  min={0}
                  max={1}
                  step={0.01}
                  value={scoringPolicy.min_confidence}
                  onChange={(e) =>
                    setScoringPolicy((prev) => ({
                      ...prev,
                      min_confidence: Number(e.target.value),
                    }))
                  }
                  className={selectClass}
                />
              </div>
              <div>
                <label className={fieldLabelClass}>Min conviction</label>
                <input
                  type="number"
                  min={0}
                  max={1}
                  step={0.01}
                  value={scoringPolicy.min_conviction}
                  onChange={(e) =>
                    setScoringPolicy((prev) => ({
                      ...prev,
                      min_conviction: Number(e.target.value),
                    }))
                  }
                  className={selectClass}
                />
              </div>
              <div>
                <label className={fieldLabelClass}>Kelly fraction</label>
                <input
                  type="number"
                  min={0}
                  max={1}
                  step={0.01}
                  value={scoringPolicy.kelly_fraction}
                  onChange={(e) =>
                    setScoringPolicy((prev) => ({
                      ...prev,
                      kelly_fraction: Number(e.target.value),
                    }))
                  }
                  className={selectClass}
                />
              </div>
            </div>

            <div>
              <FieldLabel
                className={fieldLabelClass}
                hint={agentModelHint(model)}
              >
                Model
              </FieldLabel>
              <Select
                value={model}
                onValueChange={(value) => {
                  const next = normalizeAgentModel(value);
                  setModel(next);
                  // A level the new model does not offer drops back to Default.
                  setReasoningEffort((prev) =>
                    effectiveAgentEffort(schema, next, prev),
                  );
                  setError(null);
                }}
              >
                <SelectTrigger className={selectTriggerClass}>
                  <SelectValue />
                </SelectTrigger>
                <SelectContent
                  position="popper"
                  align="start"
                  className="z-[120] border border-border bg-[var(--surface)]"
                >
                  {AGENT_MODEL_OPTIONS.map((opt) => (
                    <SelectItem key={opt.value} value={opt.value}>
                      {opt.label}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>

            <div>
              <FieldLabel className={fieldLabelClass} hint={AGENT_EFFORT_HINT}>
                Reasoning effort
              </FieldLabel>
              <ReasoningEffortSelect
                value={effectiveAgentEffort(schema, model, reasoningEffort)}
                model={model}
                schema={schema}
                onChange={(level) => {
                  setReasoningEffort(level);
                  setError(null);
                }}
                triggerClassName={selectTriggerClass}
                contentClassName="z-[120] border border-border bg-[var(--surface)]"
              />
            </div>

            <div>
              <FieldLabel className={fieldLabelClass} hint={MEMORY_TEMPERATURE_HINT}>
                Memory temperature
              </FieldLabel>
              <MemoryTemperatureSelect
                value={memoryTemperature}
                onChange={(mode) => {
                  setMemoryTemperature(mode);
                  setError(null);
                }}
                triggerClassName={selectTriggerClass}
                contentClassName="z-[120] border border-border bg-[var(--surface)]"
              />
            </div>

            <div>
              <FieldLabel
                className={fieldLabelClass}
                hint="Watches the agent's reasoning while it is written and steers it back when it leaves your memory. A cheap DeepSeek V4.1 Flash judge reads it, so each wake costs a little more."
              >
                Reasoning guardrail
              </FieldLabel>
              <div className="flex items-center gap-2">
                <Switch
                  checked={reasoningGuard}
                  onCheckedChange={(checked) => {
                    setReasoningGuard(checked);
                    setError(null);
                  }}
                  id="agent-reasoning-guard"
                  aria-label={
                    reasoningGuard
                      ? "Reasoning guardrail on"
                      : "Reasoning guardrail off"
                  }
                />
                <span className="text-xs font-medium text-foreground/80">
                  {reasoningGuard ? "On" : "Off"}
                </span>
              </div>
            </div>
          </div>
        </aside>

        {/* Middle — identity + selected loadout overview */}
        <div className="relative z-[1] min-h-0 min-w-0 flex-1 overflow-auto">
          <div className="relative mx-auto flex w-full max-w-2xl flex-col gap-6 px-5 pb-8 pt-4 md:px-7 md:pt-5">
            <section className="space-y-2">
              <label className={fieldLabelClass}>Name</label>
              <input
                value={name}
                onChange={(e) => setName(e.target.value)}
                placeholder="Name this agent…"
                maxLength={48}
                className="w-full border-0 border-b border-black/20 bg-transparent pb-2.5 text-[1.35rem] font-medium tracking-tight text-foreground/90 outline-none placeholder:text-muted-foreground/50 focus:border-black/35"
              />
            </section>

            <section className="space-y-2">
              <label className={fieldLabelClass}>Trading brief</label>
              <Textarea
                value={userPrompt}
                onChange={(e) => setUserPrompt(e.target.value)}
                placeholder="What should it watch and when should it trade?"
                className={`min-h-[140px] resize-none ${FIELD} text-sm leading-relaxed md:min-h-[160px]`}
              />
            </section>

            <section className="space-y-5 pt-1">
              <div className="flex items-baseline justify-between gap-3">
                <h3 className={fieldLabelClass}>Selected loadout</h3>
                <p className="font-mono text-[11px] tabular-nums text-muted-foreground">
                  {selectedToolItems.length} tools ·{" "}
                  {selectedTriggerItems.length} triggers ·{" "}
                  {selectedGraphs.length
                    ? `${selectedGraphs.length} memor${selectedGraphs.length === 1 ? "y" : "ies"}`
                    : "no memory"}
                </p>
              </div>

              <div className="grid gap-6 sm:grid-cols-3">
                <div>
                  <button
                    type="button"
                    onClick={() => selectCatalogTab("tools")}
                    className="mb-1.5 text-[10px] font-semibold tracking-[0.08em] text-muted-foreground uppercase transition-colors hover:text-foreground"
                  >
                    Tools
                  </button>
                  {selectedToolItems.length ? (
                    <ul>
                      {selectedToolItems.map((item) => (
                        <OverviewItem
                          key={`ov-tool-${item.id}`}
                          label={item.label}
                        />
                      ))}
                    </ul>
                  ) : (
                    <p className="py-1.5 text-sm text-muted-foreground/70">
                      None yet — pick from the right.
                    </p>
                  )}
                </div>

                <div>
                  <button
                    type="button"
                    onClick={() => selectCatalogTab("triggers")}
                    className="mb-1.5 text-[10px] font-semibold tracking-[0.08em] text-muted-foreground uppercase transition-colors hover:text-foreground"
                  >
                    Triggers
                  </button>
                  {selectedTriggerItems.length ? (
                    <ul>
                      {selectedTriggerItems.map((item) => (
                        <OverviewItem
                          key={`ov-trigger-${item.id}`}
                          label={item.label}
                        />
                      ))}
                    </ul>
                  ) : (
                    <p className="py-1.5 text-sm text-muted-foreground/70">
                      Required — pick at least one.
                    </p>
                  )}
                </div>

                <div>
                  <button
                    type="button"
                    onClick={() => selectCatalogTab("graphs")}
                    className="mb-1.5 text-[10px] font-semibold tracking-[0.08em] text-muted-foreground uppercase transition-colors hover:text-foreground"
                  >
                    Memory
                  </button>
                  {selectedGraphs.length ? (
                    <ul>
                      {selectedGraphs.map((g, idx) => (
                        <OverviewItem
                          key={`ov-graph-${g.graph_id}`}
                          label={`P${idx + 1}: ${graphDisplayName(g)}`}
                        />
                      ))}
                    </ul>
                  ) : (
                    <p className="py-1.5 text-sm text-muted-foreground/70">
                      Required — select or create one.
                    </p>
                  )}
                </div>
              </div>
            </section>
          </div>
        </div>

        {/* Right — selection catalog */}
        <aside className="relative z-[1] flex max-h-[48vh] w-full shrink-0 flex-col border-t border-border xl:max-h-none xl:w-[346px] xl:border-t-0 xl:border-l 2xl:w-[389px]">
          <div className="flex flex-wrap items-center gap-1 border-b border-border p-2">
            <button
              type="button"
              onClick={() => selectCatalogTab("tools")}
              className={cn(
                "flex flex-1 items-center justify-center gap-1 rounded-lg px-1.5 py-2 text-[11px] font-medium transition-colors",
                catalogTab === "tools"
                  ? ACCENT.tab
                  : "border border-transparent text-muted-foreground hover:bg-black/[0.04] hover:text-foreground",
              )}
            >
              Tools
            </button>
            <button
              type="button"
              onClick={() => selectCatalogTab("triggers")}
              className={cn(
                "flex flex-1 items-center justify-center gap-1 rounded-lg px-1.5 py-2 text-[11px] font-medium transition-colors",
                catalogTab === "triggers"
                  ? ACCENT.tab
                  : "border border-transparent text-muted-foreground hover:bg-black/[0.04] hover:text-foreground",
              )}
            >
              Trigger
            </button>
            <button
              type="button"
              onClick={() => selectCatalogTab("graphs")}
              className={cn(
                "flex flex-1 items-center justify-center gap-1 rounded-lg px-1.5 py-2 text-[11px] font-medium transition-colors",
                catalogTab === "graphs"
                  ? ACCENT.tab
                  : "border border-transparent text-muted-foreground hover:bg-black/[0.04] hover:text-foreground",
              )}
            >
              Memory
            </button>
          </div>

          <div className="border-b border-border px-3 py-2">
            <div className="flex items-center gap-2">
              <Input
                value={catalogQuery}
                onChange={(e) => setCatalogQuery(e.target.value)}
                placeholder={
                  catalogTab === "tools"
                    ? "Search tools…"
                    : catalogTab === "triggers"
                      ? "Search triggers…"
                      : "Search memories…"
                }
                className={`h-9 min-w-0 flex-1 rounded-xl ${FIELD}`}
              />
              {catalogTab === "triggers" ? (
                <Button
                  type="button"
                  variant="outline"
                  aria-label="Add trigger"
                  className="size-9 shrink-0 rounded-xl !border-black/20 bg-white p-0 text-base font-medium text-foreground hover:bg-[#FAFAFA]"
                  onClick={() => setShowNewTrigger(true)}
                >
                  +
                </Button>
              ) : null}
              {catalogTab === "graphs" ? (
                <Button
                  type="button"
                  variant="outline"
                  aria-label="Add memory"
                  title={
                    !name.trim()
                      ? "Set the agent name first — new memories use that name"
                      : "Create a memory named after this agent"
                  }
                  className="size-9 shrink-0 rounded-xl !border-black/20 bg-white p-0 text-base font-medium text-foreground hover:bg-[#FAFAFA]"
                  onClick={() => {
                    if (!name.trim()) {
                      setError(
                        "Set the agent name first. New memories use that name for the memory and User node.",
                      );
                      return;
                    }
                    setError(null);
                    setShowNewGraph(true);
                  }}
                >
                  +
                </Button>
              ) : null}
            </div>
          </div>

          <div className="min-h-0 flex-1 overflow-y-auto px-3 py-3">
            {catalogTab === "tools" ? (
              <div className="space-y-4">
                {toolGroups.map(([capability, rows]) => (
                  <div key={capability}>
                    <div className="mb-2 flex items-center justify-between gap-2">
                      <p className="text-[10px] font-semibold tracking-[0.08em] text-muted-foreground uppercase">
                        {capabilityLabel(capability)}
                      </p>
                      <button
                        type="button"
                        className="text-[11px] text-muted-foreground hover:text-foreground"
                        onClick={() => {
                          const names = rows.map((r) => r.name);
                          const allOn = names.every((n) => tools.includes(n));
                          patchTools((prev) =>
                            allOn
                              ? prev.filter(
                                  (n) => n === REQUIRED_TOOL || !names.includes(n),
                                )
                              : [...new Set([...prev, ...names])],
                          );
                        }}
                      >
                        {rows.every((r) => tools.includes(r.name))
                          ? "Clear"
                          : "All"}
                      </button>
                    </div>
                    <div className="space-y-1.5">
                      {rows.map((tool) => (
                        <NameChip
                          key={tool.name}
                          label={`${toolLabel(tool.name)}${
                            tool.name === REQUIRED_TOOL ? " (required)" : ""
                          }`}
                          selected={tools.includes(tool.name)}
                          disabled={tool.name === REQUIRED_TOOL}
                          onToggle={() =>
                            patchTools((prev) => toggleValue(prev, tool.name))
                          }
                        />
                      ))}
                    </div>
                  </div>
                ))}
                {!toolGroups.length ? (
                  <p className="py-8 text-center text-xs text-muted-foreground">
                    {toolCatalog.length
                      ? "No tools match."
                      : "Tool catalog unavailable."}
                  </p>
                ) : null}
              </div>
            ) : null}

            {catalogTab === "triggers" ? (
              <div className="space-y-1.5">
                {triggerRows.length ? (
                  triggerRows.map((s) => (
                    <NameChip
                      key={s.trigger_id}
                      label={catalogLabel(s.name || s.trigger_id)}
                      selected={enabledTriggers.includes(s.trigger_id)}
                      onToggle={() =>
                        setEnabledTriggers((prev) =>
                          toggleValue(prev, s.trigger_id),
                        )
                      }
                    />
                  ))
                ) : (
                  <p className="py-8 text-center text-xs text-muted-foreground">
                    {triggers.length
                      ? "No triggers match."
                      : "No triggers yet — create one to attach."}
                  </p>
                )}
              </div>
            ) : null}

            {catalogTab === "graphs" ? (
              <div className="space-y-1.5">
                {graphRows.length ? (
                  graphRows.map((g) => {
                    const pending = g.graph_id.startsWith("pending:");
                    const idx = selectedGraphIds.indexOf(g.graph_id);
                    const selected = idx >= 0;
                    return (
                      <NameChip
                        key={g.graph_id}
                        label={
                          pending
                            ? `${graphDisplayName(g)} · Creating…`
                            : selected
                            ? `P${idx + 1}: ${graphDisplayName(g)}`
                            : graphDisplayName(g)
                        }
                        selected={selected}
                        busy={pending}
                        onToggle={() =>
                          pending
                            ? undefined
                            : setSelectedGraphIds((prev) =>
                                toggleValue(prev, g.graph_id),
                              )
                        }
                      />
                    );
                  })
                ) : (
                  <p className="py-8 text-center text-xs text-muted-foreground">
                    {graphs.length
                      ? "No memories match."
                      : "No memories yet — create one to attach."}
                  </p>
                )}
              </div>
            ) : null}
          </div>
        </aside>
      </div>

      {showNewTrigger && typeof document !== "undefined"
        ? createPortal(
            <div
              className="fixed inset-0 z-[80] flex items-center justify-center p-4 sm:p-6"
              role="dialog"
              aria-modal="true"
              aria-label="Create trigger"
            >
              <button
                type="button"
                aria-label="Dismiss"
                className="absolute inset-0 bg-black/45 backdrop-blur-[6px] supports-[backdrop-filter]:bg-black/35"
                onClick={() => setShowNewTrigger(false)}
              />
              <div className="relative flex max-h-[min(860px,90dvh)] min-h-0 w-full max-w-2xl flex-col overflow-hidden rounded-2xl border border-border bg-[var(--surface)] shadow-[var(--market-shadow-hover)]">
                <div className="h-0.5 w-full shrink-0 bg-[var(--amber)]" />
                <header className="grid shrink-0 grid-cols-[2.25rem_minmax(0,1fr)_2.25rem] items-center border-b border-border px-5 py-4">
                  <span aria-hidden className="size-9" />
                  <h2 className="truncate text-center text-[1.1rem] font-semibold tracking-tight text-foreground">
                    Create trigger
                  </h2>
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon"
                    aria-label="Close create trigger"
                    onClick={() => setShowNewTrigger(false)}
                    className="size-9 shrink-0 justify-self-end rounded-full"
                  >
                    <X className="size-4" />
                  </Button>
                </header>
                <div className="flex min-h-0 flex-1 flex-col overflow-hidden">
                  <TriggerCreatePanel
                    embedded
                    onCancel={() => setShowNewTrigger(false)}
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
                      setEnabledTriggers((prev) =>
                        prev.includes(trigger.trigger_id)
                          ? prev
                          : [...prev, trigger.trigger_id],
                      );
                      setShowNewTrigger(false);
                    }}
                  />
                </div>
              </div>
            </div>,
            document.body,
          )
        : null}

      {showNewGraph && typeof document !== "undefined"
        ? createPortal(
            <div
              className="fixed inset-0 z-[80] flex items-center justify-center p-4 sm:p-6"
              role="dialog"
              aria-modal="true"
              aria-label="Create memory"
            >
              <button
                type="button"
                aria-label="Dismiss"
                className="absolute inset-0 bg-black/45 backdrop-blur-[6px] supports-[backdrop-filter]:bg-black/35"
                onClick={() => setShowNewGraph(false)}
              />
              <div className="relative flex w-full max-w-lg flex-col overflow-hidden rounded-2xl border border-border bg-[var(--surface)] shadow-[var(--market-shadow-hover)]">
                <div className="h-0.5 w-full shrink-0 bg-[var(--amber)]" />
                <header className="flex shrink-0 items-center justify-between gap-3 border-b border-border px-5 py-4">
                  <h2 className="min-w-0 truncate text-base font-semibold tracking-tight text-foreground">
                    Create memory
                  </h2>
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon"
                    aria-label="Close create memory"
                    onClick={() => setShowNewGraph(false)}
                    className="size-9 shrink-0 rounded-full"
                  >
                    <X className="size-4" />
                  </Button>
                </header>
                <div className="overflow-y-auto px-5 py-5">
                  <GraphCreatePanel
                    embedded
                    initialName={name.trim()}
                    onCancel={() => setShowNewGraph(false)}
                    onCreating={(graph) => {
                      setPendingGraphs((prev) => [
                        graph,
                        ...prev.filter((row) => row.graph_id !== graph.graph_id),
                      ]);
                    }}
                    onCreationFailed={(pendingGraphId) => {
                      setPendingGraphs((prev) =>
                        prev.filter((row) => row.graph_id !== pendingGraphId),
                      );
                    }}
                    onCreated={(graph, pendingGraphId) => {
                      if (pendingGraphId) {
                        setPendingGraphs((prev) =>
                          prev.filter((row) => row.graph_id !== pendingGraphId),
                        );
                      }
                      createdGraphsRef.current.set(graph.graph_id, graph);
                      setGraphs((prev) => mergeCreatedGraphs(prev));
                      const cachedGraphs = peekCatalogGraphs();
                      void writeCatalogGraphs({
                        graphs: mergeCreatedGraphs(cachedGraphs?.graphs || []),
                        activeGraphId: cachedGraphs?.activeGraphId || null,
                      });
                      setSelectedGraphIds((prev) =>
                        prev.includes(graph.graph_id)
                          ? prev
                          : [...prev, graph.graph_id],
                      );
                      setShowNewGraph(false);
                    }}
                  />
                </div>
              </div>
            </div>,
            document.body,
          )
        : null}
    </section>
  );
}
