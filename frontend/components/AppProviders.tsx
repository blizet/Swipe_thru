"use client";

import { Suspense, useEffect, useState, type ReactNode } from "react";
import Link from "next/link";
import dynamic from "next/dynamic";
import { usePathname } from "next/navigation";
import { X } from "lucide-react";
import { AuthProvider, useAuth } from "@/lib/auth";
import { AuthSplash } from "@/components/AuthSplash";
import { VoiceUiProvider } from "@/lib/voice/VoiceUiContext";
import { startAgentsCachePolling, type CatalogSurface } from "@/lib/agents/agentsCacheSync";
import { setAgentsCacheScope } from "@/lib/agents/agentsCache";
import { setGraphCacheScope } from "@/lib/graph/graphCache";
import { setMarketsCacheScope } from "@/lib/markets/marketsCache";
import { setRunsCacheScope } from "@/lib/agents/runCache";
import { TourProvider, useTour } from "@/components/onboarding/TourProvider";
import { setSettingsCacheScope } from "@/lib/settings/settingsCache";
import { useCpWallet } from "@/lib/settings/cpWallet";

function SidebarPlaceholder() {
  const pathname = usePathname();
  return (
    <div
      className={`h-full shrink-0 bg-[var(--bg)] ${pathname?.startsWith("/agents") ? "w-14" : "w-64"}`}
      role="status"
      aria-label="Loading navigation"
    />
  );
}

const AppSidebar = dynamic(
  () => import("@/components/desktop/DesktopSideNav").then((module) => module.AppSidebar),
  { ssr: false, loading: SidebarPlaceholder },
);
const GuestTrialModal = dynamic(
  () => import("@/components/auth/GuestTrial").then((module) => module.GuestTrialModal),
  { ssr: false },
);
const TourOverlay = dynamic(
  () => import("@/components/onboarding/TourOverlay").then((module) => module.TourOverlay),
  { ssr: false },
);

function ScopedCacheBoundary({
  scope,
  children,
}: {
  scope: string;
  children: ReactNode;
}) {
  const [synced, setSynced] = useState(false);
  useEffect(() => {
    let cancelled = false;
    // Prune old accounts and expired rows once the restored auth state is known.
    setAgentsCacheScope(scope, true);
    setGraphCacheScope(scope, true);
    setMarketsCacheScope(scope, true);
    setRunsCacheScope(scope, true);
    setSettingsCacheScope(scope, true);
    queueMicrotask(() => {
      if (!cancelled) setSynced(true);
    });
    return () => {
      cancelled = true;
    };
  }, [scope]);
  if (!synced) return <AuthSplash />;
  return <>{children}</>;
}

function BrowserCacheScopeSync({ children }: { children: ReactNode }) {
  const { ready, session } = useAuth();
  if (!ready) return <AuthSplash />;
  const scope = session?.user?.id || "anon";
  return <ScopedCacheBoundary key={scope} scope={scope}>{children}</ScopedCacheBoundary>;
}

function AgentsCachePoller() {
  const { ready, enabled, signedIn, session } = useAuth();
  const pathname = usePathname();
  const surface: CatalogSurface | null = pathname?.startsWith("/desk")
    ? "graphs"
    : pathname?.startsWith("/agents")
      ? "agents"
      : pathname?.startsWith("/library")
        ? "schema"
        : pathname?.startsWith("/triggers")
          ? "triggers"
          : null;

  useEffect(() => {
    if (!ready || !surface) return;
    // The tool library is public. Agents, triggers, and graphs stay signed-in.
    if (enabled && !signedIn && surface !== "schema") return;
    return startAgentsCachePolling(session?.user?.id || "anon", surface);
  }, [ready, enabled, signedIn, session?.user?.id, surface]);

  return null;
}

function CpBalanceBanners({
  dismissed,
  onDismissedChange,
}: {
  dismissed: boolean;
  onDismissedChange: (dismissed: boolean) => void;
}) {
  const pathname = usePathname();
  const { ready, enabled, signedIn, session } = useAuth();
  const scope = session?.user?.id || "anon";
  const { status: wallet } = useCpWallet(scope, ready && (!enabled || signedIn));
  // The only low-balance warning: the balance has reached the floor.
  const recovered = Boolean(
    wallet &&
      Number(wallet.available_cp || 0) > (wallet.floor_cp ?? 10) &&
      wallet.warning !== "floor",
  );

  // A recovered balance re-arms the warning for the next time it runs out.
  useEffect(() => {
    if (recovered) onDismissedChange(false);
  }, [recovered, onDismissedChange]);

  if (!wallet) return null;
  if (pathname?.startsWith("/settings/billing")) return null;

  const floor = wallet.floor_cp ?? 10;
  const available = Number(wallet.available_cp || 0);
  const paused = Number(wallet.paused_low_cp_agents || 0);
  const needed = Number(wallet.cp_needed_for_floor || 0);

  if (!recovered && !dismissed) {
    return (
      <div className="alert" role="alert">
        {/* One flex child, so the text and the link wrap as a sentence. */}
        <span className="min-w-0 flex-1">
          {available.toLocaleString(undefined, { maximumFractionDigits: 2 })} CP
          remaining — new agent work stops below {floor} CP
          {paused > 0 ? ` · ${paused} agent${paused === 1 ? "" : "s"} paused for low CP` : ""}.
          {paused > 0 && needed > 0
            ? ` ${needed.toLocaleString(undefined, { maximumFractionDigits: 2 })} CP more lets ${paused === 1 ? "it" : "them"} resume.`
            : ""}{" "}
          $5 / 1,000 CP.{" "}
          <Link href="/settings/billing" className="underline">
            Billing
          </Link>
          . Minimum $5. CP-paused agents resume after the webhook credits a top-up.
        </span>
        <button
          type="button"
          onClick={() => onDismissedChange(true)}
          aria-label="Dismiss low balance warning"
          title="Dismiss"
          className="flex size-5 shrink-0 items-center justify-center rounded-md transition-colors hover:bg-black/[0.08]"
        >
          <X className="size-3.5" aria-hidden="true" />
        </button>
      </div>
    );
  }

  return null;
}

function ShellInner({ children }: { children: ReactNode }) {
  const pathname = usePathname();
  const { config, ready } = useAuth();
  // Held here, above the auth-route branch, so a dismissal lasts until reload
  // or an account change: BrowserCacheScopeSync keys everything under it by
  // user id, so signing in as someone else remounts this and resets it.
  const [cpWarningDismissed, setCpWarningDismissed] = useState(false);
  const active = pathname?.startsWith("/library")
    ? "library"
    : pathname?.startsWith("/triggers")
      ? "triggers"
      : pathname?.startsWith("/agents")
        ? "agents"
        : pathname?.startsWith("/settings")
          ? "settings"
          : "chat";

  const isChatShell = active === "chat";
  // Sign-in and pricing take the whole window: no sidebar, no app frame.
  const isAuthRoute = Boolean(
    pathname?.startsWith("/auth/") || pathname?.startsWith("/pricing"),
  );

  useEffect(() => {
    if (isAuthRoute) {
      document.body.dataset.page = "auth";
      document.body.dataset.configReady = config?.ready ? "true" : "false";
      document.body.dataset.graphTheme = "light";
      document.body.classList.add("layout-desktop");
      document.body.classList.remove(
        "page-shell",
        "page-chat",
        "page-agents",
        "page-library",
        "page-triggers",
        "page-settings",
      );
      return;
    }
    document.body.dataset.page = active;
    document.body.dataset.configReady = config?.ready ? "true" : "false";
    document.body.dataset.graphTheme = "light";
    document.body.classList.add("layout-desktop");
    document.body.classList.toggle("page-shell", !isChatShell);
    document.body.classList.toggle("page-chat", isChatShell);
    document.body.classList.toggle("page-agents", active === "agents");
    document.body.classList.toggle("page-library", active === "library");
    document.body.classList.toggle("page-triggers", active === "triggers");
    document.body.classList.toggle("page-settings", active === "settings");
  }, [active, config?.ready, isAuthRoute, isChatShell]);

  if (isAuthRoute) {
    return <>{children}</>;
  }

  const configAlert =
    !ready ? null : config && config.ready === false ? (
      <div className="alert" role="alert">
        Missing keys:{" "}
        {(config.missing_keys || []).map((k, i) => (
          <span key={k}>
            {i > 0 ? ", " : ""}
            <code>{k}</code>
          </span>
        ))}
        . Copy <code>.env.example</code> → <code>.env</code> and restart.
      </div>
    ) : null;

  return (
    <>
      <div
        className="flex h-dvh min-h-dvh w-full bg-[var(--bg)] text-foreground"
        id="desktop-frame"
      >
        {/* Fallback width must match AppSidebar's route default or the layout
            jumps once it hydrates. */}
        <Suspense
          fallback={
            <div className="h-full w-64 shrink-0 bg-[var(--bg)]" />
          }
        >
          <AppSidebar active={active} />
        </Suspense>
        {/* Outside bordered workspace boxes: pure black (matches sidebar). */}
        <div className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden bg-[var(--bg)]">
          {configAlert}
          <CpBalanceBanners
            dismissed={cpWarningDismissed}
            onDismissedChange={setCpWarningDismissed}
          />
          {isChatShell ? (
            <div
              className="shell shell--desktop flex min-h-0 flex-1 flex-col bg-[var(--bg)] py-0 pr-0 pl-3"
              id="shell"
            >
              <div
                className="chat chat--desktop flex min-h-0 flex-1 flex-col"
                id="chat-col"
              >
                {children}
              </div>
            </div>
          ) : (
            <main
              className={
                active === "agents" ||
                active === "library" ||
                active === "triggers" ||
                active === "settings"
                  ? "page__main page__main--desktop flex min-h-0 flex-1 flex-col overflow-hidden bg-[var(--bg)]"
                  : "page__main page__main--desktop flex min-h-0 flex-1 flex-col overflow-auto bg-[var(--bg)]"
              }
              id="page-main"
            >
              {children}
            </main>
          )}
        </div>
      </div>
    </>
  );
}

function GuestTrialHost() {
  const { ready, enabled, session, trialOpen, closeTrial, openAuth, authReason } =
    useAuth();

  if (!ready || !enabled || session || !trialOpen) return null;

  return (
    <GuestTrialModal
      title={authReason}
      onClose={closeTrial}
      onStart={() => openAuth("signup", authReason)}
      onSignIn={() => openAuth("signin", authReason)}
    />
  );
}

function TourOverlayGate() {
  const pathname = usePathname();
  const { active } = useTour();
  if (pathname?.startsWith("/auth/") || !active) return null;
  return <TourOverlay />;
}

function AuthGate({ children }: { children: ReactNode }) {
  const pathname = usePathname();
  const { ready, session, loadError } = useAuth();
  const onAuthRoute = Boolean(pathname?.startsWith("/auth/"));

  if (!ready) {
    return <AuthSplash />;
  }
  if (loadError && !session) {
    return <AuthSplash error={loadError} />;
  }
  return (
    <>
      {children}
      {onAuthRoute ? null : <GuestTrialHost />}
    </>
  );
}

export function AppProviders({ children }: { children: ReactNode }) {
  const pathname = usePathname();
  // Legal pages must remain available even when auth or the API is unavailable.
  if (
    pathname === "/privacy-policy" ||
    pathname === "/terms-of-service"
  ) {
    return <>{children}</>;
  }

  if (pathname?.startsWith("/mobile")) {
    return <AuthProvider><AuthGate>{children}</AuthGate></AuthProvider>;
  }

  return (
    <AuthProvider>
      <AuthGate>
        <BrowserCacheScopeSync>
          <VoiceUiProvider>
            <AgentsCachePoller />
            <TourProvider>
              <ShellInner>{children}</ShellInner>
              <TourOverlayGate />
            </TourProvider>
          </VoiceUiProvider>
        </BrowserCacheScopeSync>
      </AuthGate>
    </AuthProvider>
  );
}
