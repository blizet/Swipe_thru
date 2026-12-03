"use client";

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
  type ReactNode,
} from "react";
import { createClient, type Session, type SupabaseClient } from "@supabase/supabase-js";
import { useRouter } from "next/navigation";
import { apiUrl, readJson, setApiTokenGetter } from "@/lib/api";
import { authHref, returnPathFromLocation } from "@/lib/auth-routes";
import type { AppConfig } from "@/lib/types";

type AuthView = "signin" | "signup" | "check-email";

type AuthContextValue = {
  ready: boolean;
  config: AppConfig | null;
  loadError: string | null;
  enabled: boolean;
  session: Session | null;
  client: SupabaseClient | null;
  signedIn: boolean;
  authView: AuthView;
  setAuthView: (v: AuthView) => void;
  /** True while the sign-in card is open over the app. */
  authOpen: boolean;
  /** Why the card opened, shown under its title; empty for a plain sign-in. */
  authReason: string;
  /** `returnTo` overrides the page auth comes back to (default: this one). */
  openAuth: (view?: AuthView, reason?: string, returnTo?: string) => void;
  closeAuth: () => void;
  /** True while the guest trial modal is open over the app. */
  trialOpen: boolean;
  openTrial: (reason?: string) => void;
  closeTrial: () => void;
  checkEmailAddress: string;
  setCheckEmailAddress: (v: string) => void;
  signIn: (email: string, password: string) => Promise<string | null>;
  signUp: (opts: {
    firstName: string;
    lastName: string;
    email: string;
    password: string;
  }) => Promise<"session" | "check-email" | string>;
  signInWithGoogle: () => Promise<string | null>;
  signOut: () => Promise<void>;
  getToken: () => string | null;
  displayName: string;
  email: string;
  initial: string;
};

const AuthContext = createContext<AuthContextValue | null>(null);

function getUserDisplayName(user: Session["user"] | undefined): string {
  if (!user) return "";
  const meta = user.user_metadata || {};
  const candidates = [
    meta.full_name,
    meta.name,
    [meta.first_name, meta.last_name].filter(Boolean).join(" "),
    meta.given_name,
  ];
  for (const name of candidates) {
    const trimmed = String(name || "").trim();
    if (trimmed) return trimmed;
  }
  return "";
}

function getUserInitial(user: Session["user"] | undefined): string {
  if (!user) return "?";
  const name = getUserDisplayName(user);
  if (name) return name.charAt(0).toUpperCase();
  const email = (user.email || "").trim();
  if (email) return email.charAt(0).toUpperCase();
  return "?";
}

export function AuthProvider({ children }: { children: ReactNode }) {
  const router = useRouter();
  const [ready, setReady] = useState(false);
  const [config, setConfig] = useState<AppConfig | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [client, setClient] = useState<SupabaseClient | null>(null);
  const [session, setSession] = useState<Session | null>(null);
  const [enabled, setEnabled] = useState(false);
  const [authView, setAuthView] = useState<AuthView>("signin");
  const [authOpen, setAuthOpen] = useState(false);
  const [authReason, setAuthReason] = useState("");
  const [trialOpen, setTrialOpen] = useState(false);
  const [checkEmailAddress, setCheckEmailAddress] = useState("");

  useEffect(() => {
    let cancelled = false;
    let unsubscribe: (() => void) | undefined;
    const controller = new AbortController();
    const timer = window.setTimeout(() => controller.abort(), 12_000);

    (async () => {
      try {
        const res = await fetch(apiUrl("/api/config"), {
          signal: controller.signal,
          cache: "no-store",
        });
        const cfg = (await readJson<AppConfig>(res)) || null;
        if (cancelled) return;
        if (!res.ok || !cfg) {
          setConfig(null);
          setEnabled(false);
          setLoadError("The API did not return a usable config.");
          return;
        }
        setLoadError(null);
        setConfig(cfg);
        const auth = cfg.auth;
        const on = Boolean(
          auth?.enabled && auth?.supabase_url && auth?.supabase_anon_key,
        );
        setEnabled(on);
        if (on && auth?.supabase_url && auth?.supabase_anon_key) {
          const sb = createClient(auth.supabase_url, auth.supabase_anon_key);
          setClient(sb);
          const { data } = await sb.auth.getSession();
          if (cancelled) return;
          setSession(data.session);
          const { data: sub } = sb.auth.onAuthStateChange(
            (_event, newSession) => {
              setSession(newSession);
              if (newSession) {
                setAuthOpen(false);
                setAuthReason("");
                setTrialOpen(false);
              }
            },
          );
          unsubscribe = () => sub.subscription.unsubscribe();
        }
      } catch {
        if (!cancelled) {
          setConfig(null);
          setEnabled(false);
          setLoadError(
            "Can't reach the API. Sign-in is unavailable until the backend responds.",
          );
        }
      } finally {
        window.clearTimeout(timer);
        if (!cancelled) setReady(true);
      }
    })();

    return () => {
      cancelled = true;
      window.clearTimeout(timer);
      controller.abort();
      unsubscribe?.();
    };
  }, []);

  const getToken = useCallback(
    () => session?.access_token || null,
    [session],
  );

  // Register during render so children can call apiFetch in the same commit
  // (useEffect would run too late — child effects fire before parent effects).
  setApiTokenGetter(getToken);

  useEffect(() => {
    return () => setApiTokenGetter(null);
  }, []);

  const signIn = useCallback(
    async (email: string, password: string) => {
      if (!client) return "Auth is not available.";
      const { error } = await client.auth.signInWithPassword({ email, password });
      if (!error) return null;
      const msg = (error.message || "").toLowerCase();
      if (msg.includes("email not confirmed")) {
        setCheckEmailAddress(email);
        setAuthView("check-email");
        return "check-email";
      }
      return error.message;
    },
    [client],
  );

  const signUp = useCallback(
    async (opts: {
      firstName: string;
      lastName: string;
      email: string;
      password: string;
    }) => {
      if (!client) return "Auth is not available.";
      const { data, error } = await client.auth.signUp({
        email: opts.email,
        password: opts.password,
        options: {
          data: {
            first_name: opts.firstName,
            last_name: opts.lastName,
            full_name: `${opts.firstName} ${opts.lastName}`.trim(),
          },
        },
      });
      if (error) return error.message;
      if (data.session) return "session";
      setCheckEmailAddress(opts.email);
      setAuthView("check-email");
      return "check-email";
    },
    [client],
  );

  const signInWithGoogle = useCallback(async () => {
    if (!client) return "Auth is not available.";
    // Come back to the page that asked for sign-in, not the landing page.
    const { error } = await client.auth.signInWithOAuth({
      provider: "google",
      options: { redirectTo: window.location.href },
    });
    return error?.message || null;
  }, [client]);

  const signOut = useCallback(async () => {
    if (client) await client.auth.signOut();
  }, [client]);

  const openAuth = useCallback((view: AuthView = "signup", reason = "", returnTo = "") => {
    setTrialOpen(false);
    setAuthOpen(false);
    setAuthReason(reason);
    const next = returnTo || returnPathFromLocation();
    const target =
      view === "signin" ? "signin" : "signup";
    router.push(authHref(target, next, reason));
  }, [router]);

  const closeAuth = useCallback(() => {
    setAuthOpen(false);
    setAuthReason("");
  }, []);

  const openTrial = useCallback((reason = "") => {
    setAuthOpen(false);
    setAuthReason(reason);
    setTrialOpen(true);
  }, []);

  const closeTrial = useCallback(() => {
    setTrialOpen(false);
  }, []);

  const value = useMemo<AuthContextValue>(
    () => ({
      ready,
      config,
      loadError,
      enabled,
      session,
      client,
      signedIn: ready && (!enabled || Boolean(session)),
      authView,
      setAuthView,
      authOpen,
      authReason,
      openAuth,
      closeAuth,
      trialOpen,
      openTrial,
      closeTrial,
      checkEmailAddress,
      setCheckEmailAddress,
      signIn,
      signUp,
      signInWithGoogle,
      signOut,
      getToken,
      displayName: getUserDisplayName(session?.user),
      email: session?.user?.email || "",
      initial: getUserInitial(session?.user),
    }),
    [
      ready,
      config,
      loadError,
      enabled,
      session,
      client,
      authView,
      authOpen,
      authReason,
      openAuth,
      closeAuth,
      trialOpen,
      openTrial,
      closeTrial,
      checkEmailAddress,
      signIn,
      signUp,
      signInWithGoogle,
      signOut,
      getToken,
    ],
  );

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth(): AuthContextValue {
  const ctx = useContext(AuthContext);
  if (!ctx) throw new Error("useAuth must be used within AuthProvider");
  return ctx;
}

/**
 * Run an account-only action, or offer the visitor the trial modal.
 *
 * Triggers and memories let a guest fill the whole form; its final save (and
 * any other create that uses this gate) opens the trial modal when the
 * visitor is signed out, and only that modal sends them to /auth. `gate(action)`
 * runs `action` at once when signed in.
 */
export function useAuthGate(): (action: () => void) => void {
  const { signedIn, openTrial } = useAuth();

  return useCallback(
    (action: () => void) => {
      if (signedIn) {
        action();
        return;
      }
      openTrial();
    },
    [openTrial, signedIn],
  );
}
