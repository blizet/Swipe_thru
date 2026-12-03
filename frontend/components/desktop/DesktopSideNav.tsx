"use client";

import Link from "next/link";
import { useRouter, usePathname, useSearchParams } from "next/navigation";
import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
} from "react";
import {
  Activity,
  Bot,
  ChevronDown,
  ChevronsUpDown,
  Compass,
  CreditCard,
  Library,
  Loader2,
  MoreHorizontal,
  PanelLeftClose,
  PanelLeftOpen,
  Pencil,
  Plus,
  Settings,
  Sparkles,
  SquarePen,
  Trash2,
  Zap,
} from "lucide-react";
import { apiJson, fetchAgents } from "@/lib/api";
import { loadAgentAccess } from "@/lib/agents/agentAccess";
import {
  peekAgentsList,
  readAgentsList,
  setAgentsCacheScope,
  subscribeAgentsCache,
  writeAgentsList,
} from "@/lib/agents/agentsCache";
import type { Agent } from "@/lib/types";
import { useAuth } from "@/lib/auth";
import type { SessionSummary } from "@/components/chat/SessionSwitcher";
import {
  BRAINSTORM_SESSIONS_PAGE,
  deleteBrainstormSession,
  listBrainstormSessions,
  notifyBrainstormSessionsChanged,
  openBrainstormSession,
  peekBrainstormSessions,
  peekOpeningBrainstormSessions,
  renameBrainstormSession,
  setBrainstormSessionsScope,
  subscribeBrainstormSessionsChanged,
} from "@/lib/chat/brainstormSessions";
import {
  createGuestChat,
  deleteGuestChat,
  getGuestChat,
  isGuestSessionId,
  listGuestChats,
  peekGuestChats,
  renameGuestChat,
  subscribeGuestChats,
} from "@/lib/chat/guestChats";
import {
  prefetchSessionMessages,
  primeSessionMessages,
  setSessionMessagesCacheScope,
} from "@/lib/chat/sessionMessagesCache";
import { subscribeActiveGraphId } from "@/lib/chat/activeGraph";
import {
  loadDeskChatMode,
  subscribeDeskChatMode,
  type DeskChatMode,
} from "@/lib/chat/deskSessionMode";
import {
  finishNewChatTransition,
  readNewChatTransition,
  readServerNewChatTransition,
  setNewChatTransition,
  subscribeNewChatTransition,
} from "@/lib/chat/newChatTransition";
import { cn } from "@/lib/utils";
import { avatarUrlForId, avatarUrlForUser } from "@/lib/avatars";
import { useTour } from "@/components/onboarding/TourProvider";
import { SidebarBalance } from "@/components/desktop/SidebarBalance";

export type AppSidebarActive =
  | "chat"
  | "agents"
  | "library"
  | "triggers"
  | "settings";

type AppSidebarProps = {
  active: AppSidebarActive;
};

const DESK_OPEN_KEY = "conduence_sidebar_desk_open_v1";
const AGENTS_OPEN_KEY = "conduence_sidebar_agents_open_v1";
const COLLAPSED_KEY = "conduence_sidebar_collapsed_v1";
/** Inline quick-access list under Agents (mirrors Desk chats). */
const MAX_AGENTS_IN_NAV = 6;

/** Collapse override is scoped so a toggle on Desk does not stick on Agents. */
type CollapseScope = "agents" | "app";

function collapseScopeOf(active: AppSidebarActive): CollapseScope {
  return active === "agents" ? "agents" : "app";
}

function autoCollapsed(_scope: CollapseScope): boolean {
  // Keep the full sidebar open so Agents can show + New agent and the list.
  return false;
}

/* The collapse override lives in localStorage rather than component state so it
 * survives remounts, and is read through useSyncExternalStore so the server
 * snapshot (null → route default) hydrates without a mismatch. `storage` only
 * fires cross-tab, hence the local listener set. */
const collapseListeners = new Set<() => void>();

function subscribeCollapse(listener: () => void) {
  collapseListeners.add(listener);
  window.addEventListener("storage", listener);
  return () => {
    collapseListeners.delete(listener);
    window.removeEventListener("storage", listener);
  };
}

function subscribeSettingsViewport(listener: () => void) {
  const media = window.matchMedia("(max-width: 767px)");
  media.addEventListener("change", listener);
  return () => media.removeEventListener("change", listener);
}

function readSettingsViewport() {
  return window.matchMedia("(max-width: 767px)").matches;
}

function readCollapseOverride(): string | null {
  try {
    return window.localStorage.getItem(COLLAPSED_KEY);
  } catch {
    return null;
  }
}

function writeCollapseOverride(scope: CollapseScope, collapsed: boolean) {
  try {
    window.localStorage.setItem(
      COLLAPSED_KEY,
      JSON.stringify({ scope, collapsed }),
    );
  } catch {
    /* ignore */
  }
  for (const listener of collapseListeners) listener();
}

function toMs(value?: number | string): number {
  if (value == null || value === "") return 0;
  if (typeof value === "number") return value < 1e12 ? value * 1000 : value;
  const ms = Date.parse(String(value));
  return Number.isFinite(ms) ? ms : 0;
}

function NavLink({
  href,
  active,
  icon: Icon,
  children,
  tourId,
  onClick,
}: {
  href: string;
  active: boolean;
  icon: React.ComponentType<{ className?: string; "aria-hidden"?: boolean }>;
  children: React.ReactNode;
  tourId?: string;
  onClick?: (event: React.MouseEvent<HTMLAnchorElement>) => void;
}) {
  return (
    <Link
      href={href}
      onClick={onClick}
      aria-current={active ? "page" : undefined}
      data-tour={tourId}
      className={cn(
        "flex h-9 shrink-0 items-center gap-2.5 rounded-md px-2 text-[15px] font-medium tracking-[-0.01em] transition-colors",
        active
          ? "text-[var(--ink-heading)]"
          : "text-[var(--ink-heading)] hover:bg-black/[0.04] hover:text-[var(--ink-heading)]",
      )}
    >
      <Icon className="size-[17px] shrink-0 opacity-90" aria-hidden={true} />
      {children}
    </Link>
  );
}

const RAIL_ITEM_CLASS =
  "flex size-9 shrink-0 items-center justify-center rounded-lg transition-colors";

/** Outlined disc so New chat reads as the action, not another row. */
function CreateMark() {
  return (
    <span
      className="flex size-[18px] shrink-0 items-center justify-center rounded-full border border-[var(--ink-heading)] bg-white text-[var(--ink-heading)]"
      aria-hidden="true"
    >
      <Plus className="size-3" strokeWidth={2.6} />
    </span>
  );
}

function RailLink({
  href,
  active,
  icon: Icon,
  label,
  tourId,
  onClick,
}: {
  href: string;
  active: boolean;
  icon: React.ComponentType<{ className?: string; "aria-hidden"?: boolean }>;
  label: string;
  tourId?: string;
  onClick?: (event: React.MouseEvent<HTMLAnchorElement>) => void;
}) {
  return (
    <Link
      href={href}
      onClick={onClick}
      title={label}
      aria-label={label}
      aria-current={active ? "page" : undefined}
      data-tour={tourId}
      className={cn(
        RAIL_ITEM_CLASS,
        active
          ? "bg-black/10 text-[var(--ink-heading)]"
          : "text-[var(--ink-heading)] hover:bg-black/5 hover:text-[var(--ink-heading)]",
      )}
    >
      <Icon className="size-[18px]" aria-hidden={true} />
    </Link>
  );
}

export function AppSidebar({ active }: AppSidebarProps) {
  const router = useRouter();
  const pathname = usePathname();
  const searchParams = useSearchParams();
  const {
    ready,
    enabled,
    signedIn,
    session,
    displayName,
    email,
    openTrial,
  } = useAuth();
  const tour = useTour();
  const cacheScope = session?.user?.id || "anon";
  const userId = session?.user?.id || "";
  const [storedAvatarUrl, setStoredAvatarUrl] = useState<string | null>(null);
  const avatarUrl = storedAvatarUrl || avatarUrlForUser(userId || email);

  useEffect(() => {
    if (!enabled || !signedIn || !userId) {
      setStoredAvatarUrl(null);
      return;
    }
    let cancelled = false;
    setStoredAvatarUrl(null);
    void (async () => {
      try {
        const { res, data } = await apiJson<{ avatar_id?: number }>("/api/profile");
        if (cancelled || !res.ok || !data) return;
        const url = avatarUrlForId(data.avatar_id);
        if (url) setStoredAvatarUrl(url);
      } catch {
        /* keep the local face until the profile row answers */
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [enabled, signedIn, userId]);

  /* ---------------------------------------------------------- collapse -- */
  const collapseScope = collapseScopeOf(active);
  const storedCollapse = useSyncExternalStore(
    subscribeCollapse,
    readCollapseOverride,
    () => null,
  );
  const narrowSettingsViewport = useSyncExternalStore(
    subscribeSettingsViewport,
    readSettingsViewport,
    () => false,
  );

  // The route default wins whenever you cross into a different scope, so /agents
  // keeps collapsing even after you expanded it once. A manual toggle only
  // sticks while you stay inside the scope you made it in.
  const collapsed = useMemo(() => {
    if (active === "settings" && narrowSettingsViewport) return true;
    if (storedCollapse) {
      try {
        const stored = JSON.parse(storedCollapse) as {
          scope?: string;
          collapsed?: boolean;
        };
        if (
          stored?.scope === collapseScope &&
          typeof stored.collapsed === "boolean"
        ) {
          return stored.collapsed;
        }
      } catch {
        /* ignore */
      }
    }
    return autoCollapsed(collapseScope);
  }, [active, storedCollapse, collapseScope, narrowSettingsViewport]);

  const toggleCollapsed = useCallback(() => {
    writeCollapseOverride(collapseScope, !collapsed);
  }, [collapseScope, collapsed]);

  /* ------------------------------------------------------------- desk -- */
  const [deskOpen, setDeskOpen] = useState(true);

  useEffect(() => {
    try {
      const raw = window.localStorage.getItem(DESK_OPEN_KEY);
      if (raw != null) setDeskOpen(raw === "1");
    } catch {
      /* ignore */
    }
  }, []);

  const toggleDeskOpen = useCallback(() => {
    setDeskOpen((prev) => {
      const next = !prev;
      try {
        window.localStorage.setItem(DESK_OPEN_KEY, next ? "1" : "0");
      } catch {
        /* ignore */
      }
      return next;
    });
  }, []);

  /* ------------------------------------------------------------- agents -- */
  const [agents, setAgents] = useState<Agent[]>([]);
  const [agentsLoading, setAgentsLoading] = useState(true);
  const [agentsOpen, setAgentsOpen] = useState(true);

  useEffect(() => {
    try {
      const raw = window.localStorage.getItem(AGENTS_OPEN_KEY);
      if (raw != null) setAgentsOpen(raw === "1");
    } catch {
      /* ignore */
    }
  }, []);

  const toggleAgentsOpen = useCallback(() => {
    setAgentsOpen((prev) => {
      const next = !prev;
      try {
        window.localStorage.setItem(AGENTS_OPEN_KEY, next ? "1" : "0");
      } catch {
        /* ignore */
      }
      return next;
    });
  }, []);

  const reloadAgents = useCallback(async () => {
    setAgentsCacheScope(cacheScope);
    if (!userId || (await loadAgentAccess(userId)) !== "approved") {
      setAgents([]);
      setAgentsLoading(false);
      return;
    }
    const warm = peekAgentsList();
    if (warm) {
      setAgents(warm);
      setAgentsLoading(false);
    } else {
      const cached = await readAgentsList();
      if (cached) {
        setAgents(cached);
        setAgentsLoading(false);
      }
    }
    try {
      const rows = await fetchAgents();
      setAgents(rows);
      void writeAgentsList(rows);
    } catch {
      /* keep whatever cached/warm data is already painted */
    } finally {
      setAgentsLoading(false);
    }
  }, [cacheScope, userId]);

  useEffect(() => {
    if (!ready) return;
    if (!signedIn) {
      setAgents([]);
      setAgentsLoading(false);
      return;
    }
    void reloadAgents();
  }, [ready, signedIn, reloadAgents]);

  useEffect(() => {
    return subscribeAgentsCache(() => {
      const next = peekAgentsList();
      if (next) setAgents(next);
    });
  }, []);

  const recentAgents = useMemo(
    () =>
      [...agents]
        .sort((a, b) => toMs(b.updated_at) - toMs(a.updated_at))
        .slice(0, MAX_AGENTS_IN_NAV),
    [agents],
  );

  const currentAgentId =
    active === "agents" && pathname?.startsWith("/agents/")
      ? decodeURIComponent(pathname.slice("/agents/".length).split("/")[0] || "")
      : null;

  /* --------------------------------------------------- brainstorm chats -- */
  const [sessions, setSessions] = useState<SessionSummary[]>([]);
  const [serverActiveSessionId, setServerActiveSessionId] = useState<
    string | null
  >(null);
  /** The full list hasn't arrived yet (first load, or a memory switch). */
  const [sessionsLoading, setSessionsLoading] = useState(true);
  const [sessionsFailed, setSessionsFailed] = useState(false);
  const [sessionsBusy, setSessionsBusy] = useState(false);
  const newChatTransition = useSyncExternalStore(
    subscribeNewChatTransition,
    readNewChatTransition,
    readServerNewChatTransition,
  );
  const [editingSessionId, setEditingSessionId] = useState<string | null>(null);
  const [editTitle, setEditTitle] = useState("");
  const [menuSessionId, setMenuSessionId] = useState<string | null>(null);
  const chatsListRef = useRef<HTMLDivElement | null>(null);
  /** Only the newest listing may paint; a memory switch can race an older one. */
  const sessionsRequestRef = useRef(0);
  /**
   * How many chats the list under Desk asks for: one page, and one more per
   * "Show more". Every refresh asks for that many from the newest, so a chat
   * that moves up after a turn is neither shown twice nor skipped.
   */
  const sessionLimitRef = useRef(BRAINSTORM_SESSIONS_PAGE);
  const [sessionLimit, setSessionLimit] = useState(BRAINSTORM_SESSIONS_PAGE);
  const [hasMoreSessions, setHasMoreSessions] = useState(false);
  const [loadingMoreSessions, setLoadingMoreSessions] = useState(false);

  useEffect(() => {
    setBrainstormSessionsScope(cacheScope);
    setSessionMessagesCacheScope(cacheScope);
  }, [cacheScope]);

  const refreshSessions = useCallback(async () => {
    const request = ++sessionsRequestRef.current;
    const { sessions: list, activeSessionId, hasMore, ok } =
      await listBrainstormSessions(undefined, { limit: sessionLimitRef.current });
    if (request !== sessionsRequestRef.current) return;
    setSessionsLoading(false);
    // A failed refresh keeps the chats already listed rather than wiping them.
    setSessionsFailed(!ok);
    if (!ok) return;
    // A list read before New chat's row was stored would drop that chat.
    const opening = peekOpeningBrainstormSessions().filter(
      (row) => !list.some((s) => s.session_id === row.session_id),
    );
    setSessions([...opening, ...list]);
    setHasMoreSessions(hasMore);
    setServerActiveSessionId(activeSessionId);
  }, []);

  /** Paint the last list seen for this memory, then fetch the real one. */
  const reloadSessions = useCallback(() => {
    // A memory switch or sign-in starts from one page again.
    sessionLimitRef.current = BRAINSTORM_SESSIONS_PAGE;
    setSessionLimit(BRAINSTORM_SESSIONS_PAGE);
    setBrainstormSessionsScope(cacheScope);
    setSessions(peekBrainstormSessions() || []);
    setSessionsFailed(false);
    setSessionsLoading(true);
    void refreshSessions();
  }, [cacheScope, refreshSessions]);

  useEffect(() => {
    if (!ready) return;
    if (signedIn) {
      reloadSessions();
      return;
    }
    // Signed-out chats live in IndexedDB. "No chats yet" stays up until that
    // read returns; a non-empty list replaces it.
    let cancelled = false;
    setSessionsFailed(false);
    const warm = peekGuestChats();
    setSessions(warm || []);
    setSessionsLoading(!warm);
    void listGuestChats().then(() => {
      if (cancelled) return;
      // A chat created while this read was in flight is already in memory.
      setSessions(peekGuestChats() || []);
      setSessionsLoading(false);
    });
    return () => {
      cancelled = true;
    };
  }, [ready, signedIn, reloadSessions]);

  useEffect(() => {
    if (!signedIn) {
      return subscribeGuestChats(() => {
        const next = peekGuestChats();
        if (next) setSessions(next);
      });
    }
    return subscribeBrainstormSessionsChanged(() => void refreshSessions());
  }, [signedIn, refreshSessions]);

  // A different memory has different chats: show its list, not the old one.
  // Guests have no account memories, so their local list stays put.
  useEffect(() => {
    if (!signedIn) return;
    return subscribeActiveGraphId(() => reloadSessions());
  }, [signedIn, reloadSessions]);

  useEffect(() => {
    if (!menuSessionId) return;
    function onDocClick(e: MouseEvent) {
      if (
        chatsListRef.current &&
        !chatsListRef.current.contains(e.target as Node)
      ) {
        setMenuSessionId(null);
      }
    }
    function onKey(e: KeyboardEvent) {
      if (e.key === "Escape") {
        setMenuSessionId(null);
        setEditingSessionId(null);
      }
    }
    document.addEventListener("mousedown", onDocClick);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onDocClick);
      document.removeEventListener("keydown", onKey);
    };
  }, [menuSessionId]);

  const [deskMode, setDeskMode] = useState<DeskChatMode>(() =>
    loadDeskChatMode(),
  );
  useEffect(() => subscribeDeskChatMode(setDeskMode), []);

  const urlSessionId =
    pathname === "/desk" ? searchParams.get("session") : null;
  // Only highlight a Brainstorm chat while Desk is in Brainstorm mode (or
  // the URL already points at a session, which also implies Brainstorm).
  const activeSessionId =
    pathname === "/desk" && (deskMode === "brainstorm" || urlSessionId)
      ? urlSessionId || serverActiveSessionId
      : null;

  const sortedSessions = useMemo(
    () => [...sessions].sort((a, b) => toMs(b.updated_at) - toMs(a.updated_at)),
    [sessions],
  );
  // Signed in, the server sent exactly the pages asked for. A guest's chats
  // are all in this browser already, so their pages are cut here.
  const recentSessions = useMemo(
    () => (signedIn ? sortedSessions : sortedSessions.slice(0, sessionLimit)),
    [signedIn, sortedSessions, sessionLimit],
  );
  const canShowMoreSessions = signedIn
    ? hasMoreSessions
    : sortedSessions.length > sessionLimit;

  const showMoreSessions = useCallback(async () => {
    const next = sessionLimitRef.current + BRAINSTORM_SESSIONS_PAGE;
    sessionLimitRef.current = next;
    setSessionLimit(next);
    if (!signedIn) return;
    setLoadingMoreSessions(true);
    try {
      await refreshSessions();
    } finally {
      setLoadingMoreSessions(false);
    }
  }, [refreshSessions, signedIn]);

  const goToSession = useCallback(
    (sessionId: string | null) => {
      router.push(
        sessionId ? `/desk?session=${encodeURIComponent(sessionId)}` : "/desk",
      );
    },
    [router],
  );

  const sessionsRef = useRef(sessions);
  sessionsRef.current = sessions;
  const lastOpenedSessionIdRef = useRef<string | null>(null);

  // Drop an unused empty "New chat" once the user opens a different chat.
  // Only an explicit `?session=` counts as opening one: a detour through
  // Shape (no session in the URL) comes back to the same empty chat, so it
  // is not abandoned.
  useEffect(() => {
    const next = urlSessionId;
    if (!next) return;
    const prev = lastOpenedSessionIdRef.current;
    lastOpenedSessionIdRef.current = next;
    if (!prev || prev === next) return;
    const abandoned = sessionsRef.current.find((s) => s.session_id === prev);
    if (!abandoned || Number(abandoned.message_count || 0) > 0) return;
    void (async () => {
      if (isGuestSessionId(prev)) {
        const row = await getGuestChat(prev);
        if (!row || Number(row.message_count || 0) > 0) return;
        const ok = await deleteGuestChat(prev);
        if (!ok) return;
        setSessions((list) => list.filter((s) => s.session_id !== prev));
        setServerActiveSessionId((current) =>
          current === prev ? next : current,
        );
        return;
      }
      // The list above can lag a first message by a request; ask the server
      // before deleting a chat that may no longer be empty.
      const fresh = await listBrainstormSessions();
      const row = fresh.sessions.find((s) => s.session_id === prev);
      if (!fresh.ok || !row || Number(row.message_count || 0) > 0) return;
      const ok = await deleteBrainstormSession(prev);
      if (!ok) return;
      setSessions((list) => list.filter((s) => s.session_id !== prev));
      setServerActiveSessionId((current) =>
        current === prev ? next : current,
      );
      notifyBrainstormSessionsChanged();
    })();
  }, [urlSessionId]);

  const activeEmptySession = useMemo(() => {
    if (!activeSessionId) return null;
    const current = sessions.find((s) => s.session_id === activeSessionId);
    if (!current || Number(current.message_count || 0) > 0) return null;
    return current;
  }, [activeSessionId, sessions]);

  const handleNewChat = useCallback(async () => {
    if (sessionsBusy || newChatTransition) return;
    // Already sitting on an empty new chat — don't create a second blank one.
    if (activeEmptySession) return;
    // An empty chat left elsewhere is reused rather than minting another
    // blank one.
    const unused = sessions.find((s) => Number(s.message_count || 0) === 0);
    if (unused) {
      setNewChatTransition({ phase: "opening", sessionId: unused.session_id });
      goToSession(unused.session_id);
      return;
    }
    if (!signedIn) {
      const creatingTransition = { phase: "creating" } as const;
      setNewChatTransition(creatingTransition);
      setSessionsBusy(true);
      try {
        const created = await createGuestChat();
        if (readNewChatTransition() !== creatingTransition) return;
        setNewChatTransition({
          phase: "opening",
          sessionId: created.session_id,
        });
        primeSessionMessages("brainstorm", created.session_id, {
          messages: [],
        });
        setSessions((prev) => [
          created,
          ...prev.filter((s) => s.session_id !== created.session_id),
        ]);
        setServerActiveSessionId(created.session_id);
        goToSession(created.session_id);
      } catch {
        if (readNewChatTransition() !== creatingTransition) return;
        setNewChatTransition(null);
      } finally {
        setSessionsBusy(false);
      }
      return;
    }
    // The chat opens now; its row is stored behind the click. A send waits
    // for that (see ChatApp), so the first turn can't land anywhere else.
    const opened = openBrainstormSession();
    if (!opened) {
      goToSession(null);
      return;
    }
    const { session: created, stored } = opened;
    setNewChatTransition({ phase: "opening", sessionId: created.session_id });
    // Nothing to fetch for a chat that is new and empty.
    primeSessionMessages("brainstorm", created.session_id, { messages: [] });
    setSessions((prev) => [
      created,
      ...prev.filter((s) => s.session_id !== created.session_id),
    ]);
    setServerActiveSessionId(created.session_id);
    goToSession(created.session_id);
    void stored.then((row) => {
      if (row) {
        setSessions((prev) =>
          prev.map((s) => (s.session_id === row.session_id ? row : s)),
        );
      } else {
        // Refused: take it back out. ChatApp moves off it on the notify.
        setSessions((prev) =>
          prev.filter((s) => s.session_id !== created.session_id),
        );
        setServerActiveSessionId((current) =>
          current === created.session_id ? null : current,
        );
        finishNewChatTransition(created.session_id);
      }
      notifyBrainstormSessionsChanged();
    });
  }, [
    sessionsBusy,
    newChatTransition,
    activeEmptySession,
    sessions,
    goToSession,
    signedIn,
  ]);

  const commitRenameChat = useCallback(
    async (sessionId: string, nextTitle: string) => {
      const title = nextTitle.trim();
      setEditingSessionId(null);
      if (!title) return;
      const current = sessions.find((s) => s.session_id === sessionId);
      if (current && title === (current.title || "").trim()) return;
      const updated = isGuestSessionId(sessionId)
        ? await renameGuestChat(sessionId, title)
        : await renameBrainstormSession(sessionId, title);
      if (!updated) return;
      setSessions((prev) =>
        prev.map((s) => (s.session_id === updated.session_id ? updated : s)),
      );
      notifyBrainstormSessionsChanged();
    },
    [sessions],
  );

  const handleDeleteChat = useCallback(
    async (sessionId: string) => {
      if (sessionsBusy) return;
      setMenuSessionId(null);
      setSessionsBusy(true);
      try {
        const ok = isGuestSessionId(sessionId)
          ? await deleteGuestChat(sessionId)
          : await deleteBrainstormSession(sessionId);
        if (!ok) return;
        const remaining = sessions.filter((s) => s.session_id !== sessionId);
        setSessions(remaining);
        if (serverActiveSessionId === sessionId) {
          setServerActiveSessionId(remaining[0]?.session_id || null);
        }
        notifyBrainstormSessionsChanged();
        if (activeSessionId === sessionId) {
          goToSession(remaining[0]?.session_id || null);
        }
      } finally {
        setSessionsBusy(false);
      }
    },
    [
      sessionsBusy,
      sessions,
      serverActiveSessionId,
      activeSessionId,
      goToSession,
    ],
  );

  /* ----------------------------------------------------------- account -- */
  const [accountOpen, setAccountOpen] = useState(false);
  const accountRef = useRef<HTMLDivElement | null>(null);
  const firstName = useMemo(() => {
    const meta = (session?.user?.user_metadata || {}) as Record<string, unknown>;
    const fromMeta = String(meta.first_name || meta.given_name || "").trim();
    if (fromMeta) return fromMeta;
    return displayName.trim().split(/\s+/)[0] || "";
  }, [session, displayName]);

  useEffect(() => {
    if (!accountOpen) return;
    function onDocClick(e: MouseEvent) {
      if (accountRef.current && !accountRef.current.contains(e.target as Node)) {
        setAccountOpen(false);
      }
    }
    function onKey(e: KeyboardEvent) {
      if (e.key === "Escape") setAccountOpen(false);
    }
    document.addEventListener("mousedown", onDocClick);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onDocClick);
      document.removeEventListener("keydown", onKey);
    };
  }, [accountOpen]);

  const accountButton =
    enabled && session ? (
      <button
        type="button"
        data-tour="nav-account"
        onClick={() => setAccountOpen((v) => !v)}
        aria-haspopup="true"
        aria-expanded={accountOpen}
        title={email || displayName || "Account"}
        aria-label="Account"
        className="flex size-9 shrink-0 items-center justify-center rounded-lg transition-colors hover:bg-black/5"
      >
        <span className="account-menu__avatar" aria-hidden="true">
          {/* eslint-disable-next-line @next/next/no-img-element */}
          <img src={avatarUrl} alt="" className="account-menu__avatar-img" />
        </span>
      </button>
    ) : null;

  const railSidebar = (
      <nav
        className="group/rail flex h-full w-14 shrink-0 flex-col items-center gap-1 bg-[var(--sidebar)] px-2 pt-4 pb-2"
        aria-label="Primary"
      >
        {/* Logo by default; expand control takes this slot on rail hover. */}
        <div className="relative size-9 shrink-0">
          <Link
            href="/desk"
            aria-label="Conduence home"
            title="Conduence"
            className={cn(
              RAIL_ITEM_CLASS,
              "w-full transition-opacity duration-150",
              "group-hover/rail:pointer-events-none group-hover/rail:opacity-0",
              active === "settings" &&
                "max-md:group-hover/rail:pointer-events-auto max-md:group-hover/rail:opacity-100",
            )}
          >
            {/* eslint-disable-next-line @next/next/no-img-element */}
            <img
              src="/images/brand_logo.png"
              alt=""
              className="size-[18.7px] rounded-full object-contain invert"
              aria-hidden="true"
            />
          </Link>
          <button
            type="button"
            onClick={toggleCollapsed}
            title="Expand sidebar"
            aria-label="Expand sidebar"
            className={cn(
              RAIL_ITEM_CLASS,
              "absolute inset-0 text-foreground hover:bg-black/5",
              "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-black/20",
              "transition-opacity duration-150",
              "pointer-events-none opacity-0 group-hover/rail:pointer-events-auto group-hover/rail:opacity-100",
              "focus-visible:pointer-events-auto focus-visible:opacity-100",
              active === "settings" && "max-md:hidden",
            )}
          >
            <PanelLeftOpen className="size-[18px]" aria-hidden="true" />
          </button>
        </div>
        <RailLink
          href="/desk?mode=shape"
          active={active === "chat"}
          icon={SquarePen}
          label="Desk"
          tourId="nav-desk"
        />

        <span className="my-1 h-px w-6 bg-black/10" aria-hidden="true" />

        <RailLink
          href="/triggers"
          active={active === "triggers"}
          icon={Zap}
          label="Triggers"
          tourId="nav-triggers"
        />
        <RailLink
          href="/agents"
          active={active === "agents"}
          icon={Bot}
          label="Agents"
          tourId="nav-agents"
        />
        <RailLink
          href="/library"
          active={active === "library"}
          icon={Library}
          label="Library"
          tourId="nav-library"
        />

        <span className="min-h-0 flex-1" aria-hidden="true" />

        {accountButton ? (
          <div ref={accountRef} className="relative shrink-0">
            {accountOpen ? (
              <div className="app-sidebar-account__dropdown app-sidebar-account__dropdown--rail">
                <Link
                  href="/settings/billing"
                  className="account-menu__item"
                  onClick={() => setAccountOpen(false)}
                >
                  <CreditCard className="account-menu__item-icon" aria-hidden="true" />
                  Billing
                </Link>
                <Link
                  href="/settings/usage"
                  className="account-menu__item"
                  onClick={() => setAccountOpen(false)}
                >
                  <Activity className="account-menu__item-icon" aria-hidden="true" />
                  Usage
                </Link>
                <Link
                  href="/settings"
                  className="account-menu__item"
                  onClick={() => setAccountOpen(false)}
                >
                  <Settings className="account-menu__item-icon" aria-hidden="true" />
                  Settings
                </Link>
                <button
                  type="button"
                  className="account-menu__item"
                  onClick={() => {
                    setAccountOpen(false);
                    tour.start();
                  }}
                >
                  <Compass className="account-menu__item-icon" aria-hidden="true" />
                  Take the tour
                </button>
              </div>
            ) : null}
            {accountButton}
          </div>
        ) : enabled ? (
          <button
            type="button"
            onClick={() => openTrial()}
            title="Sign in (up to $100 for new accounts)"
            aria-label="Sign in (up to $100 for new accounts)"
            className="flex size-9 shrink-0 items-center justify-center rounded-none border-[2px] border-solid border-[#0B0B0C] bg-[#48A8D0] text-[#0B0B0C] shadow-none transition-colors hover:bg-[#3A96BC]"
          >
            <Sparkles className="size-4" aria-hidden="true" />
          </button>
        ) : null}
      </nav>
  );

  const fullSidebar = (
    <nav
      className="flex h-full w-64 shrink-0 flex-col bg-[var(--sidebar)]"
      aria-label="Primary"
    >
      <div className="flex shrink-0 items-center justify-between gap-2 px-2.5 pt-3 pb-1">
        <Link
          href="/desk"
          className="flex min-w-0 flex-1 items-center gap-2 rounded-md"
          aria-label="Conduence home"
        >
          {/* eslint-disable-next-line @next/next/no-img-element */}
          <img
            src="/images/brand_logo.png"
            alt=""
            className="size-[18.7px] shrink-0 rounded-full object-contain invert"
            aria-hidden="true"
          />
          {/* eslint-disable-next-line @next/next/no-img-element */}
          <img
            src="/images/conduence-wordmark.png"
            alt=""
            className="h-[11.9px] min-w-0 flex-1 object-contain object-left"
            aria-hidden="true"
          />
        </Link>
        <button
          type="button"
          onClick={toggleCollapsed}
          title="Collapse sidebar"
          aria-label="Collapse sidebar"
          className="flex size-8 shrink-0 items-center justify-center rounded-md text-[var(--ink-heading)] transition-colors hover:bg-black/[0.06] hover:text-[var(--ink-heading)]"
        >
          <PanelLeftClose className="size-[18px]" aria-hidden="true" />
        </button>
      </div>

      <div className="app-sidebar__scroll min-h-0 flex-1 overflow-y-auto px-2.5">
        <div className="flex flex-col gap-3 pb-3">
          {/* Desk */}
          <div className="flex flex-col gap-0.5">
            <div className="flex items-center gap-0.5">
              <Link
                href="/desk"
                aria-current={active === "chat" ? "page" : undefined}
                data-tour="nav-desk"
                className={cn(
                  "flex h-9 min-w-0 flex-1 items-center gap-2.5 rounded-md px-2 text-[15px] font-medium tracking-[-0.01em] transition-colors",
                  active === "chat"
                    ? "text-[var(--ink-heading)]"
                    : "text-[var(--ink-heading)] hover:bg-black/[0.04] hover:text-[var(--ink-heading)]",
                )}
              >
                <SquarePen className="size-[17px] shrink-0 opacity-90" aria-hidden="true" />
                <span className="min-w-0 flex-1 truncate">Desk</span>
              </Link>
              <button
                type="button"
                onClick={toggleDeskOpen}
                aria-label={deskOpen ? "Collapse desk chats" : "Expand desk chats"}
                aria-expanded={deskOpen}
                className="flex size-8 shrink-0 items-center justify-center rounded-md text-[var(--ink-heading)] transition-colors hover:bg-black/[0.06] hover:text-[var(--ink-heading)]"
              >
                <ChevronDown
                  className={cn(
                    "size-[15px] transition-transform duration-150",
                    !deskOpen && "-rotate-90",
                  )}
                  aria-hidden="true"
                />
              </button>
            </div>

            {deskOpen ? (
              <div
                ref={chatsListRef}
                className="ml-3 flex flex-col gap-px border-l border-black/[0.08] py-0.5 pl-2.5"
              >
                {recentSessions.map((sessionRow) => {
                  const isActive = activeSessionId === sessionRow.session_id;
                  const label = sessionRow.title?.trim() || "Untitled";
                  const isEditing = editingSessionId === sessionRow.session_id;
                  const menuOpen = menuSessionId === sessionRow.session_id;
                  return (
                    <div
                      key={sessionRow.session_id}
                      className={cn(
                        "group relative flex min-w-0 items-center rounded-md transition-colors",
                        isActive
                          ? "bg-black/[0.08]"
                          : "hover:bg-black/[0.04]",
                      )}
                    >
                      {isEditing ? (
                        <input
                          autoFocus
                          value={editTitle}
                          disabled={sessionsBusy}
                          aria-label="Rename chat"
                          className="m-0.5 min-w-0 flex-1 rounded-md border border-black/20 bg-white px-2 py-1 text-[14.5px] leading-snug text-[var(--ink-heading)] outline-none focus:border-black/40"
                          onChange={(e) => setEditTitle(e.target.value)}
                          onKeyDown={(e) => {
                            if (e.key === "Enter") {
                              e.preventDefault();
                              void commitRenameChat(
                                sessionRow.session_id,
                                editTitle,
                              );
                            } else if (e.key === "Escape") {
                              e.preventDefault();
                              setEditingSessionId(null);
                            }
                          }}
                          onBlur={() => setEditingSessionId(null)}
                        />
                      ) : (
                        <>
                          <Link
                            href={`/desk?session=${encodeURIComponent(sessionRow.session_id)}`}
                            onClick={() => setNewChatTransition(null)}
                            aria-current={isActive ? "page" : undefined}
                            title={label}
                            // Hover/focus usually precedes the click by enough
                            // to have the transcript ready when it lands.
                            onMouseEnter={() => {
                              if (isGuestSessionId(sessionRow.session_id)) return;
                              prefetchSessionMessages(
                                "brainstorm",
                                sessionRow.session_id,
                              );
                            }}
                            onFocus={() => {
                              if (isGuestSessionId(sessionRow.session_id)) return;
                              prefetchSessionMessages(
                                "brainstorm",
                                sessionRow.session_id,
                              );
                            }}
                            className={cn(
                              "min-w-0 flex-1 truncate px-2 py-1.5 text-[14.5px] leading-snug transition-colors",
                              isActive
                                ? "font-medium text-[var(--ink-heading)]"
                                : "text-[var(--ink-heading)] group-hover:text-[var(--ink-heading)]",
                            )}
                          >
                            {label}
                          </Link>
                          <div className="relative shrink-0 pr-0.5">
                            <button
                              type="button"
                              aria-label="Chat actions"
                              aria-expanded={menuOpen}
                              disabled={sessionsBusy}
                              title="Chat actions"
                              onClick={(e) => {
                                e.preventDefault();
                                e.stopPropagation();
                                setMenuSessionId((id) =>
                                  id === sessionRow.session_id
                                    ? null
                                    : sessionRow.session_id,
                                );
                              }}
                              className={cn(
                                "flex size-7 items-center justify-center rounded-md text-[var(--ink-heading)] transition-opacity hover:bg-black/[0.08] hover:text-[var(--ink-heading)] disabled:opacity-50",
                                menuOpen
                                  ? "opacity-100"
                                  : "opacity-0 group-hover:opacity-100 focus-visible:opacity-100",
                              )}
                            >
                              <MoreHorizontal
                                className="size-3.5"
                                aria-hidden="true"
                              />
                            </button>
                            {menuOpen ? (
                              <div
                                className="absolute top-[calc(100%+2px)] right-0 z-40 flex min-w-[124px] flex-col gap-0.5 rounded-[10px] border border-black/10 bg-white p-1 shadow-[0_12px_28px_rgba(0,0,0,0.16)]"
                                onClick={(e) => e.stopPropagation()}
                              >
                                <button
                                  type="button"
                                  className="flex w-full items-center gap-2 rounded-md px-2 py-1.5 text-left text-[12.5px] text-[var(--ink-body)] transition-colors hover:bg-black/[0.06] hover:text-[var(--ink-heading)]"
                                  onClick={() => {
                                    setEditingSessionId(sessionRow.session_id);
                                    setEditTitle(sessionRow.title || "");
                                    setMenuSessionId(null);
                                  }}
                                >
                                  <Pencil
                                    className="size-3"
                                    aria-hidden="true"
                                  />
                                  Rename
                                </button>
                                <button
                                  type="button"
                                  className="flex w-full items-center gap-2 rounded-md px-2 py-1.5 text-left text-[12.5px] text-[var(--ink-body)] transition-colors hover:bg-black/[0.06] hover:text-destructive"
                                  onClick={() =>
                                    void handleDeleteChat(sessionRow.session_id)
                                  }
                                >
                                  <Trash2
                                    className="size-3"
                                    aria-hidden="true"
                                  />
                                  Delete
                                </button>
                              </div>
                            ) : null}
                          </div>
                        </>
                      )}
                    </div>
                  );
                })}
                {canShowMoreSessions && !sessionsLoading ? (
                  <button
                    type="button"
                    onClick={() => void showMoreSessions()}
                    disabled={loadingMoreSessions}
                    aria-busy={loadingMoreSessions}
                    className="flex items-center gap-2 rounded-md px-2 py-1.5 text-left text-[13.5px] text-[var(--ink-muted)] transition-colors hover:bg-black/[0.04] hover:text-[var(--ink-heading)] disabled:opacity-60"
                  >
                    {loadingMoreSessions ? (
                      <Loader2 className="size-3.5 shrink-0 animate-spin" aria-hidden="true" />
                    ) : (
                      <ChevronDown className="size-3.5 shrink-0" aria-hidden="true" />
                    )}
                    {loadingMoreSessions ? "Loading…" : "Show more"}
                  </button>
                ) : null}
                {sessionsLoading ? (
                  ready && !signedIn && !recentSessions.length ? (
                    <p className="px-2 py-1.5 text-[13.5px] text-[var(--ink-muted)]">
                      No chats yet.
                    </p>
                  ) : (
                    <div
                      role="status"
                      aria-live="polite"
                      className="flex items-center gap-2 px-2 py-1.5 text-[13.5px] text-[var(--ink-muted)]"
                    >
                      <Loader2
                        className="size-3.5 shrink-0 animate-spin"
                        aria-hidden="true"
                      />
                      {recentSessions.length ? "Syncing chats…" : "Loading chats…"}
                    </div>
                  )
                ) : sessionsFailed && !recentSessions.length ? (
                  <button
                    type="button"
                    onClick={() => reloadSessions()}
                    className="rounded-md px-2 py-1.5 text-left text-[13.5px] text-[var(--ink-muted)] transition-colors hover:bg-black/[0.04] hover:text-[var(--ink-heading)]"
                  >
                    Couldn&apos;t load chats. Retry
                  </button>
                ) : !recentSessions.length ? (
                  <p className="px-2 py-1.5 text-[13.5px] text-[var(--ink-muted)]">
                    No chats yet.
                  </p>
                ) : null}
                <button
                  type="button"
                  onClick={() => void handleNewChat()}
                  onMouseEnter={() => router.prefetch("/desk")}
                  onFocus={() => router.prefetch("/desk")}
                  aria-busy={Boolean(newChatTransition)}
                  disabled={
                    sessionsBusy ||
                    Boolean(newChatTransition) ||
                    !ready ||
                    Boolean(activeEmptySession)
                  }
                  title={
                    activeEmptySession
                      ? "You are already on a new chat"
                      : "New chat"
                  }
                  className="flex items-center gap-2 rounded-md bg-transparent px-2 py-1.5 text-left text-[14.5px] text-[var(--ink-heading)] transition-colors hover:bg-black/[0.04] disabled:opacity-50"
                >
                  {newChatTransition ? (
                    <Loader2 className="size-[18px] shrink-0 animate-spin" aria-hidden="true" />
                  ) : (
                    <CreateMark />
                  )}
                  {newChatTransition?.phase === "creating"
                    ? "Creating chat…"
                    : newChatTransition
                      ? "Opening chat…"
                      : "New chat"}
                </button>
              </div>
            ) : null}
          </div>

          <NavLink
            href="/triggers"
            active={active === "triggers"}
            icon={Zap}
            tourId="nav-triggers"
          >
            Triggers
          </NavLink>

          {/* Agents */}
          <div className="flex flex-col gap-0.5">
            <div className="flex items-center gap-0.5">
              <Link
                href="/agents"
                aria-current={active === "agents" ? "page" : undefined}
                data-tour="nav-agents"
                className={cn(
                  "flex h-9 min-w-0 flex-1 items-center gap-2.5 rounded-md px-2 text-[15px] font-medium tracking-[-0.01em] transition-colors",
                  active === "agents"
                    ? "text-[var(--ink-heading)]"
                    : "text-[var(--ink-heading)] hover:bg-black/[0.04] hover:text-[var(--ink-heading)]",
                )}
              >
                <Bot className="size-[17px] shrink-0 opacity-90" aria-hidden="true" />
                <span className="min-w-0 flex-1 truncate">Agents</span>
              </Link>
              <button
                type="button"
                onClick={toggleAgentsOpen}
                aria-label={agentsOpen ? "Collapse agents" : "Expand agents"}
                aria-expanded={agentsOpen}
                className="flex size-8 shrink-0 items-center justify-center rounded-md text-[var(--ink-heading)] transition-colors hover:bg-black/[0.06] hover:text-[var(--ink-heading)]"
              >
                <ChevronDown
                  className={cn(
                    "size-[15px] transition-transform duration-150",
                    !agentsOpen && "-rotate-90",
                  )}
                  aria-hidden="true"
                />
              </button>
            </div>

            {agentsOpen ? (
              <div className="ml-3 flex flex-col gap-px border-l border-black/[0.08] py-0.5 pl-2.5">
                {recentAgents.map((agent) => {
                  const isActive = currentAgentId === agent.agent_id;
                  return (
                    <Link
                      key={agent.agent_id}
                      href={`/agents/${encodeURIComponent(agent.agent_id)}`}
                      aria-current={isActive ? "page" : undefined}
                      title={agent.name || agent.agent_id}
                      className={cn(
                        "truncate rounded-md px-2 py-1.5 text-[14.5px] leading-snug transition-colors",
                        isActive
                          ? "bg-black/[0.08] font-medium text-[var(--ink-heading)]"
                          : "text-[var(--ink-heading)] hover:bg-black/[0.04]",
                      )}
                    >
                      {agent.name || agent.agent_id}
                    </Link>
                  );
                })}
                {!recentAgents.length ? (
                  <p className="px-2 py-1.5 text-[13.5px] text-[var(--ink-muted)]">
                    {agentsLoading
                      ? "Loading…"
                      : signedIn
                        ? "No agents yet."
                        : "Sign in to see agents."}
                  </p>
                ) : null}
                <Link
                  href="/agents?new=1"
                  className="flex items-center gap-2 rounded-md bg-transparent px-2 py-1.5 text-left text-[14.5px] text-[var(--ink-heading)] transition-colors hover:bg-black/[0.04]"
                >
                  <CreateMark />
                  New agent
                </Link>
              </div>
            ) : null}
          </div>

          <NavLink
            href="/library"
            active={active === "library"}
            icon={Library}
            tourId="nav-library"
          >
            Library
          </NavLink>
        </div>
      </div>

      {enabled && !session ? (
        <div className="relative shrink-0 border-t border-black/10 p-2">
          <button
            type="button"
            onClick={() => openTrial()}
            className="flex w-full items-center justify-center gap-2 whitespace-nowrap rounded-none border-[2px] border-solid border-[#0B0B0C] bg-[#48A8D0] px-3 py-2 text-[13.5px] font-semibold text-[#0B0B0C] shadow-none transition-colors hover:bg-[#3A96BC]"
          >
            Sign in
            <span className="rounded-full bg-black/10 px-2 py-0.5 text-[11px] font-medium">
              Up to $100 for new accounts
            </span>
          </button>
        </div>
      ) : enabled && session ? (
        <div className="shrink-0 border-t border-black/10 p-2">
          <SidebarBalance />
          <div ref={accountRef} className="relative">
          {accountOpen ? (
            <div className="app-sidebar-account__dropdown">
              <Link
                href="/settings/billing"
                className="account-menu__item"
                onClick={() => setAccountOpen(false)}
              >
                <CreditCard className="account-menu__item-icon" aria-hidden="true" />
                Billing
              </Link>
              <Link
                href="/settings/usage"
                className="account-menu__item"
                onClick={() => setAccountOpen(false)}
              >
                <Activity className="account-menu__item-icon" aria-hidden="true" />
                Usage
              </Link>
              <Link
                href="/settings"
                className="account-menu__item"
                onClick={() => setAccountOpen(false)}
              >
                <Settings className="account-menu__item-icon" aria-hidden="true" />
                Settings
              </Link>
              <button
                type="button"
                className="account-menu__item"
                onClick={() => {
                  setAccountOpen(false);
                  tour.start();
                }}
              >
                <Compass className="account-menu__item-icon" aria-hidden="true" />
                Take the tour
              </button>
            </div>
          ) : null}
          <button
            type="button"
            data-tour="nav-account"
            onClick={() => setAccountOpen((v) => !v)}
            aria-haspopup="true"
            aria-expanded={accountOpen}
            className="flex w-full items-center gap-2.5 rounded-lg p-1.5 text-left transition-colors hover:bg-black/5"
          >
            <span
              className="account-menu__avatar account-menu__avatar--lg"
              aria-hidden="true"
            >
              {/* eslint-disable-next-line @next/next/no-img-element */}
              <img src={avatarUrl} alt="" className="account-menu__avatar-img" />
            </span>
            <span className="min-w-0 flex-1 truncate text-[14.5px] font-medium uppercase text-[var(--ink-heading)]">
              {firstName || "Signed in"}
            </span>
            <ChevronsUpDown
              className="size-[15px] shrink-0 text-muted-foreground"
              aria-hidden="true"
            />
          </button>
          </div>
        </div>
      ) : (
        // Auth off (local dev): no account row, but the wallet is still real.
        <div className="shrink-0 border-t border-black/10 p-2 empty:hidden">
          <SidebarBalance />
        </div>
      )}
    </nav>
  );

  return collapsed ? railSidebar : fullSidebar;
}
