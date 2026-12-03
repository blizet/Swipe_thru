"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useAuth } from "@/lib/auth";
import {
  fetchBillingStatus,
  fetchCpUsage,
  fetchCpUsageSummary,
  type CpLedgerEntry,
  type CpUsageService,
  type CpUsageSummary,
  type CpWalletStatus,
} from "@/lib/api";
import { Button } from "@/components/ui/button";
import { ServiceUsageChart } from "@/components/desktop/settings/ServiceUsageChart";
import {
  SettingsAccessNotice,
  SettingsGroup,
  SettingsHeading,
  SettingsWorkspace,
} from "@/components/desktop/SettingsWorkspace";
import {
  breakdownText,
  formatCp,
  formatWhen,
  meterLabel,
  unitsText,
} from "@/components/desktop/settings/cpDisplay";
import {
  readUsage,
  readUsageSummary,
  readWallet,
  setSettingsCacheScope,
  writeUsage,
  writeUsageSummary,
  writeWallet,
} from "@/lib/settings/settingsCache";

type UsageServiceTotal = {
  key: CpUsageService;
  label: string;
  cp: number;
};

const USAGE_SERVICES: Omit<UsageServiceTotal, "cp">[] = [
  { key: "tokens", label: "Model tokens" },
  { key: "tools", label: "Tool calls" },
  { key: "events", label: "NewsLiquid events" },
  { key: "sandbox", label: "Sandbox" },
  { key: "other", label: "Other" },
];

/** A hung request must not leave the page stuck on "Loading usage…". */
const REQUEST_TIMEOUT_MS = 20_000;
const ACTIVITY_PAGE_SIZE = 25;

function dedupeLedgerEntries(entries: CpLedgerEntry[]): CpLedgerEntry[] {
  const seen = new Set<string>();
  const unique: CpLedgerEntry[] = [];
  for (const entry of entries) {
    const id = entry.entry_id;
    if (id) {
      if (seen.has(id)) continue;
      seen.add(id);
    }
    unique.push(entry);
  }
  return unique;
}

function withTimeout<T>(promise: Promise<T>, ms: number): Promise<T> {
  return new Promise<T>((resolve, reject) => {
    const timer = window.setTimeout(
      () => reject(new Error("Request timed out.")),
      ms,
    );
    promise.then(
      (value) => {
        window.clearTimeout(timer);
        resolve(value);
      },
      (err: unknown) => {
        window.clearTimeout(timer);
        reject(err);
      },
    );
  });
}

export default function UsagePage() {
  const { ready, enabled, session } = useAuth();
  const [wallet, setWallet] = useState<CpWalletStatus | null>(null);
  const [entries, setEntries] = useState<CpLedgerEntry[]>([]);
  const [usageSummary, setUsageSummary] = useState<CpUsageSummary | null>(null);
  const [nextOffset, setNextOffset] = useState(0);
  const [hasMore, setHasMore] = useState(false);
  const [activityLoading, setActivityLoading] = useState(true);
  const [summaryLoading, setSummaryLoading] = useState(true);
  const [loadingMore, setLoadingMore] = useState(false);
  const [activityError, setActivityError] = useState<string | null>(null);
  const loadingMoreRef = useRef(false);
  const loadMoreTriggerRef = useRef<HTMLDivElement | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async (offset = 0) => {
    const [usage, summary] = await Promise.allSettled([
      fetchCpUsage({ limit: ACTIVITY_PAGE_SIZE, offset }),
      fetchCpUsageSummary(),
    ]);
    return {
      usage: usage.status === "fulfilled" ? usage.value : null,
      summary: summary.status === "fulfilled" ? summary.value : null,
      listError: usage.status === "rejected" ? usage.reason : null,
    };
  }, []);

  useEffect(() => {
    if (!ready) return;
    const userId = session?.user?.id;
    if (!enabled || !userId) return;
    let cancelled = false;
    setSettingsCacheScope(userId);
    const cachedPromise = Promise.all([
      readWallet(),
      readUsage(),
      readUsageSummary(),
    ]);
    const networkPromise = Promise.allSettled([
      withTimeout(fetchBillingStatus(), REQUEST_TIMEOUT_MS),
      withTimeout(load(0), REQUEST_TIMEOUT_MS),
    ]);

    async function runBoot() {
      const [cachedWallet, cachedEntries, cachedSummary] = await cachedPromise;
      if (cancelled) return;
      const dedupedCache = cachedEntries
        ? dedupeLedgerEntries(cachedEntries).slice(0, ACTIVITY_PAGE_SIZE)
        : [];
      if (cachedWallet) setWallet(cachedWallet);
      if (cachedEntries) {
        setEntries(dedupedCache);
        setNextOffset(dedupedCache.length);
        setHasMore(dedupedCache.length === ACTIVITY_PAGE_SIZE);
        setActivityLoading(false);
      }
      if (cachedSummary) {
        setUsageSummary(cachedSummary);
        setSummaryLoading(false);
      }
      if (cachedWallet || cachedEntries || cachedSummary) setLoading(false);

      // Wallet status and the ledger load in parallel; either one failing
      // (or timing out) must not block the other from painting.
      const [statusRes, listsRes] = await networkPromise;
      if (cancelled) return;
      setError(null);
      setActivityError(null);

      if (statusRes.status === "fulfilled") {
        setWallet(statusRes.value);
        void writeWallet(statusRes.value);
      } else if (statusRes.reason instanceof Error) {
        setError(statusRes.reason.message);
      }

      if (listsRes.status === "fulfilled") {
        const lists = listsRes.value;
        if (lists.usage) {
          const nextEntries = dedupeLedgerEntries(lists.usage.entries);
          setEntries(nextEntries);
          setNextOffset(lists.usage.offset + lists.usage.entries.length);
          setHasMore(lists.usage.entries.length === ACTIVITY_PAGE_SIZE);
          void writeUsage(nextEntries);
        }
        if (lists.summary) {
          setUsageSummary(lists.summary);
          void writeUsageSummary(lists.summary);
        }
        if (lists.listError) {
          setActivityError(
            lists.listError instanceof Error
              ? lists.listError.message
              : "Could not load usage.",
          );
        }
      } else if (listsRes.reason instanceof Error) {
        setActivityError(listsRes.reason.message);
      }

      setActivityLoading(false);
      setSummaryLoading(false);
      setLoading(false);
    }

    void runBoot();
    return () => {
      cancelled = true;
    };
  }, [ready, enabled, session?.user?.id, load]);

  const loadMore = useCallback(async () => {
    if (loadingMoreRef.current || activityLoading || !hasMore) return;
    loadingMoreRef.current = true;
    setLoadingMore(true);
    setActivityError(null);
    try {
      const usage = await withTimeout(
        fetchCpUsage({ limit: ACTIVITY_PAGE_SIZE, offset: nextOffset }),
        REQUEST_TIMEOUT_MS,
      );
      const merged = dedupeLedgerEntries([...entries, ...usage.entries]);
      setEntries(merged);
      void writeUsage(merged.slice(0, ACTIVITY_PAGE_SIZE));
      setNextOffset(usage.offset + usage.entries.length);
      setHasMore(usage.entries.length === ACTIVITY_PAGE_SIZE);
    } catch (err) {
      setActivityError(
        err instanceof Error ? err.message : "Could not load more usage.",
      );
    } finally {
      loadingMoreRef.current = false;
      setLoadingMore(false);
    }
  }, [activityLoading, entries, hasMore, nextOffset]);

  useEffect(() => {
    const trigger = loadMoreTriggerRef.current;
    if (
      !trigger ||
      !hasMore ||
      activityLoading ||
      loadingMore ||
      activityError ||
      typeof IntersectionObserver === "undefined"
    ) return;
    const observer = new IntersectionObserver(
      ([entry]) => {
        if (entry.isIntersecting) void loadMore();
      },
      { rootMargin: "200px" },
    );
    observer.observe(trigger);
    return () => observer.disconnect();
  }, [activityError, activityLoading, hasMore, loadMore, loadingMore]);

  // Server-side aggregate over the whole ledger. Summing the loaded page here
  // is what made the table read a partial total next to lifetime spend.
  const usageByService = useMemo<UsageServiceTotal[]>(() => {
    const totals = new Map<CpUsageService, number>(
      (usageSummary?.services || []).map((row) => [
        row.service,
        Math.abs(Number(row.cp || 0)),
      ]),
    );
    return USAGE_SERVICES.map((service) => ({
      ...service,
      cp: totals.get(service.key) || 0,
    }));
  }, [usageSummary]);
  const usageTotal = usageByService.reduce((sum, service) => sum + service.cp, 0);
  const visibleUsage = usageByService.filter((service) => service.cp > 0);
  return (
    <SettingsWorkspace
      title="Usage"
      description="See where your CP goes and review every movement."
    >
      {!ready ? (
        <p className="px-5 py-8 text-sm text-muted-foreground sm:px-8">
          Loading usage…
        </p>
      ) : !enabled || !session ? (
        <SettingsAccessNotice area="usage" />
      ) : loading ? (
        <p className="px-5 py-8 text-sm text-muted-foreground sm:px-8">
          Loading usage…
        </p>
      ) : (
        <div className="mx-auto flex w-full max-w-5xl flex-col gap-9 px-4 py-6 sm:px-7 sm:py-8 lg:gap-11 lg:px-10">
          {error ? (
            <div
              role="alert"
              className="rounded-xl border border-destructive/20 bg-destructive/5 px-4 py-3 text-sm text-destructive"
            >
              {error}
            </div>
          ) : null}

          <section className="flex flex-wrap items-end justify-between gap-x-5 gap-y-2 border-b border-border/60 pb-4">
            <SettingsHeading
              title="Agents"
              description={`Scheduling requires at least ${wallet?.floor_cp ?? 10} CP.`}
            />
            <p className="text-sm font-medium text-foreground">
              {wallet
                ? `${wallet.active_agents} active${
                    wallet.paused_low_cp_agents > 0
                      ? ` · ${wallet.paused_low_cp_agents} paused for low CP`
                      : ""
                  }`
                : "Loading agent details…"}
            </p>
          </section>

          <section className="space-y-2" aria-labelledby="usage-services">
            <SettingsHeading id="usage-services" title="Usage breakdown" />
            <div>
              {usageSummary && visibleUsage.length ? (
                <ServiceUsageChart services={visibleUsage} total={usageTotal} />
              ) : (
                <p className="py-5 text-sm leading-relaxed text-muted-foreground">
                  {summaryLoading && !usageSummary
                    ? "Loading service totals…"
                    : usageSummary
                      ? "No CP usage has been recorded yet."
                      : "Usage totals are unavailable right now. Individual entries are still listed below."}
                </p>
              )}
            </div>
          </section>

          <section className="space-y-4" aria-labelledby="usage-activity">
            <div className="flex flex-wrap items-end justify-between gap-3">
              <SettingsHeading
                id="usage-activity"
                title="Activity"
                description="Individual CP movements, newest first."
              />
              {typeof usageSummary?.entry_count === "number" ? (
                <p className="text-sm font-medium tabular-nums text-muted-foreground">
                  Total - {usageSummary.entry_count}
                </p>
              ) : null}
            </div>
            <SettingsGroup>
              {entries.length === 0 ? (
                <p
                  className="px-5 py-6 text-sm text-muted-foreground"
                  role={activityLoading ? "status" : undefined}
                >
                  {activityLoading
                    ? "Loading activity…"
                    : activityError
                      ? "Activity is unavailable right now."
                      : "No CP movements yet."}
                </p>
              ) : (
                <>
                  <div className="divide-y divide-border xl:hidden">
                    {entries.map((entry, index) => {
                      const detail = [
                        entry.surface,
                        unitsText(entry),
                        breakdownText(entry),
                      ]
                        .filter(Boolean)
                        .join(" · ");
                      return (
                        <div key={`activity-card-${entry.entry_id ?? "row"}-${index}`} className="px-4 py-4 sm:px-5">
                          <div className="flex items-start justify-between gap-4">
                            <div className="min-w-0">
                              <p className="text-[13px] font-medium text-foreground">
                                {meterLabel(entry.meter_key)}
                              </p>
                              <p className="mt-1 text-[11px] text-muted-foreground">
                                {formatWhen(entry.created_at)}
                              </p>
                            </div>
                            <span className="shrink-0 font-mono text-[13px] font-medium tabular-nums text-foreground">
                              {entry.cp > 0 ? "+" : ""}
                              {formatCp(entry.cp)} CP
                            </span>
                          </div>
                          <p className="mt-3 break-words text-[12px] leading-relaxed text-muted-foreground">
                            {detail || "—"}
                          </p>
                          <div className="mt-3 flex items-center justify-between gap-3 border-t border-border/60 pt-3 text-[11px] text-muted-foreground">
                            <span>Balance after</span>
                            <span className="font-mono tabular-nums">
                              {formatCp(entry.balance_after_cp)} CP
                            </span>
                          </div>
                        </div>
                      );
                    })}
                  </div>

                  <div className="overflow-x-auto max-xl:hidden">
                    <table className="w-full min-w-[720px] text-[13px]">
                      <thead>
                        <tr className="border-b border-border bg-secondary/50 text-left text-[11px] font-medium uppercase tracking-[0.08em] text-muted-foreground">
                          <th className="whitespace-nowrap px-5 py-3 font-medium">Date</th>
                          <th className="px-4 py-3 font-medium">Type</th>
                          <th className="px-4 py-3 font-medium">Detail</th>
                          <th className="whitespace-nowrap px-4 py-3 text-right font-medium">CP</th>
                          <th className="whitespace-nowrap px-5 py-3 text-right font-medium">Balance</th>
                        </tr>
                      </thead>
                      <tbody>
                        {entries.map((entry, index) => {
                          const detail = [
                            entry.surface,
                            unitsText(entry),
                            breakdownText(entry),
                          ]
                            .filter(Boolean)
                            .join(" · ");
                          return (
                            <tr key={`activity-row-${entry.entry_id ?? "row"}-${index}`} className="border-b border-border/60 last:border-b-0">
                              <td className="whitespace-nowrap px-5 py-4 text-muted-foreground">
                                {formatWhen(entry.created_at)}
                              </td>
                              <td className="px-4 py-4 font-medium text-foreground">
                                {meterLabel(entry.meter_key)}
                              </td>
                              <td className="max-w-[300px] break-words px-4 py-4 text-[12px] leading-relaxed text-muted-foreground">
                                {detail || "—"}
                              </td>
                              <td className="whitespace-nowrap px-4 py-4 text-right font-mono tabular-nums text-foreground">
                                {entry.cp > 0 ? "+" : ""}
                                {formatCp(entry.cp)}
                              </td>
                              <td className="whitespace-nowrap px-5 py-4 text-right font-mono tabular-nums text-muted-foreground">
                                {formatCp(entry.balance_after_cp)}
                              </td>
                            </tr>
                          );
                        })}
                      </tbody>
                    </table>
                  </div>
                </>
              )}
            </SettingsGroup>
            {activityError ? (
              <p role="alert" className="text-center text-sm text-destructive">
                {activityError}
              </p>
            ) : null}
            {entries.length > 0 && hasMore ? (
              <div ref={loadMoreTriggerRef} className="flex justify-center pt-1">
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  onClick={() => void loadMore()}
                  disabled={activityLoading || loadingMore}
                >
                  {activityLoading || loadingMore ? "Loading activity…" : "Load more activity"}
                </Button>
              </div>
            ) : null}
          </section>
        </div>
      )}
    </SettingsWorkspace>
  );
}
