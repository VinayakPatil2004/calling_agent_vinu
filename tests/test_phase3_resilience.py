"""
Automated Resilience and Crash-Proofing Test Suite for CityLinc Voice Agent.
Phase 3 Verification: Circuit Breakers, Audio Cache Fallbacks, WebSocket Immunity & Zero Dead Air.
"""
import time
import asyncio
import pytest
from fastapi.testclient import TestClient

from backend.app.main import app
from backend.app.services.circuit_breaker import CircuitBreaker, CircuitState, sarvam_circuit_breaker
from backend.app.services.audio_cache import (
    audio_cache,
    SYSTEM_GREETING_MR,
    SYSTEM_LIMIT_REJECT_MR,
    SYSTEM_SERVICE_UNAVAILABLE_MR,
    SYSTEM_UNCLEAR_SPEECH_MR,
    SYSTEM_CHIME_FALLBACK,
)
from backend.app.integrations.llm.client import llm_client
from backend.app.integrations.sarvam.tts import tts_client


# ==============================================================================
# 1. CIRCUIT BREAKER UNIT TESTS
# ==============================================================================

def test_circuit_breaker_lifecycle():
    """Verify Circuit Breaker states: CLOSED -> OPEN -> HALF_OPEN -> CLOSED."""
    cb = CircuitBreaker("test_breaker", failure_threshold=2, recovery_timeout=0.2)
    assert cb.state == CircuitState.CLOSED
    assert cb.can_execute() is True

    # 1. First failure below threshold does not trip
    cb.record_failure(status_code=500, error_message="Internal Error")
    assert cb.state == CircuitState.CLOSED
    assert cb.can_execute() is True

    # 2. Second failure trips to OPEN
    cb.record_failure(status_code=500, error_message="Internal Error 2")
    assert cb.state == CircuitState.OPEN
    assert cb.can_execute() is False

    # 3. Before timeout, execution is blocked
    assert cb.can_execute() is False

    # 4. After timeout, transitions to HALF_OPEN
    time.sleep(0.25)
    assert cb.can_execute() is True
    assert cb.state == CircuitState.HALF_OPEN

    # 5. Successful probe restores to CLOSED
    cb.record_success()
    assert cb.state == CircuitState.CLOSED
    assert cb.failure_count == 0


def test_circuit_breaker_instant_quota_trip():
    """Verify HTTP 402 (Quota Exceeded) instantly trips circuit to OPEN."""
    cb = CircuitBreaker("test_quota_breaker", failure_threshold=5, recovery_timeout=60.0)
    assert cb.state == CircuitState.CLOSED

    # HTTP 402 trips on first occurrence
    cb.record_failure(status_code=402, error_message="Insufficient Quota")
    assert cb.state == CircuitState.OPEN
    assert cb.can_execute() is False
    assert cb.is_quota_exhausted is True
    assert cb.get_quota_status()["is_quota_exhausted"] is True


def test_credits_status_endpoint():
    """Verify /api/credits/status and /api/status report quota exhaustion properly."""
    test_client = TestClient(app)
    sarvam_circuit_breaker.reset()

    # 1. Normal state
    resp = test_client.get("/api/credits/status")
    assert resp.status_code == 200
    data = resp.json()
    assert data["provider"] == "sarvam"
    assert data["quota_exhausted"] is False

    # 2. Simulate HTTP 402 Quota Exhaustion
    sarvam_circuit_breaker.record_failure(status_code=402, error_message="Payment Required")
    resp402 = test_client.get("/api/credits/status")
    assert resp402.status_code == 200
    data402 = resp402.json()
    assert data402["quota_exhausted"] is True
    assert data402["status"] == "exhausted"

    status_resp = test_client.get("/api/status")
    assert status_resp.status_code == 200
    assert status_resp.json()["sarvam_quota_exhausted"] is True

    # 3. Reset
    sarvam_circuit_breaker.reset()
    assert sarvam_circuit_breaker.is_quota_exhausted is False


# ==============================================================================
# 2. PRE-RENDERED AUDIO CACHE ASSETS VERIFICATION
# ==============================================================================

def test_audio_cache_assets_integrity():
    """Verify all 5 required system audio keys exist and contain valid data."""
    required_keys = [
        SYSTEM_GREETING_MR,
        SYSTEM_LIMIT_REJECT_MR,
        SYSTEM_SERVICE_UNAVAILABLE_MR,
        SYSTEM_UNCLEAR_SPEECH_MR,
        SYSTEM_CHIME_FALLBACK
    ]

    for key in required_keys:
        wav_bytes, b64_wav = audio_cache.get_wav_audio(key)
        assert len(wav_bytes) > 1000, f"WAV asset for {key} is too small"
        assert wav_bytes.startswith(b"RIFF"), f"WAV asset for {key} is missing RIFF header"
        assert len(b64_wav) > 1000

        pcma_chunks = audio_cache.get_pcma_chunks(key)
        assert len(pcma_chunks) > 0, f"PCMA chunks missing for {key}"
        assert len(pcma_chunks[0]) == 320, f"Chunk size for {key} is not 320 bytes"


def test_audio_cache_text_matcher():
    """Verify intelligent fallback selection based on Marathi message keywords."""
    assert audio_cache.match_text_to_key("नमस्कार, आपले स्वागत आहे") == SYSTEM_GREETING_MR
    assert audio_cache.match_text_to_key("आपली आजची कॉल मर्यादा संपली आहे") == SYSTEM_LIMIT_REJECT_MR
    assert audio_cache.match_text_to_key("तांत्रिक अडचण आली आहे, सेवा अनुपलब्ध आहे") == SYSTEM_SERVICE_UNAVAILABLE_MR
    assert audio_cache.match_text_to_key("आवाज स्पष्ट ऐकू आला नाही") == SYSTEM_UNCLEAR_SPEECH_MR
    assert audio_cache.match_text_to_key("काहीतरी वेगळेच") == SYSTEM_CHIME_FALLBACK


# ==============================================================================
# 3. WEBSOCKET CRASH IMMUNITY TEST
# ==============================================================================

def test_websocket_crash_immunity_under_tts_failure(monkeypatch):
    """
    Simulate unexpected TTS failure and verify WebSocket remains connected,
    responds with text and sends fallback audio without crashing.
    """
    client = TestClient(app)

    # Force tts_client.synthesize to simulate a runtime failure
    async def _failing_synthesize(*args, **kwargs):
        raise RuntimeError("Simulated synthetic TTS failure")

    monkeypatch.setattr(tts_client, "synthesize", _failing_synthesize)

    with client.websocket_connect("/ws/conversation") as ws:
        # Initial ready message
        ready = ws.receive_json()
        assert ready["type"] == "ready"

        # Send text message that triggers response
        ws.send_json({
            "type": "text",
            "text": "विद्यार्थी पास ची माहिती द्या",
            "language": "mr-IN"
        })

        # Verify assistant transcript is delivered
        transcript_msg = ws.receive_json()
        assert transcript_msg["type"] == "transcript"
        assert transcript_msg["role"] == "user"

        status_msg = ws.receive_json()
        assert status_msg["type"] == "status"
        assert status_msg["status"] == "thinking"

        asst_msg = ws.receive_json()
        assert asst_msg["type"] == "transcript"
        assert asst_msg["role"] == "assistant"

        # Verify fallback audio is received and WebSocket did NOT crash
        speak_status = ws.receive_json()
        assert speak_status["type"] == "status"
        assert speak_status["status"] == "speaking"

        audio_msg = ws.receive_json()
        assert audio_msg["type"] == "audio"
        assert len(audio_msg["audio"]) > 100
        assert audio_msg["format"] == "audio/wav"

        # Follow-up ping still succeeds, proving session is healthy
        ws.send_json({"type": "ping"})
        pong = ws.receive_json()
        assert pong["type"] == "pong"


# ==============================================================================
# 4. TELEPHONY ZERO DEAD SILENCE TEST
# ==============================================================================

def test_telephony_zero_dead_silence_on_tts_failure(monkeypatch):
    """
    Verify VoiceLink telephony stream never experiences dead silence.
    Even when external TTS fails, client receives pre-rendered PCMA greeting chunks.
    """
    client = TestClient(app)

    async def _failing_tts(*args, **kwargs):
        return {"audio_base64": "", "error": "Quota 402"}

    monkeypatch.setattr(tts_client, "synthesize", _failing_tts)

    with client.websocket_connect("/api/telephony/exotel/stream") as ws:
        # Send start event
        ws.send_json({
            "event": "start",
            "stream_sid": "stream_resilience_test_1",
            "start": {
                "stream_sid": "stream_resilience_test_1",
                "call_sid": "call_resilience_1",
                "from": "+919800000001",
                "to": "919484957050",
                "media_format": {"encoding": "audio/x-alaw", "sample_rate": 8000}
            }
        })

        # Client MUST receive media chunk from pre-rendered cache (Zero Dead Silence)
        media_event = ws.receive_json()
        assert media_event["event"] == "media"
        assert media_event["stream_sid"] == "stream_resilience_test_1"
        assert len(media_event["media"]["payload"]) > 10
