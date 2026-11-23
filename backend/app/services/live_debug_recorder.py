"""
Live Telemetry & Audio Debug Inspector for CityLinc Voice Agent.
Records incoming commuter audio, outgoing assistant audio, latency metrics,
and NLU transcripts to data/live_debug/ during live testing.
"""
import time
import json
import logging
from pathlib import Path
from typing import Optional

logger = logging.getLogger("citylinc.live_debug")

DEBUG_DIR = Path("data/live_debug")
DEBUG_DIR.mkdir(parents=True, exist_ok=True)


class LiveDebugInspector:
    """Saves every live commuter utterance and assistant response with full telemetry."""

    @staticmethod
    def save_turn(
        session_id: str,
        turn_id: int,
        channel: str,  # 'webrtc' or 'websocket'
        user_audio_bytes: Optional[bytes],
        user_transcript: str,
        assistant_response_text: str,
        assistant_audio_bytes: Optional[bytes] = None,
        stt_latency_ms: float = 0.0,
        nlu_latency_ms: float = 0.0,
        tts_latency_ms: float = 0.0,
        total_latency_ms: float = 0.0,
        handled_deterministically: bool = True
    ) -> Optional[Path]:
        try:
            ts = int(time.time())
            prefix = f"turn_{session_id[:8]}_{turn_id}_{ts}_{channel}"

            # Save user audio
            user_wav_path = None
            if user_audio_bytes and len(user_audio_bytes) > 44:
                user_wav_path = DEBUG_DIR / f"{prefix}_user.wav"
                user_wav_path.write_bytes(user_audio_bytes)

            # Save assistant audio if present
            assistant_wav_path = None
            if assistant_audio_bytes and len(assistant_audio_bytes) > 44:
                assistant_wav_path = DEBUG_DIR / f"{prefix}_assistant.wav"
                assistant_wav_path.write_bytes(assistant_audio_bytes)

            # Metadata JSON
            meta = {
                "session_id": session_id,
                "turn_id": turn_id,
                "timestamp": ts,
                "channel": channel,
                "stt_transcript": user_transcript,
                "assistant_response": assistant_response_text,
                "stt_latency_ms": round(stt_latency_ms, 1),
                "nlu_latency_ms": round(nlu_latency_ms, 1),
                "tts_latency_ms": round(tts_latency_ms, 1),
                "total_latency_ms": round(total_latency_ms, 1),
                "handled_deterministically": handled_deterministically,
                "user_audio_file": str(user_wav_path.name) if user_wav_path else None,
                "assistant_audio_file": str(assistant_wav_path.name) if assistant_wav_path else None
            }
            meta_path = DEBUG_DIR / f"{prefix}_meta.json"
            meta_path.write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")

            logger.info(
                f"[LIVE INSPECT 🎙️] [{channel.upper()}] Turn #{turn_id} | "
                f"User: '{user_transcript}' (STT: {stt_latency_ms:.1f}ms) -> "
                f"Assistant: '{assistant_response_text[:40]}...' (TTS: {tts_latency_ms:.1f}ms) | "
                f"Total: {total_latency_ms:.1f}ms | Audio saved: {user_wav_path.name if user_wav_path else 'None'}"
            )
            return meta_path
        except Exception as e:
            logger.error(f"Error in LiveDebugInspector: {e}")
            return None


live_inspector = LiveDebugInspector()
