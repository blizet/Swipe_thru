/**
 * Pipecat WebSocket voice session for the Conduence chat UI.
 * Connects to FastAPI /ws/voice (protobuf frames, 16 kHz in / 24 kHz out).
 */

import type { PipecatClient } from "@pipecat-ai/client-js";
import type { VoiceSessionState } from "@/lib/voice/voiceSessionState";
import { VoiceTelemetry } from "@/lib/voice/voiceTelemetry";

export type { VoiceSessionState } from "@/lib/voice/voiceSessionState";
export { isVoiceSessionActive } from "@/lib/voice/voiceSessionState";

export type VoiceSessionEventMap = {
  state: VoiceSessionState;
  userTranscript: { text?: string; final?: boolean };
  botTranscript: {
    text: string;
    spoken?: boolean;
    will_be_spoken?: boolean;
    source?: string;
    spoken_status?: string;
    spoken_progress?: { accumulated_text?: string; remaining_text?: string };
    aggregated_by?: string;
  };
  userStartedSpeaking: undefined;
  userStoppedSpeaking: undefined;
  botStoppedSpeaking: undefined;
  localAudioLevel: number;
  remoteAudioLevel: number;
  error: string;
  memorySaved: {
    episodeUuid: string;
    memoryText: string;
    userText: string;
  };
  /** A Brainstorm turn's chips, market list, or sources, as text chat returns them. */
  turnUi: {
    userText: string;
    data: Record<string, unknown>;
  };
};

type Listener<T> = (payload: T) => void;

function voiceWsBaseUrl(): string {
  const explicit = (process.env.NEXT_PUBLIC_VOICE_WS_URL || "").trim();
  if (explicit) return explicit.replace(/\/$/, "");

  const apiBase = (process.env.NEXT_PUBLIC_API_BASE_URL || "").trim().replace(
    /\/$/,
    "",
  );
  if (apiBase) {
    return `${apiBase.replace(/^http/i, "ws")}/ws/voice`;
  }

  // Next.js rewrites do not upgrade WebSockets reliably — hit FastAPI directly
  // in local development (same default as next.config.ts API_PROXY_TARGET).
  if (process.env.NODE_ENV === "development") {
    return "ws://127.0.0.1:5000/ws/voice";
  }

  const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
  return `${proto}//${window.location.host}/ws/voice`;
}

function voiceWsUrl(
  mode: string,
  token: string | null,
  graphId: string | null,
  voiceSessionId: string,
): string {
  const url = new URL(voiceWsBaseUrl());
  if (mode) url.searchParams.set("mode", mode);
  if (token) url.searchParams.set("token", token);
  if (graphId) url.searchParams.set("graph_id", graphId);
  url.searchParams.set("voice_session_id", voiceSessionId);
  return url.toString();
}

/**
 * Mic chunk size in bytes of 16 kHz PCM16. Unset keeps the transport default
 * (512 bytes, 16 ms); 2560 is the 80 ms Deepgram recommends for Flux.
 */
function micChunkBytes(): number | undefined {
  const raw = Number(process.env.NEXT_PUBLIC_VOICE_MIC_CHUNK_BYTES || "");
  return Number.isFinite(raw) && raw >= 320 && raw <= 8192 ? Math.round(raw) : undefined;
}

export type VoiceSessionController = {
  connect: (opts?: {
    mode?: string;
    token?: string | null;
    graphId?: string | null;
    /** The chat session the page shows, to confirm voice writes to the same one. */
    conversationId?: string | null;
  }) => Promise<void>;
  disconnect: () => Promise<void>;
  setMicEnabled: (enabled: boolean) => Promise<void>;
  on: <K extends keyof VoiceSessionEventMap>(
    event: K,
    fn: Listener<VoiceSessionEventMap[K]>,
  ) => () => void;
  getIsReady: () => boolean;
  destroy: () => void;
};

export function createVoiceSession(): VoiceSessionController {
  let client: PipecatClient | null = null;
  let isReady = false;
  let botAudioEl: HTMLAudioElement | null = null;
  let voiceSessionId: string | null = null;
  let telemetry: VoiceTelemetry | null = null;
  let expectedConversationId: string | null = null;
  // The transport's socket wrapper, read only for bufferedAmount.
  let transportRef: { _ws?: { bufferedAmount?: number } } | null = null;

  const listeners: {
    [K in keyof VoiceSessionEventMap]: Listener<VoiceSessionEventMap[K]>[];
  } = {
    state: [],
    userTranscript: [],
    botTranscript: [],
    userStartedSpeaking: [],
    userStoppedSpeaking: [],
    botStoppedSpeaking: [],
    localAudioLevel: [],
    remoteAudioLevel: [],
    error: [],
    memorySaved: [],
    turnUi: [],
  };

  const emitState = (state: VoiceSessionState) => {
    for (const fn of listeners.state) fn(state);
  };
  const emitError = (msg: string) => {
    for (const fn of listeners.error) fn(msg);
  };

  async function unlockBotAudio() {
    if (!botAudioEl) return;
    botAudioEl.muted = false;
    botAudioEl.play().catch(() => {});
  }

  async function ensureClient() {
    if (client) return client;

    // Voice SDK and protobuf code are only needed after the user connects.
    const [clientModule, transportModule, serializerModule] = await Promise.all([
      import("@pipecat-ai/client-js"),
      import("@pipecat-ai/websocket-transport"),
      import("@/lib/voice/tolerantProtobufSerializer"),
    ]);
    if (client) return client;
    const { PipecatClient } = clientModule;
    const { WebSocketTransport } = transportModule;
    const { TolerantProtobufFrameSerializer } = serializerModule;

    const baseUrl = voiceWsBaseUrl();
    const serializer = new TolerantProtobufFrameSerializer();
    serializer.tap = {
      onAudioSent: () => telemetry?.onAudioSent(),
      onAudioReceived: () => telemetry?.onAudioReceived(),
      onMessageReceived: (message) => telemetry?.onTapMessage(message),
    };
    const chunkBytes = micChunkBytes();
    const transport = new WebSocketTransport({
      wsUrl: baseUrl,
      // Cast: stock transport types only list audio|message; our wrapper
      // also returns { type: "ignored" } for interruption/text frames.
      serializer: serializer as never,
      recorderSampleRate: 16000,
      playerSampleRate: 24000,
      ...(chunkBytes
        ? {
            mediaManager: new transportModule.DailyMediaManager(
              true,
              true,
              undefined,
              undefined,
              chunkBytes,
              16000,
              24000,
            ),
          }
        : {}),
    });
    transportRef = transport as unknown as { _ws?: { bufferedAmount?: number } };
    client = new PipecatClient({
      transport,
      enableMic: true,
      enableCam: false,
      callbacks: {
        onTransportStateChanged(state) {
          isReady = state === "ready";
          if (state === "ready") {
            emitState("listening");
          } else if (state === "connected") {
            emitState("connected");
          } else if (state === "connecting" || state === "initializing") {
            emitState("connecting");
          } else if (state === "disconnecting") {
            emitState("disconnecting");
          } else {
            isReady = false;
            emitState("disconnected");
          }
        },

        onBotReady() {
          isReady = true;
          emitState("listening");
          if (client && !telemetry) {
            const c = client;
            telemetry = new VoiceTelemetry({
              send: (payload) => c.sendClientMessage("voice_telemetry", payload),
              request: (type, data) => c.sendClientRequest(type, data, 5000),
              bufferedAmount: () => transportRef?._ws?.bufferedAmount,
              expectedConversationId,
            });
            telemetry.start();
          }
        },

        onUserTranscript(data) {
          if (!data?.text) return;
          for (const fn of listeners.userTranscript) fn(data);
        },

        // Stream assistant text as soon as LLM tokens arrive (faster bubbles).
        // Do NOT trim — BPE tokens often carry a leading space (" Tesla", " take").
        // Trimming + re-joining with spaces produces "Shar pen ed" / "thesis ,".
        onBotLlmText(data) {
          const text = String(data?.text ?? "");
          if (!text) return;
          for (const fn of listeners.botTranscript) {
            fn({ text, spoken: true, source: "llm" });
          }
        },

        // Preferred RTVI path (replaces deprecated onBotTranscript).
        onBotOutput(data) {
          // Preserve whitespace for incremental TTS progress; word/sentence
          // aggregates are normalized later in the transcript bridge.
          const text = String(data?.text ?? "");
          if (!text.trim()) return;
          for (const fn of listeners.botTranscript) {
            fn({
              text,
              spoken: data?.will_be_spoken !== false,
              source: "tts",
              spoken_status: data?.spoken_status,
              spoken_progress: data?.spoken_progress,
              aggregated_by:
                typeof data?.aggregated_by === "string"
                  ? data.aggregated_by
                  : undefined,
              will_be_spoken: data?.will_be_spoken,
            });
          }
        },

        onBotLlmStarted() {
          emitState("processing");
        },

        // Bot-speaking is the server's view and includes a hold line; answer
        // latency comes from the answer marker in VoiceTelemetry instead.
        onBotStartedSpeaking() {
          emitState("speaking");
        },

        onBotStoppedSpeaking() {
          telemetry?.onBotStoppedSpeaking();
          for (const fn of listeners.botStoppedSpeaking) fn(undefined);
          emitState("listening");
        },

        onUserStartedSpeaking() {
          for (const fn of listeners.userStartedSpeaking) fn(undefined);
          emitState("listening");
        },

        // Turn numbering comes from the server's voice_turn messages; this
        // callback can fire more than once per turn, so it never counts turns.
        onUserStoppedSpeaking() {
          for (const fn of listeners.userStoppedSpeaking) fn(undefined);
          emitState("processing");
        },

        onLocalAudioLevel(level) {
          telemetry?.onLocalLevel(level);
          for (const fn of listeners.localAudioLevel) fn(level);
        },

        onRemoteAudioLevel(level) {
          telemetry?.onRemoteLevel(level);
          for (const fn of listeners.remoteAudioLevel) fn(level);
        },

        onServerMessage(data) {
          telemetry?.onServerMessage(data);
          const payload =
            data && typeof data === "object"
              ? (data as {
                  type?: string;
                  episode_uuid?: string;
                  memory_text?: string;
                  user_text?: string;
                  data?: unknown;
                })
              : null;
          if (payload?.type === "brainstorm_turn_ui") {
            if (!payload.data || typeof payload.data !== "object") return;
            for (const fn of listeners.turnUi) {
              fn({
                userText: String(payload.user_text || ""),
                data: payload.data as Record<string, unknown>,
              });
            }
            return;
          }
          if (!payload || payload.type !== "shape_memory_saved") return;
          const episodeUuid = String(payload.episode_uuid || "").trim();
          const memoryText = String(payload.memory_text || "").trim();
          if (!episodeUuid || !memoryText) return;
          for (const fn of listeners.memorySaved) {
            fn({
              episodeUuid,
              memoryText,
              userText: String(payload.user_text || ""),
            });
          }
        },

        onError(err) {
          const msg =
            (err as { data?: { message?: string }; message?: string })?.data
              ?.message ||
            (err as { message?: string })?.message ||
            "Voice connection error";
          emitError(msg);
          emitState("disconnected");
        },

        onTrackStarted(track, participant) {
          if (participant?.local || track.kind !== "audio") return;
          if (!botAudioEl) {
            botAudioEl = document.createElement("audio");
            botAudioEl.autoplay = true;
            botAudioEl.setAttribute("playsinline", "true");
            botAudioEl.style.display = "none";
            document.body.appendChild(botAudioEl);
          }
          botAudioEl.srcObject = new MediaStream([track]);
          botAudioEl.play().catch(() => {});
        },
      },
    });

    return client;
  }

  const controller: VoiceSessionController = {
    async connect({
      mode = "brainstorm",
      token = null,
      graphId = null,
      conversationId = null,
    } = {}) {
      const pc = await ensureClient();
      voiceSessionId = crypto.randomUUID();
      expectedConversationId = conversationId;
      emitState("connecting");
      await unlockBotAudio();
      await pc.connect({ wsUrl: voiceWsUrl(mode, token, graphId, voiceSessionId) });
    },

    async disconnect() {
      if (!client) {
        emitState("disconnected");
        return;
      }
      const c = client;
      client = null;
      isReady = false;
      voiceSessionId = null;
      telemetry?.stop();
      telemetry = null;
      transportRef = null;
      emitState("disconnecting");
      try {
        await c.disconnect();
      } catch {
        // already dead
      }
      if (botAudioEl) {
        botAudioEl.srcObject = null;
        botAudioEl.remove();
        botAudioEl = null;
      }
      emitState("disconnected");
    },

    async setMicEnabled(enabled: boolean) {
      if (!client) return;
      await client.enableMic(Boolean(enabled));
    },

    on(event, fn) {
      listeners[event].push(fn as Listener<VoiceSessionEventMap[typeof event]>);
      return () => {
        const list = listeners[event];
        const idx = list.indexOf(
          fn as Listener<VoiceSessionEventMap[typeof event]>,
        );
        if (idx >= 0) list.splice(idx, 1);
      };
    },

    getIsReady() {
      return isReady;
    },

    destroy() {
      void controller.disconnect();
      for (const key of Object.keys(listeners) as (keyof VoiceSessionEventMap)[]) {
        listeners[key].length = 0;
      }
    },
  };

  return controller;
}
