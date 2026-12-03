"use client";

import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
  type ReactNode,
} from "react";
import {
  ChevronLeft,
  ChevronRight,
  PanelRight,
} from "lucide-react";
import dynamic from "next/dynamic";
import {
  BrainstormEvidenceDetailContext,
  type EvidenceDetailSelection,
} from "@/components/chat/BrainstormEvidenceDetailContext";
import { BrainstormMarketPanelContext } from "@/components/chat/BrainstormMarketPanelContext";
import {
  loadActiveGraphId,
  persistActiveGraphId,
  subscribeActiveGraphId,
} from "@/lib/chat/activeGraph";
import {
  loadDeskChatMode,
  subscribeDeskChatMode,
  type DeskChatMode,
} from "@/lib/chat/deskSessionMode";
import {
  readNewChatTransition,
  readServerNewChatTransition,
  subscribeNewChatTransition,
} from "@/lib/chat/newChatTransition";
import { cn } from "@/lib/utils";

const MemoryOverviewPanel = dynamic(
  () => import("@/components/chat/MemoryOverviewPanel").then((module) => module.MemoryOverviewPanel),
  { ssr: false, loading: () => <p className="p-4 text-sm text-muted-foreground" role="status">Loading memory…</p> },
);
const EvidenceDetailPanel = dynamic(
  () => import("@/components/chat/EvidenceDetailPanel").then((module) => module.EvidenceDetailPanel),
  { ssr: false, loading: () => <p className="p-4 text-sm text-muted-foreground" role="status">Loading evidence…</p> },
);

type ChatWorkspaceProps = {
  children?: ReactNode;
  rightPanel?: ReactNode;
  rightPanelLabel?: string;
  defaultGraphId?: string | null;
  /** When true, hide the left chat pane + splitter (agents list full-bleed). */
  hideChatPane?: boolean;
  /** When true, hide the right memory/entities pane (desk chat full-bleed). */
  hideMemoryPane?: boolean;
  /** Initial chat/right-panel split when no width has been persisted yet. */
  defaultChatPct?: number;
  /** Where the dragged split is persisted. Surfaces that want their own split
   *  must pass their own key — Desk and the agent workspace sharing one meant
   *  Desk's 73–88% leaked onto /agents/[id] and squeezed the panel to a sliver. */
  splitStorageKey?: string;
  /** Lower clamp for the split. Defaults to Desk's 48%, which is wider than
   *  the agent workspace wants (its chat is a side rail, not the main event). */
  minChatPct?: number;
  /** When true, the chat pane starts collapsed behind a floating reopen
   *  button so the right panel gets the full width (agent detail page).
   *  The chat stays mounted while collapsed so its state survives toggles. */
  collapsibleChat?: boolean;
  /** Hide the vertical splitter rule (resize still works on the hit area). */
  hideSplitterLine?: boolean;
  /** Persist right-panel open/closed under this key (defaults to desk memory key). */
  rightPanelOpenStorageKey?: string;
  /** Initial right-panel open state when nothing is persisted yet. */
  defaultRightPanelOpen?: boolean;
  /**
   * Desk Brainstorm chrome: evidence citations overlay the right pane, and
   * a custom `rightPanel` (thesis selector) is shown only in Brainstorm.
   */
  brainstormEvidencePanel?: boolean;
  /**
   * When true, the right panel occupies the full workspace and chat is taken
   * out of flow (kept mounted + hidden so composer state survives).
   */
  rightPanelExpanded?: boolean;
  /** Solid black chrome (agents detail) — chat + overview share one surface. */
  agentsChrome?: boolean;
};

const STORAGE_KEY = "conduence_chat_split_pct_v7";
const MEMORY_OPEN_KEY = "conduence_memory_open_v1";
const DEFAULT_CHAT_PCT = 73;
const MIN_CHAT_PCT = 48;
const MAX_CHAT_PCT = 88;
const EVIDENCE_CHAT_PCT = 70;
const EVIDENCE_PANEL_PCT = 30;
const EMPTY_SUBSCRIBE = () => () => {};
const MARKET_PANEL_KEY = "conduence:brainstorm-market-pct-v2";

/** Same width clamp Explore uses: open at one fifth of the viewport. */
function marketPanelPct(px: number, rowWidth: number): number {
  const screen = typeof window !== "undefined" ? window.innerWidth : rowWidth;
  const fifth = screen / 5;
  const minPx = Math.min(220, fifth, rowWidth * 0.46);
  const maxPx = Math.max(minPx, rowWidth - 340);
  const clamped = Math.min(maxPx, Math.max(minPx, px));
  return (clamped / rowWidth) * 100;
}

function readSavedMarketPct(key: string): number | undefined {
  if (typeof window === "undefined") return undefined;
  try {
    const raw = window.localStorage.getItem(key);
    if (raw == null || raw === "") return undefined;
    const n = Number(raw);
    if (!Number.isFinite(n) || n <= 0) return undefined;
    return n;
  } catch {
    return undefined;
  }
}

function getServerDeskMode(): DeskChatMode {
  return "brainstorm";
}

function subscribeToDeskMode(onStoreChange: () => void) {
  return subscribeDeskChatMode(onStoreChange);
}

function readStoredChatPct(key: string, fallback: number, min: number): number {
  if (typeof window === "undefined") return fallback;
  try {
    const raw = window.localStorage.getItem(key);
    if (!raw) return fallback;
    const n = Number.parseFloat(raw);
    if (!Number.isFinite(n)) return fallback;
    return Math.min(MAX_CHAT_PCT, Math.max(min, n));
  } catch {
    return fallback;
  }
}

function persistChatPct(key: string, value: number) {
  try {
    window.localStorage.setItem(key, String(value));
  } catch {
    /* ignore */
  }
}

function readPanelOpen(key: string, fallback: boolean): boolean {
  if (typeof window === "undefined") return fallback;
  try {
    const raw = window.localStorage.getItem(key);
    if (raw == null) return fallback;
    return raw !== "0";
  } catch {
    return fallback;
  }
}

function persistPanelOpen(key: string, open: boolean) {
  try {
    window.localStorage.setItem(key, open ? "1" : "0");
  } catch {
    /* ignore */
  }
}

export function ChatWorkspace({
  children,
  rightPanel,
  rightPanelLabel = "Memory",
  defaultGraphId,
  hideChatPane = false,
  hideMemoryPane = false,
  defaultChatPct = DEFAULT_CHAT_PCT,
  splitStorageKey = STORAGE_KEY,
  minChatPct = MIN_CHAT_PCT,
  collapsibleChat = false,
  hideSplitterLine = false,
  rightPanelOpenStorageKey = MEMORY_OPEN_KEY,
  defaultRightPanelOpen = true,
  brainstormEvidencePanel = false,
  rightPanelExpanded = false,
  agentsChrome = false,
}: ChatWorkspaceProps) {
  const deskMode = useSyncExternalStore(
    brainstormEvidencePanel ? subscribeToDeskMode : EMPTY_SUBSCRIBE,
    brainstormEvidencePanel ? loadDeskChatMode : getServerDeskMode,
    getServerDeskMode,
  );
  const newChatTransition = useSyncExternalStore(
    brainstormEvidencePanel ? subscribeNewChatTransition : EMPTY_SUBSCRIBE,
    brainstormEvidencePanel ? readNewChatTransition : readServerNewChatTransition,
    readServerNewChatTransition,
  );
  const hasCustomRightPanel = Boolean(rightPanel);
  const thesisPaneAvailable =
    brainstormEvidencePanel &&
    hasCustomRightPanel &&
    deskMode === "brainstorm" &&
    !hideChatPane;
  const persistRightPanel =
    !brainstormEvidencePanel || hasCustomRightPanel;
  const showMemoryPane =
    !hideMemoryPane &&
    (!brainstormEvidencePanel || deskMode === "brainstorm");
  const [chatPct, setChatPct] = useState(defaultChatPct);
  const [memoryOpen, setMemoryOpen] = useState(defaultRightPanelOpen);
  const [chatOpen, setChatOpen] = useState(!collapsibleChat);
  const [selectedEvidence, setSelectedEvidence] =
    useState<EvidenceDetailSelection | null>(null);
  const [marketPanelOpen, setMarketPanelOpen] = useState(false);
  const [marketHost, setMarketHost] = useState<HTMLDivElement | null>(null);
  const [marketPct, setMarketPct] = useState(20);
  // SSR-safe: localStorage is only available after mount (same pattern as chatPct).
  const [activeGraphId, setActiveGraphId] = useState<string | null>(
    () => defaultGraphId ?? null,
  );
  const [graphHydrated, setGraphHydrated] = useState(() => defaultGraphId != null);
  const draggingRef = useRef(false);
  const rootRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    setChatPct(readStoredChatPct(splitStorageKey, defaultChatPct, minChatPct));
    if (!showMemoryPane) return;
    // Expanded overview keeps the right panel always mounted.
    if (rightPanelExpanded) {
      setMemoryOpen(true);
      return;
    }
    if (brainstormEvidencePanel && !hasCustomRightPanel) return;
    setMemoryOpen(readPanelOpen(rightPanelOpenStorageKey, defaultRightPanelOpen));
  }, [
    brainstormEvidencePanel,
    hasCustomRightPanel,
    defaultChatPct,
    defaultRightPanelOpen,
    rightPanelExpanded,
    rightPanelOpenStorageKey,
    showMemoryPane,
    splitStorageKey,
    minChatPct,
  ]);

  useEffect(() => {
    if (!brainstormEvidencePanel) return;
    return subscribeDeskChatMode((nextMode) => {
      if (nextMode !== "brainstorm") {
        setMemoryOpen(false);
        setSelectedEvidence(null);
        setMarketPanelOpen(false);
        return;
      }
      if (hasCustomRightPanel) {
        setMemoryOpen(
          readPanelOpen(rightPanelOpenStorageKey, defaultRightPanelOpen),
        );
      }
    });
  }, [
    brainstormEvidencePanel,
    defaultRightPanelOpen,
    hasCustomRightPanel,
    rightPanelOpenStorageKey,
  ]);

  useEffect(() => {
    if (!showMemoryPane && !hideChatPane) return;
    const initialGraphId = defaultGraphId ?? loadActiveGraphId();
    setActiveGraphId(initialGraphId);
    setGraphHydrated(true);
    if (defaultGraphId) persistActiveGraphId(defaultGraphId);
    return subscribeActiveGraphId((next) => {
      setActiveGraphId((prev) => (prev === next ? prev : next));
    });
  }, [defaultGraphId, hideChatPane, showMemoryPane]);

  useEffect(() => {
    const onMove = (event: PointerEvent) => {
      if (
        !draggingRef.current ||
        !rootRef.current ||
        !memoryOpen ||
        !showMemoryPane ||
        rightPanelExpanded
      ) {
        return;
      }
      const rect = rootRef.current.getBoundingClientRect();
      if (rect.width <= 0) return;
      const next = ((event.clientX - rect.left) / rect.width) * 100;
      setChatPct(Math.min(MAX_CHAT_PCT, Math.max(minChatPct, next)));
    };

    const onUp = () => {
      if (!draggingRef.current) return;
      draggingRef.current = false;
      document.body.style.cursor = "";
      document.body.style.userSelect = "";
      setChatPct((current) => {
        persistChatPct(splitStorageKey, current);
        return current;
      });
    };

    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", onUp);
    window.addEventListener("pointercancel", onUp);
    return () => {
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", onUp);
      window.removeEventListener("pointercancel", onUp);
    };
  }, [
    memoryOpen,
    showMemoryPane,
    splitStorageKey,
    minChatPct,
    rightPanelExpanded,
  ]);

  const nudgeSplit = useCallback(
    (delta: number) => {
      setChatPct((v) => {
        const next = Math.min(MAX_CHAT_PCT, Math.max(minChatPct, v + delta));
        persistChatPct(splitStorageKey, next);
        return next;
      });
    },
    [splitStorageKey, minChatPct],
  );

  const setMemoryOpenPersisted = useCallback(
    (open: boolean) => {
      setMemoryOpen(open);
      if (persistRightPanel) {
        persistPanelOpen(rightPanelOpenStorageKey, open);
      }
    },
    [persistRightPanel, rightPanelOpenStorageKey],
  );

  const openEvidence = useCallback(
    (selection: EvidenceDetailSelection) => {
      if (!brainstormEvidencePanel || deskMode !== "brainstorm") return;
      setSelectedEvidence(selection);
      setMemoryOpen(true);
    },
    [brainstormEvidencePanel, deskMode],
  );
  const evidenceDetailController = useMemo(
    () =>
      brainstormEvidencePanel && deskMode === "brainstorm"
        ? { openEvidence }
        : null,
    [brainstormEvidencePanel, deskMode, openEvidence],
  );
  const showingEvidenceDetail = Boolean(
    selectedEvidence && brainstormEvidencePanel && deskMode === "brainstorm",
  );
  // Thesis sidebar uses the same collapsible pane as memory. Evidence still
  // overlays that pane when a citation is opened; without a custom right
  // panel, evidence remains the only Brainstorm occupant.
  const memoryVisible =
    showMemoryPane &&
    (hideChatPane ||
      ((!brainstormEvidencePanel || thesisPaneAvailable) && memoryOpen) ||
      showingEvidenceDetail);
  const evidenceOnlyLayout =
    brainstormEvidencePanel &&
    showMemoryPane &&
    !hideChatPane &&
    !hasCustomRightPanel;
  const evidencePanelOpen = evidenceOnlyLayout && showingEvidenceDetail;
  // rightPanelExpanded: overview full-bleed (chat kept mounted, out of flow).
  // collapsibleChat: legacy center-toggle collapse.
  const chatCollapsed =
    rightPanelExpanded || (collapsibleChat && !chatOpen);
  const marketDocked =
    brainstormEvidencePanel && marketPanelOpen && deskMode === "brainstorm";
  const marketPanelController = useMemo(
    () =>
      brainstormEvidencePanel
        ? { setOpen: setMarketPanelOpen, host: marketHost }
        : null,
    [brainstormEvidencePanel, marketHost],
  );

  useEffect(() => {
    if (!brainstormEvidencePanel) return;
    const fit = () => {
      const row = rootRef.current?.getBoundingClientRect();
      const saved = readSavedMarketPct(MARKET_PANEL_KEY);
      setMarketPct(() => {
        if (!row || row.width <= 0) return saved ?? 20;
        if (saved != null) return marketPanelPct((saved / 100) * row.width, row.width);
        return marketPanelPct(window.innerWidth / 5, row.width);
      });
    };
    fit();
    window.addEventListener("resize", fit);
    return () => window.removeEventListener("resize", fit);
  }, [brainstormEvidencePanel]);

  const resizeMarketTo = useCallback((clientX: number) => {
    const row = rootRef.current?.getBoundingClientRect();
    if (!row || row.width <= 0) return;
    setMarketPct(marketPanelPct(row.right - clientX, row.width));
  }, []);

  const persistMarketPct = useCallback((pct: number) => {
    try {
      window.localStorage.setItem(MARKET_PANEL_KEY, String(Math.round(pct)));
    } catch {
      /* ignore */
    }
  }, []);

  return (
    <BrainstormEvidenceDetailContext.Provider value={evidenceDetailController}>
    <BrainstormMarketPanelContext.Provider value={marketPanelController}>
      <div
      ref={rootRef}
      data-agents-chrome={agentsChrome ? "1" : undefined}
      className={cn(
        "chat-workspace overflow-hidden",
        marketDocked
          ? "chat-workspace--market-dock"
          : "rounded-l-[2rem] rounded-r-none border border-r-0 border-black/15",
        !marketDocked && (agentsChrome ? "bg-white" : "bg-[var(--bg)]"),
        marketDocked
          ? null
          : hideChatPane || chatCollapsed
            ? "chat-workspace--single-panel"
            : evidenceOnlyLayout
              ? evidencePanelOpen
                ? "chat-workspace--evidence-open"
                : "chat-workspace--memory-closed"
              : !showMemoryPane
                ? "chat-workspace--chat-only"
                : memoryOpen
                  ? "chat-workspace--memory-open"
                  : "chat-workspace--memory-closed",
        chatCollapsed && "chat-workspace--chat-collapsed",
        showingEvidenceDetail && "chat-workspace--evidence-detail",
      )}
      data-right-expanded={
        agentsChrome && rightPanelExpanded ? "1" : undefined
      }
      style={{
        ...(agentsChrome ? { backgroundColor: "#FFFFFF" } : null),
        ...(hideChatPane || !showMemoryPane || chatCollapsed || evidenceOnlyLayout
          ? null
          : { ["--chat-split" as string]: `${chatPct}%` }),
      }}
    >
      {newChatTransition ? (
        <div className="chat-new-transition" role="status" aria-live="polite">
          <span className="log__spinner" aria-hidden="true" />
          <span>
            {newChatTransition.phase === "creating"
              ? "Creating new chat…"
              : "Opening new chat…"}
          </span>
        </div>
      ) : null}
      {collapsibleChat && !rightPanelExpanded ? (
        <button
          type="button"
          className="chat-workspace__chat-toggle"
          aria-label={chatCollapsed ? "Open chat panel" : "Collapse chat panel"}
          title={chatCollapsed ? "Open chat" : "Collapse chat"}
          aria-pressed={!chatCollapsed}
          onClick={() => setChatOpen((v) => !v)}
        >
          {chatCollapsed ? (
            <ChevronRight className="size-4" aria-hidden="true" />
          ) : (
            <ChevronLeft className="size-4" aria-hidden="true" />
          )}
        </button>
      ) : null}
      {!hideChatPane ? (
        <>
          <div
            className={cn(
              "chat-workspace__chat",
              agentsChrome && "bg-[var(--surface)]",
              chatCollapsed && "chat-workspace__chat--collapsed hidden",
            )}
            aria-hidden={chatCollapsed}
            hidden={chatCollapsed}
            style={
              chatCollapsed
                ? {
                    display: "none",
                    width: 0,
                    flex: "0 0 0px",
                    minWidth: 0,
                    maxWidth: 0,
                    overflow: "hidden",
                    pointerEvents: "none",
                    backgroundColor: "var(--surface)",
                  }
                : evidencePanelOpen
                  ? {
                      flex: `0 0 ${EVIDENCE_CHAT_PCT}%`,
                      width: `${EVIDENCE_CHAT_PCT}%`,
                      maxWidth: `${EVIDENCE_CHAT_PCT}%`,
                      minWidth: 0,
                    }
                : agentsChrome
                  ? { backgroundColor: "var(--surface)" }
                  : undefined
            }
          >
            {children}
          </div>
          {marketDocked ? (
            <aside
              className="relative ml-3 flex h-full min-h-0 min-w-0 flex-col overflow-hidden rounded-l-[2rem] border border-r-0 border-black/15 bg-white"
              style={{
                flex: `0 0 ${marketPct}%`,
                width: `${marketPct}%`,
                maxWidth: `${marketPct}%`,
              }}
              aria-label="Market details"
            >
              <div
                role="separator"
                aria-orientation="vertical"
                aria-label="Resize market details"
                aria-valuemin={12}
                aria-valuemax={76}
                aria-valuenow={Math.round(marketPct)}
                tabIndex={0}
                className="absolute inset-y-0 left-0 z-[2] w-2 -translate-x-1/2 cursor-col-resize touch-none outline-none"
                onPointerDown={(event) => {
                  event.preventDefault();
                  document.body.style.cursor = "col-resize";
                  document.body.style.userSelect = "none";
                  event.currentTarget.setPointerCapture(event.pointerId);
                }}
                onPointerMove={(event) => {
                  if (!event.currentTarget.hasPointerCapture(event.pointerId)) return;
                  resizeMarketTo(event.clientX);
                }}
                onPointerUp={(event) => {
                  if (!event.currentTarget.hasPointerCapture(event.pointerId)) return;
                  event.currentTarget.releasePointerCapture(event.pointerId);
                  document.body.style.cursor = "";
                  document.body.style.userSelect = "";
                  setMarketPct((current) => {
                    persistMarketPct(current);
                    return current;
                  });
                }}
                onPointerCancel={() => {
                  document.body.style.cursor = "";
                  document.body.style.userSelect = "";
                }}
                onKeyDown={(event) => {
                  if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
                  event.preventDefault();
                  const row = rootRef.current?.getBoundingClientRect();
                  if (!row || row.width <= 0) return;
                  const delta = event.key === "ArrowLeft" ? 16 : -16;
                  const next = marketPanelPct(
                    (marketPct / 100) * row.width + delta,
                    row.width,
                  );
                  setMarketPct(next);
                  persistMarketPct(next);
                }}
              />
              <div
                ref={setMarketHost}
                className="flex min-h-0 min-w-0 flex-1 flex-col"
              />
            </aside>
          ) : null}
          {showMemoryPane && !chatCollapsed && !evidenceOnlyLayout ? (
            memoryOpen ? (
              <div
                role="separator"
                aria-orientation="vertical"
                aria-label="Resize chat and memory"
                aria-valuemin={minChatPct}
                aria-valuemax={MAX_CHAT_PCT}
                aria-valuenow={Math.round(chatPct)}
                tabIndex={0}
                className={cn(
                  "chat-workspace__splitter",
                  hideSplitterLine && "chat-workspace__splitter--slim",
                )}
                onPointerDown={(event) => {
                  event.preventDefault();
                  draggingRef.current = true;
                  document.body.style.cursor = "col-resize";
                  document.body.style.userSelect = "none";
                  (event.currentTarget as HTMLElement).setPointerCapture?.(
                    event.pointerId,
                  );
                }}
                onKeyDown={(event) => {
                  if (event.key === "ArrowLeft") {
                    event.preventDefault();
                    nudgeSplit(-2);
                  } else if (event.key === "ArrowRight") {
                    event.preventDefault();
                    nudgeSplit(2);
                  }
                }}
              >
                {hideSplitterLine ? null : (
                  <span className="chat-workspace__splitter-line" aria-hidden="true" />
                )}
              </div>
            ) : (
              <button
                type="button"
                className="chat-workspace__reopen chat-workspace__reopen--right"
                aria-label={`Open ${rightPanelLabel} panel`}
                title={`Open ${rightPanelLabel}`}
                onClick={() => setMemoryOpenPersisted(true)}
              >
                <PanelRight className="size-4" aria-hidden="true" />
              </button>
            )
          ) : null}
        </>
      ) : null}
      {memoryVisible ? (
        <aside
          data-tour="chat-right-panel"
          className={cn(
            "chat-workspace__graph relative flex min-h-0 min-w-0 flex-col",
            agentsChrome && "bg-white",
            showingEvidenceDetail && "chat-workspace__graph--evidence-detail",
          )}
          aria-label={showingEvidenceDetail ? "Evidence detail" : rightPanelLabel}
          style={{
            ...(evidencePanelOpen
              ? {
                  flex: `0 0 ${EVIDENCE_PANEL_PCT}%`,
                  width: `${EVIDENCE_PANEL_PCT}%`,
                  minWidth: 0,
                  maxWidth: `${EVIDENCE_PANEL_PCT}%`,
                  backgroundColor: "var(--bg)",
                }
              : agentsChrome
                ? { backgroundColor: "#FFFFFF" }
                : null),
            ...(!evidencePanelOpen && chatCollapsed
              ? {
                  flex: "1 1 auto",
                  width: "100%",
                  maxWidth: "none",
                  minWidth: 0,
                }
              : null),
          }}
        >
          {showingEvidenceDetail && selectedEvidence ? (
            <div className="chat-workspace__graph-body min-h-0 flex-1">
              <EvidenceDetailPanel
                selection={selectedEvidence}
                onBack={() => {
                  setSelectedEvidence(null);
                  if (!thesisPaneAvailable) setMemoryOpen(false);
                }}
              />
            </div>
          ) : rightPanel ? (
            <div className="chat-workspace__graph-body min-h-0 flex-1">
              {thesisPaneAvailable ? (
                <>
                  <div className="chat-workspace__panel-toolbar">
                    <button
                      type="button"
                      className="chat-workspace__panel-toggle"
                      aria-label={`Close ${rightPanelLabel} panel`}
                      title={`Close ${rightPanelLabel}`}
                      onClick={() => setMemoryOpenPersisted(false)}
                    >
                      <PanelRight className="size-4" aria-hidden="true" />
                    </button>
                  </div>
                  <div className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden">
                    {rightPanel}
                  </div>
                </>
              ) : (
                rightPanel
              )}
            </div>
          ) : activeGraphId ? (
            <div className="chat-workspace__graph-body min-h-0 flex-1">
              <MemoryOverviewPanel
                key={activeGraphId}
                graphId={activeGraphId}
                onClosePanel={
                  hideChatPane
                    ? undefined
                    : () => setMemoryOpenPersisted(false)
                }
              />
            </div>
          ) : (
            <div className="flex h-full items-center justify-center px-8 text-center text-sm text-muted-foreground">
              {graphHydrated
                ? "Create or select a memory to view it."
                : "Loading memory…"}
            </div>
          )}
        </aside>
      ) : null}
      </div>
    </BrainstormMarketPanelContext.Provider>
    </BrainstormEvidenceDetailContext.Provider>
  );
}
