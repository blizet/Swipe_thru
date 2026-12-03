"use client";

import { useCallback, useEffect, useState } from "react";
import { CircleAlert, CreditCard, Wallet } from "lucide-react";
import { useAuth } from "@/lib/auth";
import {
  fetchBillingStatus,
  fetchCpPayments,
  startTopupCheckout,
  type CpPayment,
  type CpWalletStatus,
} from "@/lib/api";
import { Button } from "@/components/ui/button";
import {
  SettingsAccessNotice,
  SettingsGroup,
  SettingsHeading,
  SettingsRow,
  SettingsWorkspace,
} from "@/components/desktop/SettingsWorkspace";
import { formatCp, formatUsd, formatWhen, meterLabel } from "@/components/desktop/settings/cpDisplay";
import {
  readPayments,
  readWallet,
  setSettingsCacheScope,
  writePayments,
  writeWallet,
} from "@/lib/settings/settingsCache";
import { primeCpWallet } from "@/lib/settings/cpWallet";

const TOPUP_PRESETS = [5, 30, 100] as const;

export default function BillingPage() {
  const { ready, enabled, session } = useAuth();
  const [wallet, setWallet] = useState<CpWalletStatus | null>(null);
  const [payments, setPayments] = useState<CpPayment[]>([]);
  const [loading, setLoading] = useState(true);
  const [paymentsLoading, setPaymentsLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [pending, setPending] = useState(false);
  const [toppingUp, setToppingUp] = useState(false);
  const [topupUsd, setTopupUsd] = useState(5);

  const loadLists = useCallback(async () => {
    const history = await Promise.allSettled([fetchCpPayments({ limit: 50 })]);
    const paymentsResult = history[0];
    return {
      payments:
        paymentsResult.status === "fulfilled" ? paymentsResult.value.payments : [],
      listError:
        paymentsResult.status === "rejected" ? paymentsResult.reason : null,
    };
  }, []);

  useEffect(() => {
    if (!ready) return;
    if (!enabled || !session) {
      setLoading(false);
      setPaymentsLoading(false);
      return;
    }
    let cancelled = false;
    const userId = session.user.id;
    setSettingsCacheScope(userId);
    const cachedData = Promise.all([readWallet(), readPayments()]);
    const params = new URLSearchParams(window.location.search);
    const redirectState = params.get("billing");
    // The pricing page's Beta button arrives with the plan's opening credit.
    const requestedUsd = Number(params.get("amount"));
    if (Number.isInteger(requestedUsd) && requestedUsd > 0) setTopupUsd(requestedUsd);
    const attempts = redirectState === "success" ? 8 : 1;
    setPending(redirectState === "success");
    setLoading(true);
    setError(null);

    async function poll() {
      const [cachedWallet, cachedPayments] = await cachedData;
      if (cancelled) return;
      if (cachedWallet) setWallet(cachedWallet);
      if (cachedPayments) {
        setPayments(cachedPayments);
        setPaymentsLoading(false);
      }
      if (cachedWallet || cachedPayments) setLoading(false);

      try {
        const status = await fetchBillingStatus();
        if (cancelled) return;
        setWallet(status);
        void writeWallet(status);
        primeCpWallet(userId, status);
        setLoading(false);
      } catch (err) {
        if (!cancelled) {
          setError(err instanceof Error ? err.message : "Could not load billing.");
          setLoading(false);
          setPaymentsLoading(false);
        }
        return;
      }

      for (let attempt = 0; attempt < attempts; attempt += 1) {
        try {
          const lists = await loadLists();
          if (cancelled) return;
          setPayments(lists.payments);
          void writePayments(lists.payments);
          if (lists.listError) {
            setError(
              lists.listError instanceof Error
                ? lists.listError.message
                : "Could not load payment history.",
            );
          }
          const credited = lists.payments.some(
            (row) => row.status === "paid" && Number(row.cp) > 0,
          );
          if (redirectState !== "success" || credited || attempt === attempts - 1) {
            if (credited) setPending(false);
            break;
          }
        } catch (err) {
          if (!cancelled) {
            setError(err instanceof Error ? err.message : "Could not load billing.");
          }
          break;
        }
        await new Promise((resolve) => window.setTimeout(resolve, 1500));
      }
      if (!cancelled) setPaymentsLoading(false);
      if (!cancelled && redirectState) {
        window.history.replaceState({}, "", "/settings/billing");
      }
    }

    void poll();
    return () => {
      cancelled = true;
    };
  }, [ready, enabled, session?.user?.id, loadLists]);

  async function topup() {
    setToppingUp(true);
    setError(null);
    try {
      await startTopupCheckout({ amountUsd: topupUsd });
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not start checkout.");
      setToppingUp(false);
    }
  }

  const minTopupUsd = wallet?.min_topup_usd ?? 5;
  const maxTopupUsd = wallet?.max_topup_usd ?? 1000;
  const cpPerUsd = wallet?.cp_per_usd ?? 200;
  const topupValid =
    Number.isInteger(topupUsd) && topupUsd >= minTopupUsd && topupUsd <= maxTopupUsd;
  const previewCp = topupValid ? topupUsd * cpPerUsd : 0;
  return (
    <SettingsWorkspace title="Billing" description="Credits, recharge, and payment history">
      {!ready ? (
        <p className="px-5 py-8 text-sm text-muted-foreground sm:px-8">Loading CP wallet…</p>
      ) : !enabled || !session ? (
        <SettingsAccessNotice area="billing" />
      ) : (
        <div className="mx-auto flex w-full max-w-5xl flex-col gap-9 px-5 py-7 sm:px-8 sm:py-9 lg:gap-11">
          {error ? (
            <div role="alert" className="flex items-start gap-2.5 rounded-xl border border-destructive/20 bg-destructive/5 px-4 py-3 text-sm text-destructive">
              <CircleAlert className="mt-0.5 size-4 shrink-0" aria-hidden="true" />
              <span>{error}</span>
            </div>
          ) : null}

          <section className="space-y-4">
            <SettingsHeading
              title="Credit balance"
              description="A clear view of the compute credits available to your agents."
            />
            <SettingsGroup>
              <div className="grid gap-7 px-5 py-6 sm:px-7 sm:py-7">
                <div className="min-w-0">
                  <div className="flex items-center gap-2 text-[11px] font-semibold uppercase tracking-[0.12em] text-muted-foreground">
                    <Wallet className="size-4" aria-hidden="true" />
                    Available CP
                  </div>
                  <p className="mt-4 flex flex-wrap items-baseline gap-2 text-5xl font-semibold leading-none tracking-tight text-foreground tabular-nums sm:text-6xl">
                    {loading && wallet == null ? "…" : formatCp(wallet?.available_cp)}
                    <span className="text-base font-medium tracking-normal text-muted-foreground">CP</span>
                  </p>
                  <p className="mt-3 text-sm text-muted-foreground">
                    Your current balance for active compute.
                  </p>
                </div>

              </div>
              <SettingsRow label="Total granted" hint="Credits added to this account over time.">
                <span className="text-sm font-medium tabular-nums text-foreground">
                  {formatCp(wallet?.lifetime_granted_cp)} CP
                </span>
              </SettingsRow>
              {pending ? (
                <div role="status" className="flex items-start gap-2.5 px-5 py-4 text-sm text-muted-foreground sm:px-7">
                  <span className="mt-1.5 size-2 shrink-0 animate-pulse rounded-full bg-foreground/60" aria-hidden="true" />
                  <span>Payment received by Stripe. Waiting for the verified webhook to credit CP…</span>
                </div>
              ) : null}
            </SettingsGroup>
          </section>

          <section className="space-y-4">
            <SettingsHeading
              title="Recharge"
              description={`Rate card v${wallet?.rate_card_version || "1"}: charged for active compute only. Purchased CP does not expire.`}
            />
            <SettingsGroup className="divide-y-0">
              <div className="px-5 py-6 sm:px-7 sm:py-7">
                <div>
                  <h3 className="text-sm font-semibold text-foreground">Choose an amount</h3>
                  <p className="mt-1 text-[13px] text-muted-foreground">
                    Select a quick amount or enter whole dollars from ${minTopupUsd} to ${maxTopupUsd}.
                    {topupValid ? ` $${topupUsd} gives you ${formatCp(previewCp)} CP.` : ""}
                  </p>
                </div>
                <div className="mt-5 grid items-end gap-3 sm:grid-cols-[minmax(0,1fr)_minmax(120px,0.45fr)_minmax(185px,0.55fr)]">
                  <div className="min-w-0">
                    <p className="mb-2 text-xs font-medium text-muted-foreground">Quick amounts</p>
                    <div className="grid grid-cols-3 gap-2" role="group" aria-label="Quick recharge amounts">
                    {TOPUP_PRESETS.filter(
                      (preset) => preset >= minTopupUsd && preset <= maxTopupUsd,
                    ).map((preset) => {
                      const selected = topupUsd === preset;
                      return (
                        <button
                          key={preset}
                          type="button"
                          aria-pressed={selected}
                          className={`h-11 rounded-lg border px-2 text-sm font-medium tabular-nums transition-colors focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-foreground ${
                            selected
                              ? "border-black bg-white text-foreground"
                              : "border-black/15 bg-white text-foreground hover:border-foreground/40 hover:bg-black/[0.025]"
                          }`}
                          onClick={() => setTopupUsd(preset)}
                        >
                          ${preset}
                        </button>
                      );
                    })}
                    </div>
                  </div>
                  <div className="min-w-0">
                    <label htmlFor="billing-custom-amount" className="mb-2 block text-xs font-medium text-muted-foreground">Custom amount (USD)</label>
                    <div className="relative">
                      <span className="pointer-events-none absolute inset-y-0 left-3 flex items-center text-sm text-muted-foreground">$</span>
                      <input
                        id="billing-custom-amount"
                        type="number"
                        inputMode="numeric"
                        min={minTopupUsd}
                        max={maxTopupUsd}
                        step={1}
                        value={topupUsd}
                        onChange={(event) => setTopupUsd(Number(event.target.value))}
                        className="h-11 w-full rounded-lg border border-black/15 bg-white pr-4 pl-7 text-sm font-medium tabular-nums text-foreground outline-none transition-colors focus:border-foreground/50"
                      />
                    </div>
                  </div>
                  <Button
                    className="h-11 w-full shrink-0"
                    disabled={toppingUp || !topupValid}
                    onClick={() => void topup()}
                  >
                    {toppingUp
                      ? "Opening…"
                      : topupValid
                        ? `Add ${formatCp(previewCp)} CP`
                        : `Minimum $${minTopupUsd}`}
                  </Button>
                </div>
                {!topupValid ? (
                  <p className="mt-2 text-xs text-destructive" role="status">
                    Enter a whole-dollar amount between ${minTopupUsd} and ${maxTopupUsd}.
                  </p>
                ) : null}
              </div>
            </SettingsGroup>
          </section>

          <section className="space-y-4">
            <SettingsHeading
              title="Payments"
              description="Verified Stripe checkouts appear here after the signed webhook settles."
            />
            <SettingsGroup className="divide-y-0">
              {payments.length === 0 ? paymentsLoading ? (
                <p className="px-5 py-8 text-center text-sm text-muted-foreground" role="status">
                  Loading payment history…
                </p>
              ) : (
                <div className="flex flex-col items-center px-5 py-10 text-center">
                  <div className="flex size-11 items-center justify-center rounded-xl border border-black/[0.08] bg-black/[0.025]">
                    <CreditCard className="size-5 text-muted-foreground" aria-hidden="true" />
                  </div>
                  <p className="mt-3 text-sm font-medium text-foreground">No payments yet</p>
                  <p className="mt-1 text-[13px] text-muted-foreground">Verified Stripe payments will appear here.</p>
                </div>
              ) : (
                <div className="overflow-x-auto">
                  <table className="w-full min-w-[620px] text-sm">
                  <caption className="sr-only">Verified Stripe payment history</caption>
                  <thead>
                    <tr className="border-b border-black/[0.08] bg-black/[0.025] text-left text-[11px] font-medium uppercase tracking-[0.08em] text-muted-foreground">
                      <th className="px-5 py-3 font-medium">Date</th>
                      <th className="px-5 py-3 font-medium">Type</th>
                      <th className="px-5 py-3 text-right font-medium">Amount</th>
                      <th className="px-5 py-3 text-right font-medium">CP</th>
                      <th className="px-5 py-3 text-right font-medium">Receipt</th>
                    </tr>
                  </thead>
                  <tbody>
                    {payments.map((row) => {
                      const typeLabel = row.label?.trim() || meterLabel(row.status);
                      const status = row.status?.trim() || "";
                      const showStatus =
                        status.length > 0 &&
                        status.toLowerCase() !== typeLabel.toLowerCase();
                      return (
                      <tr
                        key={row.payment_id || row.reference}
                        className="border-b border-black/[0.06] transition-colors last:border-b-0 hover:bg-black/[0.02]"
                      >
                        <td className="whitespace-nowrap px-5 py-3.5 text-muted-foreground">
                          {formatWhen(row.created_at)}
                        </td>
                        <td className="px-5 py-3.5 font-medium text-foreground">
                          <span className="whitespace-nowrap">{typeLabel}</span>
                          {showStatus ? (
                            <span className="ml-2 inline-flex rounded-md border border-black/[0.08] bg-black/[0.025] px-1.5 py-0.5 text-[11px] font-normal text-muted-foreground">
                              {status}
                            </span>
                          ) : null}
                        </td>
                        <td className="px-5 py-3.5 text-right tabular-nums text-foreground">
                          {formatUsd(row.amount_cents, row.currency)}
                        </td>
                        <td className="px-5 py-3.5 text-right font-medium tabular-nums text-foreground">
                          {row.cp > 0 ? "+" : ""}
                          {formatCp(row.cp)}
                        </td>
                        <td className="px-5 py-3.5 text-right">
                          {row.receipt_url ? (
                            <a
                              href={row.receipt_url}
                              target="_blank"
                              rel="noreferrer"
                              className="text-[12px] font-medium text-foreground underline decoration-black/30 underline-offset-2 hover:decoration-foreground"
                            >
                              Receipt
                            </a>
                          ) : (
                            <span className="text-muted-foreground">—</span>
                          )}
                        </td>
                      </tr>
                      );
                    })}
                  </tbody>
                  </table>
                </div>
              )}
            </SettingsGroup>
          </section>
        </div>
      )}
    </SettingsWorkspace>
  );
}
