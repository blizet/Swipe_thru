"use client";

import { useCallback, useEffect, useState, type FormEvent, type ReactNode } from "react";
import dynamic from "next/dynamic";
import { ArrowRight, LoaderCircle } from "lucide-react";
import { ChatWorkspace } from "@/components/desktop/ChatWorkspace";
import { apiJson } from "@/lib/api";
import {
  loadAgentAccess,
  peekAgentAccess,
  recordAgentAccess,
  type AgentAccessStatus,
} from "@/lib/agents/agentAccess";
import { useAuth } from "@/lib/auth";
import styles from "./access.module.css";

const AgentCreatePanel = dynamic(
  () => import("@/components/desktop/agents/AgentCreatePanel").then((module) => module.AgentCreatePanel),
  { ssr: false },
);

export default function AgentsLayout({ children }: { children: ReactNode }) {
  const { session } = useAuth();
  return <AgentAccessContent key={session?.user.id || "anon"}>{children}</AgentAccessContent>;
}

function AgentAccessContent({ children }: { children: ReactNode }) {
  const { ready, session, displayName, openAuth, config } = useAuth();
  const userId = session?.user.id;
  const accessGrantCp = config?.billing?.access_grant_cp ?? 0;
  // A remembered approval opens the page at once; otherwise wait for the server.
  const [status, setStatus] = useState<AgentAccessStatus>(() => peekAgentAccess(userId));
  const [checked, setChecked] = useState(false);
  const [error, setError] = useState("");
  const [sending, setSending] = useState(false);
  const [submitted, setSubmitted] = useState(false);

  const refresh = useCallback(async (force = false) => {
    if (!userId) return;
    const next = await loadAgentAccess(userId, { force });
    // A failed check never takes away a status the server already gave.
    if (next !== "unknown") setStatus(next);
    setChecked(true);
  }, [userId]);

  useEffect(() => {
    if (!userId) return;
    const timer = window.setTimeout(() => { void refresh(); }, 0);
    return () => window.clearTimeout(timer);
  }, [userId, refresh]);

  // Only a pending request changes outside this tab (approved from the review email).
  useEffect(() => {
    if (!userId || status !== "pending") return;
    const onFocus = () => { void refresh(true); };
    window.addEventListener("focus", onFocus);
    return () => window.removeEventListener("focus", onFocus);
  }, [userId, status, refresh]);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setSending(true);
    setError("");
    try {
      const requestName = (displayName.trim() || session?.user.email || "Conduence user").slice(0, 120);
      const { res, data } = await apiJson<{ status?: AgentAccessStatus; error?: string }>(
        "/api/agent-access", { method: "POST", body: JSON.stringify({ name: requestName }) },
      );
      if (!res.ok) throw new Error(data?.error || "Unable to request access.");
      const next = data?.status || "pending";
      if (userId) recordAgentAccess(userId, next);
      setStatus(next);
      setSubmitted(true);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Unable to request access.");
    } finally {
      setSending(false);
    }
  }

  if (ready && userId && status === "approved") return <>{children}</>;

  // Still asking the server: show a neutral wait, never the request card.
  if (userId && !checked) {
    return (
      <ChatWorkspace
        hideChatPane
        rightPanelLabel="Agents access"
        rightPanel={
          <section className={styles.page} role="status" aria-label="Checking agents access">
            <LoaderCircle size={22} className={styles.spinner} aria-hidden="true" />
          </section>
        }
      />
    );
  }

  return (
    <ChatWorkspace
      hideChatPane
      rightPanelLabel="Agents access"
      rightPanel={
        <section className={styles.page} aria-labelledby="agent-access-title">
          <div className={styles.creatorPage} aria-hidden="true" inert>
            <AgentCreatePanel lockedPreview onCreated={() => {}} onCancel={() => {}} />
          </div>
          <div className={styles.glass} aria-hidden="true" />
          <div className={styles.card}>
            <p className={styles.eyebrow}>Agents Studio</p>
            <h1 id="agent-access-title" className={styles.title}>Request Access</h1>
            <p className={styles.subtitle}>
              Agents that follow your thesis and keep working while you sleep.
              {userId ? " Request access to start building yours." : " Sign in to request access."}
            </p>
            {ready && userId ? (
              <>
                <form onSubmit={submit} className={styles.form}>
                  <p className={styles.email}>{session.user.email}</p>
                  {error && <p className={styles.error} role="alert">{error}</p>}
                  <button className={styles.cta} type="submit" disabled={sending} aria-busy={sending}>
                    Request Access
                    {sending ? <LoaderCircle size={17} className={styles.spinner} aria-hidden="true" /> : <ArrowRight size={17} aria-hidden="true" />}
                  </button>
                </form>
                {(submitted || status === "pending") && <p className={styles.notice} role="status">Your request is awaiting review. We’ll email you when a decision is made.</p>}
                {status === "rejected" && !submitted && <p className={styles.fine}>You can submit a new request for review.</p>}
              </>
            ) : (
              <button className={styles.cta} type="button" disabled={!ready} onClick={() => openAuth("signin", "Request access to agents", "/agents")}>
                Sign In <ArrowRight size={17} aria-hidden="true" />
              </button>
            )}
            <p className={styles.fine}>
              We’ll review your request and get back to you by email.
              {accessGrantCp > 0 ? ` Approved accounts get ${accessGrantCp.toLocaleString()} CP.` : ""}
            </p>
          </div>
        </section>
      }
    />
  );
}

