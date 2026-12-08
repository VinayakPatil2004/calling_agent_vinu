"""
Deterministic Regression Tests for TTS Male Voice Consistency & Provider-Isolated Cache.

Covers:
1-3. Marathi, Hindi, English Edge fallback select ManoharNeural, MadhurNeural, PrabhatNeural
4. Explicit voice parameter forwarded to edge_tts_service.synthesize and EdgeTTSService default male map
5. Different cache keys for Sarvam vs Edge-TTS on identical text/language/codec
6. Sarvam lookup never returns Edge audio
7. Edge fallback lookup never returns Sarvam audio (and hits only its own matching Edge entry)
8. Edge fallback persisted with provider='edge_tts', actual voice ID, model='edge-tts'
9. Legacy provider-ambiguous disk entries left untouched and never reused / collided
10. Sarvam primary synthesis continues using speaker='shubh' and model='bulbul:v3'
11. Normal Sarvam cache hits continue bypassing HTTP with accurate metadata
12. Circuit-breaker failover -> Edge-TTS male voice -> static chime intact
"""
from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from backend.app.integrations.sarvam.tts import SarvamTTSClient
from backend.app.services.circuit_breaker import sarvam_circuit_breaker
from backend.app.services.dynamic_tts_cache import DynamicTTSCache
from backend.app.services.edge_tts_service import (
    DEFAULT_EDGE_VOICES,
    EdgeTTSService,
    MALE_EDGE_VOICES,
    resolve_edge_voice,
)


@pytest.fixture
def isolated_cache(tmp_path: Path, monkeypatch):
    cache = DynamicTTSCache(cache_dir=tmp_path / "tts_cache")
    monkeypatch.setattr("backend.app.integrations.sarvam.tts.dynamic_tts_cache", cache)
    return cache


@pytest.fixture(autouse=True)
def reset_circuit_breaker():
    sarvam_circuit_breaker.reset()
    yield
    sarvam_circuit_breaker.reset()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "lang,text,expected_voice",
    [
        ("mr-IN", "सिटीलिंक बस सेवेत आपले स्वागत आहे.", "mr-IN-ManoharNeural"),
        ("hi-IN", "सिटीलिंक बस सेवा में आपका स्वागत है।", "hi-IN-MadhurNeural"),
        ("en-IN", "Welcome to CityLinc Nashik bus service.", "en-IN-PrabhatNeural"),
    ],
)
async def test_1_to_4_edge_fallback_uses_explicit_male_voice_per_language(
    isolated_cache, lang: str, text: str, expected_voice: str
):
    client = SarvamTTSClient(api_key="valid_sarvam_key_12345")
    sarvam_402 = SimpleNamespace(
        status_code=402,
        text="Payment Required - Insufficient Quota",
        json=lambda: {"error": {"message": "Insufficient quota", "code": "insufficient_quota"}},
    )
    fake_mp3 = b"ID3_EDGE_MALE_" + expected_voice.encode("ascii") + (b"\x00" * 240)
    mock_synth = AsyncMock(return_value=fake_mp3)

    with patch("httpx.AsyncClient.post", new=AsyncMock(return_value=sarvam_402)), patch(
        "backend.app.services.edge_tts_service.edge_tts_service.synthesize", new=mock_synth
    ):
        res = await client.synthesize(text=text, language_code=lang, output_audio_codec="mp3")

    mock_synth.assert_awaited_once()
    call_kw = mock_synth.await_args.kwargs
    assert call_kw["text"] == text
    assert call_kw["language_code"] == lang
    assert call_kw["voice"] == expected_voice

    assert res["provider"] == "edge_tts"
    assert res["voice"] == expected_voice
    assert res["speaker"] == expected_voice
    assert res["model"] == "edge-tts"
    assert res["language_code"] == lang
    assert res["is_fallback"] is True
    assert res["cached"] is False


@pytest.mark.asyncio
async def test_4_edge_tts_service_defaults_to_male_voices_while_preserving_constant():
    assert DEFAULT_EDGE_VOICES["mr-IN"] == "mr-IN-AarohiNeural"
    assert resolve_edge_voice("mr-IN") == MALE_EDGE_VOICES["mr-IN"] == "mr-IN-ManoharNeural"
    assert resolve_edge_voice("hi-IN") == MALE_EDGE_VOICES["hi-IN"] == "hi-IN-MadhurNeural"
    assert resolve_edge_voice("en-IN") == MALE_EDGE_VOICES["en-IN"] == "en-IN-PrabhatNeural"

    edge_tts = pytest.importorskip("edge_tts")
    seen_voices = []

    class _FakeCommunicate:
        def __init__(self, text: str, voice: str):
            seen_voices.append((text, voice))

        async def stream(self):
            yield {"type": "audio", "data": b"EDGE_AUDIO_" + (b"\x01" * 250)}

    svc = EdgeTTSService(timeout_seconds=2.0)
    with patch.object(edge_tts, "Communicate", new=_FakeCommunicate):
        out_mr = await svc.synthesize("चाचणी मजकूर", language_code="mr-IN")
        out_hi = await svc.synthesize("परीक्षण पाठ", language_code="hi-IN")
        out_en = await svc.synthesize("Test message", language_code="en-IN")

    assert out_mr and out_hi and out_en
    assert seen_voices == [
        ("चाचणी मजकूर", "mr-IN-ManoharNeural"),
        ("परीक्षण पाठ", "hi-IN-MadhurNeural"),
        ("Test message", "en-IN-PrabhatNeural"),
    ]


def test_5_sarvam_and_edge_produce_distinct_cache_keys(isolated_cache):
    text = "पुढची बस पाच मिनिटांत येईल."
    k_sarvam = isolated_cache.compute_cache_key(
        text=text, language_code="mr-IN", speaker="shubh", model="bulbul:v3", codec="mp3", provider="sarvam"
    )
    k_edge = isolated_cache.compute_cache_key(
        text=text,
        language_code="mr-IN",
        speaker="mr-IN-ManoharNeural",
        model="edge-tts",
        codec="mp3",
        provider="edge_tts",
    )
    k_edge_even_same_voice = isolated_cache.compute_cache_key(
        text=text, language_code="mr-IN", speaker="shubh", model="edge-tts", codec="mp3", provider="edge_tts"
    )
    assert k_sarvam != k_edge
    assert k_sarvam != k_edge_even_same_voice


@pytest.mark.asyncio
async def test_6_7_8_sarvam_and_edge_caches_strictly_isolated_and_edge_stores_real_identity(isolated_cache):
    text = "सीबीएस ते नाशिक रोड बस क्रमांक दोनशे दोन उपलब्ध आहे."
    sarvam_audio = b"SARVAM_SHUBH_AUDIO_" + (b"\x11" * 240)
    edge_audio = b"EDGE_MANOHAR_AUDIO_" + (b"\x22" * 240)

    # First: confirmed quota exhaustion runs Edge fallback and stores under edge_tts + mr-IN-ManoharNeural + edge-tts
    client_sarvam = SarvamTTSClient(api_key="valid_sarvam_key_12345")
    sarvam_circuit_breaker.mark_quota_exhausted(reason="HTTP 402 Payment Required - Insufficient Quota", status_code=402)
    with patch(
        "backend.app.services.edge_tts_service.edge_tts_service.synthesize",
        new=AsyncMock(return_value=edge_audio),
    ) as mock_edge:
        res_edge1 = await client_sarvam.synthesize(text=text, language_code="mr-IN", output_audio_codec="mp3")
        assert res_edge1["provider"] == "edge_tts"
        assert res_edge1["voice"] == "mr-IN-ManoharNeural"
        assert res_edge1["cached"] is False

        # Second fallback call for same text hits Edge's OWN isolated cache without calling Edge API again
        res_edge2 = await client_sarvam.synthesize(text=text, language_code="mr-IN", output_audio_codec="mp3")
        assert mock_edge.await_count == 1
        assert res_edge2["provider"] == "edge_tts"
        assert res_edge2["voice"] == "mr-IN-ManoharNeural"
        assert res_edge2["is_fallback"] is True
        assert res_edge2["cached"] is True
        assert base64.b64decode(res_edge2["audio_base64"]) == edge_audio

    # Verify disk .meta.json has true Edge identity (never speaker=shubh or model=bulbul:v3)
    meta_files = list(isolated_cache.cache_dir.glob("*.meta.json"))
    assert len(meta_files) == 1
    saved_meta = json.loads(meta_files[0].read_text(encoding="utf-8"))
    assert saved_meta["namespace"] == DynamicTTSCache.CACHE_KEY_NAMESPACE
    assert saved_meta["provider"] == "edge_tts"
    assert saved_meta["voice"] == "mr-IN-ManoharNeural"
    assert saved_meta["speaker"] == "mr-IN-ManoharNeural"
    assert saved_meta["model"] == "edge-tts"

    # Now restore Sarvam quota with cached Edge audio already on disk:
    # Sarvam cache lookup MUST MISS Edge audio and call Sarvam API!
    client_sarvam.reset_quota_state(reason="test_credits_restored")
    sarvam_resp = SimpleNamespace(
        status_code=200,
        json=lambda: {"audios": [base64.b64encode(sarvam_audio).decode("ascii")], "request_id": "req_sarvam_1"},
        text="",
    )
    with patch("httpx.AsyncClient.post", new=AsyncMock(return_value=sarvam_resp)) as mock_http:
        res_sarvam = await client_sarvam.synthesize(text=text, language_code="mr-IN", output_audio_codec="mp3")

    mock_http.assert_awaited_once()
    assert mock_http.await_args.kwargs["json"]["speaker"] == "shubh"
    assert mock_http.await_args.kwargs["json"]["model"] == "bulbul:v3"
    assert res_sarvam["provider"] == "sarvam"
    assert res_sarvam["voice"] == "shubh"
    assert res_sarvam["speaker"] == "shubh"
    assert res_sarvam["is_fallback"] is False
    assert res_sarvam["cached"] is False
    assert base64.b64decode(res_sarvam["audio_base64"]) == sarvam_audio

    # Conversely: Sarvam audio now cached; Edge fallback MUST NEVER reuse Sarvam's cached audio!
    assert isolated_cache.get(
        text=text,
        language_code="mr-IN",
        speaker="mr-IN-ManoharNeural",
        model="edge-tts",
        codec="mp3",
        provider="edge_tts",
        voice="mr-IN-ManoharNeural",
    )["audio_base64"] == base64.b64encode(edge_audio).decode("ascii")

    # Even for a text cached ONLY under Sarvam, Edge fallback lookup must MISS Sarvam and call Edge
    text_sarvam_only = "फक्त सर्वम ऑडिओ असलेला संदेश."
    isolated_cache.put(
        text=text_sarvam_only,
        language_code="mr-IN",
        speaker="shubh",
        model="bulbul:v3",
        codec="mp3",
        audio_bytes=sarvam_audio,
        provider="sarvam",
        voice="shubh",
    )
    assert (
        isolated_cache.get(
            text=text_sarvam_only,
            language_code="mr-IN",
            speaker="mr-IN-ManoharNeural",
            model="edge-tts",
            codec="mp3",
            provider="edge_tts",
            voice="mr-IN-ManoharNeural",
        )
        is None
    )
    sarvam_circuit_breaker.mark_quota_exhausted(reason="HTTP 402 Payment Required", status_code=402)
    with patch(
        "backend.app.services.edge_tts_service.edge_tts_service.synthesize",
        new=AsyncMock(return_value=edge_audio),
    ) as mock_edge_miss:
        res_edge_fresh = await client_sarvam._try_edge_tts_fallback(
            text=text_sarvam_only, language_code="mr-IN", codec="mp3", require_quota_exhausted=True
        )

    mock_edge_miss.assert_awaited_once()
    assert res_edge_fresh is not None
    assert res_edge_fresh["provider"] == "edge_tts"
    assert res_edge_fresh["voice"] == "mr-IN-ManoharNeural"
    assert base64.b64decode(res_edge_fresh["audio_base64"]) == edge_audio


def test_9_legacy_cache_entries_not_deleted_and_never_reused_or_collided(isolated_cache):
    text = "सिटीलिंक पासची किंमत दोन हजार शंभर रुपये आहे."
    norm = isolated_cache.normalize_text(text)
    legacy_raw = f"{norm}|mr-IN|shubh|1.00|bulbul:v3|mp3"
    legacy_key = hashlib.sha256(legacy_raw.encode("utf-8")).hexdigest()

    legacy_audio_file = isolated_cache.cache_dir / f"{legacy_key}.mp3"
    legacy_meta_file = isolated_cache.cache_dir / f"{legacy_key}.meta.json"
    legacy_audio_file.write_bytes(b"LEGACY_UNKNOWN_PROVIDER_BYTES_" + (b"\x33" * 200))
    legacy_meta_file.write_text(
        json.dumps({"key": legacy_key, "speaker": "shubh", "model": "bulbul:v3", "codec": "mp3"}),
        encoding="utf-8",
    )

    # New v2 lookups MUST NOT hit legacy key and MUST NOT delete the legacy disk file
    assert isolated_cache.get(text=text, language_code="mr-IN", provider="sarvam", voice="shubh") is None
    assert isolated_cache.get(
        text=text,
        language_code="mr-IN",
        speaker="mr-IN-ManoharNeural",
        model="edge-tts",
        provider="edge_tts",
        voice="mr-IN-ManoharNeural",
    ) is None
    assert legacy_audio_file.exists()
    assert legacy_meta_file.exists()


@pytest.mark.asyncio
async def test_10_11_12_sarvam_primary_cache_hit_and_circuit_breaker_chain(isolated_cache):
    client = SarvamTTSClient(api_key="valid_sarvam_key_12345")
    text = "निमाणी बस स्थानक येथून सकाळी पहिली बस सहा वाजता सुटते."
    sarvam_audio = b"SARVAM_PRIMARY_WAV_" + (b"\x44" * 250)

    # 10. Primary HTTP call uses shubh + bulbul:v3
    sarvam_ok = SimpleNamespace(
        status_code=200,
        json=lambda: {"audios": [base64.b64encode(sarvam_audio).decode("ascii")], "request_id": "req_ok"},
        text="",
    )
    with patch("httpx.AsyncClient.post", new=AsyncMock(return_value=sarvam_ok)) as mock_post:
        res1 = await client.synthesize(text=text, language_code="mr-IN", output_audio_codec="mp3")
    assert mock_post.await_args.kwargs["json"]["speaker"] == "shubh"
    assert mock_post.await_args.kwargs["json"]["model"] == "bulbul:v3"
    assert res1["provider"] == "sarvam"
    assert res1["voice"] == "shubh"
    assert res1["cached"] is False

    # 11. Normal Sarvam cache hit bypasses HTTP
    with patch("httpx.AsyncClient.post", new=AsyncMock()) as mock_post_hit:
        res2 = await client.synthesize(text=text, language_code="mr-IN", output_audio_codec="mp3", include_raw_bytes=True)
    mock_post_hit.assert_not_called()
    assert res2["cached"] is True
    assert res2["provider"] == "sarvam"
    assert res2["voice"] == "shubh"
    assert res2["is_fallback"] is False
    assert res2["audio_bytes"] == sarvam_audio

    # 12. 402 trips circuit breaker -> skips Sarvam HTTP on next query and invokes male Edge fallback -> then static chime if Edge fails
    text_fail = "तांत्रिक चाचणीसाठी नवीन वाक्य."
    sarvam_402 = SimpleNamespace(status_code=402, text="Payment Required", json=lambda: {})
    edge_hi_audio = b"EDGE_MADHUR_" + (b"\x55" * 240)
    with patch("httpx.AsyncClient.post", new=AsyncMock(return_value=sarvam_402)), patch(
        "backend.app.services.edge_tts_service.edge_tts_service.synthesize",
        new=AsyncMock(return_value=edge_hi_audio),
    ) as mock_edge_hi:
        res_402 = await client.synthesize(text="नई परीक्षण सूचना हिंदी में।", language_code="hi-IN", output_audio_codec="mp3")

    assert not sarvam_circuit_breaker.can_execute()
    assert mock_edge_hi.await_args.kwargs["voice"] == "hi-IN-MadhurNeural"
    assert res_402["provider"] == "edge_tts"
    assert res_402["is_fallback"] is True

    # Next call with circuit already OPEN calls Edge-TTS directly without Sarvam HTTP, then falls back to chime if Edge returns None
    with patch("httpx.AsyncClient.post", new=AsyncMock()) as mock_post_open, patch(
        "backend.app.services.edge_tts_service.edge_tts_service.synthesize",
        new=AsyncMock(return_value=None),
    ):
        res_chime = await client.synthesize(text=text_fail, language_code="mr-IN", output_audio_codec="mp3")
    mock_post_open.assert_not_called()
    assert res_chime["is_fallback"] is True
    assert res_chime["circuit_open"] is True
    assert res_chime["format"] == "audio/wav"
    assert res_chime["audio_base64"]
