/**
 * DECISION 4 — LIVE VOICE WEBSOCKET ADAPTER STATUS:
 * BLOCKED — WEBSOCKET AUTHENTICATION & PROTOCOL COMPATIBILITY REQUIRED.
 *
 * Existing backend endpoint `/ws/conversation` (backend/app/api/websocket_routes.py)
 * lacks verified admin JWT authentication on handshake and expects container-framed
 * utterance audio (audio/webm, audio/wav, audio/ogg, audio/mp4, audio/mpeg) rather than
 * `/api/voice/ws` raw PCM streaming. Per Decision 4, this client refuses connections
 * until authenticated operator WebSocket support is implemented in a dedicated backend task.
 */

export const VOICE_PANEL_BLOCKED = true;
export const VOICE_BLOCKED_REASON = "BLOCKED — WEBSOCKET AUTHENTICATION REQUIRED";

export class VoiceSocketService {
  constructor(callbacks = {}) {
    this.ws = null;
    this.state = "BLOCKED";
    this.callbacks = callbacks;
  }

  connect() {
    this.state = "BLOCKED";
    if (this.callbacks.onStateChange) {
      this.callbacks.onStateChange("BLOCKED");
    }
    if (this.callbacks.onError) {
      this.callbacks.onError(
        "Live Voice Panel is BLOCKED: /api/voice/ws does not exist and /ws/conversation lacks operator JWT authentication."
      );
    }
    return false;
  }

  sendAudio() {
    return false;
  }

  stopSession() {
    this.state = "BLOCKED";
  }
}
