/**
 * Pipecat server 1.4+ serializes InterruptionFrame (proto field 5) plus
 * text/transcription frames. @pipecat-ai/websocket-transport@1.7.x only
 * understands audio + message and throws "Unknown frame kind" for the rest,
 * which floods the console and can stall playback handling.
 *
 * This wrapper keeps audio/RTVI messages working and silently ignores
 * frames the browser transport does not need.
 *
 * It also exposes an optional tap. The transport calls the serializer in
 * socket order, so the tap sees the server's answer-audio marker immediately
 * before the first answer audio chunk, which is how voice telemetry tells the
 * answer apart from a hold line. The tap receives sizes and message objects,
 * never audio content.
 */

import { ProtobufFrameSerializer } from "@pipecat-ai/websocket-transport";
import type { RTVIMessage } from "@pipecat-ai/client-js";

type DeserializeResult =
  | { type: "audio"; audio: Int16Array }
  | { type: "message"; message: RTVIMessage }
  | { type: "ignored" };

export type SerializerTap = {
  onAudioSent?: (bytes: number) => void;
  onAudioReceived?: (bytes: number) => void;
  onMessageReceived?: (message: RTVIMessage) => void;
};

export class TolerantProtobufFrameSerializer {
  private readonly inner = new ProtobufFrameSerializer();
  tap: SerializerTap = {};

  serialize(data: unknown): unknown {
    return this.inner.serialize(data);
  }

  serializeAudio(
    data: ArrayBuffer,
    sampleRate: number,
    numChannels: number,
  ): Uint8Array {
    this.tap.onAudioSent?.(data.byteLength);
    return this.inner.serializeAudio(data, sampleRate, numChannels);
  }

  serializeMessage(msg: RTVIMessage): Uint8Array {
    return this.inner.serializeMessage(msg);
  }

  async deserialize(data: unknown): Promise<DeserializeResult> {
    let result: DeserializeResult;
    try {
      result = (await this.inner.deserialize(data)) as DeserializeResult;
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err);
      if (message.includes("Unknown frame kind")) {
        // interruption / text / transcription (or unknown future kinds)
        return { type: "ignored" };
      }
      throw err;
    }
    if (result.type === "audio") {
      this.tap.onAudioReceived?.(result.audio.byteLength);
    } else if (result.type === "message") {
      this.tap.onMessageReceived?.(result.message);
    }
    return result;
  }
}
