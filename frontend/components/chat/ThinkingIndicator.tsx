"use client";

import { useEffect, useState } from "react";

/** Present-participle status words, Claude-Code-style but flavored for markets/agents/memory. */
const THINKING_WORDS = [
  "Thinking",
  "Pondering",
  "Forecasting",
  "Triangulating",
  "Cross-referencing",
  "Synthesizing",
  "Weighing the odds",
  "Scanning the tape",
  "Consulting the graph",
  "Connecting the dots",
  "Running the numbers",
  "Parsing the signal",
  "Sizing it up",
  "Reading the room",
  "Untangling the thread",
  "Chasing the edge",
  "Digging through memory",
  "Pricing it in",
  "Checking the odds",
  "Following the money",
] as const;

function pickWord(exclude?: string): string {
  let word = THINKING_WORDS[Math.floor(Math.random() * THINKING_WORDS.length)];
  let guard = 0;
  while (word === exclude && guard++ < 6) {
    word = THINKING_WORDS[Math.floor(Math.random() * THINKING_WORDS.length)];
  }
  return word;
}

type ThinkingIndicatorProps = {
  /** Wall-clock elapsed (e.g. agents). Off for Brainstorm / Shape. */
  showTimer?: boolean;
};

/** Cycling "Pondering… / Forecasting…" status line, in the spirit of Claude Code's CLI spinner. */
export function ThinkingIndicator({ showTimer = true }: ThinkingIndicatorProps) {
  const [word, setWord] = useState<string>(() => pickWord());
  const [elapsed, setElapsed] = useState(0);

  useEffect(() => {
    const wordId = setInterval(() => {
      setWord((prev) => pickWord(prev));
    }, 2200);
    if (!showTimer) {
      return () => clearInterval(wordId);
    }
    const clockId = setInterval(() => {
      setElapsed((s) => s + 1);
    }, 1000);
    return () => {
      clearInterval(wordId);
      clearInterval(clockId);
    };
  }, [showTimer]);

  return (
    <div className="thinking-indicator" role="status" aria-live="polite">
      <span className="thinking-indicator__glyph" aria-hidden="true">
        ✳
      </span>
      <span className="thinking-indicator__word">{word}…</span>
      {showTimer ? (
        <span className="thinking-indicator__time">{elapsed}s</span>
      ) : null}
    </div>
  );
}

export default ThinkingIndicator;
