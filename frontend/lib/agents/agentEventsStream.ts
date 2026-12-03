/**
 * Live push channel for a single agent's DB state changes.
 *
 * Native EventSource can't send an Authorization header, and this API is
 * Bearer-token auth'd, so this reads the SSE stream by hand over fetch +
 * ReadableStream instead of using EventSource.
 */
import { apiUrl, getApiToken } from "@/lib/api";

export type AgentStreamEvent = {
  type: string;
  [key: string]: unknown;
};

const RECONNECT_DELAY_MS = 3000;

/** Subscribe to `/api/agents/{agentId}/events`. Returns an unsubscribe function. */
export function subscribeAgentEvents(
  agentId: string,
  onEvent: (event: AgentStreamEvent) => void,
): () => void {
  if (!agentId) return () => {};

  let active = true;
  let abortController: AbortController | null = null;
  let reconnectTimer: ReturnType<typeof setTimeout> | null = null;

  async function connect() {
    if (!active) return;
    abortController = new AbortController();
    try {
      const token = await getApiToken();
      const headers: HeadersInit = {};
      if (token) headers.Authorization = `Bearer ${token}`;
      const res = await fetch(
        apiUrl(`/api/agents/${encodeURIComponent(agentId)}/events`),
        { headers, signal: abortController.signal, cache: "no-store" },
      );
      if (!res.ok || !res.body) {
        throw new Error(`agent event stream failed (${res.status})`);
      }

      const reader = res.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";
      while (active) {
        const { value, done } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        let frameEnd: number;
        while ((frameEnd = buffer.indexOf("\n\n")) !== -1) {
          const frame = buffer.slice(0, frameEnd);
          buffer = buffer.slice(frameEnd + 2);
          const data = frame
            .split("\n")
            .filter((line) => line.startsWith("data:"))
            .map((line) => line.slice(5).trim())
            .join("");
          if (!data) continue; // keep-alive comment line, nothing to parse
          try {
            onEvent(JSON.parse(data) as AgentStreamEvent);
          } catch {
            // malformed frame; ignore and keep reading
          }
        }
      }
    } catch {
      // network drop / server restart — reconnect below unless torn down
    }
    if (active) {
      reconnectTimer = setTimeout(connect, RECONNECT_DELAY_MS);
    }
  }

  void connect();

  return () => {
    active = false;
    if (reconnectTimer) clearTimeout(reconnectTimer);
    abortController?.abort();
  };
}
