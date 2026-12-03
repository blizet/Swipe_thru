"use client";

import { useEffect, useState } from "react";
import { createPortal } from "react-dom";
import { Check, Copy, Loader2, X } from "lucide-react";
import { QRCodeSVG } from "qrcode.react";
import { Button } from "@/components/ui/button";
import type { TreasuryPortfolio } from "@/lib/types";

const DEPOSIT_COPY = {
  network: "Polygon PoS",
  send: "pUSD only",
  notes: [
    "Any other token or network will be lost.",
    "No POL needed — Polymarket pays the gas.",
  ],
};

/**
 * Add Funds: the one address to send pUSD to on Polygon.
 *
 * The address is the user's Polymarket Deposit Wallet; money is credited once
 * the deposit is final on-chain.
 */
export default function AddFundsModal({
  portfolio,
  onClose,
  onProvision,
}: {
  portfolio: TreasuryPortfolio;
  onClose: () => void;
  onProvision: () => Promise<void>;
}) {
  const [copied, setCopied] = useState(false);
  const [creating, setCreating] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    function onKey(event: KeyboardEvent) {
      if (event.key === "Escape") onClose();
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  const account = portfolio.accounts[0];
  const provisionError = portfolio.errors?.polymarket;

  const create = async (): Promise<void> => {
    setCreating(true);
    setError(null);
    try {
      await onProvision();
    } catch (err) {
      setError(
        err instanceof Error ? err.message : "Could not create the address.",
      );
    } finally {
      setCreating(false);
    }
  };

  const copyAddress = async (): Promise<void> => {
    if (!account?.address) return;
    try {
      await navigator.clipboard.writeText(account.address);
      setCopied(true);
      setTimeout(() => setCopied(false), 1500);
    } catch {
      // Clipboard access can be denied; the address is on screen.
    }
  };

  return createPortal(
    <div
      className="fixed inset-0 z-[90] flex items-center justify-center bg-black/40 p-6 backdrop-blur-sm"
      role="presentation"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <div
        className="relative w-full max-w-md rounded-2xl border border-black/10 bg-white p-6 shadow-xl"
        role="dialog"
        aria-modal="true"
        aria-labelledby="add-funds-title"
      >
        <button
          type="button"
          onClick={onClose}
          className="absolute top-4 right-4 rounded p-1.5 text-muted-foreground hover:bg-black/5 hover:text-foreground"
          aria-label="Close"
        >
          <X className="h-4 w-4" />
        </button>
        <h2
          id="add-funds-title"
          className="text-[17px] font-semibold tracking-tight text-foreground"
        >
          Add funds
        </h2>
        <p className="mt-1 text-[12px] text-muted-foreground">
          Send pUSD on Polygon to your Polymarket deposit address. Funds stay
          there and your agents trade from them.
        </p>

        <div className="mt-5 space-y-3">
          <div className="text-[12px] text-muted-foreground">
            Send <span className="font-medium text-foreground">{DEPOSIT_COPY.send}</span>{" "}
            on <span className="font-medium text-foreground">{DEPOSIT_COPY.network}</span>.
          </div>

          {account?.address ? (
            <>
              <div className="flex justify-center rounded-xl border border-black/[0.08] p-3">
                <QRCodeSVG
                  value={account.address}
                  size={148}
                  marginSize={2}
                  level="M"
                  bgColor="#FFFFFF"
                  fgColor="#0B0B0C"
                  title="Polymarket deposit address"
                />
              </div>
              <div className="flex items-center gap-2 rounded-md border border-black/15 px-2.5 py-2">
                <code className="min-w-0 flex-1 truncate font-mono text-xs text-foreground">
                  {account.address}
                </code>
                <button
                  type="button"
                  onClick={() => void copyAddress()}
                  className="rounded p-1 text-muted-foreground hover:bg-black/5 hover:text-foreground"
                  aria-label="Copy deposit address"
                >
                  {copied ? (
                    <Check className="h-4 w-4 text-[var(--green)]" />
                  ) : (
                    <Copy className="h-4 w-4" />
                  )}
                </button>
              </div>
            </>
          ) : (
            <div className="rounded-xl border border-dashed border-black/15 p-4 text-center">
              <p className="text-[12px] text-muted-foreground">
                {provisionError || "No deposit address yet."}
              </p>
              <Button
                type="button"
                variant="low"
                size="sm"
                className="mt-3 h-9 px-4"
                disabled={creating}
                onClick={() => void create()}
              >
                {creating ? (
                  <>
                    <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
                    Creating…
                  </>
                ) : (
                  "Create my deposit address"
                )}
              </Button>
            </div>
          )}

          <ul className="list-disc space-y-1 pl-4 text-[12px] leading-relaxed text-muted-foreground">
            {DEPOSIT_COPY.notes.map((note) => (
              <li key={note}>{note}</li>
            ))}
            <li>
              Your balance updates once the deposit is final on-chain; press
              Refresh after sending.
            </li>
          </ul>
          {error ? <p className="text-sm text-destructive">{error}</p> : null}
        </div>
      </div>
    </div>,
    document.body,
  );
}
