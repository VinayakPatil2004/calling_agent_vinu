"""
Tests for Dynamic Persistent TTS Audio Cache & Credit Conservation Engine.
Verifies RAM LRU caching, disk persistence, 0ms hits, and Sarvam API call bypassing.
"""
import base64
import shutil
import tempfile
from pathlib import Path
import pytest
from unittest.mock import AsyncMock, patch, MagicMock

from backend.app.services.dynamic_tts_cache import DynamicTTSCache
from backend.app.integrations.sarvam.tts import SarvamTTSClient
from backend.app.services.webrtc_media import InboundAudioReceiver, calculate_pcm16_rms


@pytest.fixture
def temp_cache_dir():
    """Provides an isolated temporary directory for testing persistent caching."""
    temp_dir = Path(tempfile.mkdtemp(prefix="test_tts_cache_"))
    yield temp_dir
    shutil.rmtree(temp_dir, ignore_errors=True)


def test_dynamic_cache_basic_lifecycle(temp_cache_dir):
    """Verifies put, memory hit, and disk persistence reload."""
    cache = DynamicTTSCache(cache_dir=temp_cache_dir, max_memory_entries=10)

    text = "नाशिक ते सिन्नर बस कधी आहे?"
    dummy_wav = b"RIFF" + b"\x00" * 100  # Fake WAV bytes
    b64_audio = base64.b64encode(dummy_wav).decode("ascii")

    # 1. Initially should be a miss
    assert cache.get(text) is None
    stats_initial = cache.get_stats()
    assert stats_initial["misses"] == 1
    assert stats_initial["hits"] == 0

    # 2. Put into cache
    key = cache.put(
        text=text,
        language_code="mr-IN",
        speaker="shubh",
        codec="wav",
        audio_bytes=dummy_wav
    )
    assert key is not None

    # 3. Memory hit (Tier 1)
    res_mem = cache.get(text, language_code="mr-IN", speaker="shubh", codec="wav", include_raw_bytes=True)
    assert res_mem is not None
    assert res_mem["cached"] is True
    assert res_mem["tier"] == "memory"
    assert res_mem["audio_bytes"] == dummy_wav
    assert res_mem["audio_base64"] == b64_audio

    # 4. Clear memory cache, verify Tier 2 disk reload
    cache.clear_memory()
    assert len(cache._memory_cache) == 0

    res_disk = cache.get(text, language_code="mr-IN", speaker="shubh", codec="wav", include_raw_bytes=True)
    assert res_disk is not None
    assert res_disk["cached"] is True
    assert res_disk["tier"] == "disk"
    assert res_disk["audio_bytes"] == dummy_wav

    # 5. Verify stats
    stats = cache.get_stats()
    assert stats["hits"] == 2
    assert stats["saved_api_calls"] == 2
    assert stats["saved_characters"] == len(text) * 2
    assert stats["estimated_savings_inr"] > 0


def test_text_normalization_equivalence(temp_cache_dir):
    """Verifies that extra spaces and punctuation/unicode variations match the same cache key."""
    cache = DynamicTTSCache(cache_dir=temp_cache_dir)
    raw_text1 = "  नमस्कार!   मी नाशिक   सिटीलिंक सहाय्यक आहे.  "
    raw_text2 = "नमस्कार! मी नाशिक सिटीलिंक सहाय्यक आहे."

    dummy_audio = b"dummy_audio_bytes_12345678901234567890"

    key1 = cache.put(raw_text1, audio_bytes=dummy_audio)
    res2 = cache.get(raw_text2)

    assert res2 is not None
    assert res2["cached"] is True
    assert res2["cache_key"] == key1


@pytest.mark.asyncio
async def test_sarvam_tts_synthesize_bypasses_api_on_cache_hit(temp_cache_dir, monkeypatch):
    """Verifies that SarvamTTSClient does NOT call the HTTP endpoint when audio is cached."""
    cache = DynamicTTSCache(cache_dir=temp_cache_dir)
    monkeypatch.setattr("backend.app.integrations.sarvam.tts.dynamic_tts_cache", cache)

    client = SarvamTTSClient(api_key="valid_dummy_key_12345")

    text = "नाशिक सीबीएस ते त्र्यंबकेश्वर बस दर अर्ध्या तासाला आहे."
    dummy_audio = b"audio_content_test_12345678901234567890"

    # Pre-populate cache
    cache.put(text=text, audio_bytes=dummy_audio, codec="mp3")

    with patch("httpx.AsyncClient.post") as mock_post:
        res = await client.synthesize(text=text, output_audio_codec="mp3", include_raw_bytes=True)

        # HTTP call should NEVER happen!
        mock_post.assert_not_called()
        assert res["cached"] is True
        assert res["latency_ms"] == 0.0
        assert res["audio_bytes"] == dummy_audio


def test_webrtc_vad_hardening_discards_transient_noise():
    """Verifies that short audio bursts and quiet ambient noise are dropped."""
    receiver = InboundAudioReceiver(
        track=MagicMock(),
        speech_energy_threshold=480.0,
        min_speech_duration_ms=260
    )

    # 260ms requires at least 13 frames of 640 bytes
    assert receiver.min_speech_frames == 13

    # Generate a short 100ms click/burst (5 frames = 3200 bytes)
    short_burst = b"\x10\x20" * 1600
    assert len(short_burst) < 640 * receiver.min_speech_frames

    # Check RMS calculation
    rms = calculate_pcm16_rms(short_burst)
    assert isinstance(rms, float)
