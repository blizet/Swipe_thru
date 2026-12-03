"use client";

import { useEffect, useImperativeHandle, useRef, forwardRef } from "react";
import { isVoiceSessionActive, type VoiceSessionState } from "@/lib/voice/voiceSessionState";

type VoiceOrbHandleInternal = {
  setVoiceState: (state: string) => void;
  setMicLevel: (level: number) => void;
  setBotLevel: (level: number) => void;
  start: () => void;
  stop: () => void;
};

export type VoiceOrbHandle = {
  setMicLevel: (level: number) => void;
  setBotLevel: (level: number) => void;
};

const LABELS: Partial<Record<VoiceSessionState, string>> = {
  connecting: "Connecting…",
  connected: "Listening…",
  listening: "Listening…",
  speaking: "Speaking…",
  processing: "Processing…",
  disconnecting: "Disconnecting…",
};

type VoiceOrbProps = {
  state: VoiceSessionState;
};

export const VoiceOrb = forwardRef<VoiceOrbHandle, VoiceOrbProps>(
  function VoiceOrb({ state }, ref) {
    const hostRef = useRef<HTMLDivElement | null>(null);
    const orbRef = useRef<VoiceOrbHandleInternal | null>(null);
    const active = isVoiceSessionActive(state);

    useImperativeHandle(
      ref,
      () => ({
        setMicLevel(level: number) {
          orbRef.current?.setMicLevel(level);
        },
        setBotLevel(level: number) {
          orbRef.current?.setBotLevel(level);
        },
      }),
      [],
    );

    useEffect(() => {
      if (!active) {
        orbRef.current?.setVoiceState(state);
        orbRef.current?.stop();
        return;
      }
      if (orbRef.current) {
        orbRef.current.setVoiceState(state);
        orbRef.current.start();
        return;
      }
      let cancelled = false;
      void import("@/lib/voice/voiceOrbCanvas")
        .then(({ mountVoiceOrb }) => {
          if (cancelled || !hostRef.current) return;
          const orb = mountVoiceOrb(hostRef.current) as VoiceOrbHandleInternal;
          orbRef.current = orb;
          orb.setVoiceState(state);
          orb.start();
        })
        .catch(() => {});
      return () => {
        cancelled = true;
      };
    }, [active, state]);

    useEffect(() => {
      return () => {
        orbRef.current?.stop();
        orbRef.current = null;
      };
    }, []);

    const label = LABELS[state] || "";

    return (
      <div
        className="voice-orb-wrap"
        id="voice-orb-wrap"
        style={{ display: active ? "flex" : "none" }}
        aria-hidden={!active}
      >
        <div className="voice-orb-stack">
          <div
            ref={hostRef}
            id="voice-orb"
            className="voice-orb-host"
            aria-hidden="true"
          />
          <p className="voice-orb-label" id="voice-orb-label">
            {label}
          </p>
        </div>
      </div>
    );
  },
);
