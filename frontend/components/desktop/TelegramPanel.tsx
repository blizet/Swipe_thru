"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { Check, Copy, ExternalLink, Loader2, Send, X } from "lucide-react";
import {
  createTelegramLink,
  disconnectTelegram,
  fetchTelegramStatus,
  type TelegramLinkChallenge,
  type TelegramLinkStatus,
} from "@/lib/api";
import { Button } from "@/components/ui/button";
import { SettingsGroup, SettingsRow } from "@/components/desktop/SettingsWorkspace";

const POLL_INTERVAL_MS = 4000;

/**
 * Connect the Conduence Telegram bot to this account.
 *
 * The handshake is a deep link, never a typed chat id: the backend mints a
 * single-use short-lived code, Telegram carries it to the bot as
 * `/start <code>`, and the bot binds the chat server-side. This panel just
 * walks the owner through tapping it and waits for the bind to land.
 *
 * Read + link only — the bot itself is read-only; it reports what agents do
 * and answers queries, it never trades from a chat message.
 */
export default function TelegramPanel() {
  const [status, setStatus] = useState<TelegramLinkStatus | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [challenge, setChallenge] = useState<TelegramLinkChallenge | null>(null);
  const [connecting, setConnecting] = useState(false);
  const [disconnecting, setDisconnecting] = useState(false);
  const [copied, setCopied] = useState(false);
  const pollRef = useRef<ReturnType<typeof setInterval> | null>(null);

  const stopPolling = useCallback((): void => {
    if (pollRef.current) {
      clearInterval(pollRef.current);
      pollRef.current = null;
    }
  }, []);

  const load = useCallback((): void => {
    // setState lives in the promise callbacks, never synchronously in the
    // caller: the mount effect invokes this, and eslint's
    // react-hooks/set-state-in-effect rejects any setState it can trace to an
    // effect body — including through an async function's awaits.
    fetchTelegramStatus()
      .then((next) => {
        setStatus(next);
        setError(null);
      })
      .catch((err: unknown) => {
        setError(err instanceof Error ? err.message : "Failed to load Telegram status");
      })
      .finally(() => {
        setLoading(false);
      });
  }, []);

  useEffect(() => {
    load();
    return stopPolling;
  }, [load, stopPolling]);

  const startPolling = useCallback(
    (expiresInSec: number): void => {
      stopPolling();
      const deadline = Date.now() + expiresInSec * 1000;
      pollRef.current = setInterval(() => {
        if (Date.now() > deadline) {
          stopPolling();
          return;
        }
        void fetchTelegramStatus()
          .then((next) => {
            setStatus(next);
            if (next.connected) {
              setChallenge(null);
              stopPolling();
            }
          })
          .catch(() => undefined);
      }, POLL_INTERVAL_MS);
    },
    [stopPolling],
  );

  const connect = useCallback(async (): Promise<void> => {
    setConnecting(true);
    setError(null);
    try {
      const next = await createTelegramLink();
      setChallenge(next);
      setCopied(false);
      window.open(next.deeplink, "_blank", "noopener,noreferrer");
      startPolling(next.expires_in);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to start linking");
    } finally {
      setConnecting(false);
    }
  }, [startPolling]);

  const disconnect = useCallback(async (): Promise<void> => {
    setDisconnecting(true);
    setError(null);
    try {
      await disconnectTelegram();
      setChallenge(null);
      stopPolling();
      load();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to disconnect");
    } finally {
      setDisconnecting(false);
    }
  }, [load, stopPolling]);

  const copyLink = useCallback(async (): Promise<void> => {
    if (!challenge?.deeplink) return;
    try {
      await navigator.clipboard.writeText(challenge.deeplink);
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch {
      setCopied(false);
    }
  }, [challenge]);

  const connected = Boolean(status?.connected);
  const enabled = status ? status.enabled !== false : true;

  if (loading) {
    return (
      <SettingsGroup>
        <div className="flex items-center gap-2 px-5 py-5 text-sm text-muted-foreground sm:px-6">
          <Loader2 className="size-3.5 animate-spin" aria-hidden="true" />
          Loading…
        </div>
      </SettingsGroup>
    );
  }

  if (!enabled) {
    return (
      <SettingsGroup>
        <p className="px-5 py-5 text-sm text-muted-foreground sm:px-6">Unavailable</p>
      </SettingsGroup>
    );
  }

  return (
    <SettingsGroup>
      {error ? (
        <p className="px-4 py-3 text-[13px] text-[var(--red)]" role="alert">
          {error}
        </p>
      ) : null}
      {connected ? (
        <SettingsRow
          label="Status"
          hint={`Chat ${status?.chat_id_masked || "linked"}${
            status?.bot_username ? ` · @${status.bot_username}` : ""
          }`}
        >
          <Button
            type="button"
            variant="low"
            size="sm"
            onClick={() => void disconnect()}
            disabled={disconnecting}
          >
            {disconnecting ? (
              <Loader2 className="size-3.5 animate-spin" aria-hidden="true" />
            ) : (
              <X className="size-3.5" aria-hidden="true" />
            )}
            Disconnect
          </Button>
        </SettingsRow>
      ) : challenge ? (
        <SettingsRow
          label="Waiting for Telegram"
          hint={`Tap Start in the bot. The code travels with the link. Expires in ${Math.max(1, Math.round(challenge.expires_in / 60))} minutes.`}
        >
          <div className="flex flex-wrap items-center justify-end gap-2">
            <Button type="button" variant="outline" size="sm" asChild>
              <a href={challenge.deeplink} target="_blank" rel="noopener noreferrer">
                <ExternalLink className="size-3.5" aria-hidden="true" />
                Open link again
              </a>
            </Button>
            <Button type="button" variant="default" size="sm" onClick={() => void copyLink()}>
              {copied ? (
                <Check className="size-3.5" aria-hidden="true" />
              ) : (
                <Copy className="size-3.5" aria-hidden="true" />
              )}
              {copied ? "Copied" : "Copy link"}
            </Button>
            <Button
              type="button"
              variant="low"
              size="sm"
              onClick={() => {
                setChallenge(null);
                stopPolling();
              }}
            >
              Cancel
            </Button>
          </div>
        </SettingsRow>
      ) : (
        <SettingsRow label="Status" hint="Not connected.">
          <Button type="button" size="sm" onClick={() => void connect()} disabled={connecting}>
            {connecting ? (
              <Loader2 className="size-3.5 animate-spin" aria-hidden="true" />
            ) : (
              <Send className="size-3.5" aria-hidden="true" />
            )}
            Connect
          </Button>
        </SettingsRow>
      )}
    </SettingsGroup>
  );
}
