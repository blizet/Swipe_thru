"use client";

import { useEffect, useState } from "react";
import { Bell, LogOut, ShieldCheck, Wallet } from "lucide-react";
import { useAuth } from "@/lib/auth";
import { apiJson } from "@/lib/api";
import { avatarUrlForId, avatarUrlForUser } from "@/lib/avatars";
import { Button } from "@/components/ui/button";
import {
  SettingsGroup,
  SettingsHeading,
  SettingsWorkspace,
} from "@/components/desktop/SettingsWorkspace";
// import TradingWalletPanel from "@/components/desktop/agents/TradingWalletPanel";
import TelegramPanel from "@/components/desktop/TelegramPanel";
import PortfolioPanel from "@/components/desktop/treasury/PortfolioPanel";

export default function SettingsPage() {
  const { ready, enabled, session, displayName, email, openAuth, signOut } = useAuth();
  const signedIn = Boolean(enabled && session);
  const canUseConnections = ready && (!enabled || signedIn);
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

  return (
    <SettingsWorkspace
      title="Account"
      description="Manage your profile, notifications, and trading wallet."
    >
      <div className="mx-auto flex w-full max-w-5xl flex-col gap-10 px-5 py-7 sm:px-8 sm:py-9 lg:px-10 lg:py-10">
        <section className="space-y-4">
          <SettingsHeading
            id="account"
            title="Profile"
            description="Your account and current browser session."
          />
          <SettingsGroup>
            {!ready ? (
              <p className="px-6 py-7 text-sm text-muted-foreground">
                Loading account…
              </p>
            ) : signedIn ? (
                <div className="flex flex-wrap items-center gap-4 px-5 py-6 sm:px-6">
                  <span className="relative size-14 shrink-0 overflow-hidden rounded-2xl border-2 border-black bg-black" aria-hidden="true">
                    {/* Circle art on a transparent square — scale it so the face fills the rounded frame. */}
                    {/* eslint-disable-next-line @next/next/no-img-element */}
                    <img
                      src={avatarUrl}
                      alt=""
                      className="absolute top-1/2 left-1/2 size-[140%] max-w-none -translate-x-1/2 -translate-y-1/2 object-cover"
                    />
                  </span>
                  <div className="min-w-0 flex-1">
                    <p className="truncate text-[20px] leading-tight font-semibold tracking-tight text-[var(--ink-heading)]">
                      {displayName || "Your account"}
                    </p>
                    <p className="mt-1 truncate text-[13px] text-muted-foreground">
                      {email || "Signed in"}
                    </p>
                  </div>
                  <Button
                    type="button"
                    variant="low"
                    size="sm"
                    onClick={() => void signOut()}
                  >
                    <LogOut className="size-3.5" aria-hidden="true" />
                    Sign out
                  </Button>
                </div>
            ) : (
              <div className="flex flex-wrap items-center gap-4 px-5 py-7 sm:px-6">
                <div className="flex size-11 shrink-0 items-center justify-center rounded-xl bg-[var(--bg)] text-muted-foreground">
                  <ShieldCheck className="size-5" aria-hidden="true" />
                </div>
                <div className="min-w-0 flex-1">
                  <p className="text-[15px] font-medium text-foreground">
                    {enabled ? "Not signed in" : "Account sign-in is unavailable"}
                  </p>
                  <p className="mt-1 text-[13px] leading-relaxed text-muted-foreground">
                    {enabled
                      ? "Sign in to manage Telegram and your trading wallet."
                      : "Your account details are not available in this environment."}
                    </p>
                </div>
                {enabled ? (
                  <Button
                    type="button"
                    size="sm"
                    onClick={() => openAuth("signin", "Sign in to manage your settings.")}
                  >
                    Sign in
                  </Button>
                ) : null}
              </div>
            )}
          </SettingsGroup>
        </section>

        {!ready ? null : canUseConnections ? (
          <>
            <section className="space-y-4">
              <div className="flex items-start gap-3">
                <div className="flex size-10 shrink-0 items-center justify-center rounded-xl border border-black/[0.08] bg-[var(--bg)] text-foreground">
                  <Bell className="size-[18px]" aria-hidden="true" />
                </div>
                <SettingsHeading
                  id="telegram"
                  title="Telegram notifications"
                  description="Get agent trade alerts and ask the bot about open positions or recent activity."
                />
              </div>
              <TelegramPanel />
            </section>

            <section className="space-y-4">
              <div className="flex items-start gap-3">
                <div className="flex size-10 shrink-0 items-center justify-center rounded-xl border border-black/[0.08] bg-[var(--bg)] text-foreground">
                  <Wallet className="size-[18px]" aria-hidden="true" />
                </div>
                <SettingsHeading
                  id="funds"
                  title="Funds"
                  description="Your Polymarket cash on Polygon. Deposit pUSD to your deposit address; keys stay in a secure enclave."
                />
              </div>
              <PortfolioPanel />
            </section>

            {/*
            <section className="space-y-4">
              <div className="flex items-start gap-3">
                <div className="flex size-10 shrink-0 items-center justify-center rounded-xl border border-black/[0.08] bg-[var(--bg)] text-foreground">
                  <Wallet className="size-[18px]" aria-hidden="true" />
                </div>
                <SettingsHeading
                  id="wallet"
                  title="Trading wallet"
                  description="One wallet for all your agents. Fund it with pUSD on Polygon; its private key stays in a secure enclave."
                />
              </div>
              <TradingWalletPanel />
            </section>
            */}
          </>
        ) : (
          <section className="space-y-4">
            <SettingsHeading
              title="Connections"
              description="These settings become available when you sign in."
            />
            <div className="grid gap-4 sm:grid-cols-2">
              <div id="telegram" className="rounded-2xl border border-black/[0.09] bg-white p-5 shadow-[0_1px_3px_rgba(0,0,0,0.03)] sm:p-6">
                <div className="flex size-10 items-center justify-center rounded-xl bg-[var(--bg)] text-foreground">
                  <Bell className="size-[18px]" aria-hidden="true" />
                </div>
                <h2 className="mt-4 text-[15px] font-semibold text-foreground">Telegram notifications</h2>
                <p className="mt-1 text-[12px] leading-relaxed text-muted-foreground">
                  Receive agent updates and check activity from the chat.
                </p>
              </div>
              {/*
              <div id="wallet" className="rounded-2xl border border-black/[0.09] bg-white p-5 shadow-[0_1px_3px_rgba(0,0,0,0.03)] sm:p-6">
                <div className="flex size-10 items-center justify-center rounded-xl bg-[var(--bg)] text-foreground">
                  <Wallet className="size-[18px]" aria-hidden="true" />
                </div>
                <h2 className="mt-4 text-[15px] font-semibold text-foreground">Trading wallet</h2>
                <p className="mt-1 text-[12px] leading-relaxed text-muted-foreground">
                  Fund one secure wallet shared by your agents.
                </p>
              </div>
              */}
            </div>
          </section>
        )}
      </div>
    </SettingsWorkspace>
  );
}
