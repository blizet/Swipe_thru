"use client";

import { useCallback, useEffect, useState } from "react";
import { AlertTriangle, Loader2, Plus, RefreshCw } from "lucide-react";
import {
  bindWithdrawAddress,
  fetchTreasuryPortfolio,
  openTreasuryAccounts,
  syncTreasury,
  withdrawFromTreasury,
} from "@/lib/api";
import { Button } from "@/components/ui/button";
import {
  SettingsGroup,
  SettingsRow,
} from "@/components/desktop/SettingsWorkspace";
import AddFundsModal from "@/components/desktop/treasury/AddFundsModal";
import type {
  TreasuryAccount,
  TreasuryMovement,
  TreasuryPortfolio,
} from "@/lib/types";

const EVM_ADDRESS_RE = /^0x[0-9a-fA-F]{40}$/;

const KIND_LABEL: Record<TreasuryMovement["kind"], string> = {
  withdrawal: "Withdrawal",
};

const STATUS_LABEL: Record<TreasuryMovement["status"], string> = {
  pending: "Starting",
  signed: "Signed",
  submitted: "Sending",
  confirmed: "Done",
  failed: "Failed",
  needs_review: "Under review",
};

function usd(value: string | null | undefined): string {
  if (value === null || value === undefined || value === "") return "—";
  const amount = Number(value);
  return Number.isFinite(amount) ? `$${amount.toFixed(2)}` : "—";
}

function short(address: string): string {
  return address.length > 12
    ? `${address.slice(0, 6)}…${address.slice(-4)}`
    : address;
}

function newKey(): string {
  return typeof crypto !== "undefined" && "randomUUID" in crypto
    ? crypto.randomUUID()
    : `${Date.now()}-${Math.random().toString(36).slice(2)}`;
}

function AccountWithdraw({
  account,
  enabled,
  onDone,
}: {
  account: TreasuryAccount;
  enabled: boolean;
  onDone: () => Promise<void>;
}) {
  const [bindInput, setBindInput] = useState("");
  const [amount, setAmount] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [key, setKey] = useState(newKey);

  const bind = async (): Promise<void> => {
    const address = bindInput.trim();
    if (!EVM_ADDRESS_RE.test(address)) {
      setError("That is not an EVM address.");
      return;
    }
    setBusy(true);
    setError(null);
    try {
      await bindWithdrawAddress(address);
      setBindInput("");
      await onDone();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not bind the address.");
    } finally {
      setBusy(false);
    }
  };

  const withdraw = async (): Promise<void> => {
    const value = amount.trim();
    if (!value || Number(value) <= 0) {
      setError("Enter an amount greater than 0.");
      return;
    }
    setBusy(true);
    setError(null);
    try {
      await withdrawFromTreasury(value, key);
      setAmount("");
      setKey(newKey());
      await onDone();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Withdrawal failed.");
    } finally {
      setBusy(false);
    }
  };

  if (!account.withdraw_to) {
    return (
      <div className="space-y-1">
        <div className="flex items-center justify-end gap-2">
          <input
            type="text"
            value={bindInput}
            onChange={(event) => setBindInput(event.target.value)}
            placeholder="Your 0x address"
            className="h-8 w-48 rounded-md border border-black/15 bg-transparent px-2.5 font-mono text-xs text-foreground outline-none placeholder:text-muted-foreground focus-visible:border-black/35"
          />
          <Button
            type="button"
            size="sm"
            disabled={busy || !bindInput.trim()}
            onClick={() => void bind()}
          >
            {busy ? "Binding…" : "Bind"}
          </Button>
        </div>
        <p className="text-[11px] text-muted-foreground">
          Withdrawals can only ever go to this address. It can be set once.
        </p>
        {error ? <p className="text-xs text-destructive">{error}</p> : null}
      </div>
    );
  }

  return (
    <div className="space-y-1">
      <div className="flex items-center justify-end gap-2">
        <input
          type="text"
          inputMode="decimal"
          value={amount}
          onChange={(event) => setAmount(event.target.value)}
          placeholder={`Amount in ${account.asset}`}
          disabled={!enabled}
          className="h-8 w-32 rounded-md border border-black/15 bg-transparent px-2.5 text-sm text-foreground outline-none placeholder:text-muted-foreground focus-visible:border-black/35 disabled:opacity-50"
        />
        <Button
          type="button"
          size="sm"
          disabled={!enabled || busy || !amount.trim() || account.blocked}
          onClick={() => void withdraw()}
        >
          {busy ? "Sending…" : "Withdraw"}
        </Button>
      </div>
      <p className="text-[11px] text-muted-foreground">
        To <code className="font-mono text-foreground">{short(account.withdraw_to)}</code>
        {" on Polygon."}
        {enabled ? "" : " Withdrawals are not enabled on this server yet."}
      </p>
      {error ? <p className="text-xs text-destructive">{error}</p> : null}
    </div>
  );
}

/**
 * The user's Polymarket cash: what is available, what is reserved, what is
 * moving, and how to add more.
 *
 * The cash is the user's own Deposit Wallet on Polygon; a deposit is credited
 * once the server has seen it on-chain.
 */
export default function PortfolioPanel() {
  const [portfolio, setPortfolio] = useState<TreasuryPortfolio | null>(null);
  const [loading, setLoading] = useState(true);
  const [syncing, setSyncing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [adding, setAdding] = useState(false);

  const load = useCallback(async (): Promise<void> => {
    try {
      setPortfolio(await fetchTreasuryPortfolio());
      setError(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not load your portfolio.");
    }
  }, []);

  useEffect(() => {
    let cancelled = false;
    fetchTreasuryPortfolio()
      .then((next) => {
        if (cancelled) return;
        setPortfolio(next);
        setError(null);
      })
      .catch((err: unknown) => {
        if (!cancelled) {
          setError(err instanceof Error ? err.message : "Could not load your portfolio.");
        }
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, []);

  const refresh = async (): Promise<void> => {
    setSyncing(true);
    setError(null);
    try {
      setPortfolio(await syncTreasury());
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not refresh your balances.");
    } finally {
      setSyncing(false);
    }
  };

  const provision = async (): Promise<void> => {
    setPortfolio(await openTreasuryAccounts());
  };

  if (loading) {
    return (
      <SettingsGroup>
        <div className="flex items-center gap-2 px-5 py-5 text-sm text-muted-foreground sm:px-6">
          <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
          Loading…
        </div>
      </SettingsGroup>
    );
  }

  if (!portfolio) {
    return (
      <SettingsGroup>
        <p className="px-5 py-5 text-sm text-destructive sm:px-6">
          {error || "Could not load your portfolio."}
        </p>
      </SettingsGroup>
    );
  }

  const openMovements = portfolio.movements.filter(
    (movement) => !["confirmed", "failed"].includes(movement.status),
  );

  return (
    <>
      <SettingsGroup>
        <div className="flex flex-wrap items-center justify-between gap-4 px-5 py-5 sm:px-6">
          <div>
            <p className="text-[12px] text-muted-foreground">Available</p>
            <p className="mt-0.5 font-mono text-[22px] font-semibold tabular-nums text-foreground">
              {usd(portfolio.totals.available_usd)}
            </p>
            <p className="mt-0.5 text-[12px] text-muted-foreground">
              {usd(portfolio.totals.balance_usd)} total ·{" "}
              {usd(portfolio.totals.held_usd)} reserved
            </p>
          </div>
          <div className="flex items-center gap-2">
            <Button
              type="button"
              variant="low"
              size="sm"
              className="h-9 px-3"
              disabled={syncing || !portfolio.provisioned}
              onClick={() => void refresh()}
              aria-label="Refresh balances"
            >
              <RefreshCw className={`h-4 w-4 ${syncing ? "animate-spin" : ""}`} />
              Refresh
            </Button>
            <Button
              type="button"
              size="sm"
              className="h-9 px-3"
              onClick={() => setAdding(true)}
            >
              <Plus className="h-4 w-4" />
              Add funds
            </Button>
          </div>
        </div>

        {portfolio.accounts.map((account) => (
          <SettingsRow
            key={account.venue}
            label={
              <span className="flex items-center gap-2">
                {account.label}
                <span className="font-mono text-[13px] tabular-nums">
                  {usd(account.available_usd)}
                </span>
              </span>
            }
            hint={
              account.provisioned ? (
                <>
                  {account.asset} · {usd(account.held_usd)} reserved
                  {account.chain_balance_usd !== null
                    ? ` · ${usd(account.chain_balance_usd)} on-chain`
                    : " · not synced yet"}
                  {account.positions.open > 0
                    ? ` · ${account.positions.open} open position${account.positions.open === 1 ? "" : "s"}`
                    : ""}
                  {account.blocked ? (
                    <span className="mt-1 flex items-start gap-1 text-[var(--amber)]">
                      <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                      Paused while a balance discrepancy is reviewed.
                    </span>
                  ) : null}
                </>
              ) : (
                "No account yet — use Add funds."
              )
            }
          >
            {account.provisioned ? (
              <AccountWithdraw
                account={account}
                enabled={portfolio.movements_enabled}
                onDone={load}
              />
            ) : null}
          </SettingsRow>
        ))}

        {portfolio.movements.length > 0 ? (
          <SettingsRow
            label="Recent activity"
            hint={openMovements.length > 0 ? `${openMovements.length} in progress` : undefined}
            stacked
          >
            <ul className="divide-y divide-black/[0.06] text-[12px]">
              {portfolio.movements.slice(0, 8).map((movement) => (
                <li key={movement.id} className="flex items-center justify-between gap-3 py-2">
                  <span className="min-w-0 truncate text-foreground">
                    {KIND_LABEL[movement.kind] ?? "Transfer"}
                    {movement.amount_usd ? ` · ${usd(movement.amount_usd)}` : ""}
                    {movement.error ? (
                      <span className="block truncate text-muted-foreground">{movement.error}</span>
                    ) : null}
                  </span>
                  <span className="shrink-0 text-muted-foreground">
                    {movement.explorer_url ? (
                      <a
                        href={movement.explorer_url}
                        target="_blank"
                        rel="noopener noreferrer"
                        className="underline"
                      >
                        {STATUS_LABEL[movement.status]}
                      </a>
                    ) : (
                      STATUS_LABEL[movement.status]
                    )}
                  </span>
                </li>
              ))}
            </ul>
          </SettingsRow>
        ) : null}

        {error ? <p className="px-5 py-4 text-sm text-destructive sm:px-6">{error}</p> : null}
      </SettingsGroup>

      {adding ? (
        <AddFundsModal
          portfolio={portfolio}
          onClose={() => setAdding(false)}
          onProvision={provision}
        />
      ) : null}
    </>
  );
}
