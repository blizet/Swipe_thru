"use client";

import {
  MEMORY_TEMPERATURE_HINT,
  normalizeMemoryTemperature,
  type MemoryTemperature,
} from "@/lib/agentMemory";
import { MemoryTemperatureSelect } from "@/components/desktop/agents/MemoryTemperatureSelect";

import {
  useEffect,
  useMemo,
  useRef,
  useState,
  type DragEvent,
} from "react";
import { createPortal } from "react-dom";
import dynamic from "next/dynamic";
import { ArrowLeft, GripVertical, Plus, X } from "lucide-react";
import {
  deleteAgent,
  fetchAgent,
  fetchAgentSchema,
  fetchGraphs,
  fetchTriggers,
  patchAgentTradingMode,
  pauseAgent,
  resumeAgent,
  TradingModeConfirmError,
  updateAgent,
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
import {
  AGENT_EFFORT_HINT,
  AGENT_MODEL_OPTIONS,
  agentModelHint,
  effectiveAgentEffort,
  normalizeAgentEffort,
  normalizeAgentModel,
  type AgentEffort,
  type AgentModel,
} from "@/lib/agentModel";
import { ReasoningEffortSelect } from "@/components/desktop/agents/ReasoningEffortSelect";
import { FieldLabel, InfoTip } from "@/components/desktop/agents/FieldLabel";
import {
  peekAgent,
  peekCatalogGraphs,
  peekCatalogSchema,
  peekCatalogTriggers,
  readAgent,
  readCatalogGraphs,
  readCatalogSchema,
  setAgentsCacheScope,
  writeAgent,
  writeCatalogGraphs,
  writeCatalogSchema,
  writeCatalogTriggers,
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

const DEFAULT_SCORING_POLICY: ScoringPolicy = {
  mode: "probability_gap",
  min_score: 0.05,
  min_confidence: 0.55,
  min_conviction: 0.03,
  kelly_fraction: 0.25,
  max_stake_fraction: 0.25,
};

const DEFAULT_STARTING_CAPITAL_USD = 10_000;

/** Mirrors DEFAULT_AGENT_MAX_SLOTS / MAX_AGENT_MAX_SLOTS in the backend. */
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

const STATUS_OPTIONS = [
  { value: "Active", label: "Active" },
  { value: "Paused", label: "Paused" },
] as const;

type AgentEditPanelProps = {
  agentId: string;
  onSaved: (agent: Agent) => void;
  onCancel: () => void;
  onDeleted?: (agentId: string) => void;
  /** Compact layout when true. Full page when false. */
  embedded?: boolean;
  /** When embedded in the agent workspace, mirrors the panel expand toggle. */
  panelExpanded?: boolean;
};

type CatalogTab = "tools" | "triggers" | "graphs";

function toggleValue(list: string[], value: string): string[] {
  return list.includes(value)
    ? list.filter((v) => v !== value)
    : [...list, value];
}

/** Shared accent for tools, triggers, and graphs (light-theme readable). */
const ACCENT = {
  title: "text-[var(--amber)]",
  tab: "border border-[var(--amber)]/55 bg-white text-[var(--amber)] shadow-sm",
  chip: "border-[var(--amber)]/55 bg-[var(--yellow-wash)] text-foreground/90",
} as const;

/** White field surfaces with greyish-black borders (light theme). */
const FIELD =
  "border-black/20 bg-white focus-visible:border-black/35 focus-visible:ring-0";
/** Settings fields with no box or line; an underline shows only while editing. */
const PLAIN_FIELD =
  "rounded-none border-0 border-b border-transparent bg-transparent px-0 shadow-none focus:border-black/35 focus-visible:border-black/35 focus-visible:ring-0";

/** Type scale from the trigger page: one heading size, one subtext style.
 *  The `!` beats the global h1–h6 colour rule, as it does there. */
const SECTION_HEADING =
  "text-[15px] font-semibold tracking-tight !text-[#274B92]";
const FIELD_HEADING = "text-[15px] font-semibold tracking-tight text-black/72";
const SUBTEXT = "text-[13.5px] leading-snug text-black/72";

/** One selected tool, trigger, or memory: a plain row, not a card. */
function ModuleCard({
  title,
  badge,
  onRemove,
  draggable = false,
  dragging = false,
  onDragStart,
  onDragOver,
  onDrop,
  onDragEnd,
}: {
  title: string;
  badge?: string;
  onRemove?: () => void;
  draggable?: boolean;
  dragging?: boolean;
  onDragStart?: (event: DragEvent<HTMLElement>) => void;
  onDragOver?: (event: DragEvent<HTMLElement>) => void;
  onDrop?: (event: DragEvent<HTMLElement>) => void;
  onDragEnd?: (event: DragEvent<HTMLElement>) => void;
}) {
  const cardRef = useRef<HTMLDivElement>(null);

  return (
    <div
      ref={cardRef}
      onDragOver={onDragOver}
      onDrop={onDrop}
      className={cn(
        "flex min-w-0 items-center justify-between gap-3 py-1.5",
        "transition-opacity duration-200 ease-out",
        dragging && "opacity-40",
      )}
    >
      <div className="flex min-w-0 items-center gap-2">
        {draggable ? (
          <button
            type="button"
            draggable
            onDragStart={(event) => {
              const card = cardRef.current;
              if (card) {
                const rect = card.getBoundingClientRect();
                const ghost = card.cloneNode(true) as HTMLElement;
                ghost.style.width = `${rect.width}px`;
                ghost.style.transform = "scale(1.02) rotate(1deg)";
                ghost.style.background = "white";
                ghost.style.opacity = "1";
                ghost.style.position = "fixed";
                ghost.style.top = "-9999px";
                ghost.style.left = "-9999px";
                ghost.style.pointerEvents = "none";
                ghost.style.zIndex = "9999";
                document.body.appendChild(ghost);
                event.dataTransfer.setDragImage(
                  ghost,
                  event.clientX - rect.left,
                  event.clientY - rect.top,
                );
                window.setTimeout(() => ghost.remove(), 0);
              }
              event.dataTransfer.effectAllowed = "move";
              onDragStart?.(event);
            }}
            onDragEnd={onDragEnd}
            aria-label={`Drag to reorder ${title}`}
            title="Drag to reorder"
            className="shrink-0 cursor-grab rounded-md p-0.5 text-muted-foreground transition-colors hover:bg-black/[0.06] hover:text-foreground active:cursor-grabbing"
          >
            <GripVertical className="size-4" />
          </button>
        ) : null}
        <h2 className="min-w-0 truncate text-[13.5px] font-medium text-black">
          {title}
        </h2>
      </div>
      <div className="flex shrink-0 items-center gap-1.5">
        {badge ? (
          <span
            className={cn(
              "text-[10px] font-medium tracking-wide uppercase",
              ACCENT.title,
            )}
          >
            {badge}
          </span>
        ) : null}
        {onRemove ? (
          <button
            type="button"
            aria-label={`Remove ${title}`}
            onClick={onRemove}
            className="inline-flex size-7 items-center justify-center rounded-full text-muted-foreground transition-colors hover:bg-black/[0.06] hover:text-foreground"
          >
            <X className="size-3.5" />
          </button>
        ) : null}
      </div>
    </div>
  );
}

function reorderIds(ids: string[], fromId: string, toId: string): string[] {
  const from = ids.indexOf(fromId);
  const to = ids.indexOf(toId);
  if (from < 0 || to < 0 || from === to) return ids;
  const next = [...ids];
  const [item] = next.splice(from, 1);
  next.splice(to, 0, item);
  return next;
}

function catalogLabel(value: string): string {
  return String(value || "")
    .replace(/[._]+/g, " ")
    .trim()
    .split(/\s+/)
    .map((word) => (word ? word[0].toUpperCase() + word.slice(1) : word))
    .join(" ");
}

function NameChip({
  label,
  selected,
  onToggle,
  disabled = false,
}: {
  label: string;
  selected: boolean;
  onToggle: () => void;
  disabled?: boolean;
}) {
  return (
    <button
      type="button"
      onClick={onToggle}
      disabled={disabled}
      aria-pressed={selected}
      className={cn(
        "flex w-full items-center gap-2 py-1.5 text-left font-sans text-xs font-medium leading-none tracking-tight transition-colors",
        selected
          ? "text-foreground/90"
          : "text-muted-foreground hover:text-foreground/90",
        disabled && "cursor-not-allowed opacity-70",
      )}
    >
      <span
        className={cn(
          "inline-block size-3 shrink-0 rounded-sm border",
          selected
            ? "border-[var(--amber)] bg-[var(--amber)]"
            : "border-black/30",
        )}
        aria-hidden
      />
      <span className="truncate">{label}</span>
    </button>
  );
}

function libraryGraphsOnly(rows: AgentGraph[]) {
  return rows.filter((g) => g.kind !== "user" && g.graph_id !== "user");
}

function normalizeStatus(raw?: string): string {
  const value = String(raw || "Active")
    .trim()
    .toLowerCase();
  if (value === "paused" || value === "disabled" || value === "testing") {
    return "Paused";
  }
  return "Active";
}

function scoringFromAgent(agent: Agent | null): ScoringPolicy {
  const policy = agent?.scoring_policy;
  if (!policy) return { ...DEFAULT_SCORING_POLICY };
  return {
    mode:
      policy.mode === "gap_over_price" ? "gap_over_price" : "probability_gap",
    min_score: Number(policy.min_score ?? DEFAULT_SCORING_POLICY.min_score),
    min_confidence: Number(
      policy.min_confidence ?? DEFAULT_SCORING_POLICY.min_confidence,
    ),
    min_conviction: Number(
      policy.min_conviction ?? DEFAULT_SCORING_POLICY.min_conviction,
    ),
    kelly_fraction: Number(
      policy.kelly_fraction ?? DEFAULT_SCORING_POLICY.kelly_fraction,
    ),
    max_stake_fraction: Number(
      policy.max_stake_fraction ?? DEFAULT_SCORING_POLICY.max_stake_fraction,
    ),
    starting_capital_usd:
      policy.starting_capital_usd != null
        ? Number(policy.starting_capital_usd)
        : undefined,
  };
}

/** tool_catalog is the agent's selected MCP tools (a name list). */
function toolsFromAgent(agent: Agent | null | undefined): string[] {
  const raw = agent?.tool_catalog;
  const list = Array.isArray(raw)
    ? raw
        .map(String)
        .map((t) => t.trim())
        .filter(Boolean)
    : [];
  if (!list.includes("find_markets")) {
    return ["find_markets", ...list];
  }
  return list;
}

type ChangedSection =
  | "identity"
  | "scoring"
  | "model"
  | "tools"
  | "triggers"
  | "memory";

const CHANGED_SECTION_LABEL: Record<ChangedSection, string> = {
  identity: "Identity",
  scoring: "Scoring",
  model: "Model",
  tools: "Tools",
  triggers: "Triggers",
  memory: "Memory",
};

function sameIds(a: string[], b: string[]): boolean {
  return a.length === b.length && a.every((id, index) => id === b[index]);
}

function nearNumber(a: number, b: number): boolean {
  return Number.isFinite(a) && Number.isFinite(b) && Math.abs(a - b) < 1e-6;
}

function slotsFromAgent(agent: Agent): number {
  return agent.max_slots &&
    agent.max_slots > 0 &&
    agent.max_slots <= MAX_MAX_SLOTS
    ? agent.max_slots
    : DEFAULT_MAX_SLOTS;
}

/** How far along memory's cause→effect links the agent may trade: 1–3, default 3. */
const MEMORY_HOP_OPTIONS = [
  { value: 1, label: "1 hop — what the event directly affects" },
  { value: 2, label: "2 hops — and what that affects" },
  { value: 3, label: "3 hops — third-order effects" },
] as const;

function guardFromAgent(agent?: Agent | null): boolean {
  return String(agent?.reasoning_guard || "").toLowerCase() === "on";
}

function effortFromAgent(agent?: Agent | null): AgentEffort {
  return normalizeAgentEffort(agent?.reasoning_effort);
}

function hopsFromAgent(agent?: Agent | null): number {
  const hops = Number(agent?.memory_scope_hops);
  return Number.isInteger(hops) && hops >= 1 && hops <= 3 ? hops : 3;
}

function baselineGraphIds(agent: Agent): string[] {
  const fromGraphs = (agent.graphs || [])
    .slice()
    .sort((a, b) => a.priority - b.priority)
    .map((g) => g.graph_id)
    .filter(Boolean);
  if (fromGraphs.length) return fromGraphs.filter((id) => id !== "user");
  if (agent.graph_id && agent.graph_id !== "user") return [agent.graph_id];
  return [];
}

function changedSections(
  baseline: Agent,
  form: {
    name: string;
    userPrompt: string;
    status: string;
    tradingMode: "paper" | "live";
    tradingPaused: boolean;
    scoringPolicy: ScoringPolicy;
    startingCapitalUsd: number;
    maxSlots: number;
    model: string;
    /** The level the agent would run at (already resolved against the model). */
    reasoningEffort: AgentEffort;
    tools: string[];
    enabledTriggers: string[];
    selectedGraphIds: string[];
    memoryHops: number;
    memoryTemperature: MemoryTemperature;
    reasoningGuard: boolean;
  },
): ChangedSection[] {
  const changed: ChangedSection[] = [];
  const baseMode =
    String(baseline.trading_mode || "paper").toLowerCase() === "live"
      ? "live"
      : "paper";
  if (
    form.name.trim() !== (baseline.name || "").trim() ||
    form.userPrompt.trim() !== (baseline.user_prompt || "").trim() ||
    form.status !== normalizeStatus(baseline.status) ||
    form.tradingMode !== baseMode ||
    form.tradingPaused !== Boolean(baseline.trading_paused)
  ) {
    changed.push("identity");
  }

  const basePolicy = scoringFromAgent(baseline);
  const baseCapital =
    basePolicy.starting_capital_usd ?? DEFAULT_STARTING_CAPITAL_USD;
  if (
    form.scoringPolicy.mode !== basePolicy.mode ||
    !nearNumber(form.scoringPolicy.min_score, basePolicy.min_score) ||
    !nearNumber(form.scoringPolicy.min_confidence, basePolicy.min_confidence) ||
    !nearNumber(form.scoringPolicy.min_conviction, basePolicy.min_conviction) ||
    !nearNumber(form.scoringPolicy.kelly_fraction, basePolicy.kelly_fraction) ||
    !nearNumber(
      form.scoringPolicy.max_stake_fraction,
      basePolicy.max_stake_fraction,
    ) ||
    !nearNumber(form.startingCapitalUsd, baseCapital) ||
    form.maxSlots !== slotsFromAgent(baseline)
  ) {
    changed.push("scoring");
  }

  if (
    form.model !== normalizeAgentModel(baseline.model) ||
    form.reasoningEffort !== effortFromAgent(baseline)
  ) {
    changed.push("model");
  }
  if (!sameIds(form.tools, toolsFromAgent(baseline))) changed.push("tools");
  if (
    !sameIds(
      form.enabledTriggers,
      (baseline.enabled_triggers || []).filter(Boolean),
    )
  ) {
    changed.push("triggers");
  }
  if (
    !sameIds(form.selectedGraphIds, baselineGraphIds(baseline)) ||
    form.memoryHops !== hopsFromAgent(baseline) ||
    form.memoryTemperature !== normalizeMemoryTemperature(baseline.memory_temperature) ||
    form.reasoningGuard !== guardFromAgent(baseline)
  ) {
    changed.push("memory");
  }
  return changed;
}

function changedSectionClass(changed: boolean): string {
  return changed
    ? "rounded-xl bg-[var(--blue-wash)] px-3 py-3 ring-1 ring-[var(--blue)]/30"
    : "";
}

function applyAgentToForm(
  agent: Agent,
  setters: {
    setName: (v: string) => void;
    setUserPrompt: (v: string) => void;
    setStatus: (v: string) => void;
    setTradingMode: (v: "paper" | "live") => void;
    setHasTradingWallet: (v: boolean) => void;
    setTradingPaused: (v: boolean) => void;
    setScoringPolicy: (v: ScoringPolicy) => void;
    setStartingCapital: (v: string) => void;
    setMaxSlots: (v: string) => void;
    setModel: (v: AgentModel) => void;
    setReasoningEffort: (v: AgentEffort) => void;
    setTools: (v: string[]) => void;
    setEnabledTriggers: (v: string[]) => void;
    setSelectedGraphIds: (v: string[]) => void;
    setMemoryHops: (v: number) => void;
    setMemoryTemperature: (v: MemoryTemperature) => void;
    setReasoningGuard: (v: boolean) => void;
    setBaseline: (v: Agent) => void;
  },
) {
  setters.setName(agent.name || "");
  setters.setUserPrompt(agent.user_prompt || "");
  setters.setStatus(
    String(agent.status || "Active").toLowerCase() === "active"
      ? normalizeStatus(agent.status)
      : normalizeStatus(agent.status),
  );
  setters.setTradingMode(
    String(agent.trading_mode || "paper").toLowerCase() === "live"
      ? "live"
      : "paper",
  );
  setters.setHasTradingWallet(Boolean(agent.has_trading_wallet));
  setters.setTradingPaused(Boolean(agent.trading_paused));

  const policy = scoringFromAgent(agent);
  setters.setScoringPolicy(policy);
  setters.setStartingCapital(
    String(policy.starting_capital_usd ?? DEFAULT_STARTING_CAPITAL_USD),
  );
  setters.setMaxSlots(
    String(
      agent.max_slots && agent.max_slots > 0 && agent.max_slots <= MAX_MAX_SLOTS
        ? agent.max_slots
        : DEFAULT_MAX_SLOTS,
    ),
  );
  setters.setModel(normalizeAgentModel(agent.model));
  setters.setReasoningEffort(effortFromAgent(agent));
  setters.setTools(toolsFromAgent(agent));
  setters.setEnabledTriggers((agent.enabled_triggers || []).filter(Boolean));
  const graphIds =
    (agent.graphs || [])
      .slice()
      .sort((a, b) => a.priority - b.priority)
      .map((g) => g.graph_id)
      .filter(Boolean) || [];
  if (!graphIds.length && agent.graph_id) {
    setters.setSelectedGraphIds([agent.graph_id]);
  } else {
    setters.setSelectedGraphIds(graphIds.filter((id) => id !== "user"));
  }
  setters.setMemoryHops(hopsFromAgent(agent));
  setters.setMemoryTemperature(normalizeMemoryTemperature(agent.memory_temperature));
  setters.setReasoningGuard(guardFromAgent(agent));
  setters.setBaseline(agent);
}

export function AgentEditPanel({
  agentId,
  onSaved,
  onCancel,
  onDeleted,
  embedded = false,
  panelExpanded = false,
}: AgentEditPanelProps) {
  const { session } = useAuth();
  const cacheScope = session?.user?.id || "anon";
  /** Collapsed workspace editor: config + modules; catalog opens on Add. */
  const compactModules = embedded && !panelExpanded;

  const [boot] = useState(() => {
    setAgentsCacheScope(cacheScope);
    return {
      agent: peekAgent(agentId),
      schema: peekCatalogSchema(),
      triggers: peekCatalogTriggers() || [],
      graphs: libraryGraphsOnly(peekCatalogGraphs()?.graphs || []),
    };
  });

  const [agent, setAgent] = useState<Agent | null>(boot.agent);
  const [baseline, setBaseline] = useState<Agent | null>(boot.agent);
  const [schema, setSchema] = useState<AgentDeploySchema | null>(boot.schema);
  const [triggers, setTriggers] = useState<AgentTrigger[]>(boot.triggers);
  const [graphs, setGraphs] = useState<AgentGraph[]>(boot.graphs);
  const [loading, setLoading] = useState(() => !boot.agent);
  const [saving, setSaving] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const [showNewTrigger, setShowNewTrigger] = useState(false);
  const [showToolPicker, setShowToolPicker] = useState(false);
  const [showTriggerPicker, setShowTriggerPicker] = useState(false);
  const [showMemoryPicker, setShowMemoryPicker] = useState(false);
  const [showNewGraph, setShowNewGraph] = useState(false);
  const [showLiveConfirm, setShowLiveConfirm] = useState(false);
  const [showDeleteConfirm, setShowDeleteConfirm] = useState(false);
  const [deleteNameConfirm, setDeleteNameConfirm] = useState("");
  const [pendingLiveSave, setPendingLiveSave] = useState(false);
  const [walletReadyForLive, setWalletReadyForLive] = useState(false);
  const [walletNonce, setWalletNonce] = useState(0);
  const [catalogTab, setCatalogTab] = useState<CatalogTab>("tools");
  const [catalogQuery, setCatalogQuery] = useState("");
  const [draggingGraphId, setDraggingGraphId] = useState<string | null>(null);

  function openCatalog(tab: CatalogTab) {
    setCatalogTab(tab);
    setCatalogQuery("");
    // Tools / triggers / memory all use centered popups.
    setShowToolPicker(tab === "tools");
    setShowTriggerPicker(tab === "triggers");
    setShowMemoryPicker(tab === "graphs");
  }

  function selectCatalogTab(tab: CatalogTab) {
    setCatalogTab(tab);
    setCatalogQuery("");
    setShowNewTrigger(false);
    setShowNewGraph(false);
    setShowToolPicker(false);
    setShowTriggerPicker(false);
    setShowMemoryPicker(false);
  }

  const [name, setName] = useState(boot.agent?.name || "");
  const [userPrompt, setUserPrompt] = useState(boot.agent?.user_prompt || "");
  const [status, setStatus] = useState(
    String(boot.agent?.status || "Active").toLowerCase() === "active"
      ? normalizeStatus(boot.agent?.status)
      : "Paused",
  );
  const [lifecycleBusy, setLifecycleBusy] = useState(false);
  const [tradingMode, setTradingMode] = useState<"paper" | "live">(
    String(boot.agent?.trading_mode || "paper").toLowerCase() === "live"
      ? "live"
      : "paper",
  );
  const [hasTradingWallet, setHasTradingWallet] = useState(
    Boolean(boot.agent?.has_trading_wallet),
  );
  const [tradingPaused, setTradingPaused] = useState(
    Boolean(boot.agent?.trading_paused),
  );
  const [scoringPolicy, setScoringPolicy] = useState<ScoringPolicy>(() =>
    scoringFromAgent(boot.agent),
  );
  const [startingCapital, setStartingCapital] = useState(
    String(
      boot.agent?.scoring_policy?.starting_capital_usd ??
        DEFAULT_STARTING_CAPITAL_USD,
    ),
  );
  const [maxSlots, setMaxSlots] = useState(
    String(boot.agent?.max_slots || DEFAULT_MAX_SLOTS),
  );
  const [model, setModel] = useState(() =>
    normalizeAgentModel(boot.agent?.model),
  );
  const [tools, setTools] = useState<string[]>(() =>
    toolsFromAgent(boot.agent),
  );
  const [enabledTriggers, setEnabledTriggers] = useState<string[]>(
    (boot.agent?.enabled_triggers || []).filter(Boolean),
  );
  const [selectedGraphIds, setSelectedGraphIds] = useState<string[]>(() => {
    const fromGraphs = (boot.agent?.graphs || [])
      .slice()
      .sort((a, b) => a.priority - b.priority)
      .map((g) => g.graph_id)
      .filter(Boolean);
    if (fromGraphs.length) return fromGraphs.filter((id) => id !== "user");
    if (boot.agent?.graph_id && boot.agent.graph_id !== "user") {
      return [boot.agent.graph_id];
    }
    return [];
  });
  const [memoryHops, setMemoryHops] = useState<number>(() =>
    hopsFromAgent(boot.agent),
  );
  const [memoryTemperature, setMemoryTemperature] = useState<MemoryTemperature>(() =>
    normalizeMemoryTemperature(boot.agent?.memory_temperature),
  );
  const [reasoningGuard, setReasoningGuard] = useState<boolean>(() =>
    guardFromAgent(boot.agent),
  );
  const [reasoningEffort, setReasoningEffort] = useState<AgentEffort>(() =>
    effortFromAgent(boot.agent),
  );

  /** Once the user edits or we save, ignore stale in-flight hydrations. */
  const allowRemoteHydrationRef = useRef(true);
  const hydrateSeqRef = useRef(0);
  const editorRef = useRef<HTMLElement>(null);

  const formSetters = {
    setName,
    setUserPrompt,
    setStatus,
    setTradingMode,
    setHasTradingWallet,
    setTradingPaused,
    setScoringPolicy,
    setStartingCapital,
    setMaxSlots,
    setModel,
    setReasoningEffort,
    setTools,
    setEnabledTriggers,
    setSelectedGraphIds,
    setMemoryHops,
    setMemoryTemperature,
    setReasoningGuard,
    setBaseline,
  };

  function markLocalEdit() {
    allowRemoteHydrationRef.current = false;
  }

  function patchScoring(patch: Partial<ScoringPolicy>) {
    markLocalEdit();
    setScoringPolicy((prev) => ({ ...prev, ...patch }));
  }

  function revealChange(section: ChangedSection) {
    if (section === "tools" || section === "triggers" || section === "memory") {
      selectCatalogTab(section === "memory" ? "graphs" : section);
    }
    const key =
      section === "tools" || section === "triggers" || section === "memory"
        ? "modules"
        : section;
    requestAnimationFrame(() => {
      editorRef.current
        ?.querySelector(`[data-edit-section="${key}"]`)
        ?.scrollIntoView({ behavior: "smooth", block: "nearest" });
    });
  }

  function patchTools(next: string[] | ((prev: string[]) => string[])) {
    markLocalEdit();
    setTools((prev) => {
      const resolved = typeof next === "function" ? next(prev) : next;
      return resolved.includes("find_markets")
        ? resolved
        : ["find_markets", ...resolved];
    });
  }

  function patchTriggers(next: string[] | ((prev: string[]) => string[])) {
    markLocalEdit();
    setEnabledTriggers(next);
  }

  function patchGraphIds(next: string[] | ((prev: string[]) => string[])) {
    markLocalEdit();
    setSelectedGraphIds(next);
  }

  useEffect(() => {
    if (!compactModules) {
      const frame = requestAnimationFrame(() => {
        setShowToolPicker(false);
        setShowTriggerPicker(false);
        setShowMemoryPicker(false);
      });
      return () => cancelAnimationFrame(frame);
    }
  }, [compactModules]);

  useEffect(() => {
    let cancelled = false;
    const seq = ++hydrateSeqRef.current;
    allowRemoteHydrationRef.current = true;
    setAgentsCacheScope(cacheScope);

    const stillCurrent = () =>
      !cancelled &&
      seq === hydrateSeqRef.current &&
      allowRemoteHydrationRef.current;

    (async () => {
      setError(null);
      if (!boot.agent) setLoading(true);
      try {
        const cached = boot.agent || (await readAgent(agentId));
        if (cancelled) return;
        if (cached && stillCurrent()) {
          setAgent(cached);
          applyAgentToForm(cached, formSetters);
          setLoading(false);
        }

        const [agentRes, schemaRes, triggersRes, graphsRes] = await Promise.all(
          [
            fetchAgent(agentId),
            fetchAgentSchema().catch(() => null),
            fetchTriggers().catch(() => [] as AgentTrigger[]),
            fetchGraphs().catch(() => ({
              graphs: [] as AgentGraph[],
              activeGraphId: null as string | null,
            })),
          ],
        );
        if (cancelled) return;

        // Never clobber in-progress edits / a just-saved form with a stale GET.
        if (stillCurrent()) {
          setAgent(agentRes);
          applyAgentToForm(agentRes, formSetters);
          void writeAgent(agentRes);
        }

        if (schemaRes) {
          setSchema(schemaRes);
          void writeCatalogSchema(schemaRes);
        } else {
          const cachedSchema = await readCatalogSchema();
          if (!cancelled && cachedSchema) setSchema(cachedSchema);
        }

        setTriggers(triggersRes);
        void writeCatalogTriggers(triggersRes);

        const libraryOnly = libraryGraphsOnly(graphsRes.graphs || []);
        setGraphs(libraryOnly);
        void writeCatalogGraphs({
          graphs: graphsRes.graphs || [],
          activeGraphId: graphsRes.activeGraphId,
        });
      } catch (err) {
        if (!cancelled) {
          setError(err instanceof Error ? err.message : "Failed to load agent");
        }
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();

    return () => {
      cancelled = true;
    };
    // Only reload when agent/scope changes.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [agentId, cacheScope]);

  const toolCatalog = useMemo(() => schema?.catalog?.tools || [], [schema]);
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
      graphs.filter((g) => {
        if (!q) return true;
        return `${g.name || ""} ${g.graph_id} ${g.description || ""}`
          .toLowerCase()
          .includes(q);
      }),
    [graphs, q],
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

  const changed = useMemo(() => {
    if (!baseline) return [] as ChangedSection[];
    const parsedSlots = Number.parseInt(maxSlots, 10);
    return changedSections(baseline, {
      name,
      userPrompt,
      status,
      tradingMode,
      tradingPaused,
      scoringPolicy,
      startingCapitalUsd,
      maxSlots: parsedSlots,
      model,
      reasoningEffort: effectiveAgentEffort(schema, model, reasoningEffort),
      tools,
      enabledTriggers,
      selectedGraphIds,
      memoryHops,
      memoryTemperature,
      reasoningGuard,
    });
  }, [
    baseline,
    name,
    userPrompt,
    status,
    tradingMode,
    tradingPaused,
    scoringPolicy,
    startingCapitalUsd,
    maxSlots,
    model,
    reasoningEffort,
    schema,
    tools,
    enabledTriggers,
    selectedGraphIds,
    memoryHops,
    memoryTemperature,
    reasoningGuard,
  ]);

  const dirty = useMemo(() => {
    const sections = new Set(changed);
    return {
      identity: sections.has("identity"),
      scoring: sections.has("scoring"),
      model: sections.has("model"),
      tools: sections.has("tools"),
      triggers: sections.has("triggers"),
      memory: sections.has("memory"),
    };
  }, [changed]);

  const isDirty = changed.length > 0;
  const activeModuleDirty =
    catalogTab === "graphs"
      ? dirty.memory
      : catalogTab === "tools"
        ? dirty.tools
        : dirty.triggers;

  const leftPanelComplete = useMemo(() => {
    if (!name.trim() || !userPrompt.trim()) return false;
    if (!model) return false;
    if (startingCapitalError) return false;
    return true;
  }, [name, userPrompt, model, startingCapitalError]);

  const canSave =
    leftPanelComplete &&
    enabledTriggers.length > 0 &&
    selectedGraphIds.length > 0 &&
    !saving &&
    !deleting;

  const saveDisabledReason = !isDirty
    ? "No changes to save"
    : startingCapitalError
      ? startingCapitalError
      : !leftPanelComplete
        ? "Fill name, brief, and model first"
        : enabledTriggers.length === 0
          ? "Select at least one trigger"
          : selectedGraphIds.length === 0
            ? "Select or create a memory"
            : undefined;

  async function persistConfig(opts?: { confirmLive?: boolean }) {
    if (!name.trim() || !userPrompt.trim()) {
      setError("Name and trading brief are required.");
      return;
    }
    if (!enabledTriggers.length) {
      setError("Select at least one trigger.");
      return;
    }
    if (!selectedGraphIds.length) {
      setError("Select or create a memory before saving.");
      return;
    }
    if (startingCapitalError) {
      setError(startingCapitalError);
      return;
    }

    const baselineMode =
      String(baseline?.trading_mode || "paper").toLowerCase() === "live"
        ? "live"
        : "paper";
    if (
      tradingMode === "live" &&
      baselineMode !== "live" &&
      !opts?.confirmLive
    ) {
      setError(null);
      setPendingLiveSave(true);
      setShowLiveConfirm(true);
      return;
    }

    const graphsPayload = selectedGraphIds.map((graph_id, index) => ({
      graph_id,
      priority: index + 1,
    }));
    const primary = graphsPayload[0];

    setSaving(true);
    setError(null);
    // Block stale hydrations for the whole save round-trip.
    allowRemoteHydrationRef.current = false;
    try {
      // Mode alone goes through the confirm endpoint path when switching to
      // live with an explicit confirmation. The wallet already exists — it is
      // created and funded beforehand — and the server re-checks that its
      // free balance covers this agent's starting capital on every switch.
      if (
        tradingMode === "live" &&
        baselineMode !== "live" &&
        opts?.confirmLive
      ) {
        let updatedAgents: Agent[] = [];
        try {
          updatedAgents = await patchAgentTradingMode(agentId, "live", false, {
            tradingPaused,
          });
        } catch (err) {
          if (!(err instanceof TradingModeConfirmError)) throw err;
          updatedAgents = await patchAgentTradingMode(agentId, "live", true, {
            tradingPaused,
          });
        }
        const updated =
          updatedAgents.find((a) => a.agent_id === agentId) ?? updatedAgents[0];
        if (updated?.has_trading_wallet) {
          setHasTradingWallet(true);
        }
      }

      const payload: Record<string, unknown> = {
        name: name.trim(),
        user_prompt: userPrompt.trim(),
        status,
        trading_mode: tradingMode,
        trading_paused: tradingPaused,
        scoring_policy: {
          ...scoringPolicy,
          starting_capital_usd: startingCapitalUsd,
        },
        model,
        max_slots: Math.min(
          MAX_MAX_SLOTS,
          Math.max(1, Number.parseInt(maxSlots, 10) || DEFAULT_MAX_SLOTS),
        ),
        tool_catalog: tools,
        enabled_triggers: enabledTriggers,
        graph_id: primary.graph_id,
        graphs: graphsPayload,
        user_graph_priority: null,
        memory_scope_hops: memoryHops,
        memory_temperature: memoryTemperature,
        reasoning_guard: reasoningGuard ? "on" : "off",
        reasoning_effort: effectiveAgentEffort(schema, model, reasoningEffort),
      };

      let updated: Agent;
      try {
        updated = await updateAgent(agentId, payload);
      } catch (err) {
        throw err;
      }
      // Lock out any in-flight GET that still has the pre-save tool list.
      allowRemoteHydrationRef.current = false;
      setAgent(updated);
      setBaseline(updated);
      applyAgentToForm(updated, formSetters);
      void writeAgent(updated);
      onSaved(updated);
    } catch (err) {
      if (err instanceof TradingModeConfirmError) {
        setPendingLiveSave(true);
        setShowLiveConfirm(true);
        setError(err.reply);
      } else if (
        err instanceof WalletRequiredError ||
        err instanceof WalletTopupRequiredError ||
        err instanceof WalletBalanceUnverifiedError
      ) {
        // The server refused at the live boundary — rescan the wallet state
        // so the confirm dialog shows exactly what is missing.
        setWalletNonce((nonce) => nonce + 1);
        setShowLiveConfirm(true);
        setPendingLiveSave(false);
        setError(err.message);
      } else {
        setError(err instanceof Error ? err.message : "Save failed");
      }
    } finally {
      setSaving(false);
      setPendingLiveSave(false);
    }
  }

  async function toggleRuntimeLifecycle() {
    const current = String(agent?.status || "Active").toLowerCase();
    setLifecycleBusy(true);
    setError(null);
    try {
      const updated =
        current === "active"
          ? await pauseAgent(agentId)
          : await resumeAgent(agentId);
      setAgent(updated);
      setBaseline(updated);
      applyAgentToForm(updated, formSetters);
      void writeAgent(updated);
      onSaved(updated);
    } catch (err) {
      setError(
        err instanceof Error ? err.message : "Could not change runtime state",
      );
    } finally {
      setLifecycleBusy(false);
    }
  }

  function closeDeleteConfirm() {
    setShowDeleteConfirm(false);
    setDeleteNameConfirm("");
  }

  async function handleDelete() {
    setDeleting(true);
    setError(null);
    closeDeleteConfirm();
    try {
      await deleteAgent(agentId);
      onDeleted?.(agentId);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Delete failed");
    } finally {
      setDeleting(false);
    }
  }

  if (loading) {
    return (
      <div
        className={cn(
          "grid place-items-center text-sm text-muted-foreground",
          !embedded &&
            "min-h-0 flex-1 rounded-l-[2rem] rounded-r-none border border-r-0 border-black/15 bg-white",
          embedded && "min-h-0 flex-1 py-16",
        )}
      >
        Loading agent…
      </div>
    );
  }

  if (!agent) {
    return (
      <div
        className={cn(
          "grid place-items-center gap-3 text-sm",
          !embedded &&
            "min-h-0 flex-1 rounded-l-[2rem] rounded-r-none border border-r-0 border-black/15 bg-white",
          embedded && "min-h-0 flex-1 py-16",
        )}
      >
        <p className="text-destructive">{error || "Agent not found"}</p>
        <Button type="button" variant="outline" size="sm" onClick={onCancel}>
          Back
        </Button>
      </div>
    );
  }

  const selectClass = `mt-1.5 w-full ${PLAIN_FIELD} py-2 text-[13.5px] text-black outline-none`;
  const selectTriggerClass = `mt-1.5 h-10 w-full ${PLAIN_FIELD} text-[13.5px] text-black data-[size=default]:h-10`;

  function renderCatalogBody({
    hideTabs = false,
    onClose,
  }: { hideTabs?: boolean; onClose?: () => void } = {}) {
    const catalogTitle =
      catalogTab === "tools"
        ? "Add tools"
        : catalogTab === "triggers"
          ? "Add triggers"
          : "Add memories";

    return (
      <>
        {onClose ? (
          <header className="flex shrink-0 items-center justify-between gap-3 border-b border-black/[0.08] px-4 py-3">
            <h2 className="min-w-0 truncate text-sm font-semibold tracking-tight">
              {catalogTitle}
            </h2>
            <button
              type="button"
              aria-label="Close"
              onClick={onClose}
              className="inline-flex size-8 shrink-0 items-center justify-center rounded-lg border border-black/[0.1] text-muted-foreground transition-colors hover:bg-black/[0.06] hover:text-foreground"
            >
              <X className="size-4" aria-hidden="true" />
            </button>
          </header>
        ) : null}

        {!hideTabs ? (
          <div className="flex flex-wrap items-center gap-1 border-b border-black/[0.06] p-2">
            {(
              [
                ["tools", "Tools"],
                ["triggers", "Trigger"],
                ["graphs", "Memory"],
              ] as const
            ).map(([tab, label]) => (
              <button
                key={tab}
                type="button"
                onClick={() => selectCatalogTab(tab)}
                className={cn(
                  "flex flex-1 items-center justify-center gap-1 rounded-lg px-1.5 py-2 text-[11px] font-medium transition-colors",
                  catalogTab === tab
                    ? ACCENT.tab
                    : "border border-transparent text-muted-foreground hover:bg-black/[0.04] hover:text-foreground",
                )}
              >
                {label}
              </button>
            ))}
          </div>
        ) : null}

        <div className="border-b border-black/[0.06] px-3 py-2">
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
              autoFocus={Boolean(onClose)}
            />
            {catalogTab === "triggers" ? (
              <Button
                type="button"
                variant="default"
                aria-label="Add trigger"
                className="size-9 shrink-0 rounded-xl border !border-black/20 bg-white p-0 text-base font-medium text-foreground/90 hover:bg-[#FAFAFA] hover:text-foreground"
                onClick={() => setShowNewTrigger(true)}
              >
                +
              </Button>
            ) : null}
            {catalogTab === "graphs" ? (
              <Button
                type="button"
                variant="default"
                aria-label="Add memory"
                className="size-9 shrink-0 rounded-xl border !border-black/20 bg-white p-0 text-base font-medium text-foreground/90 hover:bg-[#FAFAFA] hover:text-foreground"
                onClick={() => {
                  if (!name.trim()) {
                    setError(
                      "Set the agent name first. New memories use that name.",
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
                            ? prev.filter((n) => !names.includes(n))
                            : [...new Set([...prev, ...names])],
                        );
                      }}
                    >
                      {rows.every((r) => tools.includes(r.name))
                        ? "Clear"
                        : "All"}
                    </button>
                  </div>
                  <div>
                    {rows.map((tool) => (
                      <NameChip
                        key={tool.name}
                        label={`${toolLabel(tool.name)}${
                          tool.name === "find_markets" ? " (required)" : ""
                        }`}
                        selected={tools.includes(tool.name)}
                        disabled={tool.name === "find_markets"}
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
                  No tools match.
                </p>
              ) : null}
            </div>
          ) : null}

          {catalogTab === "triggers" ? (
            <div>
              {triggerRows.length ? (
                triggerRows.map((s) => (
                  <NameChip
                    key={s.trigger_id}
                    label={catalogLabel(s.name || s.trigger_id)}
                    selected={enabledTriggers.includes(s.trigger_id)}
                    onToggle={() =>
                      patchTriggers((prev) => toggleValue(prev, s.trigger_id))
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
            <div>
              {graphRows.length ? (
                graphRows.map((g) => {
                  const idx = selectedGraphIds.indexOf(g.graph_id);
                  const selected = idx >= 0;
                  return (
                    <NameChip
                      key={g.graph_id}
                      label={
                        selected
                          ? `P${idx + 1}: ${graphDisplayName(g)}`
                          : graphDisplayName(g)
                      }
                      selected={selected}
                      onToggle={() =>
                        patchGraphIds((prev) => toggleValue(prev, g.graph_id))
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
      </>
    );
  }

  return (
    <section
      ref={editorRef}
      className={cn(
        "relative flex min-h-0 flex-col overflow-hidden bg-white",
        !embedded &&
          "min-h-0 w-full flex-1 rounded-l-[2rem] rounded-r-none border border-r-0 border-black/15",
        embedded && "min-h-0 w-full flex-1",
      )}
    >
      {!embedded ? (
        <header className="relative z-[2] flex shrink-0 items-center justify-between gap-3 border-b border-black/[0.06] bg-white/95 px-4 py-3 backdrop-blur">
          <div className="flex min-w-0 items-center gap-3">
            <Button
              type="button"
              variant="ghost"
              size="icon"
              className="size-9 shrink-0 rounded-full"
              aria-label="Back"
              onClick={onCancel}
            >
              <ArrowLeft className="size-4" />
            </Button>
            <div className="min-w-0">
              <h1 className="truncate text-sm font-semibold tracking-tight sm:text-base">
                Edit {name.trim() || agent.name || agent.agent_id}
              </h1>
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
              variant="outline"
              disabled={
                lifecycleBusy ||
                String(agent?.status || "Active").toLowerCase() === "paused"
              }
              className="h-9 rounded-lg px-4 text-sm"
              onClick={() => void toggleRuntimeLifecycle()}
            >
              {lifecycleBusy
                ? "Updating…"
                : String(agent?.status || "Active").toLowerCase() === "active"
                  ? "Pause agent"
                  : "Resume agent"}
            </Button>
            <Button
              type="button"
              variant="default"
              disabled={!canSave || !isDirty}
              className="h-9 rounded-lg px-5 text-sm font-medium"
              title={saveDisabledReason}
              onClick={() => void persistConfig()}
            >
              {saving ? "Saving…" : "Save changes"}
            </Button>
          </div>
        </header>
      ) : null}

      {error ? (
        <p className="relative z-[2] shrink-0 border-b border-border bg-white px-5 py-2 text-sm text-destructive">
          {error}
        </p>
      ) : null}

      <div
        className={cn(
          "relative z-[1] flex min-h-0 flex-1",
          compactModules ? "flex-col overflow-y-auto" : "flex-col xl:flex-row",
        )}
      >
        <aside
          className={cn(
            "flex shrink-0 flex-col border-black/[0.06] bg-white",
            compactModules
              ? "w-full"
              : "max-h-[42vh] w-full xl:max-h-none xl:w-[300px] xl:border-r 2xl:w-[340px]",
          )}
        >
          <div
            className={cn(
              "space-y-8 px-4 py-4",
              compactModules
                ? "mx-auto w-full max-w-3xl px-5 md:px-7"
                : "min-h-0 flex-1 overflow-y-auto",
            )}
          >
            <section
              data-edit-section="identity"
              className={cn("space-y-3", changedSectionClass(dirty.identity))}
            >
              <h2 className={SECTION_HEADING}>
                Identity
              </h2>
              <div
                className={cn(
                  "grid grid-cols-1 items-end gap-3 sm:grid-cols-[minmax(0,1fr)_8.5rem_8.5rem]",
                  !compactModules && "xl:grid-cols-1",
                )}
              >
                <div className="min-w-0">
                  <FieldLabel className={FIELD_HEADING}>Name</FieldLabel>
                  <Input
                    value={name}
                    onChange={(e) => {
                      markLocalEdit();
                      setName(e.target.value);
                    }}
                    placeholder="Name this agent…"
                    maxLength={48}
                    className={`mt-1.5 h-10 ${PLAIN_FIELD} text-[13.5px] text-black`}
                  />
                </div>
                <div className="min-w-0">
                  <FieldLabel className={FIELD_HEADING}>Status</FieldLabel>
                  <Select
                    value={status}
                    onValueChange={(value) => {
                      markLocalEdit();
                      setStatus(value);
                    }}
                  >
                    <SelectTrigger className={selectTriggerClass}>
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent
                      position="popper"
                      align="start"
                      className="z-[120] border border-black/[0.1] bg-[var(--surface)]"
                    >
                      {STATUS_OPTIONS.map((opt) => (
                        <SelectItem key={opt.value} value={opt.value}>
                          {opt.label}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                </div>
                <div className="min-w-0">
                  <FieldLabel
                    className={FIELD_HEADING}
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
                      markLocalEdit();
                      setTradingMode(value === "live" ? "live" : "paper");
                    }}
                  >
                    <SelectTrigger className={selectTriggerClass}>
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent
                      position="popper"
                      align="start"
                      className="z-[120] border border-black/[0.1] bg-[var(--surface)]"
                    >
                      <SelectItem value="paper">Paper</SelectItem>
                      <SelectItem value="live">Live</SelectItem>
                    </SelectContent>
                  </Select>
                </div>
              </div>
              {tradingMode === "live" ? (
                <div className="space-y-3">
                  <div>
                    <FieldLabel className={FIELD_HEADING}>Trading wallet</FieldLabel>
                    {hasTradingWallet ? (
                      <div className="mt-1.5 rounded-xl border border-black/[0.1] bg-black/[0.02] px-3 py-2">
                        <p className={SUBTEXT}>
                          Ready. Your wallet is shared by all your agents — fund
                          it once with pUSD on Polygon. This agent can only ever
                          risk its starting capital, set below.
                        </p>
                        <p className={`mt-1 ${SUBTEXT}`}>
                          The deposit address lives in the Trading wallet panel.
                        </p>
                      </div>
                    ) : (
                      <p className={`mt-1.5 ${SUBTEXT}`}>
                        Conduence creates one trading wallet for you when you
                        save — no private key required, and none ever leaves the
                        secure enclave it is generated in. All your agents share
                        it.
                      </p>
                    )}
                  </div>
                  <label className={`flex items-center gap-2 ${SUBTEXT}`}>
                    <input
                      type="checkbox"
                      checked={tradingPaused}
                      onChange={(e) => {
                        markLocalEdit();
                        setTradingPaused(e.target.checked);
                      }}
                    />
                    Pause live orders for this agent
                  </label>
                </div>
              ) : null}
            </section>


            <section
              data-edit-section="scoring"
              className={cn("space-y-3", changedSectionClass(dirty.scoring))}
            >
              <h2 className={SECTION_HEADING}>
                Scoring policy
              </h2>
              <div>
                <FieldLabel
                  className={FIELD_HEADING}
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
                    patchScoring({ mode: value as ScoringPolicy["mode"] })
                  }
                >
                  <SelectTrigger className={selectTriggerClass}>
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent
                    position="popper"
                    align="start"
                    className="z-[120] border border-black/[0.1] bg-[var(--surface)]"
                  >
                    {SCORING_MODE_OPTIONS.map((opt) => (
                      <SelectItem key={opt.value} value={opt.value}>
                        {opt.label}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
              <div
                className={cn(
                  "grid grid-cols-1 gap-3 sm:grid-cols-3",
                  !compactModules && "xl:grid-cols-1",
                )}
              >
                <div>
                  <FieldLabel className={FIELD_HEADING}>Min score</FieldLabel>
                  <input
                    type="number"
                    min={0}
                    max={1}
                    step={0.01}
                    value={scoringPolicy.min_score}
                    onChange={(e) =>
                      patchScoring({ min_score: Number(e.target.value) })
                    }
                    className={selectClass}
                  />
                </div>
                <div>
                  <FieldLabel className={FIELD_HEADING}>Min confidence</FieldLabel>
                  <input
                    type="number"
                    min={0}
                    max={1}
                    step={0.01}
                    value={scoringPolicy.min_confidence}
                    onChange={(e) =>
                      patchScoring({ min_confidence: Number(e.target.value) })
                    }
                    className={selectClass}
                  />
                </div>
                <div>
                  <FieldLabel className={FIELD_HEADING}>Min conviction</FieldLabel>
                  <input
                    type="number"
                    min={0}
                    max={1}
                    step={0.01}
                    value={scoringPolicy.min_conviction}
                    onChange={(e) =>
                      patchScoring({ min_conviction: Number(e.target.value) })
                    }
                    className={selectClass}
                  />
                </div>
                <div>
                  <FieldLabel className={FIELD_HEADING}>Kelly fraction</FieldLabel>
                  <input
                    type="number"
                    min={0}
                    max={1}
                    step={0.01}
                    value={scoringPolicy.kelly_fraction}
                    onChange={(e) =>
                      patchScoring({ kelly_fraction: Number(e.target.value) })
                    }
                    className={selectClass}
                  />
                </div>
                <div>
                  <FieldLabel
                    className={FIELD_HEADING}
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
                    onChange={(e) => {
                      markLocalEdit();
                      setStartingCapital(e.target.value);
                    }}
                    placeholder={String(DEFAULT_STARTING_CAPITAL_USD)}
                    className={selectClass}
                  />
                  {startingCapitalError ? (
                    <p className="mt-1 text-[13.5px] leading-snug text-destructive">
                      {startingCapitalError}
                    </p>
                  ) : null}
                </div>
                <div>
                  <FieldLabel
                    className={FIELD_HEADING}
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
                    onChange={(e) => {
                      markLocalEdit();
                      setMaxSlots(e.target.value);
                    }}
                    placeholder={String(DEFAULT_MAX_SLOTS)}
                    className={selectClass}
                  />
                </div>
                <div>
                  <FieldLabel
                    className={FIELD_HEADING}
                    hint={
                      Number.isFinite(startingCapitalUsd)
                        ? `Up to ${formatUsd(
                            startingCapitalUsd *
                              scoringPolicy.max_stake_fraction,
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
                      patchScoring({
                        max_stake_fraction: Number(e.target.value),
                      })
                    }
                    className={selectClass}
                  />
                </div>
              </div>
            </section>

            <section
              data-edit-section="model"
              className={cn("space-y-3", changedSectionClass(dirty.model))}
            >
              <div className="flex items-center gap-1">
                <h2 className={SECTION_HEADING}>Model</h2>
                <InfoTip label="About Model">{agentModelHint(model)}</InfoTip>
              </div>
              <div className="grid grid-cols-1 items-end gap-3 sm:grid-cols-2">
                <div className="min-w-0">
                  <Select
                    value={model}
                    onValueChange={(value) => {
                      markLocalEdit();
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
                      className="z-[120] border border-black/[0.1] bg-[var(--surface)]"
                    >
                      {AGENT_MODEL_OPTIONS.map((opt) => (
                        <SelectItem key={opt.value} value={opt.value}>
                          {opt.label}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                </div>
                <div className="min-w-0">
                  <div className="flex items-center gap-1">
                    <span className="text-[12px] font-medium text-black/60">
                      Reasoning effort
                    </span>
                    <InfoTip label="About reasoning effort">{AGENT_EFFORT_HINT}</InfoTip>
                  </div>
                  <ReasoningEffortSelect
                    value={effectiveAgentEffort(schema, model, reasoningEffort)}
                    model={model}
                    schema={schema}
                    onChange={(level) => {
                      markLocalEdit();
                      setReasoningEffort(level);
                      setError(null);
                    }}
                    triggerClassName={selectTriggerClass}
                    contentClassName="z-[120] border border-black/[0.1] bg-[var(--surface)]"
                  />
                </div>
              </div>
            </section>
          </div>
        </aside>

        <div
          className={cn(
            "relative min-w-0 bg-white",
            compactModules ? "w-full shrink-0" : "min-h-0 flex-1 overflow-auto",
          )}
        >
          <div
            className={cn(
              "relative mx-auto flex w-full max-w-3xl flex-col gap-5 p-5 md:p-7",
              !compactModules && "min-h-full",
            )}
          >
            <div className="space-y-4">
              <div className="flex flex-wrap items-center justify-between gap-x-6 gap-y-2">
                {(
                  [
                    ["graphs", "Memory", selectedGraphs.length],
                    ["tools", "Tools", selectedToolItems.length],
                    ["triggers", "Triggers", selectedTriggerItems.length],
                  ] as const
                ).map(([tab, label, count]) => {
                  const tabChanged =
                    tab === "graphs"
                      ? dirty.memory
                      : tab === "tools"
                        ? dirty.tools
                        : dirty.triggers;
                  return (
                    <button
                      key={tab}
                      type="button"
                      onClick={() => {
                        selectCatalogTab(tab);
                      }}
                      aria-pressed={catalogTab === tab}
                      // Matches the Library's trigger list: black uppercase
                      // text, a blue bar on the active one.
                      className={cn(
                        "flex min-w-0 items-center gap-1.5 border-l-2 py-1.5 pl-2 text-[13.5px] text-[#0B0B0C] uppercase transition-colors",
                        catalogTab === tab
                          ? "border-[#48A8D0] font-semibold"
                          : "border-transparent hover:border-[#48A8D0]/40",
                      )}
                    >
                      <span className="truncate">{label}</span>
                      {tabChanged ? (
                        <span
                          className="size-1.5 shrink-0 rounded-full bg-[var(--blue)]"
                          aria-hidden="true"
                        />
                      ) : null}
                      <span className="font-mono text-[12px] font-normal tabular-nums text-muted-foreground">
                        {count}
                      </span>
                    </button>
                  );
                })}
              </div>

              <section
                data-edit-section="modules"
                className={cn("space-y-3", changedSectionClass(activeModuleDirty))}
              >
                <div className="flex items-center justify-between gap-3">
                  <div className="flex min-w-0 items-baseline gap-3">
                    <h3 className={SECTION_HEADING}>
                      {catalogTab === "graphs"
                        ? "Memories (priority order)"
                        : catalogTab === "tools"
                          ? "Tools"
                          : "Triggers"}
                    </h3>
                    {catalogTab === "graphs" && selectedGraphs.length > 1 ? (
                      <p className={SUBTEXT}>
                        Drag to reorder
                      </p>
                    ) : null}
                  </div>
                  {compactModules ? (
                    <button
                      type="button"
                      onClick={() => openCatalog(catalogTab)}
                      className={cn(
                        "inline-flex shrink-0 items-center gap-1 rounded-lg border px-2.5 py-1 text-[11px] font-medium transition-colors",
                        ACCENT.chip,
                        "hover:bg-black/[0.04]",
                      )}
                    >
                      <Plus className="size-3" aria-hidden="true" />
                      Add
                    </button>
                  ) : null}
                </div>

                {catalogTab === "graphs" ? (
                  <div className="flex flex-col gap-1">
                    <FieldLabel className={SUBTEXT} hint={MEMORY_TEMPERATURE_HINT}>
                      Memory temperature
                    </FieldLabel>
                    <MemoryTemperatureSelect
                      value={memoryTemperature}
                      onChange={(mode) => {
                        markLocalEdit();
                        setMemoryTemperature(mode);
                      }}
                      triggerClassName="h-9 w-full rounded-lg border border-black/10 bg-white px-2.5 text-[13.5px]"
                      contentClassName="z-[120] border border-border bg-[var(--surface)]"
                    />
                  </div>
                ) : null}

                {catalogTab === "graphs" ? (
                  <label className="flex flex-col gap-1">
                    <span className={SUBTEXT}>
                      Memory reach — how far along your memory&apos;s cause→effect
                      links this agent may research and trade
                    </span>
                    <select
                      value={memoryHops}
                      onChange={(event) => {
                        markLocalEdit();
                        setMemoryHops(Number(event.target.value));
                      }}
                      className="h-9 rounded-lg border border-black/10 bg-white px-2.5 text-[13.5px]"
                    >
                      {MEMORY_HOP_OPTIONS.map((option) => (
                        <option key={option.value} value={option.value}>
                          {option.label}
                        </option>
                      ))}
                    </select>
                  </label>
                ) : null}

                {catalogTab === "graphs" ? (
                  <div className="flex items-center justify-between gap-3">
                    <span className={SUBTEXT}>
                      Reasoning guardrail — steer the agent&apos;s reasoning back
                      inside your memory as it is written (adds a small cost per
                      wake)
                    </span>
                    <Switch
                      checked={reasoningGuard}
                      onCheckedChange={(checked) => {
                        markLocalEdit();
                        setReasoningGuard(checked);
                      }}
                      aria-label={
                        reasoningGuard
                          ? "Reasoning guardrail on"
                          : "Reasoning guardrail off"
                      }
                    />
                  </div>
                ) : null}

                {catalogTab === "graphs" ? (
                  selectedGraphs.length ? (
                    <div
                      className={cn(draggingGraphId && "cursor-grabbing")}
                    >
                      {selectedGraphs.map((g, idx) => {
                        const graphKey = g.graph_id;
                        return (
                          <ModuleCard
                            key={graphKey}
                            title={`P${idx + 1}: ${graphDisplayName(g)}`}
                            badge="reuse"
                            draggable={selectedGraphs.length > 1}
                            dragging={draggingGraphId === graphKey}
                            onDragStart={(event) => {
                              setDraggingGraphId(graphKey);
                              event.dataTransfer.setData(
                                "text/plain",
                                graphKey,
                              );
                            }}
                            onDragOver={(event) => {
                              if (!draggingGraphId) return;
                              event.preventDefault();
                              event.dataTransfer.dropEffect = "move";
                              if (draggingGraphId !== graphKey) {
                                patchGraphIds((prev) =>
                                  reorderIds(prev, draggingGraphId, graphKey),
                                );
                              }
                            }}
                            onDrop={(event) => {
                              event.preventDefault();
                              setDraggingGraphId(null);
                            }}
                            onDragEnd={() => {
                              setDraggingGraphId(null);
                            }}
                            onRemove={() =>
                              patchGraphIds((prev) =>
                                prev.filter((id) => id !== graphKey),
                              )
                            }
                          />
                        );
                      })}
                    </div>
                  ) : (
                    <p className={`py-1.5 ${SUBTEXT}`}>
                      {compactModules
                        ? "No memories yet — tap Add to attach one."
                        : "Select one or more memories — first in the list is priority 1."}
                    </p>
                  )
                ) : null}

                {catalogTab === "tools" ? (
                  selectedToolItems.length ? (
                    <div className="grid gap-x-6 sm:grid-cols-2">
                      {selectedToolItems.map((item) => (
                        <ModuleCard
                          key={`tool-${item.id}`}
                          title={item.label}
                          badge={item.id === "find_markets" ? "required" : undefined}
                          onRemove={
                            item.id === "find_markets"
                              ? undefined
                              : () =>
                                  patchTools((prev) =>
                                    prev.filter((t) => t !== item.id),
                                  )
                          }
                        />
                      ))}
                    </div>
                  ) : (
                    <p className={`py-1.5 ${SUBTEXT}`}>
                      {compactModules
                        ? "No tools yet — tap Add to equip some."
                        : "No tools selected yet."}
                    </p>
                  )
                ) : null}

                {catalogTab === "triggers" ? (
                  selectedTriggerItems.length ? (
                    <div className="grid gap-x-6 sm:grid-cols-2">
                      {selectedTriggerItems.map((item) => (
                        <ModuleCard
                          key={`trigger-${item.id}`}
                          title={item.label}
                          onRemove={() =>
                            patchTriggers((prev) =>
                              prev.filter((s) => s !== item.id),
                            )
                          }
                        />
                      ))}
                    </div>
                  ) : (
                    <p className={`py-1.5 ${SUBTEXT}`}>
                      {compactModules
                        ? "No triggers yet — tap Add to attach one."
                        : "No triggers selected yet."}
                    </p>
                  )
                ) : null}
              </section>
            </div>

            <section className="space-y-3 pt-5">
              <h2 className="text-[15px] font-semibold tracking-tight !text-destructive">
                Danger zone
              </h2>
              <p className={SUBTEXT}>
                Delete removes this agent. Runs, traces, and positions stay
                keyed by its id until you delete it. Other agents on the same
                sandbox keep running.
              </p>
              <div className="flex flex-wrap gap-2">
                <Button
                  type="button"
                  variant="destructive"
                  size="sm"
                  disabled={deleting || saving}
                  className="h-8 rounded-none"
                  onClick={() => {
                    setDeleteNameConfirm("");
                    setShowDeleteConfirm(true);
                  }}
                >
                  {deleting ? "Deleting…" : "Delete agent"}
                </Button>
              </div>
            </section>
          </div>
        </div>

        {!compactModules ? (
          <aside className="flex max-h-[48vh] w-full shrink-0 flex-col border-t border-black/[0.06] bg-white xl:max-h-none xl:w-[320px] xl:border-t-0 xl:border-l 2xl:w-[360px]">
            {renderCatalogBody()}
          </aside>
        ) : null}
      </div>

      {isDirty ? (
        <div
          className="relative z-[3] flex shrink-0 flex-wrap items-center justify-between gap-x-3 gap-y-2 border-t border-[var(--blue)]/25 bg-[var(--blue-wash)] px-4 py-2.5"
          role="status"
        >
          <p className="min-w-0 text-sm text-foreground/90">
            <span className="font-medium">Unsaved changes</span>
            <span className="text-muted-foreground"> in </span>
            {changed.map((section, index) => (
              <span key={section}>
                {index > 0 ? ", " : null}
                <button
                  type="button"
                  className="font-medium text-[var(--blue)] underline-offset-2 hover:underline"
                  onClick={() => revealChange(section)}
                >
                  {CHANGED_SECTION_LABEL[section]}
                </button>
              </span>
            ))}
            {!canSave && saveDisabledReason ? (
              <span className="mt-0.5 block text-xs text-muted-foreground">
                {saveDisabledReason}
              </span>
            ) : null}
          </p>
          <Button
            type="button"
            disabled={!canSave}
            title={saveDisabledReason}
            className="h-9 shrink-0 rounded-lg px-5 text-sm font-medium"
            onClick={() => void persistConfig()}
          >
            {saving ? "Saving…" : "Save changes"}
          </Button>
        </div>
      ) : null}

      {showToolPicker && typeof document !== "undefined"
        ? createPortal(
            <div
              className="fixed inset-0 z-[80] flex items-center justify-center p-4 sm:p-6"
              role="dialog"
              aria-modal="true"
              aria-label="Add tools"
            >
              <button
                type="button"
                aria-label="Dismiss"
                className="absolute inset-0 bg-black/45 backdrop-blur-[6px] supports-[backdrop-filter]:bg-black/35"
                onClick={() => setShowToolPicker(false)}
              />
              <div className="relative flex max-h-[min(720px,88dvh)] min-h-0 w-full max-w-lg flex-col overflow-hidden rounded-2xl border border-black/[0.12] bg-[#FFFFFF] shadow-[0_28px_90px_rgba(0,0,0,0.55)]">
                <div className="h-0.5 w-full shrink-0 bg-[var(--amber)]/55" />
                <header className="flex shrink-0 items-center justify-between gap-3 border-b border-black/[0.08] px-5 py-4">
                  <h2 className="min-w-0 truncate text-base font-semibold tracking-tight">
                    Add tools
                  </h2>
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon"
                    aria-label="Close add tools"
                    onClick={() => setShowToolPicker(false)}
                    className="size-9 shrink-0 rounded-full"
                  >
                    <X className="size-4" />
                  </Button>
                </header>
                <div className="shrink-0 border-b border-black/[0.08] px-5 py-3">
                  <Input
                    value={catalogQuery}
                    onChange={(e) => setCatalogQuery(e.target.value)}
                    placeholder="Search tools…"
                    className={`h-9 w-full rounded-xl ${FIELD}`}
                    autoFocus
                  />
                </div>
                <div className="min-h-0 flex-1 overflow-y-auto px-5 py-3">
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
                              const allOn = names.every((n) =>
                                tools.includes(n),
                              );
                              patchTools((prev) =>
                                allOn
                                  ? prev.filter((n) => !names.includes(n))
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
                              label={`${toolLabel(tool.name)}${tool.name === "find_markets" ? " (required)" : ""}`}
                              selected={tools.includes(tool.name)}
                              disabled={tool.name === "find_markets"}
                              onToggle={() =>
                                patchTools((prev) =>
                                  toggleValue(prev, tool.name),
                                )
                              }
                            />
                          ))}
                        </div>
                      </div>
                    ))}
                    {!toolGroups.length ? (
                      <p className="py-8 text-center text-xs text-muted-foreground">
                        No tools match.
                      </p>
                    ) : null}
                  </div>
                </div>
                <div className="shrink-0 border-t border-black/[0.08] px-5 py-3">
                  <Button
                    type="button"
                    variant="default"
                    className="h-9 w-full text-sm font-medium"
                    onClick={() => setShowToolPicker(false)}
                  >
                    Done
                  </Button>
                </div>
              </div>
            </div>,
            document.body,
          )
        : null}

      {showTriggerPicker && !showNewTrigger && typeof document !== "undefined"
        ? createPortal(
            <div
              className="fixed inset-0 z-[80] flex items-center justify-center p-4 sm:p-6"
              role="dialog"
              aria-modal="true"
              aria-label="Add triggers"
            >
              <button
                type="button"
                aria-label="Dismiss"
                className="absolute inset-0 bg-black/45 backdrop-blur-[6px] supports-[backdrop-filter]:bg-black/35"
                onClick={() => setShowTriggerPicker(false)}
              />
              <div className="relative flex max-h-[min(720px,88dvh)] min-h-0 w-full max-w-lg flex-col overflow-hidden rounded-2xl border border-black/[0.12] bg-[#FFFFFF] shadow-[0_28px_90px_rgba(0,0,0,0.55)]">
                <div className="h-0.5 w-full shrink-0 bg-[var(--amber)]/55" />
                <header className="flex shrink-0 items-center justify-between gap-3 border-b border-black/[0.08] px-5 py-4">
                  <h2 className="min-w-0 truncate text-base font-semibold tracking-tight">
                    Add triggers
                  </h2>
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon"
                    aria-label="Close add triggers"
                    onClick={() => setShowTriggerPicker(false)}
                    className="size-9 shrink-0 rounded-full"
                  >
                    <X className="size-4" />
                  </Button>
                </header>
                <div className="shrink-0 border-b border-black/[0.08] px-5 py-3">
                  <div className="flex items-center gap-2">
                    <Input
                      value={catalogQuery}
                      onChange={(e) => setCatalogQuery(e.target.value)}
                      placeholder="Search triggers…"
                      className={`h-9 min-w-0 flex-1 rounded-xl ${FIELD}`}
                    />
                    <Button
                      type="button"
                      variant="default"
                      aria-label="Create new trigger"
                      className="h-9 shrink-0 rounded-xl border !border-black/20 bg-white px-3 text-[12px] font-medium text-foreground/90 hover:bg-[#FAFAFA] hover:text-foreground"
                      onClick={() => setShowNewTrigger(true)}
                    >
                      <Plus className="size-3.5" aria-hidden="true" />
                      New
                    </Button>
                  </div>
                </div>
                <div className="min-h-0 flex-1 overflow-y-auto px-5 py-3">
                  <div className="space-y-1.5">
                    {triggerRows.length ? (
                      triggerRows.map((s) => (
                        <NameChip
                          key={s.trigger_id}
                          label={catalogLabel(s.name || s.trigger_id)}
                          selected={enabledTriggers.includes(s.trigger_id)}
                          onToggle={() =>
                            patchTriggers((prev) =>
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
                </div>
                <div className="shrink-0 border-t border-black/[0.08] px-5 py-3">
                  <Button
                    type="button"
                    variant="default"
                    className="h-9 w-full text-sm font-medium"
                    onClick={() => setShowTriggerPicker(false)}
                  >
                    Done
                  </Button>
                </div>
              </div>
            </div>,
            document.body,
          )
        : null}

      {showNewTrigger && typeof document !== "undefined"
        ? createPortal(
            <div
              className="fixed inset-0 z-[90] flex items-center justify-center p-4 sm:p-6"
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
              <div className="relative flex max-h-[min(860px,90dvh)] min-h-0 w-full max-w-2xl flex-col overflow-hidden rounded-2xl border border-black/[0.12] bg-[#FFFFFF] shadow-[0_28px_90px_rgba(0,0,0,0.55)]">
                <div className="h-0.5 w-full shrink-0 bg-[var(--amber)]/55" />
                <header className="grid shrink-0 grid-cols-[2.25rem_minmax(0,1fr)_2.25rem] items-center border-b border-black/[0.08] px-5 py-4">
                  <span aria-hidden className="size-9" />
                  <h2 className="truncate text-center text-[1.1rem] font-semibold tracking-tight">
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
                      patchTriggers((prev) =>
                        prev.includes(trigger.trigger_id)
                          ? prev
                          : [...prev, trigger.trigger_id],
                      );
                      setShowNewTrigger(false);
                      setShowTriggerPicker(false);
                    }}
                  />
                </div>
              </div>
            </div>,
            document.body,
          )
        : null}

      {showMemoryPicker && !showNewGraph && typeof document !== "undefined"
        ? createPortal(
            <div
              className="fixed inset-0 z-[80] flex items-center justify-center p-4 sm:p-6"
              role="dialog"
              aria-modal="true"
              aria-label="Add memories"
            >
              <button
                type="button"
                aria-label="Dismiss"
                className="absolute inset-0 bg-black/45 backdrop-blur-[6px] supports-[backdrop-filter]:bg-black/35"
                onClick={() => setShowMemoryPicker(false)}
              />
              <div className="relative flex max-h-[min(720px,88dvh)] min-h-0 w-full max-w-lg flex-col overflow-hidden rounded-2xl border border-black/[0.12] bg-[#FFFFFF] shadow-[0_28px_90px_rgba(0,0,0,0.55)]">
                <div className="h-0.5 w-full shrink-0 bg-[var(--amber)]/55" />
                <header className="flex shrink-0 items-center justify-between gap-3 border-b border-black/[0.08] px-5 py-4">
                  <h2 className="min-w-0 truncate text-base font-semibold tracking-tight">
                    Add memories
                  </h2>
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon"
                    aria-label="Close add memories"
                    onClick={() => setShowMemoryPicker(false)}
                    className="size-9 shrink-0 rounded-full"
                  >
                    <X className="size-4" />
                  </Button>
                </header>
                <div className="shrink-0 border-b border-black/[0.08] px-5 py-3">
                  <div className="flex items-center gap-2">
                    <Input
                      value={catalogQuery}
                      onChange={(e) => setCatalogQuery(e.target.value)}
                      placeholder="Search memories…"
                      className={`h-9 min-w-0 flex-1 rounded-xl ${FIELD}`}
                    />
                    <Button
                      type="button"
                      variant="default"
                      aria-label="Create new memory"
                      className="h-9 shrink-0 rounded-xl border !border-black/20 bg-white px-3 text-[12px] font-medium text-foreground/90 hover:bg-[#FAFAFA] hover:text-foreground"
                      onClick={() => {
                        if (!name.trim()) {
                          setError(
                            "Set the agent name first. New memories use that name.",
                          );
                          return;
                        }
                        setError(null);
                        setShowNewGraph(true);
                      }}
                    >
                      <Plus className="size-3.5" aria-hidden="true" />
                      New
                    </Button>
                  </div>
                </div>
                <div className="min-h-0 flex-1 overflow-y-auto px-5 py-3">
                  <div className="space-y-1.5">
                    {graphRows.length ? (
                      graphRows.map((g) => {
                        const idx = selectedGraphIds.indexOf(g.graph_id);
                        const selected = idx >= 0;
                        return (
                          <NameChip
                            key={g.graph_id}
                            label={
                              selected
                                ? `P${idx + 1}: ${graphDisplayName(g)}`
                                : graphDisplayName(g)
                            }
                            selected={selected}
                            onToggle={() =>
                              patchGraphIds((prev) =>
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
                </div>
                <div className="shrink-0 border-t border-black/[0.08] px-5 py-3">
                  <Button
                    type="button"
                    variant="default"
                    className="h-9 w-full text-sm font-medium"
                    onClick={() => setShowMemoryPicker(false)}
                  >
                    Done
                  </Button>
                </div>
              </div>
            </div>,
            document.body,
          )
        : null}

      {showNewGraph && typeof document !== "undefined"
        ? createPortal(
            <div
              className="fixed inset-0 z-[90] flex items-center justify-center p-4 sm:p-6"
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
              <div className="relative flex w-full max-w-lg flex-col overflow-hidden rounded-2xl border border-black/[0.12] bg-[#FFFFFF] shadow-[0_28px_90px_rgba(0,0,0,0.55)]">
                <div className="h-0.5 w-full shrink-0 bg-[var(--amber)]/55" />
                <header className="flex shrink-0 items-center justify-between gap-3 border-b border-black/[0.08] px-5 py-4">
                  <h2 className="min-w-0 truncate text-base font-semibold tracking-tight">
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
                <div className="flex min-h-0 flex-1 flex-col overflow-hidden p-4">
                  <GraphCreatePanel
                    embedded
                    onCancel={() => setShowNewGraph(false)}
                    onCreated={(graph) => {
                      setGraphs((prev) => {
                        const next = libraryGraphsOnly([
                          graph,
                          ...prev.filter((g) => g.graph_id !== graph.graph_id),
                        ]);
                        return next;
                      });
                      void readCatalogGraphs().then((cached) => {
                        void writeCatalogGraphs({
                          graphs: [
                            graph,
                            ...(cached?.graphs || []).filter(
                              (g) => g.graph_id !== graph.graph_id,
                            ),
                          ],
                          activeGraphId: cached?.activeGraphId ?? null,
                        });
                      });
                      patchGraphIds((prev) =>
                        prev.includes(graph.graph_id)
                          ? prev
                          : [...prev, graph.graph_id],
                      );
                      setShowNewGraph(false);
                      setShowMemoryPicker(false);
                    }}
                  />
                </div>
              </div>
            </div>,
            document.body,
          )
        : null}

      {showLiveConfirm && typeof document !== "undefined"
        ? createPortal(
            <div
              className="fixed inset-0 z-[90] flex items-center justify-center p-4"
              role="dialog"
              aria-modal="true"
              aria-label="Confirm live trading"
            >
              <button
                type="button"
                aria-label="Dismiss"
                className="absolute inset-0 bg-black/50"
                onClick={() => {
                  setShowLiveConfirm(false);
                  setPendingLiveSave(false);
                }}
              />
              <div className="relative w-full max-w-md rounded-2xl border border-black/[0.12] bg-[#FFFFFF] p-5 shadow-xl">
                <h2 className="text-base font-semibold">
                  Switch to live mode?
                </h2>
                <p className="mt-2 text-sm leading-relaxed text-muted-foreground">
                  Your agents share one Conduence-custodied trading wallet — you
                  fund it, and the signing key never leaves its secure enclave.
                  Live mode places real CLOB orders with real funds. Top up
                  first if this agent&apos;s starting capital is not free yet.
                </p>
                <div className="mt-3 rounded-xl border border-[var(--amber)]/45 bg-[var(--yellow-wash)] p-3">
                  <WalletFundingCard
                    key={walletNonce}
                    requiredUsd={startingCapitalUsd}
                    onStatusChange={(ready) => setWalletReadyForLive(ready)}
                  />
                </div>
                {error ? (
                  <p className="mt-2 text-xs text-destructive">{error}</p>
                ) : null}
                <div className="mt-5 flex justify-end gap-2">
                  <Button
                    type="button"
                    variant="low"
                    onClick={() => {
                      setShowLiveConfirm(false);
                      setPendingLiveSave(false);
                    }}
                  >
                    Cancel
                  </Button>
                  <Button
                    type="button"
                    disabled={saving || !walletReadyForLive}
                    className="border border-[var(--amber)]/55 bg-transparent text-foreground/90 hover:bg-transparent"
                    onClick={() => {
                      setShowLiveConfirm(false);
                      void persistConfig({ confirmLive: true });
                    }}
                  >
                    {pendingLiveSave && saving
                      ? "Saving…"
                      : !walletReadyForLive
                        ? "Top up to continue"
                        : "Confirm live mode"}
                  </Button>
                </div>
              </div>
            </div>,
            document.body,
          )
        : null}

      {showDeleteConfirm && typeof document !== "undefined"
        ? createPortal(
            <div
              className="fixed inset-0 z-[90] flex items-center justify-center p-4"
              role="dialog"
              aria-modal="true"
              aria-label="Confirm delete"
            >
              <button
                type="button"
                aria-label="Dismiss"
                className="absolute inset-0 bg-black/50"
                onClick={closeDeleteConfirm}
              />
              <div className="relative w-full max-w-md rounded-2xl border border-black/[0.12] bg-[#FFFFFF] p-5 shadow-xl">
                <h2 className="text-base font-semibold">Delete this agent?</h2>
                <p className="mt-2 text-sm leading-relaxed text-muted-foreground">
                  Removes {agent.name || agent.agent_id} from the registry. This
                  cannot be undone. Type the agent name to confirm.
                </p>
                <Input
                  value={deleteNameConfirm}
                  onChange={(e) => setDeleteNameConfirm(e.target.value)}
                  placeholder={String(agent.name || "").trim() || "Agent name"}
                  className="mt-4"
                  aria-label="Type agent name to confirm delete"
                  autoComplete="off"
                />
                <div className="mt-5 flex justify-end gap-2">
                  <Button
                    type="button"
                    variant="low"
                    onClick={closeDeleteConfirm}
                  >
                    Cancel
                  </Button>
                  <Button
                    type="button"
                    variant="destructive"
                    disabled={
                      deleting ||
                      deleteNameConfirm.trim() !==
                        String(agent.name || "").trim()
                    }
                    className="rounded-none"
                    onClick={() => void handleDelete()}
                  >
                    {deleting ? "Deleting…" : "Delete"}
                  </Button>
                </div>
              </div>
            </div>,
            document.body,
          )
        : null}
    </section>
  );
}
