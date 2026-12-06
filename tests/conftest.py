"""
Central Pytest Fixtures and Deterministic Mocking Infrastructure.
Phase 2: Guarantees 100% test isolation, zero database pollution, and zero external API dependencies.
"""
import io
import os
import secrets
import wave
import math
import struct
import base64
from pathlib import Path
from typing import Dict, Any, Optional
import pytest

# C-01: Configure an explicit test-session HS256 signing key when tests run without
# an external ADMIN_JWT_SECRET env var (application code itself fails closed if unset).
os.environ.setdefault("ADMIN_JWT_SECRET", secrets.token_hex(32))

from backend.app.core.config import settings
from backend.app.database.call_storage import call_storage
from backend.app.integrations.sarvam.tts import tts_client
from backend.app.integrations.sarvam.stt import stt_client
from backend.app.integrations.llm.client import llm_client


def _generate_valid_mock_wav_b64(duration_sec: float = 0.2, sample_rate: int = 16000) -> str:
    """
    Generates a valid uncompressed 16kHz mono 16-bit PCM RIFF WAV in Base64.
    Ensures that downstream audio decoders (wav_to_pcm, audio_codec) parse it cleanly.
    """
    buf = io.BytesIO()
    with wave.open(buf, 'wb') as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        num_samples = int(duration_sec * sample_rate)
        samples = bytearray()
        for i in range(num_samples):
            val = int(8000.0 * math.sin(2 * math.pi * 440.0 * i / sample_rate))
            samples.extend(struct.pack('<h', val))
        wf.writeframes(samples)
    return base64.b64encode(buf.getvalue()).decode('ascii')


# Pre-computed valid 16kHz mono WAV base64 string
MOCK_WAV_BASE64 = _generate_valid_mock_wav_b64(0.2, 16000)


@pytest.fixture(autouse=True)
def reset_circuit_breaker_isolation():
    """
    Ensures complete circuit breaker isolation across tests.
    Prevents tests that simulate 402 quota exhaustion from tripping
    circuit breakers for downstream tests (e.g. STT MIME tests).
    """
    from backend.app.services.circuit_breaker import sarvam_circuit_breaker
    sarvam_circuit_breaker.reset()
    yield
    sarvam_circuit_breaker.reset()


@pytest.fixture(autouse=True)
def isolated_test_db(tmp_path, monkeypatch):
    """
    Guarantees strict database isolation:
    Redirects CALL_RECORDS_DB_PATH to a temporary database file in tmp_path.
    Ensures tests NEVER write to, modify, or pollute data/call_records.db.
    """
    temp_db_path = tmp_path / "test_isolated_call_records.db"
    orig_path = call_storage.db_path

    monkeypatch.setattr(settings, "CALL_RECORDS_DB_PATH", temp_db_path)
    call_storage.db_path = temp_db_path
    call_storage._ensure_db_initialized()

    yield temp_db_path

    # Restore original path
    call_storage.db_path = orig_path


@pytest.fixture(autouse=True)
def isolated_default_call_limits(monkeypatch):
    """
    Ensures tests enforce standard operational call limits (3/day, 180s)
    independently of developer-local overrides in backend/.env.
    """
    from backend.app.services.call_restriction_service import call_restriction_service

    monkeypatch.setattr(settings, "MAX_CONNECTED_CALLS_PER_DAY", 3)
    monkeypatch.setattr(settings, "MAX_CALL_DURATION_SECONDS", 180)
    monkeypatch.setattr(call_restriction_service, "max_daily_calls", 3)
    monkeypatch.setattr(call_restriction_service, "max_duration_sec", 180)


@pytest.fixture(autouse=True)
def mock_sarvam_tts(monkeypatch):
    """
    Mocks tts_client.synthesize across all unit and integration tests.
    Returns valid Base64 WAV audio instantly (<1ms), avoiding Sarvam 402 Quota errors.
    """
    async def _mock_synthesize(
        text: str,
        language_code: str = "mr-IN",
        speaker: str = "shubh",
        output_audio_codec: str = "wav",
        pace: float = 1.0,
        **kwargs
    ) -> Dict[str, Any]:
        return {
            "audio_base64": MOCK_WAV_BASE64,
            "format": "audio/wav",
            "duration_seconds": 0.2,
            "sample_rate": 16000,
            "language_code": language_code,
            "speaker": speaker
        }

    monkeypatch.setattr(tts_client, "synthesize", _mock_synthesize)
    return _mock_synthesize


@pytest.fixture(autouse=True)
def mock_sarvam_stt(monkeypatch):
    """
    Mocks stt_client.transcribe across all unit tests.
    Returns deterministic Marathi/Hindi transcriptions instantly.
    """
    async def _mock_transcribe(
        audio_bytes: bytes,
        language_code: str = "mr-IN",
        mime_type: str = "audio/wav",
        **kwargs
    ) -> Dict[str, Any]:
        return {
            "transcript": "विद्यार्थी पास ची माहिती द्या",
            "language_code": language_code or "mr-IN",
            "confidence": 0.98
        }

    monkeypatch.setattr(stt_client, "transcribe", _mock_transcribe)
    return _mock_transcribe


@pytest.fixture(autouse=True)
def mock_llm_client(monkeypatch):
    """
    Mocks external LLM network completions while preserving local transit knowledge facts.
    """
    async def _mock_generate(messages, language_code: str = "mr-IN", **kwargs) -> str:
        user_message = ""
        for m in reversed(messages):
            if m.get("role") == "user":
                user_message = m.get("content", "")
                break

        from backend.app.services.conversation_context import context_engine
        if user_message and not context_engine.is_transit_relevant(user_message):
            return ""

        from backend.app.services.citylinc_knowledge import knowledge_service
        local_ans = knowledge_service.answer_query_locally(user_message, language=language_code)
        if local_ans:
            return local_ans
        return "मी सिटीलिंक नाशिक बस सहाय्यक आहे. मी आपली काय मदत करू शकतो?"

    monkeypatch.setattr(llm_client, "generate_response", _mock_generate)
    return _mock_generate
