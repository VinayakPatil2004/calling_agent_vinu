"""
Tests for Edge-TTS Free Neural Voice Fallback & Tiered Synthesis Pipeline.
Verifies Sarvam -> Edge-TTS -> Static Chimes failover chain.
"""
import base64
from unittest.mock import AsyncMock, patch, MagicMock
import pytest
edge_tts = pytest.importorskip("edge_tts")

from backend.app.services.edge_tts_service import EdgeTTSService, edge_tts_service
from backend.app.integrations.sarvam.tts import SarvamTTSClient
from backend.app.services.circuit_breaker import sarvam_circuit_breaker


@pytest.mark.asyncio
async def test_edge_tts_service_mocked_synthesis():
    """Verifies that EdgeTTSService handles chunks and returns audio bytes."""
    service = EdgeTTSService(timeout_seconds=2.0)

    dummy_audio = b"fake_mp3_data_12345678901234567890_bytes_more_than_200" + b"\x00" * 200

    async def mock_stream(self):
        yield {"type": "audio", "data": dummy_audio}

    with patch("edge_tts.Communicate.stream", new=mock_stream):
        audio = await service.synthesize("नमस्कार, चाचणी संदेश", language_code="mr-IN")
        assert audio is not None
        assert audio == dummy_audio


@pytest.mark.asyncio
async def test_sarvam_tts_cascades_to_edge_tts_when_circuit_open():
    """Verifies that when Sarvam is quota-exhausted (circuit OPEN), Edge-TTS is called."""
    from backend.app.services.dynamic_tts_cache import dynamic_tts_cache
    dynamic_tts_cache.clear()

    client = SarvamTTSClient(api_key="valid_dummy_key_12345")

    dummy_edge_audio = b"edge_mp3_bytes_12345678901234567890" + b"\x00" * 200
    mock_edge = AsyncMock(return_value=dummy_edge_audio)

    # Force circuit breaker OPEN (simulate HTTP 402 quota exhaustion)
    sarvam_circuit_breaker.record_failure(status_code=402, error_message="HTTP 402 Payment Required")
    assert not sarvam_circuit_breaker.can_execute()

    with patch("backend.app.services.edge_tts_service.edge_tts_service.synthesize", new=mock_edge):
        res = await client.synthesize(text="नाशिक ते सिन्नर बस कधी आहे?", language_code="mr-IN")

        assert res is not None
        assert res.get("provider") == "edge_tts"
        assert res.get("is_fallback") is True
        assert res.get("audio_base64") == base64.b64encode(dummy_edge_audio).decode("ascii")

    # Clean up circuit breaker
    sarvam_circuit_breaker.state = "CLOSED"
    sarvam_circuit_breaker.consecutive_failures = 0
    sarvam_circuit_breaker.is_quota_exhausted = False


@pytest.mark.asyncio
async def test_sarvam_tts_emergency_chime_if_edge_fails():
    """Verifies that if both Sarvam and Edge-TTS fail, pre-rendered static chimes kick in without crash."""
    client = SarvamTTSClient(api_key="valid_dummy_key_12345")

    # Force circuit OPEN
    sarvam_circuit_breaker.record_failure(status_code=402, error_message="HTTP 402 Payment Required")

    # Edge-TTS returns None (simulate offline / network down)
    mock_edge_fail = AsyncMock(return_value=None)

    with patch("backend.app.services.edge_tts_service.edge_tts_service.synthesize", new=mock_edge_fail):
        res = await client.synthesize(text="सर्व सेवा तात्पुरत्या बंद आहेत.", language_code="mr-IN")

        assert res is not None
        assert res.get("is_fallback") is True
        assert res.get("circuit_open") is True
        assert res.get("format") == "audio/wav"
        assert res.get("audio_base64") != ""

    # Clean up circuit breaker
    sarvam_circuit_breaker.state = "CLOSED"
    sarvam_circuit_breaker.consecutive_failures = 0
    sarvam_circuit_breaker.is_quota_exhausted = False
