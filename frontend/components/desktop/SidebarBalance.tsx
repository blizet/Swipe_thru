"use client";

import { useEffect, useState } from "react";
import { fetchUserWallet } from "@/lib/api";
import { useAuth } from "@/lib/auth";
import { useCpWallet } from "@/lib/settings/cpWallet";
import type { UserWallet } from "@/lib/types";

const usd = new Intl.NumberFormat("en-US", {
  style: "currency",
  currency: "USD",
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
});

const WALLET_POLL_MS = 60_000;

/**
 * The pUSD in this user's Polymarket Deposit Wallet on Polygon, read on-chain
 * by the server. `undefined` until the first answer, `null` when unreadable.
 */
function useDepositWallet(scope: string, active: boolean) {
  const [wallet, setWallet] = useState<{ scope: string; value: UserWallet | null }>();

  useEffect(() => {
    if (!active) return;
    let cancelled = false;
    const load = async () => {
      try {
        const value = await fetchUserWallet();
        if (!cancelled) setWallet({ scope, value });
      } catch {
        // Keep the last known balance rather than blanking it.
        if (!cancelled) setWallet((prev) => (prev?.scope === scope ? prev : { scope, value: null }));
      }
    };
    void load();
    const timer = window.setInterval(() => void load(), WALLET_POLL_MS);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [scope, active]);

  return wallet?.scope === scope ? wallet.value : undefined;
}

/**
 * Everything the user has: free pUSD in the wallet (their own and their agents'
 * unspent allocations, which share one wallet) plus what is in open trades.
 */
function walletTotals(wallet: UserWallet | null | undefined) {
  if (wallet === undefined || wallet === null) return null;
  if (!wallet.provisioned) return { cash: 0, deployed: 0, total: 0 };
  if (wallet.pusd_balance === null) return null;
  const cash = Number(wallet.pusd_balance);
  if (!Number.isFinite(cash)) return null;
  const deployed = Number(wallet.deployed_usd ?? 0);
  const safeDeployed = Number.isFinite(deployed) ? deployed : 0;
  return { cash, deployed: safeDeployed, total: cash + safeDeployed };
}

/**
 * Real money only: the pUSD in the user's Polymarket wallet plus the cost of
 * the shares their agents hold in open trades. Conduence Points (usage credits)
 * are not money and live under Billing; they appear here only as the
 * low-credit warning, because agents pause at the floor.
 */
export function SidebarBalance() {
  const { ready, enabled, signedIn, session } = useAuth();
  const scope = session?.user?.id || "anon";
  const active = ready && (!enabled || signedIn);
  const wallet = useDepositWallet(scope, active);
  const { status } = useCpWallet(scope, active);

  if (!active) return null;

  const available = Number(status?.available_cp || 0);
  const floor = Number(status?.floor_cp ?? 10);
  const low = Boolean(status) && (available <= floor || status?.warning === "floor");
  const totals = walletTotals(wallet);
  const title = totals
    ? `${usd.format(totals.cash)} free in your wallet + ${usd.format(totals.deployed)} in open trades`
    : "pUSD in your Polymarket wallet plus open trades";

  return (
    <div className="flex flex-col gap-2 pb-1">
      <div
        className="flex items-center rounded-xl border border-black/10 bg-white px-3 py-2.5"
        title={title}
      >
        <span className="min-w-0 flex-1 truncate text-[20px] font-semibold tracking-[-0.01em] tabular-nums text-[var(--ink-heading)]">
          {totals ? usd.format(totals.total) : "—"}
        </span>
      </div>

      {low ? (
        <p className="px-1 text-center text-[12.5px] leading-snug text-[var(--ink-muted)]">
          Credits ran low. Top up to keep your agents running.
        </p>
      ) : null}
    </div>
  );
}

export default SidebarBalance;
