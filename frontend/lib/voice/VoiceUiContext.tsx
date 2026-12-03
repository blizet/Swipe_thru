"use client";

import {
  createContext,
  useCallback,
  useContext,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import {
  isVoiceSessionActive,
  type VoiceSessionState,
} from "@/lib/voice/voiceSessionState";

type VoiceUiContextValue = {
  voiceState: VoiceSessionState;
  setVoiceState: (state: VoiceSessionState) => void;
  voiceActive: boolean;
  onVoiceClick: (() => void) | undefined;
  registerVoiceHandler: (handler: (() => void) | null) => void;
};

const VoiceUiContext = createContext<VoiceUiContextValue | null>(null);

export function VoiceUiProvider({ children }: { children: ReactNode }) {
  const [voiceState, setVoiceState] = useState<VoiceSessionState>("disconnected");
  const handlerRef = useRef<(() => void) | null>(null);

  const voiceActive = isVoiceSessionActive(voiceState);

  const registerVoiceHandler = useCallback((next: (() => void) | null) => {
    handlerRef.current = next;
  }, []);

  const onVoiceClick = useCallback(() => {
    handlerRef.current?.();
  }, []);

  const value = useMemo<VoiceUiContextValue>(
    () => ({
      voiceState,
      setVoiceState,
      voiceActive,
      onVoiceClick,
      registerVoiceHandler,
    }),
    [voiceState, voiceActive, onVoiceClick, registerVoiceHandler],
  );

  return (
    <VoiceUiContext.Provider value={value}>{children}</VoiceUiContext.Provider>
  );
}

export function useVoiceUi(): VoiceUiContextValue {
  const ctx = useContext(VoiceUiContext);
  if (!ctx) {
    throw new Error("useVoiceUi must be used within VoiceUiProvider");
  }
  return ctx;
}
