/**
 * Streaming client for a Brainstorm turn.
 *
 * `/api/chat` builds the whole turn before replying, so the user watches a
 * spinner for the full guardrail + tool + reply round trip. This reads the SSE
 * variant instead: stage markers and per-source chips arrive while the work is
 * still happening, and reply text arrives as the model writes it.
 *
 * Native EventSource can't send an Authorization header and can't POST, so
 * this reads the stream by hand over fetch + ReadableStream (same approach as
 * `lib/agents/agentEventsStream.ts`). Unlike that channel this one is a single
 * request per turn: it must NOT reconnect on drop, because a retry would
 * re-run the turn and double-charge the model.
 */
import { apiUrl, getApiToken } from "@/lib/api";
import type { GuestBudget } from "@/lib/chat/guestBudget";

/** One live-data source resolving mid-turn. */
export type BrainstormToolEvent = {
  type: "tool";
  tool: string;
  label: string;
  status: "ok" | "error";
  count: number;
  cached: boolean;
  error: string | null;
};

export type BrainstormStreamEvent =
  | {
      type: "stage";
      stage: "checking" | "routing" | "sources" | "composing" | "extras";
      label: string;
      calls?: { tool: string; family: string }[];
    }
  | BrainstormToolEvent
  | { type: "graph"; nodes: number; edges: number; label: string }
  | { type: "delta"; text: string }
  | { type: "done"; payload: Record<string, unknown> }
  /** A guest's balance once the turn is charged; follows `done`. */
  | { type: "guest_cp"; balance: GuestBudget }
  | { type: "error"; error: string };

export type BrainstormStreamHandlers = {
  onEvent: (event: BrainstormStreamEvent) => void;
  signal?: AbortSignal;
  /** Endpoint; the guest route when nobody is signed in. */
  path?: string;
};

/** Signed-in turns: memory graph + stored thread. */
export const BRAINSTORM_STREAM_PATH = "/api/chat/brainstorm/stream";
/**
 * Signed-out turns: live data only. No memory graph, no stored thread — the
 * page sends its own transcript back as `history`.
 */
export const GUEST_BRAINSTORM_STREAM_PATH = "/api/chat/brainstorm/guest/stream";

export class BrainstormStreamError extends Error {
  readonly status: number;
  /** An account is the way on (a guest limit, not a failure). */
  readonly authRequired: boolean;
  constructor(message: string, status: number, authRequired = false) {
    super(message);
    this.name = "BrainstormStreamError";
    this.status = status;
    this.authRequired = authRequired;
  }
}

/**
 * Run one turn against the streaming endpoint.
 *
 * Resolves when the stream closes. Throws `BrainstormStreamError` if the
 * endpoint is unreachable or rejects the request, which is the caller's signal
 * to fall back to the blocking `/api/chat` path.
 */
export async function streamBrainstormTurn(
  body: Record<string, unknown>,
  { onEvent, signal, path = BRAINSTORM_STREAM_PATH }: BrainstormStreamHandlers,
): Promise<void> {
  const token = await getApiToken();
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    Accept: "text/event-stream",
  };
  if (token) headers.Authorization = `Bearer ${token}`;

  const res = await fetch(apiUrl(path), {
    method: "POST",
    headers,
    body: JSON.stringify(body),
    signal,
    cache: "no-store",
    // Guests are known by a cookie, also when the API is on another origin.
    ...(path === GUEST_BRAINSTORM_STREAM_PATH
      ? { credentials: "include" as const }
      : {}),
  });

  if (!res.ok || !res.body) {
    // The server sends JSON (not SSE) for setup failures — surface its message.
    let message = `Stream failed (${res.status})`;
    let authRequired = false;
    try {
      const data = (await res.json()) as {
        error?: string;
        auth_required?: boolean;
      };
      if (data?.error) message = data.error;
      authRequired = data?.auth_required === true;
    } catch {
      /* non-JSON body; keep the status message */
    }
    throw new BrainstormStreamError(message, res.status, authRequired);
  }

  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";

  try {
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });

      let frameEnd: number;
      while ((frameEnd = buffer.indexOf("\n\n")) !== -1) {
        const frame = buffer.slice(0, frameEnd);
        buffer = buffer.slice(frameEnd + 2);
        // A frame's data may be split across several `data:` lines.
        const data = frame
          .split("\n")
          .filter((line) => line.startsWith("data:"))
          .map((line) => line.slice(5).trim())
          .join("");
        if (!data) continue; // keep-alive comment frame
        let parsed: BrainstormStreamEvent;
        try {
          parsed = JSON.parse(data) as BrainstormStreamEvent;
        } catch {
          // Malformed frame; keep reading rather than failing the turn. The
          // handler call is deliberately outside this catch — swallowing its
          // exceptions would hide the server's own `error` frames.
          continue;
        }
        onEvent(parsed);
      }
    }
  } finally {
    // Abort mid-turn leaves bytes in flight; releasing lets fetch tear down.
    reader.releaseLock();
  }
}
