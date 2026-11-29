"""
Tests for Free STT (Speech-to-Text) Fallback Engine.
Verifies Sarvam Saaras -> Google Free STT cascading under quota exhaustion (HTTP 402) and circuit breaker trips.
"""
from unittest.mock import AsyncMock, patch, MagicMock
import pytest
speech_recognition = pytest.importorskip("speech_recognition")

from backend.app.services.free_stt_service import FreeSTTService, free_stt_service
from backend.app.integrations.sarvam.stt import SarvamSTTClient
from backend.app.services.circuit_breaker import sarvam_circuit_breaker


@pytest.mark.asyncio
async def test_free_stt_service_mocked_transcription():
    """Verifies that FreeSTTService successfully returns transcript."""
    service = FreeSTTService(timeout_seconds=2.0)

    # 1 second of 16kHz mono 16-bit PCM (32,000 bytes)
    dummy_pcm = b"\x00\x10" * 16000

    with patch("backend.app.services.free_stt_service.decode_audio_to_pcm16k", return_value=dummy_pcm):
        with patch("speech_recognition.Recognizer.recognize_google", return_value="नाशिक ते सिन्नर बस"):
            res = await service.transcribe(audio_bytes=b"fake_audio_container_data_bytes_12345" + b"\x00" * 300, language_code="mr-IN")

            assert res is not None
            assert res["transcript"] == "नाशिक ते सिन्नर बस"
            assert res["language_code"] == "mr-IN"
            assert res["provider"] == "google_free"
            assert res["is_fallback"] is True


@pytest.mark.asyncio
async def test_sarvam_stt_cascades_to_free_stt_when_circuit_open():
    """Verifies that when Sarvam is quota-exhausted (circuit OPEN), Free STT takes over."""
    client = SarvamSTTClient(api_key="valid_dummy_key_12345")

    # Trip circuit breaker
    sarvam_circuit_breaker.record_failure(status_code=402, error_message="Payment Required")
    assert not sarvam_circuit_breaker.can_execute()

    mock_free_res = {
        "transcript": "पुढची बस कधी आहे",
        "language_code": "mr-IN",
        "provider": "google_free",
        "is_fallback": True
    }

    with patch("backend.app.services.free_stt_service.free_stt_service.transcribe", AsyncMock(return_value=mock_free_res)):
        # Pass dummy audio longer than 150 bytes
        res = await client.transcribe(audio_bytes=b"RIFF" + b"\x00" * 300, language_code="mr-IN")

        assert res is not None
        assert res["transcript"] == "पुढची बस कधी आहे"
        assert res.get("provider") == "google_free"
        assert res.get("is_fallback") is True

    # Clean up circuit breaker
    sarvam_circuit_breaker.reset()


@pytest.mark.asyncio
async def test_sarvam_stt_cascades_to_free_stt_on_http_402():
    """Verifies that if live Sarvam API returns 402, it falls over to Free STT."""
    client = SarvamSTTClient(api_key="valid_dummy_key_12345")
    sarvam_circuit_breaker.reset()

    mock_free_res = {
        "transcript": "सीबीएस बस स्थानक",
        "language_code": "mr-IN",
        "provider": "google_free",
        "is_fallback": True
    }

    mock_resp = MagicMock()
    mock_resp.status_code = 402
    mock_resp.text = "Payment Required - Insufficient Balance"

    with patch("httpx.AsyncClient.post", AsyncMock(return_value=mock_resp)):
        with patch("backend.app.services.free_stt_service.free_stt_service.transcribe", AsyncMock(return_value=mock_free_res)):
            res = await client.transcribe(audio_bytes=b"RIFF" + b"\x00" * 300, language_code="mr-IN")

            assert res is not None
            assert res["transcript"] == "सीबीएस बस स्थानक"
            assert res.get("provider") == "google_free"

    # Clean up circuit breaker
    sarvam_circuit_breaker.reset()
