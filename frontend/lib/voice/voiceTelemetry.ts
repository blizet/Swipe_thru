/**
 * Content-free browser timing for each voice turn.
 *
 * The server owns turn identity: it announces every user turn with a
 * `voice_turn` message (turn_id, turn_index), and writes an
 * `answer_audio_start` marker on the socket right before the first chunk of
 * the answer, so a hold line can never be mistaken for the answer here.
 * Milestones that happen before the server names the turn (speech start, the
 * first mic frame) are held briefly and attached to the next turn.
 *
 * Times are `performance.now()` milliseconds. The server converts them with
 * the clock offset from the lowest-RTT `voice_ping`. Nothing here carries
 * audio, transcript, or answer text; batches go to the server as an RTVI
 * client message on the existing socket.
 */

import type { RTVIMessage } from "@pipecat-ai/client-js";

export type BrowserMilestone =
  | "browser_speech_started"
  | "browser_first_mic_frame"
  | "browser_speech_stopped"
  | "browser_last_mic_frame"
  | "browser_answer_audio_received"
  | "browser_playback_started"
  | "browser_playback_completed"
  | "browser_playback_interrupted";

type TelemetryEvent = { turn_id: string; milestone: BrowserMilestone; t_ms: number };
type ClockSample = { rtt_ms: number; offset_ms: number };

/** Local mic level that counts as speech, and the level that ends it. */
const SPEECH_ON_LEVEL = 0.06;
const SPEECH_OFF_LEVEL = 0.03;
/** Quiet this long ends local speech; the end time is the last loud sample. */
const SPEECH_OFF_HOLD_MS = 250;
/** Remote (player) level that means answer audio is actually audible. */
const PLAYBACK_LEVEL = 0.02;
/** A pre-turn milestone older than this is not attached to the next turn. */
const PRE_TURN_WINDOW_MS = 4000;
const FLUSH_INTERVAL_MS = 2000;
const PING_INTERVAL_MS = 10000;

type VoiceTurnMessage = {
  type?: string;
  event?: string;
  turn_id?: string;
  conversation_id?: string | null;
};

export type VoiceTelemetryDeps = {
  send: (payload: Record<string, unknown>) => void;
  request: (type: string, data: Record<string, unknown>) => Promise<unknown>;
  bufferedAmount: () => number | undefined;
  expectedConversationId: string | null;
};

function isVoiceTurn(data: unknown): data is VoiceTurnMessage {
  return !!data && typeof data === "object" && (data as VoiceTurnMessage).type !== undefined;
}

function deviceClass(): "mobile" | "desktop" {
  const nav = navigator as Navigator & { userAgentData?: { mobile?: boolean } };
  if (typeof nav.userAgentData?.mobile === "boolean") {
    return nav.userAgentData.mobile ? "mobile" : "desktop";
  }
  return /Mobi|Android|iPhone|iPad/i.test(navigator.userAgent) ? "mobile" : "desktop";
}

function networkType(): string | undefined {
  const nav = navigator as Navigator & { connection?: { effectiveType?: string } };
  return nav.connection?.effectiveType;
}

export class VoiceTelemetry {
  private readonly deps: VoiceTelemetryDeps;
  private turnId: string | null = null;
  private events: TelemetryEvent[] = [];
  private preTurn: { milestone: BrowserMilestone; t_ms: number }[] = [];
  private clock: ClockSample[] = [];
  private speaking = false;
  private lastLoudAt = 0;
  private quietSince: number | null = null;
  private wantFirstFrame = false;
  private wantLastFrame = false;
  private answerTurnId: string | null = null;
  private answerReceived = false;
  private playingTurnId: string | null = null;
  private sendTimes: number[] = [];
  private conversationMatch: boolean | null = null;
  private flushTimer: ReturnType<typeof setInterval> | null = null;
  private pingTimer: ReturnType<typeof setInterval> | null = null;

  constructor(deps: VoiceTelemetryDeps) {
    this.deps = deps;
  }

  start() {
    void this.ping();
    window.setTimeout(() => void this.ping(), 1000);
    window.setTimeout(() => void this.ping(), 2000);
    this.pingTimer = setInterval(() => void this.ping(), PING_INTERVAL_MS);
    this.flushTimer = setInterval(() => this.flush(), FLUSH_INTERVAL_MS);
  }

  stop() {
    if (this.pingTimer) clearInterval(this.pingTimer);
    if (this.flushTimer) clearInterval(this.flushTimer);
    this.pingTimer = null;
    this.flushTimer = null;
    this.flush();
  }

  private async ping() {
    const sent = performance.now();
    try {
      const reply = (await this.deps.request("voice_ping", { t_client_ms: sent })) as
        | { t_server_ms?: number }
        | undefined;
      const now = performance.now();
      if (typeof reply?.t_server_ms !== "number") return;
      const rtt = now - sent;
      this.clock.push({
        rtt_ms: Math.round(rtt * 10) / 10,
        offset_ms: Math.round((reply.t_server_ms - (sent + rtt / 2)) * 10) / 10,
      });
    } catch {
      // A missed ping only widens the offset error; never break the call.
    }
  }

  private record(milestone: BrowserMilestone, t_ms = performance.now()) {
    if (this.turnId) {
      this.events.push({ turn_id: this.turnId, milestone, t_ms });
    } else {
      this.preTurn.push({ milestone, t_ms });
    }
  }

  /** Local mic level: a level proxy for when the user starts and stops. */
  onLocalLevel(level: number) {
    const now = performance.now();
    if (level >= SPEECH_ON_LEVEL) {
      this.lastLoudAt = now;
      this.quietSince = null;
      if (!this.speaking) {
        this.speaking = true;
        this.wantFirstFrame = true;
        // Speech before the server names the turn belongs to the next turn.
        this.preTurn.push({ milestone: "browser_speech_started", t_ms: now });
      }
      return;
    }
    if (!this.speaking || level > SPEECH_OFF_LEVEL) return;
    this.quietSince ??= now;
    if (now - this.quietSince >= SPEECH_OFF_HOLD_MS) {
      this.speaking = false;
      this.wantLastFrame = true;
      this.record("browser_speech_stopped", this.lastLoudAt);
    }
  }

  onAudioSent() {
    const now = performance.now();
    this.sendTimes.push(now);
    if (this.sendTimes.length > 400) this.sendTimes.splice(0, this.sendTimes.length - 400);
    if (this.wantFirstFrame) {
      this.wantFirstFrame = false;
      this.preTurn.push({ milestone: "browser_first_mic_frame", t_ms: now });
    }
    if (this.wantLastFrame) {
      this.wantLastFrame = false;
      this.record("browser_last_mic_frame", now);
    }
  }

  /** Server messages in callback order: turn announcements and the session id. */
  onServerMessage(data: unknown) {
    if (!isVoiceTurn(data)) return;
    if (data.type === "voice_session") {
      const expected = this.deps.expectedConversationId;
      if (expected) this.conversationMatch = data.conversation_id === expected;
      return;
    }
    if (data.type !== "voice_turn" || data.event !== "user_turn_started" || !data.turn_id) return;
    if (this.playingTurnId && this.playingTurnId !== data.turn_id) {
      this.events.push({
        turn_id: this.playingTurnId,
        milestone: "browser_playback_interrupted",
        t_ms: performance.now(),
      });
      this.playingTurnId = null;
    }
    this.turnId = data.turn_id;
    const cutoff = performance.now() - PRE_TURN_WINDOW_MS;
    for (const mark of this.preTurn) {
      if (mark.t_ms >= cutoff) this.events.push({ turn_id: data.turn_id, ...mark });
    }
    this.preTurn = [];
  }

  /** The serializer tap: messages in socket order, so the answer marker is exact. */
  onTapMessage(message: RTVIMessage) {
    const data = (message as { type?: string; data?: unknown }).data;
    if ((message as { type?: string }).type !== "server-message" || !isVoiceTurn(data)) return;
    if (data.type === "voice_turn" && data.event === "answer_audio_start" && data.turn_id) {
      this.answerTurnId = data.turn_id;
      this.answerReceived = false;
    }
  }

  onAudioReceived() {
    if (!this.answerTurnId || this.answerReceived) return;
    this.answerReceived = true;
    this.events.push({
      turn_id: this.answerTurnId,
      milestone: "browser_answer_audio_received",
      t_ms: performance.now(),
    });
  }

  /** Player output level: the first audible answer sample after the marker. */
  onRemoteLevel(level: number) {
    if (!this.answerTurnId || !this.answerReceived || level < PLAYBACK_LEVEL) return;
    this.playingTurnId = this.answerTurnId;
    this.events.push({
      turn_id: this.answerTurnId,
      milestone: "browser_playback_started",
      t_ms: performance.now(),
    });
    this.answerTurnId = null;
  }

  onBotStoppedSpeaking() {
    if (!this.playingTurnId) return;
    this.events.push({
      turn_id: this.playingTurnId,
      milestone: "browser_playback_completed",
      t_ms: performance.now(),
    });
    this.playingTurnId = null;
    this.flush();
  }

  private sendJitterMs(): number | undefined {
    const times = this.sendTimes;
    if (times.length < 10) return undefined;
    const gaps = times.slice(1).map((t, i) => t - times[i]);
    const sorted = [...gaps].sort((a, b) => a - b);
    const median = sorted[Math.floor(sorted.length / 2)];
    const deviations = gaps.map((g) => Math.abs(g - median)).sort((a, b) => a - b);
    return Math.round(deviations[Math.floor(deviations.length * 0.95)] * 10) / 10;
  }

  flush() {
    if (!this.events.length && !this.clock.length && this.conversationMatch === null) return;
    const bestRtt = this.clock.reduce<number | undefined>(
      (best, s) => (best === undefined || s.rtt_ms < best ? s.rtt_ms : best),
      undefined,
    );
    const payload: Record<string, unknown> = {
      events: this.events.splice(0, 64),
      clock: this.clock.splice(0, 16),
      device: deviceClass(),
      transport: {
        rtt_ms: bestRtt,
        buffered_amount: this.deps.bufferedAmount(),
        send_interval_jitter_ms: this.sendJitterMs(),
        network_type: networkType(),
      },
    };
    if (this.conversationMatch !== null) {
      payload.conversation_id_match = this.conversationMatch;
      this.conversationMatch = null;
    }
    try {
      this.deps.send(payload);
    } catch {
      // Telemetry never interrupts a call.
    }
  }
}
