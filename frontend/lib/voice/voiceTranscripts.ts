/**
 * Live voice → chat bubble bridge (ported from the pre-React app.js logic).
 * Streams interim user / bot transcripts into ChatApp messages with debounced commits.
 */

import {
  appendLlmTokenChunk,
  normalizeAssistantDisplayText,
} from "@/lib/chat/textFormat";

export type VoiceBubbleRole = "user" | "assistant";

export { appendLlmTokenChunk, normalizeAssistantDisplayText };

export type VoiceBubbleMessage = {
  id: string;
  role: VoiceBubbleRole;
  text: string;
  pending?: boolean;
  sourceMode?: string | null;
};

type AppendFn = (partial: {
  role: VoiceBubbleRole;
  text: string;
  pending?: boolean;
  sourceMode?: string | null;
}) => VoiceBubbleMessage;

type UpdateFn = (id: string, updates: { text?: string; pending?: boolean }) => void;
type RemoveFn = (id: string) => void;

const USER_TRANSCRIPT_DEBOUNCE_MS = 900;
const BOT_TRANSCRIPT_DEBOUNCE_MS = 1200;
const USER_IDLE_FLUSH_MS = 1500;
const DEDUPE_WINDOW_MS = 12000;
const BOT_CHUNK_DEDUPE_MS = 2500;
const TRANSCRIPT_MERGE_WINDOW_MS = 3500;

function normalizeTranscriptText(text: string | undefined | null): string {
  return (text || "").trim().replace(/\s+/g, " ");
}

function endsWithTerminalPunctuation(text: string): boolean {
  return /[.!?]$/.test((text || "").trim());
}

/**
 * Append word/sentence transcript chunks (TTS / STT). These arrive as whole
 * words, so a joining space is appropriate when there is no overlap.
 */
function appendTranscriptChunk(previous: string, incoming: string): string {
  const prev = normalizeTranscriptText(previous);
  const next = normalizeTranscriptText(incoming);
  if (!next) return prev;
  if (!prev) return next;
  if (next === prev) return prev;
  if (next.startsWith(prev) || next.includes(prev)) return next;
  if (prev.startsWith(next) || prev.includes(next)) return prev;

  const overlapMin = 4;
  const maxOverlap = Math.min(prev.length, next.length);
  for (let i = maxOverlap; i >= overlapMin; i -= 1) {
    if (prev.endsWith(next.slice(0, i))) {
      return `${prev}${next.slice(i)}`.replace(/\s+/g, " ").trim();
    }
  }

  return `${prev} ${next}`.replace(/\s+/g, " ").trim();
}

function isLikelyDuplicateTranscript(
  next: string,
  lastText: string,
  lastAt: number,
): boolean {
  const a = normalizeTranscriptText(next).toLowerCase();
  const b = normalizeTranscriptText(lastText).toLowerCase();
  if (!a || !b) return false;
  if (Date.now() - lastAt > DEDUPE_WINDOW_MS) return false;
  if (a === b) return true;
  if (a.includes(b) || b.includes(a)) return true;
  return false;
}

export type BotTranscriptPayload = {
  text?: string;
  spoken?: boolean;
  will_be_spoken?: boolean;
  source?: string;
  spoken_status?: string;
  spoken_progress?: { accumulated_text?: string };
  aggregated_by?: string;
};

export type VoiceTranscriptBridge = {
  handleUserTranscript: (data: { text?: string; final?: boolean }) => void;
  handleBotTranscript: (data: BotTranscriptPayload) => void;
  onUserStartedSpeaking: () => void;
  onUserStoppedSpeaking: () => void;
  onBotStartedSpeaking: () => void;
  onBotStoppedSpeaking: () => void;
  onListening: () => void;
  commitAll: () => void;
  reset: () => void;
};

export function createVoiceTranscriptBridge(opts: {
  appendMessage: AppendFn;
  updateMessage: UpdateFn;
  removeMessage: RemoveFn;
  scrollToEnd: () => void;
  getSourceMode?: () => string | null;
}): VoiceTranscriptBridge {
  let partialUserId: string | null = null;
  let botMsgId: string | null = null;
  let lastUserId: string | null = null;
  let lastBotId: string | null = null;
  let lastUserText = "";
  let lastBotText = "";
  let lastUserCommitAt = 0;
  let lastBotCommitAt = 0;

  let pendingUserFinalText = "";
  let pendingUserInterimText = "";
  let pendingBotText = "";
  let committedBotResponseText = "";
  let botReceivedSentence = false;
  let botSpokeAfterLastUser = false;
  let lastBotChunkText = "";
  let lastBotChunkAt = 0;
  let preferLlmText = false;

  let userCommitTimer: ReturnType<typeof setTimeout> | null = null;
  let botCommitTimer: ReturnType<typeof setTimeout> | null = null;

  // Mirror of last written bubble text for merge decisions without reading React state.
  const textById = new Map<string, string>();

  const currentSourceMode = () => opts.getSourceMode?.() ?? null;

  const clearUserCommitTimer = () => {
    if (userCommitTimer) {
      clearTimeout(userCommitTimer);
      userCommitTimer = null;
    }
  };
  const clearBotCommitTimer = () => {
    if (botCommitTimer) {
      clearTimeout(botCommitTimer);
      botCommitTimer = null;
    }
  };

  const combinedPendingUserText = () => {
    const finalText = normalizeTranscriptText(pendingUserFinalText);
    const interimText = normalizeTranscriptText(pendingUserInterimText);
    if (!finalText) return interimText;
    if (!interimText) return finalText;
    if (
      interimText === finalText ||
      interimText.startsWith(finalText) ||
      interimText.includes(finalText)
    ) {
      return interimText;
    }
    if (finalText.includes(interimText)) return finalText;
    return appendTranscriptChunk(finalText, interimText);
  };

  const renderPendingUserBubble = () => {
    const pendingUserText = combinedPendingUserText();
    if (!pendingUserText) return;
    if (!partialUserId) {
      const msg = opts.appendMessage({
        role: "user",
        text: pendingUserText,
        pending: true,
        sourceMode: currentSourceMode(),
      });
      partialUserId = msg.id;
      textById.set(msg.id, pendingUserText);
    } else {
      opts.updateMessage(partialUserId, { text: pendingUserText, pending: true });
      textById.set(partialUserId, pendingUserText);
    }
    opts.scrollToEnd();
  };

  const updatePendingUserBubble = (
    text: string,
    { final = false }: { final?: boolean } = {},
  ) => {
    const t = normalizeTranscriptText(text);
    if (!t) return;

    if (final) {
      const merged = appendTranscriptChunk(pendingUserFinalText, t);
      if (
        normalizeTranscriptText(merged) ===
        normalizeTranscriptText(pendingUserFinalText)
      ) {
        return;
      }
      pendingUserFinalText = merged;
      pendingUserInterimText = "";
    } else {
      pendingUserInterimText = t;
    }

    renderPendingUserBubble();
  };

  const commitPendingUserTranscript = () => {
    clearUserCommitTimer();
    const text = combinedPendingUserText().trim();
    if (!text) {
      if (partialUserId) {
        opts.removeMessage(partialUserId);
        textById.delete(partialUserId);
        partialUserId = null;
      }
      pendingUserFinalText = "";
      pendingUserInterimText = "";
      return;
    }

    if (partialUserId) {
      if (isLikelyDuplicateTranscript(text, lastUserText, lastUserCommitAt)) {
        opts.removeMessage(partialUserId);
        textById.delete(partialUserId);
        partialUserId = null;
        pendingUserFinalText = "";
        pendingUserInterimText = "";
        return;
      }
      if (lastUserId && partialUserId !== lastUserId) {
        const merged = appendTranscriptChunk(lastUserText, text);
        opts.updateMessage(lastUserId, { text: merged, pending: false });
        textById.set(lastUserId, merged);
        opts.removeMessage(partialUserId);
        textById.delete(partialUserId);
        lastUserCommitAt = Date.now();
        lastUserText = normalizeTranscriptText(merged);
      } else {
        opts.updateMessage(partialUserId, { text, pending: false });
        textById.set(partialUserId, text);
        lastUserId = partialUserId;
        lastUserCommitAt = Date.now();
        lastUserText = text;
      }
      partialUserId = null;
    } else {
      if (isLikelyDuplicateTranscript(text, lastUserText, lastUserCommitAt)) {
        pendingUserFinalText = "";
        pendingUserInterimText = "";
        return;
      }
      const msg = opts.appendMessage({
        role: "user",
        text,
        sourceMode: currentSourceMode(),
      });
      lastUserId = msg.id;
      textById.set(msg.id, text);
      lastUserCommitAt = Date.now();
      lastUserText = text;
    }
    pendingUserFinalText = "";
    pendingUserInterimText = "";
    opts.scrollToEnd();
  };

  const scheduleUserTranscriptCommit = (delay = USER_TRANSCRIPT_DEBOUNCE_MS) => {
    clearUserCommitTimer();
    userCommitTimer = setTimeout(commitPendingUserTranscript, delay);
  };

  const commitPendingBotTranscript = ({
    resetActive = false,
  }: { resetActive?: boolean } = {}) => {
    clearBotCommitTimer();
    const text = normalizeAssistantDisplayText(
      pendingBotText || (botMsgId ? textById.get(botMsgId) : "") || "",
    );
    if (!text) {
      if (resetActive) {
        botMsgId = null;
        pendingBotText = "";
        botReceivedSentence = false;
      }
      return;
    }

    if (botMsgId) {
      if (
        botMsgId !== lastBotId &&
        isLikelyDuplicateTranscript(text, lastBotText, lastBotCommitAt)
      ) {
        opts.removeMessage(botMsgId);
        textById.delete(botMsgId);
        pendingBotText = "";
        botMsgId = null;
        botReceivedSentence = false;
        return;
      }

      const recentBotCommit =
        Date.now() - lastBotCommitAt <= TRANSCRIPT_MERGE_WINDOW_MS;
      const lastText = lastBotId ? textById.get(lastBotId) || "" : "";
      if (
        lastBotId &&
        botMsgId !== lastBotId &&
        recentBotCommit &&
        (!endsWithTerminalPunctuation(lastText) ||
          (text && text.startsWith(normalizeTranscriptText(lastText))))
      ) {
        const merged = appendTranscriptChunk(lastText, text);
        opts.updateMessage(lastBotId, { text: merged });
        textById.set(lastBotId, merged);
        opts.removeMessage(botMsgId);
        textById.delete(botMsgId);
        botMsgId = lastBotId;
        lastBotCommitAt = Date.now();
        lastBotText = normalizeTranscriptText(merged);
      } else {
        opts.updateMessage(botMsgId, { text });
        textById.set(botMsgId, text);
        lastBotId = botMsgId;
        lastBotCommitAt = Date.now();
        lastBotText = normalizeTranscriptText(text);
      }
    }

    pendingBotText = resetActive ? "" : text;
    if (resetActive) {
      botMsgId = null;
      botReceivedSentence = false;
      committedBotResponseText = "";
    }
    opts.scrollToEnd();
  };

  const scheduleBotTranscriptCommit = (delay = BOT_TRANSCRIPT_DEBOUNCE_MS) => {
    clearBotCommitTimer();
    botCommitTimer = setTimeout(() => commitPendingBotTranscript(), delay);
  };

  const extractBotDisplayText = (data: BotTranscriptPayload) => {
    const accumulated = data?.spoken_progress?.accumulated_text;
    if (typeof accumulated === "string" && accumulated.trim()) return accumulated;
    return data?.text || "";
  };

  const handleBotTranscript = (data: BotTranscriptPayload) => {
    const spoken = data.will_be_spoken ?? data.spoken;
    if (spoken === false) return;

    if (data.source === "llm") {
      const chunk = String(data.text ?? "");
      if (!chunk) return;
      const merged = appendLlmTokenChunk(pendingBotText, chunk);
      if (merged === pendingBotText) return;
      pendingBotText = merged;
      preferLlmText = true;
    } else {
      // Prefer the LLM token stream as the text of record so TTS word/sentence
      // aggregates cannot flatten newlines the section parser needs.
      if (preferLlmText && pendingBotText.trim()) {
        scheduleBotTranscriptCommit();
        return;
      }
      const rawText = extractBotDisplayText(data);
      const chunk = normalizeTranscriptText(rawText);
      if (!chunk) return;

      const isProgress =
        data.spoken_status === "in-progress" ||
        data.spoken_status === "completed";

      if (!isProgress) {
        if (data.aggregated_by === "word" && botReceivedSentence) return;
        if (
          chunk === lastBotChunkText &&
          Date.now() - lastBotChunkAt <= BOT_CHUNK_DEDUPE_MS
        ) {
          return;
        }
        lastBotChunkText = chunk;
        lastBotChunkAt = Date.now();
        if (data.aggregated_by === "sentence") botReceivedSentence = true;
      }

      if (isProgress) {
        pendingBotText = committedBotResponseText
          ? appendTranscriptChunk(committedBotResponseText, chunk)
          : chunk;
      } else {
        pendingBotText = committedBotResponseText
          ? appendTranscriptChunk(
              committedBotResponseText,
              normalizeTranscriptText(rawText),
            )
          : normalizeTranscriptText(rawText);
      }
    }

    const displayText = normalizeAssistantDisplayText(pendingBotText);
    if (!displayText) return;

    if (!botMsgId) {
      const msg = opts.appendMessage({
        role: "assistant",
        text: displayText,
        sourceMode: currentSourceMode(),
      });
      botMsgId = msg.id;
      textById.set(msg.id, displayText);
    } else {
      opts.updateMessage(botMsgId, { text: displayText });
      textById.set(botMsgId, displayText);
    }
    opts.scrollToEnd();

    if (data.spoken_status === "completed") {
      committedBotResponseText = pendingBotText;
    }

    scheduleBotTranscriptCommit();
  };

  const reset = () => {
    clearUserCommitTimer();
    clearBotCommitTimer();
    partialUserId = null;
    botMsgId = null;
    pendingUserFinalText = "";
    pendingUserInterimText = "";
    pendingBotText = "";
    lastUserId = null;
    lastUserCommitAt = 0;
    lastUserText = "";
    lastBotId = null;
    lastBotCommitAt = 0;
    lastBotText = "";
    botReceivedSentence = false;
    committedBotResponseText = "";
    botSpokeAfterLastUser = false;
    lastBotChunkText = "";
    lastBotChunkAt = 0;
    preferLlmText = false;
    textById.clear();
  };

  return {
    handleUserTranscript(data) {
      if (!data?.text) return;
      updatePendingUserBubble(data.text, { final: data.final === true });
      scheduleUserTranscriptCommit(USER_IDLE_FLUSH_MS);
    },

    handleBotTranscript,

    onUserStartedSpeaking() {
      if (botSpokeAfterLastUser) {
        lastUserId = null;
        lastUserCommitAt = 0;
        botSpokeAfterLastUser = false;
      }
      commitPendingBotTranscript({ resetActive: true });
      committedBotResponseText = "";
      preferLlmText = false;
    },

    onUserStoppedSpeaking() {
      scheduleUserTranscriptCommit(USER_IDLE_FLUSH_MS);
    },

    onBotStartedSpeaking() {
      commitPendingUserTranscript();
    },

    onBotStoppedSpeaking() {
      botSpokeAfterLastUser = true;
      commitPendingBotTranscript();
    },

    onListening() {
      scheduleBotTranscriptCommit();
    },

    commitAll() {
      commitPendingUserTranscript();
      commitPendingBotTranscript();
    },

    reset,
  };
}
