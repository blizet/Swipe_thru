"use client";

import {
  FormEvent,
  KeyboardEvent,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { createPortal } from "react-dom";
import { useRouter, useSearchParams } from "next/navigation";
import dynamic from "next/dynamic";
import { useAuth } from "@/lib/auth";
import { apiJson, fetchGraphs, setActiveGraph } from "@/lib/api";
import {
  isUserSessionGraphId,
  loadActiveGraphId,
  persistActiveGraphId,
} from "@/lib/chat/activeGraph";
import {
  fetchSessionGraph,
  hydrateSessionGraphFromCache,
  loadSessionGraphFromStorage,
  SESSION_GRAPH_REFRESH_MS,
  toSessionGraphPayload,
  type SessionGraph,
  type SessionGraphPayload,
} from "@/lib/chat/sessionGraph";
import { useVoiceUi } from "@/lib/voice/VoiceUiContext";
import {
  createVoiceSession,
  type VoiceSessionController,
} from "@/lib/voice/pipecatSession";
import { isVoiceSessionActive, type VoiceSessionState } from "@/lib/voice/voiceSessionState";
import { createVoiceTranscriptBridge } from "@/lib/voice/voiceTranscripts";
import { VoiceOrb, type VoiceOrbHandle } from "@/components/chat/VoiceOrb";
import type { AgentGraph, ChatResponse } from "@/lib/types";
import { graphDisplayName } from "@/lib/types";
import {
  ChatMessage,
  type ChatMessageData,
  type ChipSelection,
  type ChatMessageModel,
  type MarketCard,
} from "@/components/chat/ChatMessage";
import type { ConsideredNode } from "@/components/chat/ConsideredNodesPanel";
import {
  emptyTrace,
  type BrainstormTrace,
} from "@/components/chat/BrainstormProgress";
import {
  BrainstormStreamError,
  GUEST_BRAINSTORM_STREAM_PATH,
  streamBrainstormTurn,
} from "@/lib/chat/brainstormStream";
import {
  appendToComposer,
  marketBrainstormPrompt,
  marketChatDraft,
} from "@/lib/chat/marketHandoff";
import { clearDraft, loadDraft, saveDraft } from "@/lib/drafts";
import { type SessionSummary } from "@/components/chat/SessionSwitcher";
import {
  brainstormSessionInGraph,
  brainstormSessionStored,
  createBrainstormSession,
  isBrainstormSessionOpening,
  listBrainstormSessions,
  notifyBrainstormSessionsChanged,
  subscribeBrainstormSessionsChanged,
} from "@/lib/chat/brainstormSessions";
import {
  createGuestChat,
  isGuestSessionId,
  listGuestChats,
  readGuestChatMessages,
  saveGuestChatMessages,
} from "@/lib/chat/guestChats";
import {
  fetchGuestBudget,
  guestBudgetLabel,
  type GuestBudget,
} from "@/lib/chat/guestBudget";
import {
  brainstormStateFor,
  fetchSessionMessages,
  invalidateSessionMessages,
  isSessionMessagesFresh,
  peekSessionMessages,
  primeSessionMessages,
  rememberBrainstormState,
  sessionMessagesEndpoint,
  setSessionMessagesCacheScope,
  type BrainstormSessionState,
  type SessionMessageRow,
  type SessionMessagesResponse,
} from "@/lib/chat/sessionMessagesCache";
import {
  clearThesisSelection,
  subscribeThesisSelection,
} from "@/lib/chat/thesisPicker";
import {
  loadDeskChatMode,
  loadLastBrainstormSessionId,
  normalizeDeskChatMode,
  persistDeskChatMode,
  persistLastBrainstormSessionId,
  type DeskChatMode,
} from "@/lib/chat/deskSessionMode";
import {
  finishNewChatTransition,
} from "@/lib/chat/newChatTransition";
import {
  loadConsideredFilter,
  publishConsideredFilter,
} from "@/lib/chat/consideredFilter";
import { LazyMarketDetailModal as MarketDetailModal } from "@/components/market/LazyMarketDetailModal";
import { useBrainstormMarketPanel } from "@/components/chat/BrainstormMarketPanelContext";
import {
  peekCatalogGraphs,
  readCatalogGraphs,
  setAgentsCacheScope,
  subscribeAgentsCache,
  writeCatalogGraphs,
} from "@/lib/agents/agentsCache";
import { setGraphCacheScope } from "@/lib/graph/graphCache";
import { Button } from "@/components/ui/button";
import { ComposerQuickPrompts, ThesisLibrary } from "@/components/chat/ThesisSidebar";
import { Network, Plus, X } from "lucide-react";

const GraphCreatePanel = dynamic(
  () =>
    import("@/components/desktop/agents/GraphCreatePanel").then(
      (module) => module.GraphCreatePanel,
    ),
  {
    ssr: false,
    loading: () => (
      <p role="status" className="text-sm text-muted-foreground">
        Loading memory form…
      </p>
    ),
  },
);

function isMemoryGraph(graph: AgentGraph): boolean {
  return graph.kind !== "user" && !isUserSessionGraphId(graph.graph_id);
}

function pickDeskMemoryId(
  graphs: AgentGraph[],
  activeGraphId: string | null | undefined,
  preferredId?: string | null,
): string | null {
  const memories = graphs.filter(isMemoryGraph);
  if (!memories.length) return null;
  const candidates = [activeGraphId, preferredId, loadActiveGraphId()];
  for (const candidate of candidates) {
    const id = String(candidate || "").trim();
    if (id && memories.some((graph) => graph.graph_id === id)) return id;
  }
  return memories[0]?.graph_id || null;
}

/* -------------------------------------------------------------------------- */
/* Modes                                                                       */
/* -------------------------------------------------------------------------- */

/** Desk composer modes. */
export type ChatMode = DeskChatMode;

type ModeConfig = {
  label: string;
  placeholder: string;
};

const DESK_MODES: Record<DeskChatMode, ModeConfig> = {
  shape: {
    label: "Shape",
    placeholder: "Share your beliefs and thesis.",
  },
  brainstorm: {
    label: "Brainstorm",
    placeholder:
      "It helps you refine your thesis and gets better with each iteration.",
  },
};

function modeConfig(mode: ChatMode): ModeConfig {
  return DESK_MODES[mode];
}

/** Legacy URL modes that used to live on /desk. */
function isLegacyPolymarketMode(raw: string | null | undefined): boolean {
  const value = String(raw || "")
    .trim()
    .toLowerCase();
  return (
    value === "tools" ||
    value === "wallets" ||
    value === "polymarket" ||
    value === "agents"
  );
}

const POLYMARKET_TOPIC_TOKENS = [
  "geopolitics",
  "politics",
  "economy",
  "crypto",
  "sports",
  "science",
  "tech",
  "business",
  "culture",
  "world",
];

/** Drop Markets-desk turns that previously leaked into Desk history. */
function isPolymarketHistoryNoise(text: string): boolean {
  const content = String(text || "")
    .trim()
    .toLowerCase();
  if (!content) return false;
  if (content.includes("show markets for")) return true;
  if (
    content.includes("select the topics you want") ||
    content.includes("click show markets")
  ) {
    return true;
  }
  if (content.includes("i found markets for")) return true;
  if (content.includes("prediction markets across")) return true;
  if (
    content.includes("prediction market") &&
    (content.startsWith("here are") || content.includes("here are "))
  ) {
    return true;
  }
  if (
    content.includes(" · ") &&
    POLYMARKET_TOPIC_TOKENS.some((token) => content.includes(token))
  ) {
    return true;
  }
  return false;
}

function loadPersistedDeskMode(): DeskChatMode {
  return loadDeskChatMode();
}

function persistDeskMode(mode: DeskChatMode) {
  persistDeskChatMode(mode);
}

function pickPending(mode: ChatMode): string {
  if (mode === "shape") return "Updating your Shape memory…";
  return "Thinking through your question…";
}

/* -------------------------------------------------------------------------- */
/* Component                                                                   */
/* -------------------------------------------------------------------------- */

type HistoryEntry = {
  role?: string;
  content?: string;
  data?: ChatMessageData;
  episode_uuid?: string;
  memory_text?: string;
};

function nextId(): string {
  return Date.now().toString(36) + Math.random().toString(36).slice(2, 8);
}

/** What a guest typed before Shape asked them to sign in, kept past a reload. */
const GUEST_COMPOSER_DRAFT = "desk-composer";
/**
 * A guest's Brainstorm chat. It lives only in this browser: a reload paints it
 * back, and signing in files it as a saved chat under their memory.
 */
const GUEST_CHAT_DRAFT = "guest-brainstorm";
/** The only display blocks a guest turn produces (see the guest route). */
const GUEST_UI_KEYS = [
  "live_sources",
  "tool_usage",
  "market_cards",
] as const;

/**
 * A guest's finished turns in the stored-message shape, so one form serves
 * the guest route's history, the browser copy and the sign-in import.
 */
function guestChatRows(messages: ChatMessageModel[]): SessionMessageRow[] {
  return messages
    .filter(
      (m) =>
        (m.role === "user" || m.role === "assistant") &&
        !m.error &&
        !m.pending &&
        !m.streaming &&
        m.text.trim(),
    )
    .map((m) => {
      const data = (m.role === "assistant" && m.data) || null;
      const shown = data
        ? Object.fromEntries(
            GUEST_UI_KEYS.filter((key) => key in data).map((key) => [
              key,
              data[key as keyof ChatMessageData],
            ]),
          )
        : {};
      return Object.keys(shown).length
        ? { role: m.role, content: m.text, ui_payload: { version: 1, data: shown } }
        : { role: m.role, content: m.text };
    });
}

/**
 * Durable thread storage exists only for Brainstorm. Shape stores nothing:
 * each visit is a new session, and what it learned is in the memory graph.
 */
function brainstormSessionsEndpoint(graphId?: string | null): string {
  const base = "/api/brainstorm/sessions";
  const id = String(graphId || "").trim();
  return id ? `${base}?graph_id=${encodeURIComponent(id)}` : base;
}

/** How opening a thread ended; "stale" means a newer open superseded it. */
type SessionActivation = "ok" | "missing" | "error" | "stale";

function transcriptKey(mode: DeskChatMode, sessionId: string): string {
  return `${mode}:${sessionId}`;
}

/** Same stored turns, in order — the only thing a revalidation can change. */
function sameStoredTurns(
  a: SessionMessageRow[] | undefined,
  b: SessionMessageRow[] | undefined,
): boolean {
  return JSON.stringify(a || []) === JSON.stringify(b || []);
}

/**
 * Whether what's on screen already says what the server stored. A live
 * transcript keeps things the stored rows can't (the streamed trace), so it
 * is only replaced when the turns themselves differ.
 */
function liveMatchesStored(
  live: ChatMessageModel[],
  rows: SessionMessageRow[] | undefined,
): boolean {
  const turns = live.filter(
    (m) => !m.error && !m.pending && !m.streaming && m.text.trim(),
  );
  const stored = (rows || []).filter((row) => {
    const role = String(row?.role || "").toLowerCase();
    return (role === "user" || role === "assistant") && row?.content?.trim();
  });
  if (turns.length !== stored.length) return false;
  return turns.every(
    (m, i) =>
      m.role === String(stored[i]?.role || "").toLowerCase() &&
      m.text.trim() === String(stored[i]?.content || "").trim(),
  );
}

function sessionUpdatedMs(session: SessionSummary): number {
  const raw = session.updated_at || session.created_at;
  if (!raw) return 0;
  const ms = Date.parse(String(raw));
  return Number.isFinite(ms) ? ms : 0;
}

/**
 * Whether a Brainstorm chat belongs to the open memory. The listing is only
 * its newest page, so a chat opened from further down is asked about once.
 * A listing or check that failed trusts the chat rather than dropping it.
 */
async function isMemoryChat(
  list: SessionSummary[],
  ok: boolean,
  sessionId: string,
  graphId: string | null | undefined,
): Promise<boolean> {
  if (!ok || list.some((s) => s.session_id === sessionId)) return true;
  if (isGuestSessionId(sessionId)) return false;
  return (await brainstormSessionInGraph(sessionId, graphId)) !== false;
}

function mostRecentSessionId(list: SessionSummary[]): string | null {
  if (!list.length) return null;
  // A newly created, empty thread can be newer than every real conversation.
  // When returning from Shape, prefer the latest chat that can actually be
  // resumed; only fall back to an empty session when there is no history yet.
  const resumable = list.filter((session) => Number(session.message_count) > 0);
  const candidates = resumable.length ? resumable : list;
  let best = candidates[0]!;
  let bestMs = sessionUpdatedMs(best);
  for (let i = 1; i < candidates.length; i++) {
    const row = candidates[i]!;
    const ms = sessionUpdatedMs(row);
    if (ms > bestMs) {
      best = row;
      bestMs = ms;
    }
  }
  return best.session_id || null;
}

/**
 * Brainstorm's session list/switcher now lives in the global left sidebar
 * (outside ChatApp), which drives ChatApp via a `?session=` URL param.
 * Shape has no stored sessions to pick from, so `urlSessionId` only ever
 * wins for Brainstorm.
 * Switching Shape → Brainstorm prefers the most recently updated chat.
 */
function pickSessionToActivate(
  mode: DeskChatMode,
  list: SessionSummary[],
  activeId: string | null,
  urlSessionId: string | null,
): string | null {
  if (
    mode === "brainstorm" &&
    urlSessionId &&
    list.some((s) => s.session_id === urlSessionId)
  ) {
    return urlSessionId;
  }
  if (mode === "brainstorm") {
    return mostRecentSessionId(list);
  }
  if (activeId && list.some((s) => s.session_id === activeId)) return activeId;
  return list[0]?.session_id || null;
}

/** The guest chat this browser kept, as rows; empty when there is none. */
function keptGuestChatRows(): SessionMessageRow[] {
  const kept = loadDraft<SessionMessageRow[]>(GUEST_CHAT_DRAFT);
  return Array.isArray(kept) ? kept : [];
}

function sessionRowsToMessages(
  rows: SessionMessageRow[] | undefined,
  sourceMode: DeskChatMode,
  /** Stable ids per stored turn, so a revalidated transcript doesn't remount. */
  sessionId?: string,
): ChatMessageModel[] {
  const restoredData = (value: unknown): ChatMessageData | null => {
    if (sourceMode !== "brainstorm" || !value || typeof value !== "object") {
      return null;
    }
    const payload = value as { version?: unknown; data?: unknown };
    if (
      payload.version !== 1 ||
      !payload.data ||
      typeof payload.data !== "object"
    ) {
      return null;
    }
    return payload.data as ChatMessageData;
  };
  const out: ChatMessageModel[] = [];
  for (const row of rows || []) {
    const role = String(row?.role || "").toLowerCase();
    if (role !== "user" && role !== "assistant") continue;
    out.push({
      id: sessionId
        ? `${sourceMode}:${sessionId}:${out.length}`
        : nextId(),
      role: role as "user" | "assistant",
      text: String(row?.content || ""),
      data: restoredData(row?.ui_payload),
      episodeUuid: null,
      memoryText: null,
      sourceMode,
    });
  }
  return out;
}

type ChatAppProps = {
  /** When set, parent owns market detail UI. */
  onMarketOpen?: (market: MarketCard) => void;
};

export function ChatApp({ onMarketOpen }: ChatAppProps) {
  const marketPanel = useBrainstormMarketPanel();
  const { ready, signedIn, enabled, config, getToken, session, openTrial } =
    useAuth();
  const router = useRouter();
  const searchParams = useSearchParams();
  const voiceUi = useVoiceUi();
  const basePath = "/desk";
  const cacheScope = session?.user?.id || "anon";

  const configReady = Boolean(config?.ready);

  useEffect(() => {
    // Desk + Agents share conduence-agents-cache (catalog-graphs), not a
    // separate desk DB — same list Agents/Library already warm.
    setAgentsCacheScope(cacheScope);
    // Graph payloads share the cache used by the right-panel memory directory.
    setGraphCacheScope(cacheScope);
    setSessionMessagesCacheScope(cacheScope);
  }, [cacheScope]);

  // SSR-safe: never read localStorage during initial render (hydration mismatch).
  const urlMode = searchParams.get("mode");
  const [mode, setModeState] = useState<ChatMode>(() => {
    if (urlMode && !isLegacyPolymarketMode(urlMode)) {
      return normalizeDeskChatMode(urlMode);
    }
    return "brainstorm";
  });
  const [messages, setMessages] = useState<ChatMessageModel[]>([]);
  const [selectedConsideredMessageId, setSelectedConsideredMessageId] =
    useState<string | null>(null);
  const [detailMarket, setDetailMarket] = useState<MarketCard | null>(null);
  const [input, setInput] = useState<string>(() => {
    const q = searchParams.get("q");
    if (q) return q;
    // What a guest typed in Shape before signing in, back after a Google
    // sign-in reloads the page. (AuthGate never server-renders this.)
    const kept = loadDraft<string>(GUEST_COMPOSER_DRAFT);
    return typeof kept === "string" ? kept : "";
  });
  const [thinking, setThinking] = useState(false);
  /** A Brainstorm turn is streaming and can be stopped. */
  const [streamActive, setStreamActive] = useState(false);
  const [graphMenuOpen, setGraphMenuOpen] = useState(false);
  const [showGraphCreate, setShowGraphCreate] = useState(false);
  // Guests brainstorm freely (live data, no memory, nothing stored). Shape
  // writes to a memory graph, so sending in Shape asks them to sign in.
  const guest = enabled && ready && !session;
  const [guestBudget, setGuestBudget] = useState<GuestBudget | null>(null);
  const refreshGuestBudget = useCallback(async () => {
    const budget = await fetchGuestBudget();
    if (budget) setGuestBudget(budget);
    return budget;
  }, []);
  useEffect(() => {
    if (!guest) return;
    let live = true;
    void fetchGuestBudget().then((budget) => {
      if (live && budget) setGuestBudget(budget);
    });
    return () => {
      live = false;
    };
  }, [guest]);
  const chatMainRef = useRef<HTMLDivElement | null>(null);
  const composerWrapRef = useRef<HTMLDivElement | null>(null);
  const [graphMenuPos, setGraphMenuPos] = useState<{
    left: number;
    top: number;
    width: number;
  } | null>(null);
  const [historyLoaded, setHistoryLoaded] = useState(false);
  const [activeSessionIdByMode, setActiveSessionIdByMode] = useState<
    Record<DeskChatMode, string | null>
  >({ brainstorm: null, shape: null });
  /** A thread is being opened and nothing of it is on screen yet. */
  const [sessionLoading, setSessionLoading] = useState(false);
  /** The thread that failed to open, so the log can offer a retry. */
  const [sessionLoadError, setSessionLoadError] = useState<{
    mode: DeskChatMode;
    sessionId: string;
  } | null>(null);
  const [welcomeLockedOff, setWelcomeLockedOff] = useState(false);
  // Until the thread is known, the welcome screen would be a lie that flashes
  // before the real chat lands, and a send would land above missing history.
  const chatLoading = !historyLoaded || sessionLoading;
  const inflightTurnRef = useRef(false);
  /** A Brainstorm thread another tab added to during this turn; reread after it. */
  const staleThreadAfterTurnRef = useRef<string | null>(null);
  const [brainstormActivationRequest, setBrainstormActivationRequest] =
    useState(0);
  const [voiceBanner, setVoiceBanner] = useState<string | null>(null);
  // Instant paint from shared agents IndexedDB/memory (same catalog-graphs key).
  const [libraryGraphs, setLibraryGraphs] = useState<AgentGraph[]>(() => {
    if (typeof window === "undefined") return [];
    setAgentsCacheScope(cacheScope);
    return peekCatalogGraphs()?.graphs || [];
  });
  const [selectedGraphId, setSelectedGraphId] = useState<string | null>(() => {
    if (typeof window === "undefined") {
      return null;
    }
    setAgentsCacheScope(cacheScope);
    const warm = peekCatalogGraphs();
    return pickDeskMemoryId(warm?.graphs || [], warm?.activeGraphId);
  });
  const [graphsLoaded, setGraphsLoaded] = useState(() => {
    if (typeof window === "undefined") return false;
    return Boolean(peekCatalogGraphs()?.graphs?.length);
  });

  const logRef = useRef<HTMLElement | null>(null);
  const inputRef = useRef<HTMLTextAreaElement | null>(null);
  const graphMenuRef = useRef<HTMLDivElement | null>(null);
  const graphMenuPanelRef = useRef<HTMLDivElement | null>(null);
  const sessionGraphRef = useRef<SessionGraph | null>(null);
  const selectedGraphIdRef = useRef<string | null>(selectedGraphId);
  const autoSentQueryRef = useRef<string | null>(null);
  const takenDraftRef = useRef<string | null>(null);
  const modeHydratedRef = useRef(
    Boolean(urlMode && !isLegacyPolymarketMode(urlMode)),
  );
  const graphRefreshTimerRef = useRef<ReturnType<typeof setInterval> | null>(
    null,
  );
  const deskModeRef = useRef<DeskChatMode | null>(null);
  const currentModeRef = useRef<ChatMode>(mode);
  /** Aborts the in-flight streamed Brainstorm turn (Stop button, unmount). */
  const streamAbortRef = useRef<AbortController | null>(null);
  const activeSessionIdRef = useRef(activeSessionIdByMode);
  const searchParamsRef = useRef(searchParams);
  const handledBrainstormActivationRef = useRef(0);
  /** Every thread open bumps this; a slower, older open can't paint over it. */
  const activationSeqRef = useRef(0);
  /** Which thread the on-screen messages belong to. */
  const messagesOwnerRef = useRef<{
    mode: DeskChatMode;
    sessionId: string;
  } | null>(null);
  const messagesRef = useRef<ChatMessageModel[]>([]);
  /**
   * The last on-screen copy of each thread this visit, kept when switching
   * away so coming back (Shape ↔ Brainstorm, or another chat) is instant and
   * still shows what only the live turn had, like its source trace.
   */
  const liveTranscriptsRef = useRef(new Map<string, ChatMessageModel[]>());
  /** The memory whose threads are loaded, so a memory switch reloads them. */
  const hydratedGraphIdRef = useRef<string | null | undefined>(undefined);
  /**
   * A `?session=` value this component already rejected and replaced. The URL
   * can still show it for a render or two after `router.replace`; it must not
   * be re-opened in that window.
   */
  const rejectedUrlSessionRef = useRef<string | null>(null);
  currentModeRef.current = mode;
  searchParamsRef.current = searchParams;

  selectedGraphIdRef.current = selectedGraphId;
  activeSessionIdRef.current = activeSessionIdByMode;
  useLayoutEffect(() => {
    messagesRef.current = messages;
  }, [messages]);

  const memoryGraphs = useMemo(
    () => libraryGraphs.filter(isMemoryGraph),
    [libraryGraphs],
  );

  const selectedGraph = useMemo(
    () =>
      selectedGraphId
        ? memoryGraphs.find((g) => g.graph_id === selectedGraphId) || null
        : null,
    [memoryGraphs, selectedGraphId],
  );

  const canCreateGraph = true;

  const selectGraph = useCallback(async (graphId: string) => {
    const id = String(graphId || "").trim();
    if (!id) return;
    setSelectedGraphId(id);
    persistActiveGraphId(id);
    try {
      await setActiveGraph(id);
    } catch {
      // local selection still wins if the profile patch fails
    }
  }, []);

  /** The Brainstorm chat to return to: the one open before Shape, if any. */
  const rememberedBrainstormSessionId = useCallback(
    (): string | null =>
      activeSessionIdRef.current.brainstorm ||
      loadLastBrainstormSessionId(selectedGraphIdRef.current),
    [],
  );

  const setMode = useCallback(
    (
      next: ChatMode,
      options: { persist?: boolean; activateRecentBrainstorm?: boolean } = {},
    ) => {
      const { persist = true, activateRecentBrainstorm = false } = options;
      if (next !== "brainstorm" && next !== "shape") return;
      const returningToBrainstorm =
        next === "brainstorm" &&
        currentModeRef.current !== "brainstorm" &&
        activateRecentBrainstorm;
      if (returningToBrainstorm) {
        setBrainstormActivationRequest((request) => request + 1);
      }
      setModeState(next);
      if (persist) persistDeskMode(next);
      const params = new URLSearchParams(searchParams.toString());
      let dirty = false;
      // Shape has no brainstorm sidebar selection. Drop `?session=` so the
      // URL-session effect can't yank the composer back to Brainstorm.
      if (next === "shape") {
        if (params.has("session")) {
          params.delete("session");
          dirty = true;
        }
        if (params.get("mode") !== "shape") {
          params.set("mode", "shape");
          dirty = true;
        }
      } else {
        // Brainstorm: clear Shape's `?mode=shape` so the URL mode effect
        // doesn't immediately switch us back.
        if (params.has("mode")) {
          params.delete("mode");
          dirty = true;
        }
        // Returning to a known chat names it in the same URL write, so the
        // sidebar highlights it at once instead of a different chat for a
        // beat (and never treats the empty new chat as abandoned). Without
        // one, the activation effect resolves the chat and sets `?session=`.
        const remembered = returningToBrainstorm
          ? rememberedBrainstormSessionId()
          : null;
        if (remembered && params.get("session") !== remembered) {
          params.set("session", remembered);
          dirty = true;
        }
      }
      if (dirty) {
        const query = params.toString();
        router.replace(query ? `${basePath}?${query}` : basePath);
      }
    },
    [basePath, rememberedBrainstormSessionId, router, searchParams],
  );

  // Legacy market and wallet modes return to the Desk.
  useEffect(() => {
    const raw = searchParams.get("mode");
    if (!raw || !isLegacyPolymarketMode(raw)) return;
    const params = new URLSearchParams(searchParams.toString());
    params.delete("mode");
    const value = raw.trim().toLowerCase();
    if (value === "agents") {
      const query = params.toString();
      router.replace(query ? `/agents?${query}` : "/agents");
      return;
    }
    const query = params.toString();
    router.replace(query ? `/desk?${query}` : "/desk");
  }, [router, searchParams]);

  // Restore persisted mode after mount (avoids SSR/client text mismatch).
  useEffect(() => {
    if (modeHydratedRef.current) return;
    modeHydratedRef.current = true;
    const persisted = loadPersistedDeskMode();
    if (persisted !== "brainstorm") setModeState(persisted);
  }, [searchParams]);

  // URL ?mode= wins when it changes after navigation.
  useEffect(() => {
    const raw = searchParams.get("mode");
    if (!raw || isLegacyPolymarketMode(raw)) return;
    modeHydratedRef.current = true;
    setMode(normalizeDeskChatMode(raw), { persist: true });
  }, [searchParams, setMode]);

  /* -------------------- helpers ----------------------------------------- */

  const appendMessage = useCallback(
    (partial: Omit<ChatMessageModel, "id"> & { id?: string }) => {
      const model: ChatMessageModel = {
        id: partial.id || nextId(),
        role: partial.role,
        text: partial.text,
        pending: partial.pending,
        error: partial.error,
        data: partial.data || null,
        episodeUuid: partial.episodeUuid || null,
        memoryText: partial.memoryText || null,
        sourceMode: partial.sourceMode || null,
        streaming: partial.streaming,
        trace: partial.trace || null,
      };
      setMessages((prev) => [...prev, model]);
      return model;
    },
    [],
  );

  const updateMessage = useCallback(
    (id: string, updates: Partial<ChatMessageModel>) => {
      setMessages((prev) =>
        prev.map((m) => (m.id === id ? { ...m, ...updates } : m)),
      );
    },
    [],
  );

  const removeMessage = useCallback((id: string) => {
    setMessages((prev) => prev.filter((m) => m.id !== id));
  }, []);

  const scrollToEnd = useCallback(() => {
    const el = logRef.current;
    if (!el) return;
    requestAnimationFrame(() => {
      el.scrollTop = el.scrollHeight;
    });
  }, []);

  // Streaming updates `messages` many times a second. Yanking the log to the
  // bottom on every one of those makes it impossible to scroll up and re-read
  // an earlier turn while the answer is still arriving.
  //
  // A change in message *count* is a new turn (or a freshly loaded history)
  // and always scrolls. Same count means the newest message's text just grew,
  // which only follows the tail if the user is already reading there.
  const messageCountRef = useRef(0);
  /** Set when a whole thread was just painted: land on its end, don't glide. */
  const jumpToEndRef = useRef(false);
  useEffect(() => {
    const el = logRef.current;
    const grew = messages.length !== messageCountRef.current;
    messageCountRef.current = messages.length;
    if (!el) return;
    if (messages.length === 0) return;
    if (jumpToEndRef.current) {
      jumpToEndRef.current = false;
      // `.log` scrolls smoothly for new turns; opening a long thread that way
      // is a visible slide from its first message.
      requestAnimationFrame(() => {
        el.scrollTo({ top: el.scrollHeight, behavior: "instant" });
      });
      return;
    }
    if (grew) {
      scrollToEnd();
      return;
    }
    const distanceFromBottom = el.scrollHeight - el.scrollTop - el.clientHeight;
    if (distanceFromBottom > 160) return;
    scrollToEnd();
  }, [messages, scrollToEnd]);

  /* -------------------- library graphs + session snapshot ---------------- */

  const applyLibraryGraphs = useCallback(
    (graphs: AgentGraph[], activeGraphId: string | null | undefined) => {
      setLibraryGraphs(graphs);
      const nextGraphId = pickDeskMemoryId(
        graphs,
        activeGraphId,
        selectedGraphIdRef.current,
      );
      setSelectedGraphId(nextGraphId);
      persistActiveGraphId(nextGraphId);
    },
    [],
  );

  useEffect(() => {
    if (!ready || !signedIn || !configReady) {
      return;
    }
    let cancelled = false;
    setAgentsCacheScope(cacheScope);

    (async () => {
      // 1) Stale-while-revalidate: memory → IndexedDB → unlock composer.
      const warm = peekCatalogGraphs();
      if (warm?.graphs?.length) {
        applyLibraryGraphs(warm.graphs, warm.activeGraphId);
        setGraphsLoaded(true);
      } else {
        const cached = await readCatalogGraphs().catch(() => null);
        if (cancelled) return;
        if (cached?.graphs?.length) {
          applyLibraryGraphs(cached.graphs, cached.activeGraphId);
          setGraphsLoaded(true);
        }
      }

      // 2) Network refresh into the shared catalog (one store for Desk/Agents/Library).
      try {
        const { graphs, activeGraphId } = await fetchGraphs();
        if (cancelled) return;
        void writeCatalogGraphs({ graphs, activeGraphId });
        applyLibraryGraphs(graphs, activeGraphId);
      } catch {
        if (!cancelled && !peekCatalogGraphs()?.graphs?.length) {
          setLibraryGraphs([]);
          setSelectedGraphId(null);
          persistActiveGraphId(null);
        }
      } finally {
        if (!cancelled) setGraphsLoaded(true);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [
    applyLibraryGraphs,
    cacheScope,
    configReady,
    ready,
    signedIn,
  ]);

  // Live list updates when agentsCacheSync / other surfaces write catalog-graphs.
  // Keep the user's current memory selection unless it disappeared from the catalog.
  useEffect(() => {
    return subscribeAgentsCache(() => {
      const next = peekCatalogGraphs();
      if (!next?.graphs) return;
      setLibraryGraphs(next.graphs);
      const current = selectedGraphIdRef.current;
      if (current && next.graphs.some((g) => g.graph_id === current)) return;
      const nextId = pickDeskMemoryId(next.graphs, next.activeGraphId, current);
      setSelectedGraphId(nextId);
      persistActiveGraphId(nextId);
    });
  }, []);

  const refreshGraph = useCallback(async () => {
    if (!configReady) return;
    const graphId = selectedGraphIdRef.current;
    if (!graphId) {
      sessionGraphRef.current = null;
      return;
    }
    const graph = await fetchSessionGraph(graphId);
    if (graph) sessionGraphRef.current = graph;
  }, [configReady]);

  useEffect(() => {
    if (!configReady) return;
    const graphId = selectedGraphId;
    let cancelled = false;
    sessionGraphRef.current = loadSessionGraphFromStorage(graphId);

    (async () => {
      // Warm from shared graph IndexedDB when sessionStorage is cold.
      if (!sessionGraphRef.current) {
        const cached = await hydrateSessionGraphFromCache(graphId);
        if (!cancelled && cached) sessionGraphRef.current = cached;
      }
      if (!cancelled) void refreshGraph();
    })();

    graphRefreshTimerRef.current = setInterval(
      () => void refreshGraph(),
      SESSION_GRAPH_REFRESH_MS,
    );
    return () => {
      cancelled = true;
      if (graphRefreshTimerRef.current) {
        clearInterval(graphRefreshTimerRef.current);
        graphRefreshTimerRef.current = null;
      }
    };
  }, [configReady, refreshGraph, selectedGraphId]);

  const chatRequestBody = useCallback(
    (extra: Record<string, unknown>): Record<string, unknown> => {
      const payload: Record<string, unknown> = { ...extra };
      const graphId = selectedGraphIdRef.current;
      if (graphId) payload.graph_id = graphId;
      const graph: SessionGraphPayload | null = toSessionGraphPayload(
        sessionGraphRef.current,
      );
      if (graph) payload.session_graph = graph;
      const requestMode = String(extra.mode || "");
      if (requestMode === "brainstorm") {
        const sessionId = activeSessionIdRef.current.brainstorm;
        if (sessionId) payload.brainstorm_session_id = sessionId;
        // With this the server starts the turn without reading the session.
        const state = brainstormStateFor(sessionId);
        if (state) payload.session_state = state;
      }
      return payload;
    },
    [],
  );

  /* -------------------- session storage (Brainstorm + Shape) ------------ */

  const loadSessionsForMode = useCallback(
    async (
      m: DeskChatMode,
    ): Promise<{
      list: SessionSummary[];
      activeId: string | null;
      /** False when the request failed, as opposed to "no threads yet". */
      ok: boolean;
    }> => {
      // Shape keeps no threads: every visit opens an empty session.
      if (m === "shape") return { list: [], activeId: null, ok: true };
      if (guest) {
        const list = await listGuestChats();
        return { list, activeId: null, ok: true };
      }
      const graphId = String(selectedGraphIdRef.current || "").trim();
      if (!graphId) return { list: [], activeId: null, ok: true };
      // Same request the sidebar makes; the two share it.
      const { sessions, activeSessionId, ok } =
        await listBrainstormSessions(graphId);
      return { list: sessions, activeId: activeSessionId, ok };
    },
    [guest],
  );

  const publishSessionConsidered = useCallback(
    (
      m: DeskChatMode,
      sessionId: string | null,
      data: SessionMessagesResponse | null,
    ) => {
      if (m === "brainstorm") {
        // Reopening a past session has no "just answered" turn, so the
        // Overview panel's "Considered in this answer" card starts empty
        // even though the cumulative nodeNames/edgeIds set is restored.
        publishConsideredFilter({
          mode: "brainstorm",
          sessionId,
          nodeNames: Array.isArray(data?.considered_node_names)
            ? data!.considered_node_names!
            : [],
          edgeIds: Array.isArray(data?.considered_edge_ids)
            ? data!.considered_edge_ids!
            : [],
          consideredNodes: [],
          consideredEdges: [],
        });
        return;
      }
      publishConsideredFilter({
        mode: "shape",
        sessionId: null,
        nodeNames: [],
        edgeIds: [],
        consideredNodes: [],
        consideredEdges: [],
      });
    },
    [],
  );

  const paintMessages = useCallback((next: ChatMessageModel[]) => {
    // Updated now, not at the next render, so a second open in the same tick
    // can't file this thread's messages under the one before it.
    messagesRef.current = next;
    jumpToEndRef.current = true;
    setMessages(next);
    setWelcomeLockedOff(next.length > 0);
  }, []);

  /** Keep the thread being left, so returning to it is instant. */
  const leaveCurrentThread = useCallback(() => {
    const owner = messagesOwnerRef.current;
    const leaving = messagesRef.current;
    if (
      owner &&
      leaving.length &&
      !leaving.some((msg) => msg.pending || msg.streaming)
    ) {
      liveTranscriptsRef.current.set(
        transcriptKey(owner.mode, owner.sessionId),
        leaving,
      );
    }
    messagesOwnerRef.current = null;
  }, []);

  /**
   * Open one thread. Paints whatever is already known — this visit's live
   * copy, else the shared transcript cache — and only shows the loading state
   * when neither exists, then revalidates against the server. Never leaves the
   * previous thread's messages on screen under the new thread's id.
   */
  const activateSession = useCallback(
    async (
      m: DeskChatMode,
      sessionId: string | null,
    ): Promise<SessionActivation> => {
      const seq = ++activationSeqRef.current;
      setActiveSessionIdByMode((prev) => ({ ...prev, [m]: sessionId }));
      setSelectedConsideredMessageId(null);
      setSessionLoadError(null);
      if (m === "brainstorm" && sessionId) {
        persistLastBrainstormSessionId(selectedGraphIdRef.current, sessionId);
      }
      if (inflightTurnRef.current) {
        if (m === "brainstorm" && sessionId) finishNewChatTransition(sessionId);
        return "ok";
      }

      leaveCurrentThread();
      messagesOwnerRef.current = sessionId ? { mode: m, sessionId } : null;

      // A signed-out Brainstorm chat is a browser row, never a server thread.
      // No row named is a blank chat: the browser draft may be one just
      // deleted, and painting it would bring it back.
      if (guest && m === "brainstorm") {
        if (!sessionId) {
          setSessionLoading(false);
          paintMessages([]);
          publishSessionConsidered(m, null, null);
          return "ok";
        }
        const cached = isGuestSessionId(sessionId)
          ? peekSessionMessages(m, sessionId)
          : null;
        if (cached) {
          paintMessages(
            sessionRowsToMessages(cached.data.messages, m, sessionId),
          );
          publishSessionConsidered(m, sessionId, cached.data);
          setSessionLoading(false);
          finishNewChatTransition(sessionId);
        } else {
          paintMessages([]);
          publishSessionConsidered(m, null, null);
          setSessionLoading(true);
        }
        const rows = isGuestSessionId(sessionId)
          ? await readGuestChatMessages(sessionId)
          : [];
        if (seq !== activationSeqRef.current) return "stale";
        if (inflightTurnRef.current) return "ok";
        primeSessionMessages(m, sessionId, { messages: rows });
        if (!(cached && sameStoredTurns(cached.data.messages, rows))) {
          paintMessages(sessionRowsToMessages(rows, m, sessionId));
        }
        setSessionLoading(false);
        finishNewChatTransition(sessionId);
        return "ok";
      }

      if (!sessionId) {
        setSessionLoading(false);
        paintMessages([]);
        publishSessionConsidered(m, null, null);
        return "ok";
      }

      const live = liveTranscriptsRef.current.get(transcriptKey(m, sessionId));
      const cached = peekSessionMessages(m, sessionId);
      if (live) {
        paintMessages(live);
        if (cached) publishSessionConsidered(m, sessionId, cached.data);
      } else if (cached) {
        paintMessages(sessionRowsToMessages(cached.data.messages, m, sessionId));
        publishSessionConsidered(m, sessionId, cached.data);
      } else {
        paintMessages([]);
      }
      setSessionLoading(!live && !cached);
      if (m === "brainstorm" && (live || cached)) {
        finishNewChatTransition(sessionId);
      }
      if (!live && isSessionMessagesFresh(cached)) return "ok";

      const result = await fetchSessionMessages(m, sessionId);
      if (seq !== activationSeqRef.current) return "stale";
      setSessionLoading(false);
      if (inflightTurnRef.current) return "ok";
      if (result.status === "ok") {
        const rows = result.data.messages;
        const onScreenIsCurrent = live
          ? liveMatchesStored(live, rows)
          : Boolean(cached && sameStoredTurns(cached.data.messages, rows));
        if (!onScreenIsCurrent) {
          liveTranscriptsRef.current.delete(transcriptKey(m, sessionId));
          paintMessages(sessionRowsToMessages(rows, m, sessionId));
        }
        publishSessionConsidered(m, sessionId, result.data);
        if (m === "brainstorm") finishNewChatTransition(sessionId);
        return "ok";
      }
      if (result.status === "missing") {
        liveTranscriptsRef.current.delete(transcriptKey(m, sessionId));
        paintMessages([]);
        publishSessionConsidered(m, null, null);
        if (m === "brainstorm") finishNewChatTransition(sessionId);
        return "missing";
      }
      // A failed revalidation leaves a painted thread alone; only an empty
      // screen needs the retry.
      if (!live && !cached) setSessionLoadError({ mode: m, sessionId });
      if (m === "brainstorm") finishNewChatTransition(sessionId);
      return "error";
    },
    [guest, leaveCurrentThread, paintMessages, publishSessionConsidered],
  );

  /** Point `?session=` at the Brainstorm thread that is now open. */
  const replaceBrainstormUrlSession = useCallback(
    (sessionId: string | null) => {
      const params = new URLSearchParams(searchParamsRef.current.toString());
      const current = params.get("session");
      if ((current || null) === (sessionId || null) && !params.has("mode")) {
        return;
      }
      if (current && current !== sessionId) {
        rejectedUrlSessionRef.current = current;
      }
      params.delete("mode");
      if (sessionId) params.set("session", sessionId);
      else params.delete("session");
      const query = params.toString();
      router.replace(query ? `${basePath}?${query}` : basePath);
    },
    [basePath, router],
  );

  const hydrateLegacyHistory = useCallback(async (): Promise<void> => {
    try {
      const { res, data } = await apiJson<{ messages?: HistoryEntry[] }>(
        "/api/history",
      );
      if (!res.ok || !Array.isArray(data?.messages)) return;
      const hydrated: ChatMessageModel[] = [];
      for (const entry of data!.messages!) {
        const role = (entry.role || "").toLowerCase();
        if (role !== "user" && role !== "assistant") continue;
        const text = String(entry.content || "");
        // Defense-in-depth: never paint Markets-desk turns into Session.
        if (isPolymarketHistoryNoise(text)) continue;
        const episodeUuid = entry.episode_uuid || null;
        const memoryText = entry.memory_text || null;
        // Shape turns land memory on the user message; mark that pair.
        const isShapeUser = Boolean(episodeUuid || memoryText);
        const prev = hydrated[hydrated.length - 1];
        const isShapeAssistant =
          role === "assistant" &&
          prev?.role === "user" &&
          prev.sourceMode === "shape";
        hydrated.push({
          id: nextId(),
          role: role === "user" ? "user" : "assistant",
          text,
          data: entry.data || null,
          episodeUuid,
          memoryText,
          sourceMode: isShapeUser || isShapeAssistant ? "shape" : null,
        });
      }
      setMessages(hydrated);
    } catch {
      // non-fatal; start with an empty log.
    }
  }, []);

  /* -------------------- history hydration ------------------------------- */
  // Brainstorm keeps durable sessions; on first load we pick up the active (or
  // most recent) one. Only when NO Brainstorm session has ever been created do
  // we fall back to the legacy ephemeral /api/history log, so pre-migration
  // turns aren't lost. Shape stores nothing and always opens empty.
  //
  // Reads the URL through a ref: this effect writes `?session=` itself, and
  // depending on searchParams would cancel it halfway through.

  useEffect(() => {
    if (historyLoaded) return;
    if (!ready) return;
    if (signedIn && !graphsLoaded) return;
    let cancelled = false;
    const currentMode = mode as DeskChatMode;
    (async () => {
      if (!signedIn) {
        try {
          const urlId = searchParamsRef.current.get("session");
          // A local chat named in the URL is opened by the session effect from
          // IndexedDB. Otherwise open the latest one this browser kept, as an
          // account would, so its next turn is saved to it.
          if (currentMode !== "brainstorm" || (urlId && isGuestSessionId(urlId))) {
            return;
          }
          const recent = mostRecentSessionId(await listGuestChats());
          if (cancelled) return;
          if (recent) {
            const status = await activateSession("brainstorm", recent);
            if (cancelled || status === "stale") return;
            replaceBrainstormUrlSession(recent);
            return;
          }
          // IndexedDB refused (it would have taken the draft in otherwise):
          // the single browser draft is all this browser has.
          const kept = keptGuestChatRows();
          if (kept.length) paintMessages(sessionRowsToMessages(kept, "brainstorm"));
        } finally {
          if (!cancelled) setHistoryLoaded(true);
        }
        return;
      }
      const graphId = selectedGraphIdRef.current;
      // Listing and opening run side by side: the thread named by the URL,
      // or the one this memory had open last, doesn't need the list to open.
      const listing = loadSessionsForMode(currentMode);
      try {
        if (currentMode === "brainstorm") {
          const direct =
            searchParamsRef.current.get("session") ||
            loadLastBrainstormSessionId(graphId);
          // Just opened from New chat and still being stored: the list would
          // only confirm it once that lands, so don't hold the window for it.
          if (direct && isBrainstormSessionOpening(direct)) {
            const status = await activateSession("brainstorm", direct);
            if (cancelled || status === "stale") return;
            replaceBrainstormUrlSession(direct);
            return;
          }
          if (direct) {
            const [status, { list, ok }] = await Promise.all([
              activateSession("brainstorm", direct),
              listing,
            ]);
            if (cancelled || status === "stale") return;
            // The list is what proves the thread belongs to this memory.
            const belongs =
              status !== "missing" && (await isMemoryChat(list, ok, direct, graphId));
            if (cancelled) return;
            if (belongs) {
              replaceBrainstormUrlSession(direct);
              return;
            }
          }
        }
        const { list, activeId } = await listing;
        if (cancelled) return;
        if (list.length) {
          const chosen = pickSessionToActivate(
            currentMode,
            list,
            activeId,
            null,
          );
          const status = await activateSession(currentMode, chosen);
          if (cancelled || status === "stale") return;
          if (currentMode === "brainstorm") replaceBrainstormUrlSession(chosen);
        } else {
          await activateSession(currentMode, null);
          if (cancelled) return;
          // Shape always opens empty; the legacy log is Brainstorm's fallback.
          if (currentMode === "brainstorm") {
            replaceBrainstormUrlSession(null);
            await hydrateLegacyHistory();
          }
        }
      } finally {
        if (!cancelled) {
          hydratedGraphIdRef.current = graphId;
          deskModeRef.current = currentMode;
          setHistoryLoaded(true);
        }
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [
    activateSession,
    graphsLoaded,
    historyLoaded,
    hydrateLegacyHistory,
    loadSessionsForMode,
    mode,
    paintMessages,
    ready,
    replaceBrainstormUrlSession,
    signedIn,
  ]);

  /* -------------------- mode switch: load that mode's session ----------- */

  useEffect(() => {
    if (!historyLoaded) return;
    const currentMode = mode as DeskChatMode;
    // Brainstorm is activated by either the selected `?session=` URL below
    // or the dedicated Shape → Brainstorm request effect. Keeping it out of
    // this generic loader avoids two competing requests for the same messages.
    if (currentMode === "brainstorm") return;
    if (deskModeRef.current === currentMode) return;
    let cancelled = false;
    (async () => {
      const known = activeSessionIdRef.current[currentMode];
      const listing = loadSessionsForMode(currentMode);
      if (known) {
        // Back to a thread already opened this visit: paint it now, and let
        // the list only confirm it still exists.
        const [status, { list, ok }] = await Promise.all([
          activateSession(currentMode, known),
          listing,
        ]);
        if (cancelled || status === "stale") return;
        if (
          status !== "missing" &&
          (!ok || list.some((s) => s.session_id === known))
        ) {
          deskModeRef.current = currentMode;
          return;
        }
      } else {
        // Nothing of this mode's thread is known yet. Clear the other mode's
        // messages now rather than showing them under this mode's toggle.
        leaveCurrentThread();
        paintMessages([]);
        setSessionLoading(true);
      }
      const { list, activeId } = await listing;
      if (cancelled) return;
      const chosen = pickSessionToActivate(currentMode, list, activeId, null);
      const status = await activateSession(currentMode, chosen);
      if (cancelled || status === "stale") return;
      // Mark a mode ready only after its messages are in state.
      deskModeRef.current = currentMode;
    })();
    return () => {
      cancelled = true;
    };
  }, [
    activateSession,
    historyLoaded,
    leaveCurrentThread,
    loadSessionsForMode,
    mode,
    paintMessages,
  ]);

  // The composer toggle entering Brainstorm returns to the chat that was open
  // before Shape — including a brand-new, still-empty one. Only when there is
  // none (first Brainstorm visit, or it was deleted meanwhile) does it fall
  // back to the most recent chat with history. `setMode` already put a known
  // chat in `?session=`; this writes the URL for the fallback.
  // This effect intentionally does not depend on searchParams: setting the
  // URL is the final step and must not cancel its own request.
  useEffect(() => {
    if (
      !historyLoaded ||
      mode !== "brainstorm" ||
      brainstormActivationRequest === 0 ||
      handledBrainstormActivationRef.current === brainstormActivationRequest
    ) {
      return;
    }
    let cancelled = false;
    (async () => {
      try {
        const remembered = rememberedBrainstormSessionId();
        if (remembered) {
          const status = await activateSession("brainstorm", remembered);
          if (cancelled || status === "stale") return;
          if (status !== "missing") {
            replaceBrainstormUrlSession(remembered);
            return;
          }
        } else {
          leaveCurrentThread();
          paintMessages([]);
          setSessionLoading(true);
        }
        const { list } = await loadSessionsForMode("brainstorm");
        if (cancelled) return;
        const sessionId = mostRecentSessionId(list);
        const status = await activateSession("brainstorm", sessionId);
        if (cancelled || status === "stale") return;
        replaceBrainstormUrlSession(sessionId);
      } finally {
        if (!cancelled) {
          deskModeRef.current = "brainstorm";
          handledBrainstormActivationRef.current = brainstormActivationRequest;
        }
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [
    activateSession,
    brainstormActivationRequest,
    historyLoaded,
    leaveCurrentThread,
    loadSessionsForMode,
    mode,
    paintMessages,
    rememberedBrainstormSessionId,
    replaceBrainstormUrlSession,
  ]);

  // Selecting a Brainstorm chat from the global sidebar sets `?session=` —
  // honor that even if Shape is active (switch back to Brainstorm). Switching
  // to Shape clears `?session=` in setMode so a leftover param can't yank
  // the composer back on its own.
  const urlSessionId = searchParams.get("session");
  useEffect(() => {
    if (!historyLoaded) return;
    if (rejectedUrlSessionRef.current !== null) {
      // Still the value this component already replaced; the new one is on
      // its way.
      if (urlSessionId === rejectedUrlSessionRef.current) return;
      rejectedUrlSessionRef.current = null;
    }
    if (!urlSessionId) return;
    const leavingShape = mode !== "brainstorm";
    if (
      !leavingShape &&
      urlSessionId === activeSessionIdRef.current.brainstorm
    ) {
      return;
    }
    if (leavingShape) {
      deskModeRef.current = "brainstorm";
      setMode("brainstorm", { persist: true });
    }
    // Even when it is the Brainstorm chat already remembered: the log is
    // showing Shape's messages until this repaints it.
    void activateSession("brainstorm", urlSessionId);
  }, [
    activateSession,
    historyLoaded,
    mode,
    setMode,
    urlSessionId,
  ]);

  // Each memory owns its own threads. Picking a different memory opens that
  // memory's thread for the current mode, instead of leaving the previous
  // memory's chat on screen and sending the next turn into it.
  useEffect(() => {
    if (!historyLoaded) return;
    const previous = hydratedGraphIdRef.current;
    if (previous === undefined || previous === selectedGraphId) return;
    hydratedGraphIdRef.current = selectedGraphId;
    const currentMode = currentModeRef.current;
    let cancelled = false;
    const cleared = { brainstorm: null, shape: null };
    activeSessionIdRef.current = cleared;
    setActiveSessionIdByMode(cleared);
    deskModeRef.current = currentMode;
    leaveCurrentThread();
    paintMessages([]);
    setSessionLoading(true);
    (async () => {
      const { list, activeId } = await loadSessionsForMode(currentMode);
      if (cancelled) return;
      let chosen: string | null;
      if (currentMode === "brainstorm") {
        const last = loadLastBrainstormSessionId(selectedGraphId);
        chosen =
          last && (await isMemoryChat(list, true, last, selectedGraphId))
            ? last
            : mostRecentSessionId(list);
        if (cancelled) return;
      } else {
        chosen = pickSessionToActivate(currentMode, list, activeId, null);
      }
      const status = await activateSession(currentMode, chosen);
      if (cancelled || status === "stale") return;
      if (currentMode === "brainstorm") replaceBrainstormUrlSession(chosen);
    })();
    return () => {
      cancelled = true;
    };
  }, [
    activateSession,
    historyLoaded,
    leaveCurrentThread,
    loadSessionsForMode,
    paintMessages,
    replaceBrainstormUrlSession,
    selectedGraphId,
  ]);

  // Global sidebar rename/delete mutates brainstorm sessions outside ChatApp.
  // If the chat this component would show was deleted, move off it.
  useEffect(() => {
    return subscribeBrainstormSessionsChanged(() => {
      void loadSessionsForMode("brainstorm").then(async ({ list, activeId, ok }) => {
        if (!ok) return;
        const current = activeSessionIdRef.current.brainstorm;
        if (!current) return;
        if (await isMemoryChat(list, true, current, selectedGraphIdRef.current)) return;
        // Another chat may have been opened while that check ran.
        if (activeSessionIdRef.current.brainstorm !== current) return;
        liveTranscriptsRef.current.delete(transcriptKey("brainstorm", current));
        if (currentModeRef.current !== "brainstorm") {
          // Shape is on screen; just forget the chat it would return to.
          setActiveSessionIdByMode((prev) => ({ ...prev, brainstorm: null }));
          persistLastBrainstormSessionId(selectedGraphIdRef.current, null);
          return;
        }
        void activateSession(
          "brainstorm",
          activeId || list[0]?.session_id || null,
        );
      });
    });
  }, [activateSession, loadSessionsForMode]);

  /* -------------------- send message ------------------------------------ */

  /**
   * Everything that happens once a turn's payload is final, shared by the
   * blocking `/api/chat` path and the Brainstorm SSE path so the two can never
   * drift on session bookkeeping, considered-evidence, or memory receipts.
   */
  const applyReplyPayload = useCallback(
    (
      replyData: ChatMessageData,
      reply: string,
      requestMode: string,
      body: Record<string, unknown>,
    ) => {
      // This turn's exact evidence — feeds both the Overview panel's
      // "Considered in this answer" cards and the optional graph highlight.
      const consideredNodes = Array.isArray(replyData.considered_nodes)
        ? replyData.considered_nodes.filter((n) => String(n?.name || "").trim())
        : [];
      const consideredEdges = Array.isArray(replyData.considered_edges)
        ? replyData.considered_edges.filter((e) => String(e?.id || "").trim())
        : [];
      const consideredNodeNames = consideredNodes.map((n) =>
        String(n.name || "").trim(),
      );
      const consideredEdgeIds = consideredEdges.map((e) =>
        String(e.id || "").trim(),
      );
      if (requestMode === "brainstorm" || requestMode === "shape") {
        const sessionMode = requestMode as DeskChatMode;
        // Only Brainstorm names a stored thread; a Shape session has no id.
        const returnedSessionId =
          sessionMode === "brainstorm"
            ? String(replyData?.brainstorm_session_id || "").trim()
            : "";
        if (
          returnedSessionId &&
          returnedSessionId !== activeSessionIdRef.current[sessionMode]
        ) {
          // First turn in a fresh mode lazily creates a session server-side.
          setActiveSessionIdByMode((prev) => ({
            ...prev,
            [sessionMode]: returnedSessionId,
          }));
          if (sessionMode === "brainstorm") {
            persistLastBrainstormSessionId(
              selectedGraphIdRef.current,
              returnedSessionId,
            );
          }
        }
        if (returnedSessionId) {
          // The log on screen is this thread now, and its stored copy just
          // gained a turn.
          messagesOwnerRef.current = {
            mode: sessionMode,
            sessionId: returnedSessionId,
          };
          invalidateSessionMessages(sessionMode, returnedSessionId);
        }
        if (sessionMode === "brainstorm") {
          // The signed copy for this chat's next turn: kept when the server
          // sent one, dropped when it sent null (the next turn re-reads).
          const stateReply = replyData as {
            session_state?: BrainstormSessionState | null;
            state_refreshed?: boolean;
          };
          rememberBrainstormState(
            returnedSessionId || String(body.brainstorm_session_id || ""),
            stateReply.session_state,
          );
          if (stateReply.state_refreshed && returnedSessionId) {
            // Another tab's turn landed first; this screen is missing it.
            staleThreadAfterTurnRef.current = returnedSessionId;
          }
        }
        // Brainstorm's session list lives in the global sidebar now — let
        // it know titles/timestamps (and possibly a lazily-created id)
        // just changed. A guest's turn is stored nowhere.
        if (sessionMode === "brainstorm" && !guest) {
          notifyBrainstormSessionsChanged();
        }
        if (sessionMode === "brainstorm") {
          // Server returns the session's cumulative considered set only
          // when this turn added new evidence; otherwise keep the running set.
          const prevFilter = loadConsideredFilter();
          const rawNodeNames = replyData?.considered_node_names;
          const rawEdgeIds = replyData?.considered_edge_ids;
          const nodeNames = Array.isArray(rawNodeNames)
            ? rawNodeNames.map((n) => String(n || "").trim()).filter(Boolean)
            : Array.from(
                new Set([...prevFilter.nodeNames, ...consideredNodeNames]),
              );
          const edgeIds = Array.isArray(rawEdgeIds)
            ? rawEdgeIds.map((n) => String(n || "").trim()).filter(Boolean)
            : Array.from(
                new Set([...prevFilter.edgeIds, ...consideredEdgeIds]),
              );
          publishConsideredFilter({
            mode: "brainstorm",
            sessionId:
              returnedSessionId ||
              activeSessionIdRef.current.brainstorm ||
              null,
            nodeNames,
            edgeIds,
            consideredNodes,
            consideredEdges,
          });
        } else {
          publishConsideredFilter({
            mode: "shape",
            sessionId: null,
            nodeNames: [],
            edgeIds: [],
            consideredNodes: [],
            consideredEdges: [],
          });
        }
      }
      const memoryCapture = replyData?.memory_capture;
      const episodeUuid = String(
        memoryCapture?.episode_uuid || replyData?.episode_uuid || "",
      ).trim();
      const memoryText =
        memoryCapture?.status === "saved"
          ? String(
              memoryCapture.memory_text || replyData?.memory_text || "",
            ).trim()
          : "";
      if (episodeUuid || memoryText) {
        // attach to the most recent user message
        setMessages((prev) => {
          for (let i = prev.length - 1; i >= 0; i -= 1) {
            if (prev[i].role === "user" && !prev[i].episodeUuid) {
              const next = prev.slice();
              next[i] = {
                ...prev[i],
                episodeUuid: episodeUuid || null,
                memoryText: memoryText || null,
              };
              return next;
            }
          }
          return prev;
        });
      }
      void refreshGraph();
    },
    [guest, refreshGraph],
  );

  const sendChatRequest = useCallback(
    async (
      body: Record<string, unknown>,
      pendingText: string,
    ): Promise<void> => {
      if (!configReady) return;
      setSelectedConsideredMessageId(null);
      const requestMode = String(body.mode || mode || "").trim();
      const pendingMsg = appendMessage({
        role: "assistant",
        text: pendingText,
        pending: true,
        sourceMode: requestMode || null,
      });
      setThinking(true);
      try {
        const { res, data } = await apiJson<ChatResponse>("/api/chat", {
          method: "POST",
          body: JSON.stringify(chatRequestBody(body)),
        });
        if (!res.ok) {
          throw new Error(
            String(
              data?.error || `Something went wrong (${res.status}).`,
            ) || "Chat failed.",
          );
        }
        const reply = String(data?.reply || "");
        const replyData = (data || {}) as ChatMessageData;
        updateMessage(pendingMsg.id, {
          text: reply || "(no reply)",
          pending: false,
          error: false,
          data: replyData,
          sourceMode: requestMode || null,
        });
        applyReplyPayload(replyData, reply, requestMode, body);
      } catch (err) {
        const message =
          err instanceof Error ? err.message : "Couldn't get a reply.";
        updateMessage(pendingMsg.id, {
          text: `Couldn't get a reply: ${message}`,
          pending: false,
          error: true,
        });
      } finally {
        setThinking(false);
      }
    },
    [
      appendMessage,
      applyReplyPayload,
      chatRequestBody,
      configReady,
      mode,
      updateMessage,
    ],
  );

  /**
   * Brainstorm turn over SSE.
   *
   * The turn's work (guardrail, tool planning, MCP fan-out, graph search,
   * reply) is narrated as it happens rather than delivered as one blob after
   * 20-40s of silence. A stream that fails to start falls back to the
   * blocking `/api/chat` path, so a proxy that eats event-streams degrades to
   * the old behaviour instead of breaking the mode.
   */
  const sendBrainstormStream = useCallback(
    async (
      body: Record<string, unknown>,
      pendingText: string,
    ): Promise<void> => {
      if (!configReady) return;
      setSelectedConsideredMessageId(null);

      const controller = new AbortController();
      streamAbortRef.current = controller;
      const pendingMsg = appendMessage({
        role: "assistant",
        text: "",
        pending: false,
        streaming: true,
        sourceMode: "brainstorm",
        trace: emptyTrace(Date.now()),
      });
      setThinking(true);
      setStreamActive(true);

      let text = "";
      let sawDelta = false;
      /** Any frame at all: the server accepted the turn and started work. */
      let sawEvent = false;
      let finished = false;
      // Deltas arrive far faster than the browser can paint. Buffer them and
      // flush on an animation frame so a fast stream costs one render per
      // frame instead of one per token.
      let frame = 0;
      const flush = () => {
        frame = 0;
        updateMessage(pendingMsg.id, { text });
      };
      const scheduleFlush = () => {
        if (frame) return;
        frame = requestAnimationFrame(flush);
      };
      const patchTrace = (patch: Partial<BrainstormTrace>) => {
        setMessages((prev) =>
          prev.map((m) =>
            m.id === pendingMsg.id && m.trace
              ? { ...m, trace: { ...m.trace, ...patch } }
              : m,
          ),
        );
      };

      // A guest's turn names no memory or thread: it goes to the guest route
      // with just the message and the transcript on screen.
      const guestTurn = guest;
      let sawBalance = false;
      try {
        await streamBrainstormTurn(guestTurn ? body : chatRequestBody(body), {
          signal: controller.signal,
          ...(guestTurn ? { path: GUEST_BRAINSTORM_STREAM_PATH } : {}),
          onEvent: (event) => {
            sawEvent = true;
            switch (event.type) {
              case "stage":
                patchTrace({
                  stage: event.stage,
                  stageLabel: event.label,
                  ...(event.calls
                    ? {
                        planned: Array.from(
                          new Set(event.calls.map((c) => c.family)),
                        ),
                      }
                    : {}),
                });
                break;
              case "tool":
                setMessages((prev) =>
                  prev.map((m) =>
                    m.id === pendingMsg.id && m.trace
                      ? {
                          ...m,
                          trace: {
                            ...m.trace,
                            tools: [
                              ...m.trace.tools.filter(
                                (t) => t.tool !== event.tool,
                              ),
                              event,
                            ],
                          },
                        }
                      : m,
                  ),
                );
                break;
              case "graph":
                patchTrace({
                  graph: { nodes: event.nodes, edges: event.edges },
                });
                break;
              case "delta":
                sawDelta = true;
                text += event.text;
                scheduleFlush();
                break;
              case "done": {
                finished = true;
                if (frame) cancelAnimationFrame(frame);
                frame = 0;
                const replyData = (event.payload || {}) as ChatMessageData;
                const reply = String(replyData.reply || text);
                updateMessage(pendingMsg.id, {
                  text: reply || "(no reply)",
                  pending: false,
                  error: false,
                  streaming: false,
                  data: replyData,
                  sourceMode: "brainstorm",
                });
                applyReplyPayload(replyData, reply, "brainstorm", body);
                break;
              }
              case "guest_cp":
                sawBalance = true;
                setGuestBudget(event.balance);
                break;
              case "error":
                throw new Error(event.error);
            }
          },
        });
        if (!finished)
          throw new Error("Stream ended before the answer landed.");
      } catch (err) {
        if (frame) cancelAnimationFrame(frame);
        if (controller.signal.aborted) {
          // User pressed Stop. Keep whatever text arrived; it is still useful.
          updateMessage(pendingMsg.id, {
            text: text.trim() || "Stopped.",
            pending: false,
            streaming: false,
            trace: null,
          });
          return;
        }
        if (sawEvent && !guestTurn) {
          // A turn that failed after it started may have stored part of its
          // reply, so the copy from before it is out of date: the next turn
          // reads the session instead.
          rememberBrainstormState(activeSessionIdRef.current.brainstorm, null);
        }
        if (guestTurn && !sawDelta) {
          // There is no blocking guest route to fall back to. Past the free
          // CP or the hour's turns the way on is an account, so offer one.
          const capped =
            err instanceof BrainstormStreamError &&
            (err.authRequired || err.status === 401);
          const message =
            err instanceof Error ? err.message : "Couldn't get a reply.";
          updateMessage(pendingMsg.id, {
            text: capped ? message : `Couldn't get a reply: ${message}`,
            pending: false,
            streaming: false,
            error: true,
            trace: null,
          });
          if (capped) openTrial();
          return;
        }
        if (!sawEvent) {
          // No frame ever arrived: the endpoint refused or was unreachable,
          // or a proxy swallowed the event stream. The blocking endpoint can
          // serve this turn. A turn that failed after its frames started is
          // not re-run: its tools already ran once. Clear the stream flags
          // first — the fallback has nothing to Stop.
          setStreamActive(false);
          streamAbortRef.current = null;
          removeMessage(pendingMsg.id);
          await sendChatRequest(body, pendingText);
          return;
        }
        const message =
          err instanceof Error ? err.message : "Couldn't finish the reply.";
        updateMessage(pendingMsg.id, {
          text: text.trim()
            ? `${text.trim()}\n\n(Interrupted: ${message})`
            : `Couldn't get a reply: ${message}`,
          pending: false,
          streaming: false,
          error: !text.trim(),
          trace: null,
        });
      } finally {
        streamAbortRef.current = null;
        setStreamActive(false);
        setThinking(false);
        // Stopped or refused: the stream never said what is left. A stopped
        // turn is charged once its reply thread ends, so read again after that.
        if (guestTurn && !sawBalance) {
          void refreshGuestBudget();
          for (const delay of [4_000, 15_000]) {
            window.setTimeout(() => void refreshGuestBudget(), delay);
          }
        }
      }
    },
    [
      appendMessage,
      applyReplyPayload,
      chatRequestBody,
      configReady,
      guest,
      openTrial,
      refreshGuestBudget,
      removeMessage,
      sendChatRequest,
      updateMessage,
    ],
  );

  /** Abort an in-flight streamed turn, keeping the partial answer. */
  const stopStreaming = useCallback(() => {
    streamAbortRef.current?.abort();
  }, []);

  // Leaving the surface mid-turn must not leave the request (and its reader)
  // running against an unmounted component.
  useEffect(() => () => streamAbortRef.current?.abort(), []);

  const submitMessage = useCallback(
    async (
      rawText: string,
      options: {
        /** Chips picked on a Brainstorm market lookup ("Show markets"). */
        marketSelections?: ChipSelection[];
      } = {},
    ): Promise<boolean> => {
      const text = rawText.trim();
      if (!text || !configReady) return false;
      const requestMode = mode;
      if (guest) {
        if (requestMode !== "brainstorm") {
          // Shape writes to a memory graph, which needs an account. Keep the
          // text (past a Google sign-in's reload too) and offer one.
          saveDraft(GUEST_COMPOSER_DRAFT, text);
          openTrial("Log in to continue with shape mode.");
          return false;
        }
        // Read again first: a turn still settling holds more than it costs.
        if (guestBudget?.exhausted && (await refreshGuestBudget())?.exhausted) {
          saveDraft(GUEST_COMPOSER_DRAFT, text);
          openTrial("You've used your free CP. Sign in to keep going.");
          return false;
        }
      } else if (!selectedGraphIdRef.current) {
        setGraphMenuOpen(true);
        return false;
      }
      clearDraft(GUEST_COMPOSER_DRAFT);
      clearThesisSelection();
      inflightTurnRef.current = true;
      setWelcomeLockedOff(true);
      const sessionBefore = activeSessionIdRef.current[requestMode];
      // Neither a guest's chat nor a Shape session is stored, so the page
      // sends the turns it has shown.
      const history =
        guest || requestMode === "shape"
        ? guestChatRows(messagesRef.current).map(({ role, content }) => ({
            role,
            content,
          }))
        : null;
      appendMessage({ role: "user", text, sourceMode: requestMode });
      const marketSelections =
        requestMode === "brainstorm" ? options.marketSelections : undefined;
      const body = {
        message: text,
        mode: requestMode,
        ...(history ? { history } : {}),
        // The server fetches exactly these picks instead of reading the label.
        ...(marketSelections?.length
          ? { market_chip_selections: marketSelections }
          : {}),
      };
      try {
        // Brainstorm is the long turn (tools + graph + reasoning), so it is the
        // one that earns a streamed response. Other modes stay on the blocking
        // endpoint, which they already return from quickly.
        if (requestMode === "brainstorm") {
          // A chat from New chat is stored behind the click. Its first turn
          // waits for that, and one the server refused must not fall through
          // to whichever thread the server has active.
          if (!guest && isBrainstormSessionOpening(sessionBefore)) {
            setThinking(true);
            const stored = await brainstormSessionStored(sessionBefore);
            setThinking(false);
            if (!stored) {
              appendMessage({
                role: "assistant",
                text: "This chat couldn't be saved, so nothing was sent. Start a new chat and try again.",
                error: true,
              });
              return true;
            }
          }
          await sendBrainstormStream(body, pickPending(requestMode));
          return true;
        }
        await sendChatRequest(body, pickPending(requestMode));
        return true;
      } finally {
        inflightTurnRef.current = false;
        // A stopped or failed turn may still have been stored; never serve
        // the copy from before it.
        invalidateSessionMessages(requestMode, sessionBefore);
        const stale = staleThreadAfterTurnRef.current;
        staleThreadAfterTurnRef.current = null;
        if (stale && stale === activeSessionIdRef.current.brainstorm) {
          // Repaints from the stored thread, which holds both tabs' turns.
          void activateSession("brainstorm", stale);
        }
      }
    },
    [
      activateSession,
      appendMessage,
      configReady,
      guest,
      guestBudget,
      mode,
      openTrial,
      refreshGuestBudget,
      sendBrainstormStream,
      sendChatRequest,
    ],
  );

  // The composer stays editable during a turn so a thought is never lost, but
  // sending is still one-at-a-time: a second concurrent turn would overwrite
  // `streamAbortRef` (orphaning the first stream past Stop) and interleave two
  // writes into the same brainstorm session.
  //
  // Cleared on send, not when the turn ends: `submitMessage` resolves only once
  // the reply has finished, so clearing then left the sent text sitting in the
  // composer and wiped anything typed meanwhile. A send that doesn't go (Shape
  // for a guest, no memory picked yet) puts the text back.
  const sendComposer = useCallback(async () => {
    const text = input.trim();
    if (!text || thinking || chatLoading) return;
    setInput("");
    const sent = await submitMessage(text);
    if (!sent) setInput(text);
  }, [chatLoading, input, submitMessage, thinking]);

  const handleFormSubmit = useCallback(
    (e: FormEvent<HTMLFormElement>) => {
      e.preventDefault();
      void sendComposer();
    },
    [sendComposer],
  );

  const handleTextareaKeyDown = useCallback(
    (e: KeyboardEvent<HTMLTextAreaElement>) => {
      if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        void sendComposer();
      }
    },
    [sendComposer],
  );

  const handleFollowupText = useCallback(
    (text: string) => {
      void submitMessage(text);
    },
    [submitMessage],
  );

  useEffect(() => {
    return subscribeThesisSelection((selection) => {
      if (!selection) return;
      setInput(selection.prompt);
      requestAnimationFrame(() => {
        const el = inputRef.current;
        if (!el) return;
        el.focus();
        const end = el.value.length;
        el.setSelectionRange(end, end);
      });
    });
  }, []);

  const handleMarketChip = useCallback(
    (
      tags: string[],
      displayLabel: string,
      entitySearch: string,
      selections: ChipSelection[],
    ) => {
      if (!Array.isArray(tags) || !tags.length || !configReady) return;
      const picks = selections?.length
        ? selections
        : [
            {
              tags,
              display_label: displayLabel,
              ...(entitySearch ? { search: entitySearch } : {}),
            },
          ];
      void submitMessage(displayLabel || tags.join(" "), {
        marketSelections: picks,
      });
    },
    [configReady, submitMessage],
  );

  const handleForgetMemory = useCallback(
    async (episodeUuid: string) => {
      if (!episodeUuid) return;
      try {
        const { res, data } = await apiJson<{ error?: string }>(
          "/api/memory/forget",
          {
            method: "POST",
            body: JSON.stringify({ episode_uuid: episodeUuid }),
          },
        );
        if (!res.ok) throw new Error(data?.error || "Could not forget.");
        setMessages((prev) => {
          const next: ChatMessageModel[] = [];
          for (let i = 0; i < prev.length; i += 1) {
            const m = prev[i];
            if (m.role === "user" && m.episodeUuid === episodeUuid) {
              const nxt = prev[i + 1];
              if (nxt && nxt.role === "assistant") {
                i += 1; // skip the assistant reply too
              }
              continue;
            }
            next.push(m);
          }
          return next;
        });
        void refreshGraph();
      } catch (err) {
        const message =
          err instanceof Error ? err.message : "Could not forget this message.";
        appendMessage({ role: "assistant", text: message, error: true });
      }
    },
    [appendMessage, refreshGraph],
  );

  /* -------------------- session switcher handlers ------------------------ */

  /* -------------------- auto-send ?q= ----------------------------------- */

  // Guests can brainstorm a linked market without an account.
  useEffect(() => {
    if (!ready || !configReady) return;
    if (!historyLoaded) return;
    const q = searchParams.get("q");
    if (!q) return;
    if (autoSentQueryRef.current === q) return;
    autoSentQueryRef.current = q;
    setInput("");
    // A send that doesn't go (Shape for a guest, no memory picked yet)
    // leaves the text in the composer rather than dropping it.
    void submitMessage(q).then((sent) => {
      if (!sent) setInput(q);
    });
    // remove ?q= from URL so refreshes don't re-send
    const params = new URLSearchParams(searchParams.toString());
    params.delete("q");
    const query = params.toString();
    router.replace(query ? `${basePath}?${query}` : basePath);
  }, [
    basePath,
    configReady,
    historyLoaded,
    ready,
    router,
    searchParams,
    submitMessage,
  ]);

  // `?draft=` ("Take to chat"): into the composer, unsent, so the user adds
  // their question and picks the mode. Taking in another market appends.
  useEffect(() => {
    const draft = searchParams.get("draft");
    if (!draft) {
      takenDraftRef.current = null;
      return;
    }
    // Mode and draft can each replace the URL during the same navigation.
    // Apply the text once, but always clear a draft left by that race.
    if (takenDraftRef.current !== draft) {
      takenDraftRef.current = draft;
      setInput((prev) => appendToComposer(prev, draft));
      requestAnimationFrame(() => inputRef.current?.focus());
    }
    const params = new URLSearchParams(searchParams.toString());
    params.delete("draft");
    const query = params.toString();
    router.replace(query ? `${basePath}?${query}` : basePath);
  }, [basePath, router, searchParams]);

  // A guest's Brainstorm chat is kept in this browser as it grows. Only while
  // Brainstorm is on screen and settled: Shape's empty log, or a turn still
  // streaming, must not overwrite it. It is saved to the chat whose messages
  // are on screen, which a chat opened mid-turn is not yet. A conversation no
  // stored chat owns (a fresh Desk) becomes one, so it is listed and New chat
  // can't wipe it.
  const adoptingGuestChatRef = useRef(false);
  useEffect(() => {
    if (!guest || !historyLoaded || mode !== "brainstorm") return;
    if (messages.some((m) => m.pending || m.streaming)) return;
    const rows = guestChatRows(messages);
    if (!rows.length) return;
    saveDraft(GUEST_CHAT_DRAFT, rows);
    const owner = messagesOwnerRef.current;
    if (owner?.mode === "brainstorm" && isGuestSessionId(owner.sessionId)) {
      void saveGuestChatMessages(owner.sessionId, rows);
      return;
    }
    if (adoptingGuestChatRef.current) return;
    adoptingGuestChatRef.current = true;
    void (async () => {
      try {
        const created = await createGuestChat();
        await saveGuestChatMessages(created.session_id, rows);
        // Another chat opened meanwhile: this one is listed with its turns.
        if (messagesOwnerRef.current !== owner) return;
        messagesOwnerRef.current = {
          mode: "brainstorm",
          sessionId: created.session_id,
        };
        activeSessionIdRef.current = {
          ...activeSessionIdRef.current,
          brainstorm: created.session_id,
        };
        setActiveSessionIdByMode((prev) => ({
          ...prev,
          brainstorm: created.session_id,
        }));
        replaceBrainstormUrlSession(created.session_id);
        // A turn that settled while this was being filed.
        const latest = messagesRef.current;
        if (!latest.some((m) => m.pending || m.streaming)) {
          void saveGuestChatMessages(created.session_id, guestChatRows(latest));
        }
      } catch {
        /* IndexedDB refused: the browser draft above still keeps the chat. */
      } finally {
        adoptingGuestChatRef.current = false;
      }
    })();
  }, [guest, historyLoaded, messages, mode, replaceBrainstormUrlSession]);

  // Signing in files the guest's chat as a saved Brainstorm chat under the
  // memory they land in, so the next turn continues it rather than going to
  // whichever thread was active. With no memory yet, it waits for one. After
  // a Google sign-in's reload this runs once the usual thread has opened, and
  // then replaces it with the carried-over chat.
  const importingGuestChatRef = useRef(false);
  useEffect(() => {
    if (guest || !signedIn || !historyLoaded || !selectedGraphId) return;
    if (importingGuestChatRef.current) return;
    const rows = keptGuestChatRows();
    if (!rows.length) return;
    importingGuestChatRef.current = true;
    const graphId = selectedGraphId;
    void (async () => {
      try {
        const created = await createBrainstormSession(undefined, {
          graphId,
          messages: rows,
        });
        // Failed: keep the browser copy and try again on the next load.
        if (!created) return;
        clearDraft(GUEST_CHAT_DRAFT);
        primeSessionMessages("brainstorm", created.session_id, {
          messages: rows,
        });
        notifyBrainstormSessionsChanged();
        if (selectedGraphIdRef.current !== graphId) return;
        if (currentModeRef.current === "brainstorm") {
          const status = await activateSession("brainstorm", created.session_id);
          if (status !== "stale") replaceBrainstormUrlSession(created.session_id);
        } else {
          // Mid-Shape: it opens when they switch back to Brainstorm.
          persistLastBrainstormSessionId(graphId, created.session_id);
        }
      } finally {
        importingGuestChatRef.current = false;
      }
    })();
  }, [
    activateSession,
    guest,
    historyLoaded,
    replaceBrainstormUrlSession,
    selectedGraphId,
    signedIn,
  ]);

  /* -------------------- voice UI wiring --------------------------------- */

  const {
    voiceState,
    setVoiceState,
    voiceActive,
    registerVoiceHandler,
    onVoiceClick,
  } = voiceUi;
  const voiceStateRef = useRef(voiceState);
  voiceStateRef.current = voiceState;
  const refreshGraphRef = useRef(refreshGraph);
  refreshGraphRef.current = refreshGraph;
  const voiceSessionRef = useRef<VoiceSessionController | null>(null);
  const voiceOrbRef = useRef<VoiceOrbHandle | null>(null);
  const voiceHadSessionRef = useRef(false);
  const modeRef = useRef(mode);
  modeRef.current = mode;
  const voiceEnabled = config?.voice_enabled !== false;

  const transcriptOpsRef = useRef({
    appendMessage,
    updateMessage,
    removeMessage,
    scrollToEnd,
  });
  transcriptOpsRef.current = {
    appendMessage,
    updateMessage,
    removeMessage,
    scrollToEnd,
  };

  const transcriptsRef = useRef(
    createVoiceTranscriptBridge({
      appendMessage: (partial) => {
        const sourceMode =
          partial.sourceMode ||
          (modeRef.current === "shape"
            ? "shape"
            : modeRef.current === "brainstorm"
              ? "brainstorm"
              : null);
        const msg = transcriptOpsRef.current.appendMessage({
          role: partial.role,
          text: partial.text,
          pending: partial.pending,
          sourceMode,
        });
        return {
          id: msg.id,
          role: partial.role,
          text: msg.text,
          pending: msg.pending,
          sourceMode: msg.sourceMode,
        };
      },
      updateMessage: (id, updates) =>
        transcriptOpsRef.current.updateMessage(id, updates),
      removeMessage: (id) => transcriptOpsRef.current.removeMessage(id),
      scrollToEnd: () => transcriptOpsRef.current.scrollToEnd(),
      getSourceMode: () =>
        modeRef.current === "shape"
          ? "shape"
          : modeRef.current === "brainstorm"
            ? "brainstorm"
            : null,
    }),
  );

  const ensureVoiceChatSession = useCallback(async (): Promise<
    string | null
  > => {
    // Voice Shape, like text Shape, has no stored session to attach to.
    if (modeRef.current === "shape") return null;
    const sessionMode: DeskChatMode = "brainstorm";
    const existing = activeSessionIdRef.current[sessionMode];
    if (existing) return existing;
    const graphId = String(selectedGraphIdRef.current || "").trim();
    if (!graphId) return null;
    try {
      const { list, activeId } = await loadSessionsForMode(sessionMode);
      const chosen = activeId || list[0]?.session_id || null;
      if (chosen) {
        activeSessionIdRef.current = {
          ...activeSessionIdRef.current,
          [sessionMode]: chosen,
        };
        setActiveSessionIdByMode((prev) => ({
          ...prev,
          [sessionMode]: chosen,
        }));
        return chosen;
      }
      const { res, data } = await apiJson<{ session_id?: string }>(
        brainstormSessionsEndpoint(selectedGraphIdRef.current),
        {
          method: "POST",
          body: JSON.stringify({
            title: "Voice session",
            graph_id: selectedGraphIdRef.current || undefined,
          }),
        },
      );
      const created = res.ok
        ? String(data?.session_id || "").trim() || null
        : null;
      if (created) {
        activeSessionIdRef.current = {
          ...activeSessionIdRef.current,
          [sessionMode]: created,
        };
        setActiveSessionIdByMode((prev) => ({
          ...prev,
          [sessionMode]: created,
        }));
      }
      return created;
    } catch {
      return null;
    }
  }, [loadSessionsForMode]);

  const reconcileVoiceSession = useCallback(async () => {
    // Nothing stored to reconcile with: the live voice bubbles are the session.
    if (modeRef.current === "shape") return;
    // Guests keep voice turns only in the live overlay (and local guest chat).
    if (guest) return;
    const sessionMode: DeskChatMode = "brainstorm";
    let sessionId = activeSessionIdRef.current[sessionMode];
    if (!sessionId) {
      sessionId = await ensureVoiceChatSession();
    }
    if (!sessionId) return;
    try {
      const { res, data } = await apiJson<SessionMessagesResponse>(
        sessionMessagesEndpoint(sessionId),
      );
      if (!res.ok || !Array.isArray(data?.messages)) return;
      const hydrated = sessionRowsToMessages(data.messages, sessionMode);
      if (!hydrated.length) return;
      setMessages((prev) => {
        // Prefer durable rows when they catch up to (or surpass) the live
        // voice overlay, so ui_payload surfaces appear without a full reset.
        if (hydrated.length >= prev.length) return hydrated;
        return prev;
      });
    } catch {
      // Soft-fail: live bubbles remain until the next successful hydrate.
    }
  }, [ensureVoiceChatSession, guest]);

  useEffect(() => {
    const session = createVoiceSession();
    voiceSessionRef.current = session;
    let levelRaf = 0;
    let pendingLevel = 0;
    // A voice turn's chips or market list can arrive before its reply bubble.
    let pendingTurnUi: { userText: string; data: Record<string, unknown> } | null =
      null;
    const sameUtterance = (a: string, b: string) => {
      const x = a.trim().replace(/\s+/g, " ").toLowerCase();
      const y = b.trim().replace(/\s+/g, " ").toLowerCase();
      return !x || !y || x === y || x.includes(y) || y.includes(x);
    };
    const applyTurnUi = () => {
      const turn = pendingTurnUi;
      if (!turn) return;
      setMessages((prev) => {
        const last = prev.length - 1;
        if (last < 1 || prev[last].role !== "assistant") return prev;
        let askedAt = last - 1;
        while (askedAt >= 0 && prev[askedAt].role !== "user") askedAt -= 1;
        if (askedAt < 0 || !sameUtterance(prev[askedAt].text, turn.userText)) {
          return prev;
        }
        pendingTurnUi = null;
        const next = prev.slice();
        next[last] = {
          ...next[last],
          data: { ...(next[last].data || {}), ...turn.data } as ChatMessageData,
        };
        return next;
      });
    };

    const unsubState = session.on("state", (state: VoiceSessionState) => {
      const prev = voiceStateRef.current;
      setVoiceState(state);
      const bridge = transcriptsRef.current;
      if (state === "speaking") {
        bridge.onBotStartedSpeaking();
      } else if (state === "listening" && prev === "speaking") {
        // Only schedule bot commit when leaving speaking → listening.
        bridge.onListening();
        void reconcileVoiceSession();
      }
      if (state === "connected" || state === "listening") {
        voiceHadSessionRef.current = true;
        setVoiceBanner(null);
      }
      if (state === "disconnected") {
        voiceOrbRef.current?.setMicLevel(0);
        bridge.commitAll();
        void reconcileVoiceSession().finally(() => {
          bridge.reset();
        });
        if (voiceHadSessionRef.current && prev !== "connecting") {
          setVoiceBanner("Voice session ended.");
          voiceHadSessionRef.current = false;
        }
      }
    });
    const unsubLevel = session.on("localAudioLevel", (level) => {
      // Drive the canvas orb imperatively — avoid re-rendering ChatApp ~60fps.
      pendingLevel = level;
      if (levelRaf) return;
      levelRaf = requestAnimationFrame(() => {
        levelRaf = 0;
        voiceOrbRef.current?.setMicLevel(pendingLevel);
      });
    });
    const unsubRemote = session.on("remoteAudioLevel", (level) => {
      voiceOrbRef.current?.setBotLevel(level);
    });
    const unsubUserTx = session.on("userTranscript", (data) => {
      transcriptsRef.current.handleUserTranscript(data);
    });
    const unsubBotTx = session.on("botTranscript", (data) => {
      transcriptsRef.current.handleBotTranscript(data);
    });
    const unsubUserStart = session.on("userStartedSpeaking", () => {
      transcriptsRef.current.onUserStartedSpeaking();
    });
    const unsubUserStop = session.on("userStoppedSpeaking", () => {
      transcriptsRef.current.onUserStoppedSpeaking();
    });
    const unsubBotStop = session.on("botStoppedSpeaking", () => {
      transcriptsRef.current.onBotStoppedSpeaking();
      applyTurnUi();
      void reconcileVoiceSession();
    });
    const unsubTurnUi = session.on("turnUi", (turn) => {
      pendingTurnUi = turn;
      applyTurnUi();
    });
    const unsubError = session.on("error", (msg) => {
      setVoiceBanner(msg || "Voice connection error.");
      voiceHadSessionRef.current = false;
    });
    const unsubMemory = session.on("memorySaved", (saved) => {
      const needle = saved.userText.trim().replace(/\s+/g, " ").toLowerCase();
      setMessages((prev) => {
        const matches = (text: string) => {
          const bubble = text.trim().replace(/\s+/g, " ").toLowerCase();
          if (!needle) return true;
          return (
            bubble === needle ||
            bubble.includes(needle) ||
            needle.includes(bubble)
          );
        };
        let index = -1;
        for (let i = prev.length - 1; i >= 0; i -= 1) {
          const message = prev[i];
          if (message.role !== "user" || message.episodeUuid) continue;
          if (matches(message.text)) {
            index = i;
            break;
          }
        }
        if (index < 0) {
          for (let i = prev.length - 1; i >= 0; i -= 1) {
            if (prev[i].role === "user" && !prev[i].episodeUuid) {
              index = i;
              break;
            }
          }
        }
        if (index < 0) return prev;
        const next = prev.slice();
        next[index] = {
          ...next[index],
          episodeUuid: saved.episodeUuid,
          memoryText: saved.memoryText,
        };
        return next;
      });
      void refreshGraphRef.current();
    });

    return () => {
      if (levelRaf) cancelAnimationFrame(levelRaf);
      unsubState();
      unsubLevel();
      unsubRemote();
      unsubUserTx();
      unsubBotTx();
      unsubUserStart();
      unsubUserStop();
      unsubBotStop();
      unsubError();
      unsubMemory();
      unsubTurnUi();
      session.destroy();
      voiceSessionRef.current = null;
    };
  }, [reconcileVoiceSession, setVoiceState]);

  const voiceGateRef = useRef({
    configReady,
    voiceEnabled,
    authEnabled: Boolean(config?.auth?.enabled),
    guest,
    guestVoice: Boolean(config?.guest?.voice_enabled),
    mode,
    getToken,
    openTrial,
  });
  voiceGateRef.current = {
    configReady,
    voiceEnabled,
    authEnabled: Boolean(config?.auth?.enabled),
    guest,
    guestVoice: Boolean(config?.guest?.voice_enabled),
    mode,
    getToken,
    openTrial,
  };

  useEffect(() => {
    const handler = () => {
      const session = voiceSessionRef.current;
      if (!session) return;
      const gate = voiceGateRef.current;

      if (isVoiceSessionActive(voiceStateRef.current)) {
        transcriptsRef.current.commitAll();
        void session.disconnect().then(() => {
          transcriptsRef.current.reset();
        });
        return;
      }
      if (!gate.configReady || !gate.voiceEnabled) {
        setVoiceBanner(
          gate.voiceEnabled
            ? "Voice is unavailable until the API is ready."
            : "Voice is disabled on this deployment.",
        );
        return;
      }

      // Shape needs a signed-in memory graph, same as text Shape.
      if (gate.guest && gate.mode === "shape") {
        gate.openTrial("Log in to continue with shape mode.");
        return;
      }
      if (gate.guest && !gate.guestVoice) {
        gate.openTrial("Sign in to use voice.");
        return;
      }

      const token = gate.getToken();
      if (gate.authEnabled && !token && !gate.guest) {
        setVoiceBanner("Sign in to use voice.");
        return;
      }

      const graphId = selectedGraphIdRef.current;
      if (!gate.guest && !graphId) {
        setVoiceBanner("Select or create a memory to use voice.");
        setGraphMenuOpen(true);
        return;
      }

      // Same composer mode as text chat plus the activated library graph id.
      const voiceMode = modeRef.current;

      setVoiceBanner(null);
      voiceHadSessionRef.current = false;
      transcriptsRef.current.reset();
      if (token) {
        void fetch("/api/voice/clear", {
          method: "POST",
          headers: { Authorization: `Bearer ${token}` },
        }).catch(() => {});
      }
      setVoiceState("connecting");
      void (async () => {
        // Align frontend session id with the active Brainstorm/Shape thread
        // the voice backend will persist into (ensure_active_session).
        const conversationId = gate.guest ? null : await ensureVoiceChatSession();
        try {
          await session.connect({
            mode: voiceMode,
            token: token || undefined,
            graphId: gate.guest ? undefined : graphId,
            conversationId,
          });
        } catch (err: unknown) {
          const message =
            err instanceof Error
              ? err.message
              : "Couldn't connect to voice. Is FastAPI running on :5000?";
          const denied =
            /NotAllowed|PermissionDenied/i.test(
              err instanceof Error ? err.name : "",
            ) || /permission/i.test(message);
          setVoiceState("disconnected");
          setVoiceBanner(
            denied
              ? "Microphone permission denied. Allow mic access and try again."
              : message,
          );
        }
      })();
    };
    registerVoiceHandler(handler);
    return () => registerVoiceHandler(null);
  }, [
    ensureVoiceChatSession,
    registerVoiceHandler,
    setVoiceState,
  ]);

  useEffect(() => {
    if (!voiceBanner) return;
    const t = window.setTimeout(() => setVoiceBanner(null), 6000);
    return () => window.clearTimeout(t);
  }, [voiceBanner]);

  useEffect(() => {
    if (!voiceActive) return;
    scrollToEnd();
  }, [voiceActive, scrollToEnd]);

  /* -------------------- menus / outside click --------------------------- */

  useLayoutEffect(() => {
    if (!graphMenuOpen) {
      setGraphMenuPos(null);
      return;
    }

    const place = () => {
      const btn = graphMenuRef.current?.querySelector(
        ".mode-select__btn",
      ) as HTMLElement | null;
      if (!btn) return;
      const r = btn.getBoundingClientRect();
      const width = Math.round(r.width);
      setGraphMenuPos({
        left: Math.max(8, Math.min(r.left, window.innerWidth - width - 8)),
        top: Math.min(r.bottom + 6, window.innerHeight - 16),
        width,
      });
    };

    place();
    window.addEventListener("resize", place);
    window.addEventListener("scroll", place, true);
    return () => {
      window.removeEventListener("resize", place);
      window.removeEventListener("scroll", place, true);
    };
  }, [graphMenuOpen]);

  useEffect(() => {
    function onDocClick(event: MouseEvent) {
      const target = event.target as Node;
      if (
        graphMenuOpen &&
        !graphMenuRef.current?.contains(target) &&
        !graphMenuPanelRef.current?.contains(target)
      ) {
        setGraphMenuOpen(false);
      }
    }
    function onKey(event: globalThis.KeyboardEvent) {
      if (event.key === "Escape") {
        setGraphMenuOpen(false);
        setShowGraphCreate(false);
      }
    }
    document.addEventListener("click", onDocClick);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("click", onDocClick);
      document.removeEventListener("keydown", onKey);
    };
  }, [graphMenuOpen]);

  /* -------------------- textarea auto-grow ------------------------------ */

  const autoGrow = useCallback(() => {
    const el = inputRef.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${Math.min(el.scrollHeight, 140)}px`;
  }, []);

  useEffect(() => {
    autoGrow();
  }, [input, autoGrow]);

  useEffect(() => {
    const main = chatMainRef.current;
    const wrap = composerWrapRef.current;
    if (!main || !wrap) return;

    let reserved = 0;
    const updateScrollReserve = () => {
      const bottomInset = parseFloat(getComputedStyle(wrap).paddingBottom) || 0;
      const height = Math.ceil(wrap.getBoundingClientRect().height - bottomInset);
      main.style.setProperty("--composer-scroll-reserve", `${height}px`);
      // The dock grew (quick prompts opened, a long draft): move the chat up
      // by as much, so what was just above the dock stays in view instead of
      // sliding under it. Shrinking moves it back down.
      const log = logRef.current;
      if (reserved && log && height !== reserved) {
        log.scrollTo({ top: log.scrollTop + (height - reserved), behavior: "instant" });
      }
      reserved = height;
    };
    const observer = new ResizeObserver(updateScrollReserve);
    observer.observe(wrap);
    updateScrollReserve();
    return () => {
      observer.disconnect();
      main.style.removeProperty("--composer-scroll-reserve");
    };
  }, []);

  /* -------------------- render ------------------------------------------ */

  const activeModeConfig = modeConfig(mode);
  const graphReady = Boolean(selectedGraphId) || guest;
  const placeholder = !configReady
    ? "Configure .env to start"
    : !selectedGraphId && !guest
      ? "Select or create a memory to start"
      : activeModeConfig.placeholder;
  // A guest has no memories to load; Brainstorm runs without one.
  const disabled = !configReady || (!guest && !graphsLoaded);
  const composerDisabled = disabled;
  const hasMessages = messages.length > 0;
  // Voice leaves the centered new-chat hero. The composer docks at the bottom
  // and transcripts land in the thread, instead of the orb covering the copy.
  const showWelcome =
    !welcomeLockedOff &&
    !voiceActive &&
    !hasMessages &&
    !chatLoading &&
    !sessionLoadError;
  const handleConsideredNodesSelect = useCallback(
    (messageId: string, nodes: ConsideredNode[]) => {
      const message = messages.find((m) => m.id === messageId);
      const edges = Array.isArray(message?.data?.considered_edges)
        ? message.data.considered_edges.filter((edge) =>
            String(edge?.id || "").trim(),
          )
        : [];
      setSelectedConsideredMessageId(messageId);
      const prevFilter = loadConsideredFilter();
      publishConsideredFilter({
        mode: "brainstorm",
        sessionId: prevFilter.sessionId,
        nodeNames: prevFilter.nodeNames,
        edgeIds: prevFilter.edgeIds,
        consideredNodes: nodes,
        consideredEdges: edges,
      });
    },
    [messages],
  );

  const handleConsideredNodesClear = useCallback(() => {
    setSelectedConsideredMessageId(null);
  }, []);

  const prevModeForMarketRef = useRef(mode);
  useEffect(() => {
    if (!marketPanel || onMarketOpen) return;
    const leftBrainstorm =
      prevModeForMarketRef.current === "brainstorm" && mode !== "brainstorm";
    prevModeForMarketRef.current = mode;
    if (leftBrainstorm) {
      setDetailMarket(null);
      marketPanel.setOpen(false);
      return;
    }
    marketPanel.setOpen(mode === "brainstorm" && Boolean(detailMarket));
  }, [detailMarket, marketPanel, mode, onMarketOpen]);

  const callbacks = useMemo(
    () => ({
      onMarketChip: handleMarketChip,
      onFollowupText: handleFollowupText,
      onForgetMemory: handleForgetMemory,
      onMarketOpen: (market: MarketCard) => {
        if (onMarketOpen) onMarketOpen(market);
        else setDetailMarket(market);
      },
      onConsideredNodesSelect: handleConsideredNodesSelect,
      onConsideredNodesClear: handleConsideredNodesClear,
    }),
    [
      handleConsideredNodesClear,
      handleConsideredNodesSelect,
      handleFollowupText,
      handleForgetMemory,
      handleMarketChip,
      onMarketOpen,
    ],
  );

  const dockMarketDetail =
    Boolean(marketPanel) &&
    mode === "brainstorm" &&
    !onMarketOpen &&
    Boolean(detailMarket);
  const marketDetail = !onMarketOpen ? (
    <MarketDetailModal
      market={detailMarket}
      variant={dockMarketDetail ? "docked" : "viewport"}
      onClose={() => setDetailMarket(null)}
      onBrainstorm={(market, url) => {
        setDetailMarket(null);
        const prompt = marketBrainstormPrompt(market, url);
        if (mode !== "brainstorm") {
          setMode("brainstorm", { activateRecentBrainstorm: true });
        }
        setInput((prev) => appendToComposer(prev, prompt));
        requestAnimationFrame(() => inputRef.current?.focus());
      }}
      onTakeToChat={(market, url) => {
        setDetailMarket(null);
        setInput((prev) =>
          appendToComposer(prev, marketChatDraft(market, url)),
        );
        requestAnimationFrame(() => inputRef.current?.focus());
      }}
    />
  ) : null;

  return (
    <>
      {dockMarketDetail && marketPanel?.host
        ? createPortal(marketDetail, marketPanel.host)
        : dockMarketDetail
          ? null
          : marketDetail}

      <div
        ref={chatMainRef}
        className={`chat-main${showWelcome ? " chat-main--welcome" : ""}${
          voiceActive ? " chat-main--voice" : ""
        }`}
      >
        <div className="chat-main__conversation">
            <div className="session-graph-toolbar">
              <div
                className="mode-select mode-select--graph"
                ref={graphMenuRef}
              >
                <button
                  type="button"
                  className="mode-select__btn mode-select__btn--graph"
                  aria-haspopup="listbox"
                  aria-expanded={graphMenuOpen}
                  // A turn in flight belongs to this memory's thread.
                  disabled={disabled || thinking}
                  onClick={(e) => {
                    e.stopPropagation();
                    setGraphMenuOpen((v) => !v);
                  }}
                >
                  <Network
                    className="mode-select__graph-glyph"
                    size={14}
                    strokeWidth={2}
                    aria-hidden="true"
                  />
                  <span className="mode-select__label mode-select__label--graph">
                    {/* A guest has no memories to load; the picker opens on
                    an empty list whose Create memory offers the trial. */}
                    {!graphsLoaded && !guest
                      ? "Loading memories…"
                      : selectedGraph?.name ||
                        (selectedGraphId ? "Memory" : "Choose memory")}
                  </span>
                  <svg
                    className={`mode-select__caret mode-select__caret--graph${
                      graphMenuOpen ? " is-open" : ""
                    }`}
                    viewBox="0 0 24 24"
                    width="12"
                    height="12"
                    fill="none"
                    stroke="currentColor"
                    strokeWidth="2.2"
                    strokeLinecap="round"
                    strokeLinejoin="round"
                    aria-hidden="true"
                  >
                    <polyline points="6 9 12 15 18 9" />
                  </svg>
                </button>
                {graphMenuOpen && graphMenuPos
                  ? createPortal(
                      <div
                        ref={graphMenuPanelRef}
                        className="mode-select__menu mode-select__menu--portal mode-select__menu--graph"
                        role="listbox"
                        aria-label="Memory"
                        style={{
                          left: graphMenuPos.left,
                          top: graphMenuPos.top,
                          width: graphMenuPos.width,
                          minWidth: graphMenuPos.width,
                          maxWidth: graphMenuPos.width,
                        }}
                        onClick={(e) => e.stopPropagation()}
                      >
                        <div className="mode-select__graph-scroll">
                          {memoryGraphs.length ? (
                            <>
                              <div className="mode-select__graph-group">
                                <div className="mode-select__section-label">
                                  Memory
                                </div>
                                {memoryGraphs.map((graph) => {
                                  const selected =
                                    graph.graph_id === selectedGraphId;
                                  return (
                                    <button
                                      key={graph.graph_id}
                                      type="button"
                                      className={`mode-select__graph-item${
                                        selected
                                          ? " mode-select__graph-item--selected"
                                          : ""
                                      }`}
                                      role="option"
                                      aria-selected={selected}
                                      onClick={() => {
                                        void selectGraph(graph.graph_id);
                                        setGraphMenuOpen(false);
                                      }}
                                    >
                                      <span className="mode-select__graph-item-name">
                                        {graphDisplayName(graph)}
                                      </span>
                                    </button>
                                  );
                                })}
                              </div>
                            </>
                          ) : (
                            <p className="mode-select__empty">
                              No memories yet.
                            </p>
                          )}
                        </div>

                        {canCreateGraph ? (
                          <button
                            type="button"
                            className="mode-select__graph-create"
                            onClick={() => {
                              setShowGraphCreate(true);
                              setGraphMenuOpen(false);
                            }}
                          >
                            <Plus
                              size={13}
                              strokeWidth={2.25}
                              aria-hidden="true"
                            />
                            Create memory
                          </button>
                        ) : null}
                      </div>,
                      document.body,
                    )
                  : null}
              </div>
            </div>

          <main
            className="log"
            id="log"
            aria-live="polite"
            ref={(el) => {
              logRef.current = el;
            }}
          >
            {chatLoading && !hasMessages ? (
              <div className="log__loading" role="status" aria-live="polite">
                <span className="log__spinner" aria-hidden="true" />
                <span className="log__loading-label">Loading chat…</span>
              </div>
            ) : sessionLoadError && !hasMessages ? (
              <div className="log__load-error" role="alert">
                <p>Couldn&apos;t load this chat.</p>
                <button
                  type="button"
                  className="log__retry"
                  onClick={() => {
                    const failed = sessionLoadError;
                    void activateSession(failed.mode, failed.sessionId);
                  }}
                >
                  Try again
                </button>
              </div>
            ) : showWelcome && ready ? (
              mode === "brainstorm" ? (
                <div className="log__welcome">
                  <p className="log__welcome-kicker">Your AI Quant Engineer</p>
                  <h1>Stress-test a thesis.</h1>
                  <p>
                  Bring a market belief. Brainstorm pressure-tests it against what you already know and the tools you trust.
                  </p>
                </div>
              ) : (
                <div className="log__welcome">
                  <p className="log__welcome-kicker">Share a belief.</p>
                  <h1>Build your Second Brain</h1>
                  <p>
                    Bring your reasoning and perspective. Conduence converts
                    it into a brain that runs when you sleep.
                  </p>
                </div>
              )
            ) : !hasMessages && ready ? (
              <div className="log__empty">
                Start a conversation to see your chat here.
              </div>
            ) : null}
            {messages.map((message) => (
              <ChatMessage
                key={message.id}
                message={message}
                callbacks={callbacks}
                consideredNodesSelected={
                  selectedConsideredMessageId === message.id
                }
                hideConsideredNodes={mode === "brainstorm"}
              />
            ))}
          </main>

          <VoiceOrb ref={voiceOrbRef} state={voiceState} />

          <div className="composer-wrap" ref={composerWrapRef}>
            {voiceBanner ? (
              <div className="voice-ended" role="status">
                <div className="voice-ended__main">
                  <span className="voice-ended__text">
                    <span className="voice-ended__title">{voiceBanner}</span>
                  </span>
                </div>
                <div className="voice-ended__actions">
                  <button
                    type="button"
                    className="voice-ended__close"
                    aria-label="Dismiss"
                    onClick={() => setVoiceBanner(null)}
                  >
                    <svg
                      viewBox="0 0 24 24"
                      width="16"
                      height="16"
                      fill="none"
                      stroke="currentColor"
                      strokeWidth="2.3"
                      strokeLinecap="round"
                      strokeLinejoin="round"
                    >
                      <line x1="18" y1="6" x2="6" y2="18" />
                      <line x1="6" y1="6" x2="18" y2="18" />
                    </svg>
                  </button>
                </div>
              </div>
            ) : null}

            {guest && guestBudget && mode === "brainstorm" && !voiceActive ? (
              <div className="guest-budget" role="status">
                <span>{guestBudgetLabel(guestBudget)}</span>
                {guestBudget.exhausted ? (
                  <button
                    type="button"
                    className="guest-budget__action"
                    onClick={() =>
                      openTrial("You've used your free CP. Sign in to keep going.")
                    }
                  >
                    Sign in to keep going
                  </button>
                ) : null}
              </div>
            ) : null}

            {!showWelcome && !voiceActive && hasMessages ? (
              <ComposerQuickPrompts
                mode={mode}
                disabled={composerDisabled}
                onPromptSelect={(prompt) => {
                  setInput(prompt);
                  requestAnimationFrame(() => inputRef.current?.focus());
                }}
              />
            ) : null}

            <div className="composer-shell">
              <form
                className={`composer composer--cradle${
                  input.trim().length ? " composer--has-text" : ""
                }${composerDisabled ? " pointer-events-none opacity-60" : ""}`}
                onSubmit={(event) => {
                  if (composerDisabled) {
                    event.preventDefault();
                    return;
                  }
                  handleFormSubmit(event);
                }}
                data-disabled={composerDisabled ? "true" : "false"}
              >
                {/* Not disabled while `thinking`: a brainstorm turn can run for
                tens of seconds and locking the composer meant losing the
                thought you had while reading. Send is what gates, not typing. */}
                <textarea
                  id="input"
                  className="composer__input"
                  placeholder={placeholder}
                  rows={1}
                  disabled={composerDisabled}
                  value={input}
                  onChange={(e) => setInput(e.target.value)}
                  onKeyDown={handleTextareaKeyDown}
                  ref={(el) => {
                    inputRef.current = el;
                  }}
                />
                <div className="composer__bar">
                  <div
                    className="composer-mode-toggle"
                    role="radiogroup"
                    aria-label="Composer mode"
                    data-tour="composer-mode-toggle"
                    onKeyDown={(e) => {
                      if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
                      if (!configReady || thinking) return;
                      e.preventDefault();
                      const order: DeskChatMode[] = ["shape", "brainstorm"];
                      const index = order.indexOf(mode);
                      const step = e.key === "ArrowRight" ? 1 : -1;
                      const next = order[(index + step + order.length) % order.length];
                      setMode(next, {
                        activateRecentBrainstorm: next === "brainstorm",
                      });
                      setGraphMenuOpen(false);
                      const group = e.currentTarget;
                      requestAnimationFrame(() => {
                        group
                          .querySelector<HTMLButtonElement>(`[data-mode="${next}"]`)
                          ?.focus();
                      });
                    }}
                  >
                    {(["shape", "brainstorm"] as const).map((value) => {
                      const selected = mode === value;
                      return (
                        <button
                          key={value}
                          type="button"
                          role="radio"
                          aria-checked={selected}
                          tabIndex={selected ? 0 : -1}
                          data-mode={value}
                          className={`composer-mode-toggle__opt${
                            selected ? " is-active" : ""
                          }`}
                          // A turn in flight belongs to this mode's thread;
                          // switching mid-answer would strand it.
                          disabled={!configReady || thinking}
                          onClick={(e) => {
                            e.stopPropagation();
                            if (selected) return;
                            setMode(value, {
                              activateRecentBrainstorm: value === "brainstorm",
                            });
                            setGraphMenuOpen(false);
                            requestAnimationFrame(() => {
                              inputRef.current?.focus();
                            });
                          }}
                        >
                          {DESK_MODES[value].label}
                        </button>
                      );
                    })}
                  </div>
                  <div className="composer__actions">
                    <button
                      type="button"
                      className={`orb-btn${
                        voiceState === "connecting" ||
                        voiceState === "disconnecting"
                          ? " orb-btn--connecting"
                          : voiceActive
                            ? " orb-btn--connected"
                            : ""
                      }`}
                      disabled={
                        composerDisabled ||
                        !configReady ||
                        !graphReady ||
                        !voiceEnabled ||
                        voiceState === "connecting" ||
                        voiceState === "disconnecting"
                      }
                      aria-label={
                        voiceActive
                          ? "Disconnect voice agent"
                          : "Connect voice agent"
                      }
                      title={
                        voiceEnabled
                          ? "Voice agent"
                          : "Voice disabled on this deployment"
                      }
                      onClick={(e) => {
                        e.preventDefault();
                        onVoiceClick?.();
                      }}
                    >
                      <svg
                        className="orb-icon orb-icon--wave"
                        viewBox="0 0 24 24"
                        width="18"
                        height="18"
                        fill="none"
                        stroke="currentColor"
                        strokeWidth="2"
                        strokeLinecap="round"
                        strokeLinejoin="round"
                        aria-hidden="true"
                      >
                        <path d="M12 3a3 3 0 0 0-3 3v5a3 3 0 0 0 6 0V6a3 3 0 0 0-3-3Z" />
                        <path d="M19 10v1a7 7 0 0 1-14 0v-1" />
                        <line x1="12" y1="18" x2="12" y2="21" />
                      </svg>
                      <svg
                        className="orb-icon orb-icon--close"
                        viewBox="0 0 24 24"
                        width="15"
                        height="15"
                        fill="none"
                        stroke="currentColor"
                        strokeWidth="2.4"
                        strokeLinecap="round"
                        strokeLinejoin="round"
                        aria-hidden="true"
                      >
                        <line x1="6" y1="6" x2="18" y2="18" />
                        <line x1="18" y1="6" x2="6" y2="18" />
                      </svg>
                    </button>
                    {streamActive ? (
                      <button
                        type="button"
                        className="sq-btn sq-btn--stop"
                        aria-label="Stop generating"
                        title="Stop generating"
                        onClick={stopStreaming}
                      >
                        <svg
                          viewBox="0 0 24 24"
                          width="14"
                          height="14"
                          fill="currentColor"
                          aria-hidden="true"
                        >
                          <rect x="6" y="6" width="12" height="12" rx="2" />
                        </svg>
                      </button>
                    ) : (
                      <button
                        type="submit"
                        className="sq-btn sq-btn--send"
                        disabled={
                          composerDisabled ||
                          thinking ||
                          chatLoading ||
                          !input.trim()
                        }
                        aria-label="Send"
                      >
                        <svg
                          viewBox="0 0 24 24"
                          width="16"
                          height="16"
                          fill="none"
                          stroke="currentColor"
                          strokeWidth="2.4"
                          strokeLinecap="round"
                          strokeLinejoin="round"
                          aria-hidden="true"
                        >
                          <path d="M12 19V5" />
                          <path d="M5 12l7-7 7 7" />
                        </svg>
                      </button>
                    )}
                  </div>
                </div>
              </form>
            </div>
            {showWelcome ? (
              <ThesisLibrary
                mode={mode}
                onPromptSelect={(prompt) => {
                  setInput(prompt);
                  requestAnimationFrame(() => inputRef.current?.focus());
                }}
              />
            ) : null}
          </div>
        </div>
      </div>

      {showGraphCreate && canCreateGraph ? (
        <div
          className="fixed inset-0 z-[80] flex items-center justify-center bg-black/70 p-4 backdrop-blur-sm"
          role="dialog"
          aria-modal="true"
          aria-label="Create memory"
        >
          <div className="flex w-full max-w-[442px] flex-col overflow-hidden rounded-2xl border border-border bg-[var(--bg)] shadow-2xl">
            <header className="flex shrink-0 items-center justify-between gap-3 border-b border-border px-4 py-3">
              <div className="min-w-0">
                <h2 className="truncate text-sm font-semibold tracking-tight">
                  Create memory
                </h2>
              </div>
              <Button
                type="button"
                variant="ghost"
                size="icon"
                aria-label="Close create memory"
                onClick={() => setShowGraphCreate(false)}
                className="size-9 shrink-0"
              >
                <X className="size-4" />
              </Button>
            </header>
            <div className="px-4 py-4">
              <GraphCreatePanel
                embedded
                onCancel={() => setShowGraphCreate(false)}
                onCreated={(graph) => {
                  setLibraryGraphs((prev) => {
                    const cached = peekCatalogGraphs()?.graphs;
                    const base = cached?.length ? cached : prev;
                    const merged = [
                      graph,
                      ...base.filter((g) => g.graph_id !== graph.graph_id),
                    ];
                    void writeCatalogGraphs({
                      graphs: merged,
                      activeGraphId: graph.graph_id,
                    });
                    return merged;
                  });
                  void selectGraph(graph.graph_id);
                  setShowGraphCreate(false);
                }}
              />
            </div>
          </div>
        </div>
      ) : null}
    </>
  );
}

export default ChatApp;
