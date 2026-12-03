"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  Check,
  CheckCircle2,
  Copy,
  Loader2,
  QrCode,
  RefreshCw,
  Wallet,
} from "lucide-react";
import { QRCodeSVG } from "qrcode.react";
import { createUserWallet, fetchUserWallet } from "@/lib/api";
import type { UserWallet } from "@/lib/types";
import { formatUsd } from "@/lib/format";
import { Button } from "@/components/ui/button";

const POLL_MS = 10_000;

export type WalletFundingStatus =
  | "loading"
  | "creating"
  | "needs_wallet"
  | "unverified"
  | "short"
  | "ready";

function deriveStatus(
  wallet: UserWallet | null,
  requiredUsd: number,
): WalletFundingStatus {
  if (!wallet) return "loading";
  if (!wallet.provisioned) return "needs_wallet";
  if (
    wallet.pusd_balance === null ||
    wallet.pusd_balance === undefined ||
    wallet.balance_error
  ) {
    return "unverified";
  }
  const req = Number.isFinite(requiredUsd) ? requiredUsd : 0;
  const free = Math.max(
    0,
    Number(wallet.pusd_balance) - (wallet.allocated_usd ?? 0),
  );
  return free + 1e-9 >= req ? "ready" : "short";
}

/**
 * The single inline wallet touchpoint for live-mode boundaries.
 *
 * One click covers everything: the first "Top up wallet" click creates the
 * wallet in the background (idempotent) and the card flips straight to the
 * deposit view. While funds are short — or the balance cannot be verified —
 * it polls every 10 s, so the moment pUSD lands the card turns green and the
 * parent can unlock live creation without leaving the panel.
 */
export default function WalletFundingCard({
  requiredUsd,
  onStatusChange,
}: {
  requiredUsd: number;
  onStatusChange?: (ready: boolean, status: WalletFundingStatus) => void;
}) {
  const [wallet, setWallet] = useState<UserWallet | null>(null);
  const [creating, setCreating] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  const [copied, setCopied] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const status: WalletFundingStatus = creating
    ? "creating"
    : deriveStatus(wallet, requiredUsd);
  const ready = status === "ready";

  const readyRef = useRef<boolean | null>(null);
  useEffect(() => {
    if (readyRef.current !== ready) {
      readyRef.current = ready;
      onStatusChange?.(ready, status);
    }
  }, [ready, status, onStatusChange]);

  const load = useCallback(async () => {
    let next: UserWallet;
    try {
      next = await fetchUserWallet();
    } catch (err) {
      setError(
        err instanceof Error ? err.message : "Could not load your wallet.",
      );
      return;
    }
    setWallet(next);
    setError(null);
  }, []);

  useEffect(() => {
    // Mount fetch: every setState here happens after the network await.
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void load();
  }, [load]);

  useEffect(() => {
    if (status !== "short" && status !== "unverified") return;
    const timer = setInterval(() => {
      void load();
    }, POLL_MS);
    return () => clearInterval(timer);
  }, [status, load]);

  const refresh = useCallback(async () => {
    setRefreshing(true);
    try {
      await load();
    } finally {
      setRefreshing(false);
    }
  }, [load]);

  const topUp = useCallback(async () => {
    setCreating(true);
    setError(null);
    try {
      setWallet(await createUserWallet());
    } catch (err) {
      setError(
        err instanceof Error ? err.message : "Could not create your trading wallet.",
      );
    } finally {
      setCreating(false);
    }
  }, []);

  const copyAddress = useCallback(async () => {
    if (!wallet?.wallet_address) return;
    try {
      await navigator.clipboard.writeText(wallet.wallet_address);
      setCopied(true);
      setTimeout(() => setCopied(false), 1500);
    } catch {
      // Clipboard is denied in some contexts; the address stays on screen.
    }
  }, [wallet]);

  const numbers = useMemo(() => {
    if (
      !wallet ||
      wallet.pusd_balance === null ||
      wallet.pusd_balance === undefined
    ) {
      return null;
    }
    const req = Number.isFinite(requiredUsd) ? Math.max(0, requiredUsd) : 0;
    const balance = Math.max(0, Number(wallet.pusd_balance));
    const allocated = Math.max(0, wallet.allocated_usd ?? 0);
    const free = Math.max(0, balance - allocated);
    const shortfall = Math.max(0, req - free);
    return { balance, allocated, free, shortfall };
  }, [wallet, requiredUsd]);

  if (status === "loading") {
    return (
      <div className="flex items-center gap-2 py-1 text-[12px] text-muted-foreground">
        <Loader2 className="h-3.5 w-3.5 animate-spin" />
        Checking your trading wallet…
      </div>
    );
  }

  if (status === "creating") {
    return (
      <div className="flex items-center gap-2 py-1 text-[12px] text-muted-foreground">
        <Loader2 className="h-3.5 w-3.5 animate-spin" />
        Creating your trading wallet…
      </div>
    );
  }

  if (status === "needs_wallet") {
    return (
      <div className="space-y-2">
        <p className="text-[12px] leading-relaxed text-foreground/80">
          Live mode needs a trading wallet. We create it for you on your first
          top-up — the key stays in a secure enclave and you never handle it.
        </p>
        <Button
          type="button"
          size="sm"
          className="rounded-lg border border-transparent bg-[#0B0B0C] text-white hover:bg-[#232326]"
          onClick={() => void topUp()}
        >
          <Wallet />
          Top up wallet
        </Button>
        {error ? (
          <p className="text-[11px] leading-relaxed text-destructive">{error}</p>
        ) : null}
      </div>
    );
  }

  if (status === "unverified") {
    return (
      <div className="space-y-2">
        <div className="flex items-start gap-2">
          <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[var(--amber)]" />
          <p className="text-[12px] leading-relaxed text-foreground/80">
            {wallet?.wallet_address
              ? "Could not verify the wallet balance. Live trading stays locked until it is confirmed."
              : "Could not reach your wallet. Checking again…"}
          </p>
        </div>
        {wallet?.wallet_address ? (
          <DepositLine wallet={wallet} copied={copied} onCopy={copyAddress} />
        ) : null}
        <div className="flex items-center gap-2">
          <Button
            type="button"
            size="sm"
            variant="outline"
            onClick={() => void refresh()}
          >
            <RefreshCw className={refreshing ? "animate-spin" : ""} />
            Retry
          </Button>
          <span className="text-[11px] text-muted-foreground">
            Retries automatically
          </span>
        </div>
        {error ? (
          <p className="text-[11px] leading-relaxed text-destructive">{error}</p>
        ) : null}
      </div>
    );
  }

  if (status === "ready") {
    return (
      <div className="space-y-2">
        <p className="flex items-center gap-1.5 text-[12px] font-medium text-[var(--green)]">
          <CheckCircle2 className="h-4 w-4" />
          Wallet ready
        </p>
        {numbers ? (
          <p className="text-[11px] leading-relaxed text-muted-foreground">
            {formatUsd(numbers.free)} is free in your wallet, which covers this
            agent&apos;s {formatUsd(Math.max(0, requiredUsd))} starting capital.
          </p>
        ) : null}
        {wallet?.wallet_address ? (
          <DepositLine wallet={wallet} copied={copied} onCopy={copyAddress} />
        ) : null}
      </div>
    );
  }

  return (
    <div className="space-y-2">
      <div className="flex items-start gap-2 rounded border border-[var(--amber)]/35 bg-[var(--yellow-wash)] p-2">
        <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[var(--amber)]" />
        <p className="text-[11px] leading-relaxed text-[var(--amber)]">
          {numbers
            ? `${formatUsd(numbers.free)} is free in your wallet — this agent needs ${formatUsd(Math.max(0, requiredUsd))}. Send at least ${formatUsd(numbers.shortfall)} more pUSD to the address below, then it turns green automatically.`
            : "Top up your wallet to cover this agent's starting capital."}
        </p>
      </div>
      {wallet?.wallet_address ? (
        <DepositLine wallet={wallet} copied={copied} onCopy={copyAddress} />
      ) : null}
      {numbers ? (
        <div className="grid grid-cols-3 gap-2 text-center">
          <MiniStat label="Balance" value={formatUsd(numbers.balance)} />
          <MiniStat label="Allocated" value={formatUsd(numbers.allocated)} />
          <MiniStat label="Free" value={formatUsd(numbers.free)} />
        </div>
      ) : null}
      <div className="flex items-center gap-2">
        <Button
          type="button"
          size="sm"
          variant="outline"
          onClick={() => void refresh()}
        >
          <RefreshCw className={refreshing ? "animate-spin" : ""} />
          Refresh
        </Button>
        <span className="text-[11px] text-muted-foreground">
          Checks every 10 s while funds are short
        </span>
      </div>
      {error ? (
        <p className="text-[11px] leading-relaxed text-destructive">{error}</p>
      ) : null}
    </div>
  );
}

function MiniStat({ label, value }: { label: string; value: string }) {
  return (
    <div className="rounded border border-black/10 bg-white px-2 py-1.5">
      <p className="text-[10px] uppercase tracking-wide text-muted-foreground">
        {label}
      </p>
      <p className="mt-0.5 font-mono text-[11px] text-foreground">{value}</p>
    </div>
  );
}

function DepositLine({
  wallet,
  copied,
  onCopy,
}: {
  wallet: UserWallet;
  copied: boolean;
  onCopy: () => void;
}) {
  const [showQr, setShowQr] = useState(false);
  return (
    <div className="space-y-1">
      <p className="text-[10px] font-semibold uppercase tracking-wide text-muted-foreground">
        Deposit address — pUSD on Polygon only
      </p>
      <div className="flex items-center gap-1.5">
        <code className="flex-1 overflow-hidden text-ellipsis whitespace-nowrap rounded border border-black/10 bg-white px-2 py-1.5 font-mono text-[11px] text-foreground">
          {wallet.wallet_address}
        </code>
        <button
          type="button"
          onClick={() => setShowQr((v) => !v)}
          className="rounded p-1.5 text-muted-foreground hover:bg-black/5 hover:text-foreground"
          aria-label={showQr ? "Hide QR code" : "Show QR code"}
        >
          <QrCode className="h-3.5 w-3.5" />
        </button>
        <button
          type="button"
          onClick={onCopy}
          className="rounded p-1.5 text-muted-foreground hover:bg-black/5 hover:text-foreground"
          aria-label="Copy deposit address"
        >
          {copied ? (
            <Check className="h-3.5 w-3.5 text-[var(--green)]" />
          ) : (
            <Copy className="h-3.5 w-3.5" />
          )}
        </button>
      </div>
      {showQr ? (
        <div className="mt-1 inline-flex flex-col items-center gap-1.5 rounded border border-black/10 bg-white p-2">
          <QRCodeSVG
            value={wallet.wallet_address}
            size={128}
            marginSize={2}
            level="M"
            title="Deposit address"
          />
          <p className="max-w-[150px] text-center text-[10px] leading-snug text-muted-foreground">
            Scan from a wallet app. pUSD on Polygon only — any other token or
            network is lost and cannot be recovered.
          </p>
        </div>
      ) : null}
    </div>
  );
}
