"use client";

import { useCallback, useEffect, useState } from "react";
import {
  AlertTriangle,
  Check,
  Copy,
  Loader2,
  QrCode,
  RefreshCw,
} from "lucide-react";
import { QRCodeSVG } from "qrcode.react";
import {
  bindWithdrawAddress,
  createUserWallet,
  fetchUserWallet,
  withdrawFromWallet,
} from "@/lib/api";
import { Button } from "@/components/ui/button";
import type { UserWallet } from "@/lib/types";
import {
  SettingsGroup,
  SettingsRow,
} from "@/components/desktop/SettingsWorkspace";

const ADDRESS_RE = /^0x[0-9a-fA-F]{40}$/;

function shortAddress(address: string): string {
  return address.length > 12
    ? `${address.slice(0, 6)}…${address.slice(-4)}`
    : address;
}

/**
 * The owner's single trading wallet: fund it, watch it, take money out.
 *
 * One wallet per person, not per agent — every agent an owner runs signs against
 * this one address, and each is bounded by its own starting capital. That is why
 * the allocation line matters: if the live agents' allocations add up to more
 * than the balance, they cannot all trade, and it is far better to say so here
 * than to let Polymarket reject an order mid-strategy.
 *
 * There is no key export. The signing key is generated inside Privy's TEE and
 * never reaches Conduence's servers, so withdrawing is the only exit — which is
 * also the safer one: nothing to phish, nothing to leak in a screenshot.
 */
export default function TradingWalletPanel() {
  const [wallet, setWallet] = useState<UserWallet | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);
  const [creating, setCreating] = useState(false);
  const [showQr, setShowQr] = useState(false);

  const [bindInput, setBindInput] = useState("");
  const [binding, setBinding] = useState(false);

  const [amount, setAmount] = useState("");
  const [withdrawing, setWithdrawing] = useState(false);
  const [txHash, setTxHash] = useState<string | null>(null);

  const load = useCallback(async (): Promise<void> => {
    setError(null);
    try {
      setWallet(await fetchUserWallet());
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not load your wallet.");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const createWallet = async (): Promise<void> => {
    setCreating(true);
    setError(null);
    try {
      await createUserWallet();
      await load();
    } catch (err) {
      setError(
        err instanceof Error ? err.message : "Could not create your wallet.",
      );
    } finally {
      setCreating(false);
    }
  };

  const copyAddress = async (): Promise<void> => {
    if (!wallet?.wallet_address) return;
    try {
      await navigator.clipboard.writeText(wallet.wallet_address);
      setCopied(true);
      setTimeout(() => setCopied(false), 1500);
    } catch {
      // Clipboard access is denied in some contexts; the address is on screen.
    }
  };

  const submitBind = async (): Promise<void> => {
    const address = bindInput.trim();
    if (!ADDRESS_RE.test(address)) {
      setError("That is not a valid Polygon address.");
      return;
    }
    setBinding(true);
    setError(null);
    try {
      await bindWithdrawAddress(address);
      setBindInput("");
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Could not bind the address.");
    } finally {
      setBinding(false);
    }
  };

  const submitWithdraw = async (): Promise<void> => {
    if (!wallet?.withdraw_to) return;
    const value = amount.trim();
    if (!value || Number(value) <= 0) {
      setError("Enter an amount greater than 0.");
      return;
    }
    setWithdrawing(true);
    setError(null);
    setTxHash(null);
    try {
      const result = await withdrawFromWallet(wallet.withdraw_to, value);
      setTxHash(result.transaction_hash);
      setAmount("");
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Withdrawal failed.");
    } finally {
      setWithdrawing(false);
    }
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

  if (!wallet?.provisioned) {
    return (
      <SettingsGroup>
        <div className="flex flex-wrap items-center justify-between gap-4 px-5 py-5 sm:px-6">
          <div>
            <p className="text-[13px] font-medium text-foreground">No trading wallet yet</p>
            <p className="mt-1 text-[12px] text-muted-foreground">
              Create one to fund your agents with pUSD on Polygon.
            </p>
          </div>
          <Button
            type="button"
            variant="low"
            size="sm"
            className="h-12 px-5"
            disabled={creating}
            onClick={() => void createWallet()}
          >
            {creating ? (
              <>
                <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
                Creating…
              </>
            ) : (
              "Create trading wallet"
            )}
          </Button>
        </div>
        {error ? (
          <p className="px-5 py-4 text-sm text-destructive sm:px-6">{error}</p>
        ) : null}
      </SettingsGroup>
    );
  }

  const balance = wallet.pusd_balance !== null ? Number(wallet.pusd_balance) : null;
  const overAllocated =
    balance !== null && wallet.allocated_usd > balance + 1e-9;

  return (
    <SettingsGroup>
      <SettingsRow
        label="Deposit address"
        hint="pUSD on Polygon (PoS) only. Any other token or network will be lost. No POL is needed — Polymarket pays the gas."
      >
        <div className="flex items-center justify-end gap-1">
          <code className="max-w-[220px] truncate font-mono text-xs text-foreground">
            {wallet.wallet_address}
          </code>
          <button
            type="button"
            onClick={() => setShowQr((v) => !v)}
            className="rounded p-1.5 text-muted-foreground hover:bg-black/5 hover:text-foreground"
            aria-label={showQr ? "Hide QR code" : "Show QR code"}
          >
            <QrCode className="h-4 w-4" />
          </button>
          <button
            type="button"
            onClick={() => void copyAddress()}
            className="rounded p-1.5 text-muted-foreground hover:bg-black/5 hover:text-foreground"
            aria-label="Copy deposit address"
          >
            {copied ? (
              <Check className="h-4 w-4 text-[var(--green)]" />
            ) : (
              <Copy className="h-4 w-4" />
            )}
          </button>
          <button
            type="button"
            onClick={() => void load()}
            className="rounded p-1.5 text-muted-foreground hover:bg-black/5 hover:text-foreground"
            aria-label="Refresh wallet"
          >
            <RefreshCw className="h-4 w-4" />
          </button>
        </div>
      </SettingsRow>
      {showQr ? (
        <div className="px-4 py-3">
          <QRCodeSVG
            value={wallet.wallet_address}
            size={140}
            marginSize={2}
            level="M"
            bgColor="#FFFFFF"
            fgColor="#0B0B0C"
            title="Deposit address"
          />
        </div>
      ) : null}
      <SettingsRow
        label="Balance"
        hint={wallet.balance_error ? "Could not read" : undefined}
      >
        <span className="font-mono text-sm tabular-nums">
          {balance === null ? "—" : `$${balance.toFixed(2)}`}
        </span>
      </SettingsRow>
      <SettingsRow
        label="Allocated"
        hint={`${wallet.live_agents} live agent${wallet.live_agents === 1 ? "" : "s"}`}
      >
        <span className="font-mono text-sm tabular-nums">
          ${wallet.allocated_usd.toFixed(2)}
        </span>
      </SettingsRow>
      <SettingsRow label="Unallocated">
        <span className="font-mono text-sm tabular-nums">
          {wallet.unallocated_usd === undefined
            ? "—"
            : `$${wallet.unallocated_usd.toFixed(2)}`}
        </span>
      </SettingsRow>
      {overAllocated ? (
        <div className="flex items-start gap-2 px-4 py-3 text-xs text-[var(--amber)]">
          <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
          <p>
            Your live agents are allocated ${wallet.allocated_usd.toFixed(2)} but
            the wallet holds ${balance?.toFixed(2)}. They cannot all trade at
            once. Top up, lower an agent&apos;s starting capital, or pause one.
          </p>
        </div>
      ) : null}
      {wallet.withdraw_to ? (
        <SettingsRow
          label="Withdraw"
          hint={
            <>
              Funds can only go to{" "}
              <code className="font-mono text-foreground">
                {shortAddress(wallet.withdraw_to)}
              </code>
              .
            </>
          }
        >
          <div className="flex items-center justify-end gap-2">
            <input
              type="text"
              inputMode="decimal"
              value={amount}
              onChange={(event) => setAmount(event.target.value)}
              placeholder="Amount in pUSD"
              className="h-8 w-32 rounded-md border border-black/15 bg-transparent px-2.5 text-sm text-foreground outline-none placeholder:text-muted-foreground focus-visible:border-black/35"
            />
            <Button
              type="button"
              size="sm"
              disabled={withdrawing || !amount.trim()}
              onClick={() => void submitWithdraw()}
            >
              {withdrawing ? "Sending…" : "Withdraw"}
            </Button>
          </div>
        </SettingsRow>
      ) : (
        <SettingsRow
          label="Withdraw address"
          hint="Can only be set once. Funds sent to a wrong address are gone."
        >
          <div className="flex items-center justify-end gap-2">
            <input
              type="text"
              value={bindInput}
              onChange={(event) => setBindInput(event.target.value)}
              placeholder="0x…"
              className="h-8 w-48 rounded-md border border-black/15 bg-transparent px-2.5 font-mono text-xs text-foreground outline-none placeholder:text-muted-foreground focus-visible:border-black/35"
            />
            <Button
              type="button"
              size="sm"
              disabled={binding || !bindInput.trim()}
              onClick={() => void submitBind()}
            >
              {binding ? "Binding…" : "Bind"}
            </Button>
          </div>
        </SettingsRow>
      )}
      {txHash ? (
        <p className="px-4 py-3 text-xs text-muted-foreground">
          Withdrawal submitted:{" "}
          <a
            href={`https://polygonscan.com/tx/${txHash}`}
            target="_blank"
            rel="noopener noreferrer"
            className="font-medium text-foreground underline"
          >
            {shortAddress(txHash)}
          </a>
        </p>
      ) : null}
      {error ? <p className="px-4 py-3 text-sm text-destructive">{error}</p> : null}
    </SettingsGroup>
  );
}
