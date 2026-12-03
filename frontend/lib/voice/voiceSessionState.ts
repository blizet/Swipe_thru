export type VoiceSessionState =
  | "disconnected"
  | "connecting"
  | "connected"
  | "listening"
  | "speaking"
  | "processing"
  | "disconnecting";

export function isVoiceSessionActive(state: VoiceSessionState): boolean {
  return state !== "disconnected";
}
