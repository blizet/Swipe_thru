"use client";

import {
  FormEvent,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { ChevronDownIcon, ExternalLink, Loader2, Send, Trash2Icon, XIcon } from "lucide-react";
import {
  createTelegramLink,
  createTrigger,
  fetchTelegramStatus,
  fetchTriggerSchema,
  patchTriggerLifecycle,
  updateTrigger,
  type TelegramLinkChallenge,
  type TelegramLinkStatus,
} from "@/lib/api";
import type { AgentTrigger, TriggerFormSchema } from "@/lib/types";
import { useAuth, useAuthGate } from "@/lib/auth";
import { clearDraft, loadDraft, saveDraft } from "@/lib/drafts";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuCheckboxItem,
  DropdownMenuContent,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Switch } from "@/components/ui/switch";
import { Textarea } from "@/components/ui/textarea";
import { cn } from "@/lib/utils";

type TriggerCreatePanelProps = {
  onCreated: (trigger: AgentTrigger) => void;
  /** Pause or resume, without closing the editor. */
  onUpdated?: (trigger: AgentTrigger) => void;
  onCancel?: () => void;
  agentId?: string;
  /** Compact sidebar layout without outer card chrome */
  embedded?: boolean;
  /** When set, the form edits this trigger instead of creating one. */
  trigger?: AgentTrigger | null;
  /**
   * Where a guest lands after the footer's Sign in. That page should reopen
   * this builder, which then refills the form they left.
   */
  signInReturnPath?: string;
};

/**
 * A guest's unsaved trigger, kept across the sign-in round trip. Stored as
 * the save payload, so the refilled form saves the same trigger.
 */
const TRIGGER_DRAFT = "trigger-builder";

function triggerIsRunning(row: AgentTrigger): boolean {
  if (row.enabled === false) return false;
  const life = String(row.lifecycle || "active").trim().toLowerCase();
  return life === "active";
}

function triggerCanPauseOrResume(row: AgentTrigger): boolean {
  const life = String(row.lifecycle || "active").trim().toLowerCase();
  return life === "active" || life === "paused" || life === "draft" || life === "";
}

type NewsGroup = {
  id: string;
  keywords: string;
  matchType: string;
  newsScore: string;
};

type MarketCondition = {
  id: string;
  metric: string;
  window: string;
  threshold: string;
};

/** Trader-facing platform labels — keep Polymarket; hide other venue brands. */
function walletPlatformLabel(value: string, fallbackLabel?: string): string {
  const key = String(value || "").trim().toLowerCase();
  if (key === "polymarket") return "Polymarket";
  if (key === "hyperliquid") return "Perps";
  return String(fallbackLabel || value || "Polymarket").trim() || "Polymarket";
}

type MarketGroup = {
  id: string;
  conditions: MarketCondition[];
};

type TwitterGroup = {
  id: string;
  eventTypes: string[];
  keywords: string;
};

function stringList(value: unknown): string[] {
  if (Array.isArray(value)) {
    return value.map((entry) => String(entry).trim()).filter(Boolean);
  }
  if (typeof value === "string") {
    return value
      .split(/[,;\n]+/)
      .map((entry) => entry.trim())
      .filter(Boolean);
  }
  return [];
}

function savedForm(trigger?: AgentTrigger | null): Record<string, unknown> | null {
  if (!trigger) return null;
  const raw = (trigger.raw_config || {}) as Record<string, unknown>;
  const form = raw.form;
  if (form && typeof form === "object") return form as Record<string, unknown>;
  return raw;
}

function initialNewsGroups(saved: Record<string, unknown> | null): NewsGroup[] {
  const groups = saved?.condition_groups;
  if (!Array.isArray(groups) || !groups.length) {
    return [{ id: "g1", keywords: "", matchType: "contains", newsScore: "70" }];
  }
  return groups.map((group, index) => {
    const row = group && typeof group === "object" ? (group as Record<string, unknown>) : {};
    const items = Array.isArray(row.items) ? row.items : [];
    let keywords = "";
    let matchType = "contains";
    let newsScore = "";
    for (const item of items) {
      if (!item || typeof item !== "object") continue;
      const condition = item as Record<string, unknown>;
      if (condition.keywords !== undefined) {
        keywords = stringList(condition.keywords).join(", ");
        if (typeof condition.matchType === "string" && condition.matchType) {
          matchType = condition.matchType;
        }
      }
      if (condition.metric === "news_score" && condition.value != null) {
        newsScore = String(condition.value);
      }
    }
    return {
      id: String(row.id || `g${index + 1}`),
      keywords,
      matchType,
      newsScore,
    };
  });
}

function initialMarketGroups(saved: Record<string, unknown> | null): MarketGroup[] {
  const fallback: MarketGroup[] = [
    {
      id: "g1",
      conditions: [
        { id: "c1", metric: "price_rise_pct", window: "300", threshold: "5" },
      ],
    },
  ];
  const groups = saved?.condition_groups;
  if (!Array.isArray(groups) || !groups.length) return fallback;
  return groups.map((group, index) => {
    const row = group && typeof group === "object" ? (group as Record<string, unknown>) : {};
    const items = Array.isArray(row.items) ? row.items : [];
    const conditions = items.flatMap((item, itemIndex) => {
      if (!item || typeof item !== "object") return [];
      const condition = item as Record<string, unknown>;
      if (condition.metric == null) return [];
      return [
        {
          id: String(condition.id || `c${itemIndex + 1}`),
          metric: String(condition.metric),
          window: String(condition.window ?? "300"),
          threshold: String(condition.value ?? ""),
        },
      ];
    });
    return {
      id: String(row.id || `g${index + 1}`),
      conditions: conditions.length
        ? conditions
        : fallback[0].conditions,
    };
  });
}

function initialTwitterGroups(saved: Record<string, unknown> | null): TwitterGroup[] {
  const groups = saved?.condition_groups;
  if (!Array.isArray(groups) || !groups.length) {
    return [{ id: "g1", eventTypes: ["NEW_TWEET"], keywords: "" }];
  }
  return groups.map((group, index) => {
    const row = group && typeof group === "object" ? (group as Record<string, unknown>) : {};
    const items = Array.isArray(row.items) ? row.items : [];
    let eventTypes: string[] = [];
    let keywords = "";
    for (const item of items) {
      if (!item || typeof item !== "object") continue;
      const condition = item as Record<string, unknown>;
      if (Array.isArray(condition.eventTypes)) {
        eventTypes = stringList(condition.eventTypes);
      }
      if (condition.keywords !== undefined) {
        keywords = stringList(condition.keywords).join(", ");
      }
    }
    return {
      id: String(row.id || `g${index + 1}`),
      eventTypes: eventTypes.length ? eventTypes : ["NEW_TWEET"],
      keywords,
    };
  });
}

function newId(prefix: string) {
  return `${prefix}-${Math.random().toString(36).slice(2, 9)}`;
}

function toggleInList(list: string[], value: string): string[] {
  return list.includes(value) ? list.filter((v) => v !== value) : [...list, value];
}

function sortOptionsByLabel(
  options: Array<{ value: string; label: string }>,
): Array<{ value: string; label: string }> {
  return [...options].sort((a, b) =>
    a.label.localeCompare(b.label, undefined, {
      numeric: true,
      sensitivity: "base",
    }),
  );
}

const FIELD_CONTROL =
  "h-9 py-0 data-[size=default]:h-9 border-black/[0.1] bg-black/[0.03] focus-visible:border-black/20 focus-visible:ring-0";

const FIELD_CONTROL_SM =
  "h-8 py-0 data-[size=default]:h-8 border-black/[0.1] bg-black/[0.03] focus-visible:border-black/20 focus-visible:ring-0";

const GROUP_CARD =
  "space-y-3 rounded-xl border border-black/[0.08] bg-black/[0.02] p-3.5";

const TELEGRAM_POLL_MS = 4000;

/**
 * Account link plus this trigger's Telegram switch. The switch is
 * ``telegram_notify``; it does not pause the strategy.
 */
function TriggerTelegramRow({
  telegramNotify,
  onTelegramNotifyChange,
}: {
  telegramNotify: boolean;
  onTelegramNotifyChange: (next: boolean) => void;
}) {
  // A guest has no Telegram link to read; Connect offers the trial modal.
  const { signedIn, openTrial } = useAuth();
  const [status, setStatus] = useState<TelegramLinkStatus | null>(null);
  const [loading, setLoading] = useState(signedIn);
  const [error, setError] = useState<string | null>(null);
  const [challenge, setChallenge] = useState<TelegramLinkChallenge | null>(null);
  const [connecting, setConnecting] = useState(false);
  const pollRef = useRef<ReturnType<typeof setInterval> | null>(null);

  const stopPolling = useCallback(() => {
    if (pollRef.current) {
      clearInterval(pollRef.current);
      pollRef.current = null;
    }
  }, []);

  const load = useCallback(() => {
    fetchTelegramStatus()
      .then((next) => {
        setStatus(next);
        setError(null);
      })
      .catch((err: unknown) => {
        setError(
          err instanceof Error ? err.message : "Failed to load Telegram status",
        );
      })
      .finally(() => {
        setLoading(false);
      });
  }, []);

  useEffect(() => {
    if (!signedIn) return;
    load();
    return stopPolling;
  }, [load, signedIn, stopPolling]);

  const startPolling = useCallback(
    (expiresInSec: number) => {
      stopPolling();
      const deadline = Date.now() + expiresInSec * 1000;
      pollRef.current = setInterval(() => {
        if (Date.now() > deadline) {
          stopPolling();
          setChallenge(null);
          return;
        }
        void fetchTelegramStatus()
          .then((next) => {
            setStatus(next);
            if (next.connected) {
              setChallenge(null);
              stopPolling();
            }
          })
          .catch(() => undefined);
      }, TELEGRAM_POLL_MS);
    },
    [stopPolling],
  );

  const connect = useCallback(async () => {
    setConnecting(true);
    setError(null);
    try {
      const next = await createTelegramLink();
      setChallenge(next);
      window.open(next.deeplink, "_blank", "noopener,noreferrer");
      startPolling(next.expires_in);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to start linking");
    } finally {
      setConnecting(false);
    }
  }, [startPolling]);

  const connected = Boolean(status?.connected);

  return (
    <div className="flex items-center justify-between gap-3 rounded-xl border border-black/[0.08] bg-black/[0.02] px-3.5 py-3">
      <div className="min-w-0">
        <p className="text-xs font-medium text-foreground/90">
          {challenge ? "Waiting for Telegram" : "Telegram notifications"}
        </p>
        <p className="mt-0.5 text-[11px] text-muted-foreground">
          {challenge
            ? "Tap Start in the bot to finish connecting."
            : connected
              ? "Send this trigger's events to Telegram."
              : "Turn this on to send this trigger's events once Telegram is connected."}
        </p>
        {error ? (
          <p className="mt-0.5 text-[11px] text-destructive">{error}</p>
        ) : null}
      </div>
      <div className="flex shrink-0 items-center gap-2">
        <span className="text-xs font-medium text-foreground/80">
          {telegramNotify ? "On" : "Off"}
        </span>
        <Switch
          checked={telegramNotify}
          onCheckedChange={onTelegramNotifyChange}
          id="trigger-telegram-notify"
          aria-label={
            telegramNotify
              ? "Telegram notifications on"
              : "Telegram notifications off"
          }
        />
        {loading ? (
          <Loader2 className="size-3.5 animate-spin text-muted-foreground" aria-hidden="true" />
        ) : challenge ? (
          <>
            <Button type="button" variant="outline" size="sm" asChild>
              <a href={challenge.deeplink} target="_blank" rel="noopener noreferrer">
                <ExternalLink className="size-3.5" aria-hidden="true" />
                Open link
              </a>
            </Button>
            <Button
              type="button"
              variant="low"
              size="sm"
              onClick={() => {
                setChallenge(null);
                stopPolling();
              }}
            >
              Cancel
            </Button>
          </>
        ) : connected ? null : (
          <Button
            type="button"
            size="sm"
            onClick={() => {
              if (!signedIn) {
                openTrial();
                return;
              }
              void connect();
            }}
            disabled={connecting}
          >
            {connecting ? (
              <Loader2 className="size-3.5 animate-spin" aria-hidden="true" />
            ) : (
              <Send className="size-3.5" aria-hidden="true" />
            )}
            Connect
          </Button>
        )}
      </div>
    </div>
  );
}

export function TriggerCreatePanel({
  onCreated,
  onUpdated,
  onCancel,
  agentId,
  embedded = false,
  trigger = null,
  signInReturnPath,
}: TriggerCreatePanelProps) {
  const editing = trigger != null;
  // Read once: every field below seeds from it, and it is cleared on mount.
  const [draft] = useState(() =>
    editing ? null : loadDraft<Record<string, unknown>>(TRIGGER_DRAFT),
  );
  const saved = savedForm(trigger) ?? draft;
  const initialSource = String(
    saved?.sourceType || saved?.source_type || trigger?.source_type || "news",
  );
  const gate = useAuthGate();
  const { signedIn, openAuth } = useAuth();

  const [schema, setSchema] = useState<TriggerFormSchema | null>(null);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const [name, setName] = useState(
    () => String(saved?.name || trigger?.name || ""),
  );
  const [sourceType, setSourceType] = useState(initialSource);
  const [description, setDescription] = useState(
    () => String(saved?.description || ""),
  );
  const [running, setRunning] = useState(() =>
    trigger ? triggerIsRunning(trigger) : true,
  );
  const [runBusy, setRunBusy] = useState(false);
  const [telegramNotify, setTelegramNotify] = useState(() => {
    if (typeof trigger?.telegram_notify === "boolean") return trigger.telegram_notify;
    if (typeof saved?.telegram_notify === "boolean") return saved.telegram_notify;
    if (trigger?.enabled === false || saved?.enabled === false) return false;
    return true;
  });

  // News scope + conditions
  const [newsTypes, setNewsTypes] = useState<string[]>(
    () => stringList(saved?.news_types ?? saved?.newsSource),
  );
  const [newsCoins, setNewsCoins] = useState<string[]>(
    () => stringList(saved?.coins ?? saved?.coin),
  );
  const [newsExcludedCoins, setNewsExcludedCoins] = useState<string[]>(
    () => stringList(saved?.excluded_coins),
  );
  const [newsGroups, setNewsGroups] = useState<NewsGroup[]>(
    () =>
      initialSource === "news"
        ? initialNewsGroups(saved)
        : [{ id: "g1", keywords: "", matchType: "contains", newsScore: "70" }],
  );

  // Market scope + conditions
  const [marketSymbols, setMarketSymbols] = useState<string[]>(
    () => stringList(saved?.symbols),
  );
  const [marketExcludedSymbols, setMarketExcludedSymbols] = useState<string[]>(
    () => stringList(saved?.excluded_symbols),
  );
  const [marketCex, setMarketCex] = useState<string[]>(
    () => stringList(saved?.exchanges ?? saved?.cex),
  );
  const [marketGroups, setMarketGroups] = useState<MarketGroup[]>(
    () =>
      initialSource === "market"
        ? initialMarketGroups(saved)
        : [
            {
              id: "g1",
              conditions: [
                {
                  id: "c1",
                  metric: "price_rise_pct",
                  window: "300",
                  threshold: "5",
                },
              ],
            },
          ],
  );

  // Twitter scope + conditions
  const [watchAccounts, setWatchAccounts] = useState(
    () => stringList(saved?.twitter_accounts).join(", "),
  );
  const [accountDraft, setAccountDraft] = useState("");
  const [twitterGroups, setTwitterGroups] = useState<TwitterGroup[]>(
    () =>
      initialSource === "twitter"
        ? initialTwitterGroups(saved)
        : [{ id: "g1", eventTypes: ["NEW_TWEET"], keywords: "" }],
  );

  // Wallet scope
  const [walletPlatform, setWalletPlatform] = useState(
    () => String(saved?.platform || "polymarket"),
  );
  const [wallets, setWallets] = useState<string[]>(
    () => stringList(saved?.wallets),
  );
  const [walletDraft, setWalletDraft] = useState("");
  const [walletRemark, setWalletRemark] = useState("");

  useEffect(() => {
    let cancelled = false;
    (async () => {
      setLoading(true);
      try {
        const data = await fetchTriggerSchema();
        if (cancelled) return;
        setSchema(data);
        // Defaults seed a blank form; editing or a draft keeps its values.
        if (editing || draft) return;
        const defaults = data.defaults || {};
        if (typeof defaults.sourceType === "string") {
          setSourceType(defaults.sourceType);
        }
        if (typeof defaults.telegram_notify === "boolean") {
          setTelegramNotify(defaults.telegram_notify);
        }
        if (typeof defaults.platform === "string") {
          setWalletPlatform(defaults.platform);
        }
        const firstMetric = data.market_metrics?.[0]?.value;
        if (firstMetric) {
          setMarketGroups((prev) =>
            prev.map((g) => ({
              ...g,
              conditions: g.conditions.map((c, i) =>
                i === 0 ? { ...c, metric: firstMetric } : c,
              ),
            })),
          );
        }
      } catch (err) {
        if (!cancelled) {
          setError(
            err instanceof Error ? err.message : "Failed to load trigger schema",
          );
        }
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [draft, editing]);

  // The form now holds the draft; a later builder starts blank.
  useEffect(() => {
    if (draft) clearDraft(TRIGGER_DRAFT);
  }, [draft]);

  const coinOptions = schema?.major_coins;

  const newsCoinOptions = useMemo(
    () => (coinOptions || []).filter((o) => !newsExcludedCoins.includes(o.value)),
    [coinOptions, newsExcludedCoins],
  );
  const newsExcludedCoinOptions = useMemo(
    () => (coinOptions || []).filter((o) => !newsCoins.includes(o.value)),
    [coinOptions, newsCoins],
  );
  const marketSymbolOptions = useMemo(
    () =>
      (coinOptions || []).filter((o) => !marketExcludedSymbols.includes(o.value)),
    [coinOptions, marketExcludedSymbols],
  );
  const marketExcludedSymbolOptions = useMemo(
    () => (coinOptions || []).filter((o) => !marketSymbols.includes(o.value)),
    [coinOptions, marketSymbols],
  );

  const accountList = useMemo(
    () =>
      watchAccounts
        .split(/[,;\n]+/)
        .map((s) => s.trim().replace(/^@/, ""))
        .filter(Boolean),
    [watchAccounts],
  );

  const canSave = useMemo(() => {
    if (!name.trim()) return false;
    if (sourceType === "twitter" && accountList.length === 0) return false;
    if (sourceType === "wallet" && (wallets.length === 0 || !walletPlatform)) {
      return false;
    }
    return true;
  }, [name, sourceType, accountList, wallets, walletPlatform]);

  function buildPayload(): Record<string, unknown> {
    const payload: Record<string, unknown> = {
      name: name.trim(),
      sourceType,
      description: description.trim(),
      enabled: editing ? running : true,
      telegram_notify: telegramNotify,
    };
    if (editing && typeof saved?.default_trigger_id === "string") {
      payload.default_trigger_id = saved.default_trigger_id;
    }
    if (agentId) payload.agent_id = agentId;

    if (sourceType === "news") {
      if (newsTypes.length) payload.news_types = newsTypes;
      if (newsCoins.length) payload.coins = newsCoins;
      if (newsExcludedCoins.length) {
        payload.excluded_coins = newsExcludedCoins;
      }
      payload.condition_groups = newsGroups.map((g) => {
        const items: Record<string, unknown>[] = [];
        const score = Number(g.newsScore);
        if (Number.isFinite(score) && score > 0) {
          items.push({
            type: "metric",
            metric: "news_score",
            operator: ">=",
            value: score,
          });
        }
        const keywords = g.keywords
          .split(/[,;\n]+/)
          .map((k) => k.trim())
          .filter(Boolean);
        if (keywords.length) {
          items.push({
            type: "keyword",
            operator: "hit",
            matchType: g.matchType || "contains",
            keywords,
          });
        }
        return { id: g.id, logic: "and", items };
      });
    }

    if (sourceType === "market") {
      if (marketSymbols.length) payload.symbols = marketSymbols;
      if (marketExcludedSymbols.length) {
        payload.excluded_symbols = marketExcludedSymbols;
      }
      if (marketCex.length) payload.exchanges = marketCex;
      payload.condition_groups = marketGroups.map((g) => ({
        id: g.id,
        logic: "and",
        items: g.conditions.map((c) => ({
          type: "metric",
          metric: c.metric,
          window: Number(c.window) || 300,
          operator: ">=",
          value: Number(c.threshold) || 0,
        })),
      }));
    }

    if (sourceType === "twitter") {
      payload.twitter_accounts = accountList;
      payload.condition_groups = twitterGroups.map((g) => {
        const items: Record<string, unknown>[] = [];
        if (g.eventTypes.length) {
          items.push({
            type: "event_type",
            operator: "",
            eventTypes: g.eventTypes,
          });
        }
        const keywords = g.keywords
          .split(/[,;\n]+/)
          .map((k) => k.trim())
          .filter(Boolean);
        if (keywords.length) {
          items.push({
            type: "keyword",
            operator: "hit",
            matchType: "contains",
            keywords,
          });
        }
        return { id: g.id, logic: "and", items };
      });
    }

    if (sourceType === "wallet") {
      payload.platform = walletPlatform;
      payload.wallets = wallets;
    }

    return payload;
  }

  function onSubmit(event: FormEvent) {
    event.preventDefault();
    if (!canSave) return;
    gate(() => void save());
  }

  async function toggleRun() {
    if (!trigger || runBusy || !triggerCanPauseOrResume(trigger)) return;
    const next = running ? "paused" : "active";
    setRunBusy(true);
    setError(null);
    try {
      const saved = await patchTriggerLifecycle(trigger.trigger_id, next);
      setRunning(triggerIsRunning(saved));
      onUpdated?.(saved);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not update the trigger.");
    } finally {
      setRunBusy(false);
    }
  }

  async function save() {
    setSaving(true);
    setError(null);
    try {
      const payload = buildPayload();
      const savedTrigger = trigger
        ? (await updateTrigger(trigger.trigger_id, payload)).trigger
        : (await createTrigger(payload)).trigger;
      onCreated(savedTrigger);
      if (trigger) return;
      setName("");
      setDescription("");
      setNewsTypes([]);
      setNewsCoins([]);
      setNewsExcludedCoins([]);
      setNewsGroups([
        { id: "g1", keywords: "", matchType: "contains", newsScore: "70" },
      ]);
      setMarketSymbols([]);
      setMarketExcludedSymbols([]);
      setMarketCex([]);
      setWatchAccounts("");
      setWallets([]);
    } catch (err) {
      setError(err instanceof Error ? err.message : editing ? "Save failed" : "Create failed");
    } finally {
      setSaving(false);
    }
  }

  if (loading) {
    return (
      <p
        className={cn(
          "py-6 text-sm text-muted-foreground",
          embedded && "px-5 sm:px-6",
        )}
      >
        Loading trigger schema…
      </p>
    );
  }

  const cancel = onCancel;

  const actions = (
    <div
      className={cn(
        "flex shrink-0 items-center justify-end gap-2 border-t border-black/[0.06]",
        embedded ? "bg-[var(--bg)] px-5 py-4 sm:px-6" : "pt-4",
      )}
    >
      {/* A guest can build the whole trigger; saving it needs an account. */}
      {!signedIn ? (
        <Button
          type="button"
          onClick={() => {
            saveDraft(TRIGGER_DRAFT, buildPayload());
            openAuth("signin", "Sign in to save this trigger.", signInReturnPath);
          }}
          className="rounded-xl border border-[var(--amber)]/30 bg-[var(--yellow-wash)] text-[var(--amber)]/90 hover:bg-[var(--amber)]/20 hover:text-[var(--amber)]"
        >
          Sign in
        </Button>
      ) : (
        <>
          {cancel ? (
            <Button
              type="button"
              variant="low"
              onClick={cancel}
            >
              Cancel
            </Button>
          ) : null}
          <Button
            type="submit"
            disabled={saving || !canSave}
            className="rounded-xl border border-[var(--amber)]/30 bg-[var(--yellow-wash)] text-[var(--amber)]/90 hover:bg-[var(--amber)]/20 hover:text-[var(--amber)]"
          >
            {saving ? "Saving…" : editing ? "Save changes" : "Save trigger"}
          </Button>
        </>
      )}
    </div>
  );

  return (
    <div
      className={cn(
        embedded && "flex h-full min-h-0 flex-1 flex-col overflow-hidden",
        !embedded &&
          "flex max-h-[min(860px,90dvh)] flex-col overflow-hidden rounded-2xl border border-black/[0.08] bg-[#FFFFFF]",
      )}
    >
      {!embedded ? (
        <div className="flex shrink-0 items-center justify-between gap-3 border-b border-black/[0.06] px-5 py-4">
          <h2 className="min-w-0 truncate text-base font-semibold tracking-tight">
            {editing ? "Edit trigger" : "Create trigger"}
          </h2>
          {cancel ? (
            <Button
              type="button"
              variant="ghost"
              size="icon"
              aria-label="Close create trigger"
              onClick={cancel}
              className="size-9 shrink-0 rounded-full"
            >
              <XIcon className="size-4" />
            </Button>
          ) : null}
        </div>
      ) : null}

      <form
        onSubmit={onSubmit}
        className="flex min-h-0 flex-1 flex-col overflow-hidden"
      >
        <div className="min-h-0 flex-1 space-y-6 overflow-y-auto overscroll-contain px-5 py-5 sm:px-6">
        {error ? <p className="text-sm text-destructive">{error}</p> : null}

        <Section title="Basic Info">
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <Field label="Trigger Type">
              <Select
                value={sourceType}
                onValueChange={setSourceType}
                disabled={editing}
              >
                <SelectTrigger className={cn("w-full", FIELD_CONTROL)}>
                  <SelectValue />
                </SelectTrigger>
                <SelectContent position="popper" className="z-[100]">
                  {(
                    schema?.source_types || [
                      { value: "news", label: "News" },
                      { value: "market", label: "Market" },
                      { value: "twitter", label: "Twitter" },
                      { value: "wallet", label: "Wallet" },
                    ]
                  ).map((opt) => (
                    <SelectItem key={opt.value} value={opt.value}>
                      {opt.label}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </Field>

            <Field label="Trigger Name" htmlFor="trigger-name">
              <Input
                id="trigger-name"
                required
                value={name}
                onChange={(e) => setName(e.target.value)}
                placeholder="e.g. BTC 5-min price alert"
                className={FIELD_CONTROL}
              />
            </Field>
          </div>

          {editing && trigger ? (
            <div className="flex items-center justify-between gap-3 rounded-xl border border-black/[0.08] bg-black/[0.02] px-3.5 py-3">
              <div className="min-w-0">
                <p className="text-xs font-medium text-foreground/90">Trigger</p>
                <p className="mt-0.5 text-[11px] text-muted-foreground">
                  {running
                    ? "Running. Pause stops new events."
                    : "Paused. Resume turns it back on."}
                </p>
              </div>
              {triggerCanPauseOrResume(trigger) ? (
                <Button
                  type="button"
                  variant="low"
                  size="sm"
                  className="shrink-0"
                  disabled={runBusy}
                  onClick={() => void toggleRun()}
                >
                  {runBusy ? "…" : running ? "Pause" : "Resume"}
                </Button>
              ) : null}
            </div>
          ) : null}

          <TriggerTelegramRow
            telegramNotify={telegramNotify}
            onTelegramNotifyChange={setTelegramNotify}
          />

          <Field label="Description" htmlFor="trigger-description">
            <Textarea
              id="trigger-description"
              rows={2}
              value={description}
              onChange={(e) => setDescription(e.target.value)}
              placeholder="What does this trigger detect? (optional)"
              className="min-h-[72px] resize-y border-black/[0.1] bg-black/[0.03] focus-visible:border-black/20 focus-visible:ring-0"
            />
          </Field>
        </Section>

        {sourceType === "news" ? (
          <Section title="Scope">
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
              <MultiSelectDropdown
                label="News Type"
                options={schema?.news_sources || []}
                selected={newsTypes}
                onChange={setNewsTypes}
                emptyHint="All"
                allOption
              />
              <MultiSelectDropdown
                label="Related Coins"
                options={newsCoinOptions}
                selected={newsCoins}
                onChange={setNewsCoins}
                emptyHint="All"
                allOption
              />
              <MultiSelectDropdown
                label="Excluded Coins"
                options={newsExcludedCoinOptions}
                selected={newsExcludedCoins}
                onChange={setNewsExcludedCoins}
                emptyHint="All"
                allOption
              />
            </div>
          </Section>
        ) : null}

        {sourceType === "market" ? (
          <Section title="Scope">
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
              <MultiSelectDropdown
                label="Symbol"
                options={marketSymbolOptions}
                selected={marketSymbols}
                onChange={setMarketSymbols}
                emptyHint="All"
                allOption
              />
              <MultiSelectDropdown
                label="Excluded Symbols"
                options={marketExcludedSymbolOptions}
                selected={marketExcludedSymbols}
                onChange={setMarketExcludedSymbols}
                emptyHint="All"
                allOption
              />
              <MultiSelectDropdown
                label="CEX"
                options={schema?.market_cex || []}
                selected={marketCex}
                onChange={setMarketCex}
                emptyHint="All"
                allOption
              />
            </div>
          </Section>
        ) : null}

        {sourceType === "twitter" ? (
          <Section title="Scope">
            <Field label="Watch Accounts">
              <div className="flex gap-2">
                <Input
                  value={accountDraft}
                  onChange={(e) => setAccountDraft(e.target.value)}
                  placeholder="Twitter username"
                  className={FIELD_CONTROL}
                  onKeyDown={(e) => {
                    if (e.key === "Enter") {
                      e.preventDefault();
                      const h = accountDraft.trim().replace(/^@/, "");
                      if (!h) return;
                      setWatchAccounts((prev) => (prev ? `${prev}, ${h}` : h));
                      setAccountDraft("");
                    }
                  }}
                />
                <Button
                  type="button"
                  variant="outline"
                  onClick={() => {
                    const h = accountDraft.trim().replace(/^@/, "");
                    if (!h) return;
                    setWatchAccounts((prev) => (prev ? `${prev}, ${h}` : h));
                    setAccountDraft("");
                  }}
                >
                  + Add
                </Button>
              </div>
              <Input
                value={watchAccounts}
                onChange={(e) => setWatchAccounts(e.target.value)}
                placeholder="Select watch accounts (comma separated)"
                className={cn("mt-2", FIELD_CONTROL)}
              />
            </Field>
          </Section>
        ) : null}

        {sourceType === "wallet" ? (
          <Section title="Scope">
            <Field label="Monitor Platform">
              <div className="grid grid-cols-2 gap-2">
                {(
                  schema?.wallet_platforms || [
                    { value: "polymarket", label: "Polymarket" },
                    { value: "hyperliquid", label: "Perps" },
                  ]
                ).map((opt) => {
                  const label = walletPlatformLabel(opt.value, opt.label);
                  return (
                  <button
                    key={opt.value}
                    type="button"
                    onClick={() => setWalletPlatform(opt.value)}
                    className={cn(
                      "rounded-lg border px-3 py-2.5 text-left text-sm transition-colors",
                      walletPlatform === opt.value
                        ? "border-foreground/40 bg-foreground/10"
                        : "border-border bg-[var(--bg)]",
                    )}
                  >
                    <span className="font-medium">{label}</span>
                    <span className="mt-0.5 block text-[11px] text-muted-foreground">
                      Monitor {label} wallet activity.
                    </span>
                  </button>
                  );
                })}
              </div>
            </Field>
            <Field label="Enter wallet address">
              <div className="flex gap-2">
                <Input
                  value={walletDraft}
                  onChange={(e) => setWalletDraft(e.target.value)}
                  placeholder="0x…"
                  className={FIELD_CONTROL}
                />
                <Button
                  type="button"
                  variant="outline"
                  onClick={() => {
                    const addr = walletDraft.trim();
                    if (!addr) return;
                    setWallets((prev) =>
                      prev.includes(addr) ? prev : [...prev, addr],
                    );
                    setWalletDraft("");
                    setWalletRemark("");
                  }}
                >
                  + Add
                </Button>
              </div>
              <Input
                value={walletRemark}
                onChange={(e) => setWalletRemark(e.target.value)}
                placeholder="Remark (optional, local only)"
                className="mt-2 h-9 border-black/[0.1] bg-black/[0.03] text-xs focus-visible:border-black/20 focus-visible:ring-0"
              />
            </Field>
            <div className="overflow-hidden rounded-lg border border-border">
              <div className="grid grid-cols-[1fr_auto] gap-2 border-b border-border bg-[var(--bg)] px-3 py-2 text-[11px] text-muted-foreground uppercase">
                <span>Wallet Address</span>
                <span>Operation</span>
              </div>
              {wallets.length === 0 ? (
                <p className="px-3 py-4 text-xs text-muted-foreground">
                  No wallet address limit.
                </p>
              ) : (
                wallets.map((addr) => (
                  <div
                    key={addr}
                    className="grid grid-cols-[1fr_auto] items-center gap-2 border-b border-border px-3 py-2 last:border-0"
                  >
                    <span className="truncate font-mono text-xs">{addr}</span>
                    <Button
                      type="button"
                      variant="destructive"
                      size="sm"
                      className="h-7 text-destructive"
                      onClick={() =>
                        setWallets((prev) => prev.filter((a) => a !== addr))
                      }
                    >
                      <Trash2Icon className="size-3.5" />
                    </Button>
                  </div>
                ))
              )}
            </div>
          </Section>
        ) : null}

        {sourceType === "news" ? (
          <Section
            title="Trigger Conditions"
            note={
              schema?.notes?.groups ||
              "All conditions in a group must match; any group can trigger."
            }
          >
            {newsGroups.map((g, gi) => (
              <div
                key={g.id}
                className={GROUP_CARD}
              >
                <div className="flex items-center justify-between">
                  <p className="text-xs font-medium">Condition Group {gi + 1}</p>
                  {newsGroups.length > 1 ? (
                    <Button
                      type="button"
                      variant="destructive"
                      size="sm"
                      className="h-7 gap-1.5 text-destructive"
                      onClick={() =>
                        setNewsGroups((prev) =>
                          prev.filter((x) => x.id !== g.id),
                        )
                      }
                    >
                      <Trash2Icon className="size-3.5" />
                      Delete
                    </Button>
                  ) : null}
                </div>
                <Field label="Keywords" inline>
                  <Input
                    value={g.keywords}
                    onChange={(e) =>
                      setNewsGroups((prev) =>
                        prev.map((x) =>
                          x.id === g.id ? { ...x, keywords: e.target.value } : x,
                        ),
                      )
                    }
                    placeholder="Separate multiple keywords with commas"
                    className={FIELD_CONTROL}
                  />
                </Field>
                <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
                  <Label className="shrink-0 text-[10px] font-semibold tracking-[0.08em] text-muted-foreground uppercase">
                    Match Type
                  </Label>
                  <Select
                    value={g.matchType}
                    onValueChange={(v) =>
                      setNewsGroups((prev) =>
                        prev.map((x) =>
                          x.id === g.id ? { ...x, matchType: v } : x,
                        ),
                      )
                    }
                  >
                    <SelectTrigger
                      className={cn(
                        "w-[8.5rem] shrink-0 py-0 data-[size=default]:h-8",
                        FIELD_CONTROL_SM,
                      )}
                    >
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent position="popper" className="z-[100]">
                      {(schema?.match_types || [
                        { value: "contains", label: "Contains" },
                        { value: "exact", label: "Exact" },
                      ]).map((opt) => (
                        <SelectItem key={opt.value} value={opt.value}>
                          {opt.label}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                  <Label className="shrink-0 text-[10px] font-semibold tracking-[0.08em] text-muted-foreground uppercase">
                    News Score
                  </Label>
                  <Input
                    type="number"
                    min={1}
                    max={100}
                    value={g.newsScore}
                    onChange={(e) =>
                      setNewsGroups((prev) =>
                        prev.map((x) =>
                          x.id === g.id
                            ? { ...x, newsScore: e.target.value }
                            : x,
                        ),
                      )
                    }
                    placeholder="≥ score"
                    className={cn("w-[5.5rem] shrink-0", FIELD_CONTROL_SM)}
                  />
                </div>
              </div>
            ))}
            <Button
              type="button"
              variant="low"
              size="sm"
              className="w-full"
              onClick={() =>
                setNewsGroups((prev) => [
                  ...prev,
                  {
                    id: newId("g"),
                    keywords: "",
                    matchType: "contains",
                    newsScore: "70",
                  },
                ])
              }
            >
              + Add Condition Group
            </Button>
          </Section>
        ) : null}

        {sourceType === "market" ? (
          <Section
            title="Trigger Conditions"
            note={
              schema?.notes?.groups ||
              "All conditions in a group must match; any group can trigger."
            }
          >
            {marketGroups.map((g, gi) => (
              <div
                key={g.id}
                className={GROUP_CARD}
              >
                <div className="flex items-center justify-between">
                  <p className="text-xs font-medium">Condition Group {gi + 1}</p>
                  {marketGroups.length > 1 ? (
                    <Button
                      type="button"
                      variant="destructive"
                      size="sm"
                      className="h-7 gap-1.5 text-destructive"
                      onClick={() =>
                        setMarketGroups((prev) =>
                          prev.filter((x) => x.id !== g.id),
                        )
                      }
                    >
                      <Trash2Icon className="size-3.5" />
                      Delete
                    </Button>
                  ) : null}
                </div>
                {g.conditions.map((c) => (
                  <div
                    key={c.id}
                    className="grid w-full grid-cols-1 items-end gap-2 sm:grid-cols-[minmax(0,1fr)_5.75rem_minmax(0,6.5rem)_auto]"
                  >
                    <Field label="Metric" className="min-w-0">
                      <Select
                        value={c.metric}
                        onValueChange={(v) =>
                          setMarketGroups((prev) =>
                            prev.map((x) =>
                              x.id !== g.id
                                ? x
                                : {
                                    ...x,
                                    conditions: x.conditions.map((row) =>
                                      row.id === c.id
                                        ? { ...row, metric: v }
                                        : row,
                                    ),
                                  },
                            ),
                          )
                        }
                      >
                        <SelectTrigger className={cn(FIELD_CONTROL, "w-full")}>
                          <SelectValue />
                        </SelectTrigger>
                        <SelectContent
                          position="popper"
                          align="start"
                          collisionPadding={24}
                          className="z-[110] w-(--radix-select-trigger-width) min-w-(--radix-select-trigger-width)"
                        >
                          {(schema?.market_metrics || []).map((opt) => (
                            <SelectItem
                              key={opt.value}
                              value={opt.value}
                              className="whitespace-nowrap"
                            >
                              {opt.label}
                            </SelectItem>
                          ))}
                        </SelectContent>
                      </Select>
                    </Field>
                    <Field label="Window">
                      <Select
                        value={c.window}
                        onValueChange={(v) =>
                          setMarketGroups((prev) =>
                            prev.map((x) =>
                              x.id !== g.id
                                ? x
                                : {
                                    ...x,
                                    conditions: x.conditions.map((row) =>
                                      row.id === c.id
                                        ? { ...row, window: v }
                                        : row,
                                    ),
                                  },
                            ),
                          )
                        }
                      >
                        <SelectTrigger
                          className={cn(FIELD_CONTROL, "w-full max-w-[5.75rem]")}
                        >
                          <SelectValue />
                        </SelectTrigger>
                        <SelectContent
                          position="popper"
                          align="end"
                          collisionPadding={24}
                          className="z-[110] w-(--radix-select-trigger-width) min-w-0! max-w-[5.75rem]"
                        >
                          {(
                            schema?.windows || [
                              { value: "300", label: "5 min" },
                            ]
                          ).map((opt) => (
                            <SelectItem
                              key={String(opt.value)}
                              value={String(opt.value)}
                            >
                              {opt.label}
                            </SelectItem>
                          ))}
                        </SelectContent>
                      </Select>
                    </Field>
                    <Field label="Threshold">
                      <div className="flex items-center gap-2">
                        <Input
                          type="number"
                          value={c.threshold}
                          onChange={(e) =>
                            setMarketGroups((prev) =>
                              prev.map((x) =>
                                x.id !== g.id
                                  ? x
                                  : {
                                      ...x,
                                      conditions: x.conditions.map((row) =>
                                        row.id === c.id
                                          ? {
                                              ...row,
                                              threshold: e.target.value,
                                            }
                                          : row,
                                      ),
                                    },
                              ),
                            )
                          }
                          className={FIELD_CONTROL}
                        />
                        <span className="text-xs text-muted-foreground">%</span>
                      </div>
                    </Field>
                    {g.conditions.length > 1 ? (
                      <Button
                        type="button"
                        variant="destructive"
                        size="icon"
                        className="mb-0.5 size-9 shrink-0 text-destructive"
                        onClick={() =>
                          setMarketGroups((prev) =>
                            prev.map((x) =>
                              x.id !== g.id
                                ? x
                                : {
                                    ...x,
                                    conditions: x.conditions.filter(
                                      (row) => row.id !== c.id,
                                    ),
                                  },
                            ),
                          )
                        }
                      >
                        <Trash2Icon className="size-3.5" />
                      </Button>
                    ) : (
                      <span className="hidden sm:block sm:size-9" />
                    )}
                  </div>
                ))}
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  className="h-8 px-0 text-muted-foreground hover:text-foreground"
                  onClick={() =>
                    setMarketGroups((prev) =>
                      prev.map((x) =>
                        x.id !== g.id
                          ? x
                          : {
                              ...x,
                              conditions: [
                                ...x.conditions,
                                {
                                  id: newId("c"),
                                  metric:
                                    schema?.market_metrics?.[0]?.value ||
                                    "price_rise_pct",
                                  window: "300",
                                  threshold: "5",
                                },
                              ],
                            },
                      ),
                    )
                  }
                >
                  + Add Condition
                </Button>
              </div>
            ))}
            <Button
              type="button"
              variant="low"
              size="sm"
              className="w-full"
              onClick={() =>
                setMarketGroups((prev) => [
                  ...prev,
                  {
                    id: newId("g"),
                    conditions: [
                      {
                        id: newId("c"),
                        metric:
                          schema?.market_metrics?.[0]?.value ||
                          "price_rise_pct",
                        window: "300",
                        threshold: "5",
                      },
                    ],
                  },
                ])
              }
            >
              + Add Condition Group
            </Button>
          </Section>
        ) : null}

        {sourceType === "twitter" ? (
          <Section
            title="Trigger Conditions"
            note={
              schema?.notes?.groups ||
              "All conditions in a group must match; any group can trigger."
            }
          >
            {twitterGroups.map((g, gi) => (
              <div
                key={g.id}
                className={GROUP_CARD}
              >
                <div className="flex items-center justify-between">
                  <p className="text-xs font-medium">Condition Group {gi + 1}</p>
                  {twitterGroups.length > 1 ? (
                    <Button
                      type="button"
                      variant="destructive"
                      size="sm"
                      className="h-7 gap-1.5 text-destructive"
                      onClick={() =>
                        setTwitterGroups((prev) =>
                          prev.filter((x) => x.id !== g.id),
                        )
                      }
                    >
                      <Trash2Icon className="size-3.5" />
                      Delete
                    </Button>
                  ) : null}
                </div>
                <MultiSelectDropdown
                  label="Event Type"
                  options={schema?.twitter_event_types || []}
                  selected={g.eventTypes}
                  onChange={(next) =>
                    setTwitterGroups((prev) =>
                      prev.map((x) =>
                        x.id === g.id ? { ...x, eventTypes: next } : x,
                      ),
                    )
                  }
                  emptyHint="Select event types (optional)"
                />
                <Field label="Keywords" inline>
                  <Input
                    value={g.keywords}
                    onChange={(e) =>
                      setTwitterGroups((prev) =>
                        prev.map((x) =>
                          x.id === g.id
                            ? { ...x, keywords: e.target.value }
                            : x,
                        ),
                      )
                    }
                    placeholder="Tweet text keywords, comma separated, leave empty for all"
                    className={FIELD_CONTROL}
                  />
                </Field>
              </div>
            ))}
            <Button
              type="button"
              variant="low"
              size="sm"
              className="w-full"
              onClick={() =>
                setTwitterGroups((prev) => [
                  ...prev,
                  { id: newId("g"), eventTypes: [], keywords: "" },
                ])
              }
            >
              + Add Condition Group
            </Button>
          </Section>
        ) : null}

        </div>
        {actions}
      </form>
    </div>
  );
}

function Section({
  title,
  note,
  children,
}: {
  title: string;
  note?: string;
  children: ReactNode;
}) {
  return (
    <section className="space-y-3.5">
      <div className="flex items-end justify-between gap-3">
        <h3 className="text-[11px] font-semibold tracking-[0.1em] text-[var(--amber)]/75 uppercase">
          {title}
        </h3>
        {note ? (
          <p className="max-w-[60%] text-right text-[11px] leading-relaxed text-muted-foreground">
            {note}
          </p>
        ) : null}
      </div>
      <div className="space-y-3.5">{children}</div>
    </section>
  );
}

function Field({
  label,
  htmlFor,
  className,
  children,
  inline = false,
}: {
  label: string;
  htmlFor?: string;
  className?: string;
  children: ReactNode;
  /** Label and control on one row. */
  inline?: boolean;
}) {
  return (
    <div
      className={cn(
        inline ? "flex items-center gap-3" : "space-y-1.5",
        className,
      )}
    >
      <Label
        htmlFor={htmlFor}
        className={cn(
          "text-[10px] font-semibold tracking-[0.08em] text-muted-foreground uppercase",
          inline && "w-[5.5rem] shrink-0",
        )}
      >
        {label}
      </Label>
      {inline ? <div className="min-w-0 flex-1">{children}</div> : children}
    </div>
  );
}

function MultiSelectDropdown({
  label,
  options,
  selected,
  onChange,
  emptyHint,
  allOption = false,
}: {
  label: string;
  options: Array<{ value: string; label: string }>;
  selected: string[];
  onChange: (next: string[]) => void;
  emptyHint: string;
  /** Checked when nothing else is selected. Same payload as an empty list. */
  allOption?: boolean;
}) {
  const sortedOptions = useMemo(() => sortOptionsByLabel(options), [options]);

  const labelByValue = useMemo(() => {
    const map = new Map(sortedOptions.map((opt) => [opt.value, opt.label]));
    return map;
  }, [sortedOptions]);

  const summary = useMemo(() => {
    if (selected.length === 0) return allOption ? "All" : emptyHint;
    const names = selected
      .map((value) => labelByValue.get(value) || value)
      .filter(Boolean);
    if (names.length <= 2) return names.join(", ");
    return `${names.slice(0, 2).join(", ")} +${names.length - 2}`;
  }, [allOption, emptyHint, labelByValue, selected]);

  const allChecked = allOption && selected.length === 0;

  return (
    <Field label={label}>
      <DropdownMenu>
        <DropdownMenuTrigger asChild>
          <button
            type="button"
            className={cn(
              "flex h-10 w-full items-center justify-between gap-2 rounded-lg border border-black/[0.1] bg-black/[0.03] px-3 text-left text-sm transition-colors outline-none",
              "hover:bg-black/[0.05] focus-visible:border-black/20 focus-visible:ring-0",
              selected.length === 0 && !allOption && "text-muted-foreground",
            )}
          >
            <span className="min-w-0 truncate">{summary}</span>
            <ChevronDownIcon className="size-4 shrink-0 text-muted-foreground" />
          </button>
        </DropdownMenuTrigger>
        <DropdownMenuContent
          align="start"
          className="z-[100] w-(--radix-dropdown-menu-trigger-width) min-w-[12rem] border-border bg-[var(--black)]"
        >
          <DropdownMenuLabel className="flex items-center justify-between gap-2">
            <span>{label}</span>
            {selected.length > 0 ? (
              <button
                type="button"
                className="inline-flex items-center gap-1 text-[11px] font-normal text-muted-foreground transition-colors hover:text-foreground"
                onClick={(e) => {
                  e.preventDefault();
                  onChange([]);
                }}
              >
                <XIcon className="size-3" />
                Clear
              </button>
            ) : null}
          </DropdownMenuLabel>
          <DropdownMenuSeparator />
          <div className="max-h-52 overflow-y-auto">
            {allOption ? (
              <DropdownMenuCheckboxItem
                checked={allChecked}
                onSelect={(e) => e.preventDefault()}
                onCheckedChange={(checked) => {
                  if (checked) onChange([]);
                }}
                className="rounded-md"
              >
                All
              </DropdownMenuCheckboxItem>
            ) : null}
            {sortedOptions.length === 0 ? (
              allOption ? null : (
                <p className="px-2 py-3 text-xs text-muted-foreground">
                  No options available
                </p>
              )
            ) : (
              sortedOptions.map((opt) => {
                const checked = selected.includes(opt.value);
                return (
                  <DropdownMenuCheckboxItem
                    key={opt.value}
                    checked={checked}
                    onSelect={(e) => e.preventDefault()}
                    onCheckedChange={() =>
                      onChange(toggleInList(selected, opt.value))
                    }
                    className="rounded-md"
                  >
                    {opt.label}
                  </DropdownMenuCheckboxItem>
                );
              })
            )}
          </div>
        </DropdownMenuContent>
      </DropdownMenu>
    </Field>
  );
}
