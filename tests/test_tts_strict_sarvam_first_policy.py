"""
Strict Sarvam-First Fallback Policy Regression Suite.

Tests all required guarantees:
1. Available Sarvam credits -> Sarvam only (bulbul:v3, speaker=shubh, mr/hi/en).
2. HTTP 402 confirmed quota exhaustion -> Edge fallback (male voice).
3. HTTP 500 -> no Edge fallback.
4. HTTP 503 -> no Edge fallback.
5. Network timeout -> no Edge fallback.
6. HTTP 401 / 403 -> no Edge fallback.
7. Missing API key -> no Edge fallback.
8. Generic circuit breaker OPEN -> no Edge fallback.
9. Confirmed quota exhaustion + subsequent call -> Edge fallback.
10. Quota reset / replenishment -> Sarvam becomes primary again.
11. Edge cache is never read while Sarvam is active.
12. Existing male voice mapping remains correct (mr-IN-ManoharNeural, hi-IN-MadhurNeural, en-IN-PrabhatNeural).
Plus extra boundary cases:
- HTTP 429 generic rate limit -> no Edge fallback.
- HTTP 429 with explicit exhausted-credits confirmation -> Edge fallback.
- HTTP 502 / 504 / ConnectError -> no Edge fallback.
- HTTP 402 without verified quota body -> no Edge fallback.
- HTTP 200 malformed JSON / empty audio -> no Edge fallback.
"""
from __future__ import annotations

import base64
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from backend.app.integrations.sarvam.tts import SarvamTTSClient
from backend.app.services.circuit_breaker import CircuitState, sarvam_circuit_breaker
from backend.app.services.dynamic_tts_cache import DynamicTTSCache
from backend.app.services.edge_tts_service import MALE_EDGE_VOICES, resolve_edge_voice


@pytest.fixture
def isolated_cache(tmp_path: Path, monkeypatch):
    cache = DynamicTTSCache(cache_dir=tmp_path / "tts_cache")
    monkeypatch.setattr("backend.app.integrations.sarvam.tts.dynamic_tts_cache", cache)
    return cache


@pytest.fixture(autouse=True)
def reset_breaker():
    sarvam_circuit_breaker.reset()
    yield
    sarvam_circuit_breaker.reset()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "lang,text",
    [
        ("mr-IN", "सिटीलिंक बस सेवेत आपले स्वागत आहे."),
        ("hi-IN", "सिटीलिंक बस सेवा में आपका स्वागत है।"),
        ("en-IN", "Welcome to CityLinc bus service."),
    ],
)
async def test_1_available_sarvam_credits_uses_sarvam_only(isolated_cache, lang: str, text: str):
    client = SarvamTTSClient(api_key="valid_sarvam_key_12345")
    sarvam_audio = b"SARVAM_OK_" + lang.encode("ascii") + (b"\x10" * 200)
    resp = SimpleNamespace(
        status_code=200,
        json=lambda: {"audios": [base64.b64encode(sarvam_audio).decode("ascii")], "request_id": "req_1"},
        text="",
    )

    with patch("httpx.AsyncClient.post", new=AsyncMock(return_value=resp)) as mock_http, patch(
        "backend.app.services.edge_tts_service.edge_tts_service.synthesize",
        new=AsyncMock(side_effect=AssertionError("Edge-TTS must NEVER be called while Sarvam credits are available")),
    ) as mock_edge:
        res = await client.synthesize(text=text, language_code=lang, output_audio_codec="mp3")

    mock_http.assert_awaited_once()
    mock_edge.assert_not_called()
    payload = mock_http.await_args.kwargs["json"]
    assert payload["model"] == "bulbul:v3"
    assert payload["speaker"] == "shubh"
    assert res["provider"] == "sarvam"
    assert res["model"] == "bulbul:v3"
    assert res["speaker"] == "shubh"
    assert res["voice"] == "shubh"
    assert res["is_fallback"] is False
    assert sarvam_circuit_breaker.is_quota_exhausted is False


@pytest.mark.asyncio
async def test_2_http_402_confirmed_quota_exhaustion_activates_edge_fallback(isolated_cache):
    client = SarvamTTSClient(api_key="valid_sarvam_key_12345")
    edge_audio = b"EDGE_MANOHAR_" + (b"\x20" * 240)
    resp_402 = SimpleNamespace(
        status_code=402,
        text='{"error":{"code":"insufficient_quota","message":"Insufficient credits in your Sarvam account."}}',
        json=lambda: {"error": {"code": "insufficient_quota", "message": "Insufficient credits in your Sarvam account."}},
    )

    with patch("httpx.AsyncClient.post", new=AsyncMock(return_value=resp_402)), patch(
        "backend.app.services.edge_tts_service.edge_tts_service.synthesize",
        new=AsyncMock(return_value=edge_audio),
    ) as mock_edge:
        res = await client.synthesize(text="पुढची बस कधी येईल?", language_code="mr-IN", output_audio_codec="mp3")

    mock_edge.assert_awaited_once()
    assert mock_edge.await_args.kwargs["voice"] == "mr-IN-ManoharNeural"
    assert sarvam_circuit_breaker.is_quota_exhausted is True
    assert sarvam_circuit_breaker.open_reason == "quota_exhausted"
    assert sarvam_circuit_breaker.state == CircuitState.OPEN
    assert res["provider"] == "edge_tts"
    assert res["voice"] == "mr-IN-ManoharNeural"
    assert res["is_fallback"] is True
    assert res["quota_exhausted"] is True


@pytest.mark.asyncio
async def test_3_http_500_never_activates_edge_fallback(isolated_cache):
    client = SarvamTTSClient(api_key="valid_sarvam_key_12345")
    resp_500 = SimpleNamespace(status_code=500, text="Internal Server Error", json=lambda: {"error": "Internal Error"})

    with patch("httpx.AsyncClient.post", new=AsyncMock(return_value=resp_500)), patch(
        "backend.app.services.edge_tts_service.edge_tts_service.synthesize",
        new=AsyncMock(),
    ) as mock_edge:
        res = await client.synthesize(text="नमस्कार", language_code="mr-IN", output_audio_codec="mp3")

    mock_edge.assert_not_called()
    assert sarvam_circuit_breaker.is_quota_exhausted is False
    assert res["provider"] == "static_cache"
    assert res["is_fallback"] is True
    assert res["format"] == "audio/wav"
    assert res["quota_exhausted"] is False
    assert res["audio_base64"]


@pytest.mark.asyncio
async def test_4_http_503_never_activates_edge_fallback(isolated_cache):
    client = SarvamTTSClient(api_key="valid_sarvam_key_12345")
    resp_503 = SimpleNamespace(status_code=503, text="Service Unavailable", json=lambda: {"error": "Overloaded"})

    with patch("httpx.AsyncClient.post", new=AsyncMock(return_value=resp_503)), patch(
        "backend.app.services.edge_tts_service.edge_tts_service.synthesize",
        new=AsyncMock(),
    ) as mock_edge:
        res = await client.synthesize(text="नमस्कार", language_code="mr-IN", output_audio_codec="mp3")

    mock_edge.assert_not_called()
    assert sarvam_circuit_breaker.state == CircuitState.OPEN
    assert sarvam_circuit_breaker.is_quota_exhausted is False
    assert sarvam_circuit_breaker.open_reason == "server_error"
    assert res["provider"] == "static_cache"
    assert res["is_fallback"] is True


@pytest.mark.asyncio
async def test_5_network_timeout_never_activates_edge_fallback(isolated_cache):
    client = SarvamTTSClient(api_key="valid_sarvam_key_12345")

    with patch("httpx.AsyncClient.post", new=AsyncMock(side_effect=httpx.ReadTimeout("Timed out after 5s"))), patch(
        "backend.app.services.edge_tts_service.edge_tts_service.synthesize",
        new=AsyncMock(),
    ) as mock_edge:
        res = await client.synthesize(text="नमस्कार", language_code="mr-IN", output_audio_codec="mp3")

    mock_edge.assert_not_called()
    assert sarvam_circuit_breaker.is_quota_exhausted is False
    assert res["provider"] == "static_cache"
    assert res["is_fallback"] is True
    assert res["open_reason"] == "timeout"


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code,body", [(401, "Unauthorized"), (403, "Forbidden")])
async def test_6_http_401_and_403_never_activate_edge_fallback(isolated_cache, status_code: int, body: str):
    client = SarvamTTSClient(api_key="valid_sarvam_key_12345")
    resp_auth = SimpleNamespace(status_code=status_code, text=body, json=lambda: {"detail": body})

    with patch("httpx.AsyncClient.post", new=AsyncMock(return_value=resp_auth)), patch(
        "backend.app.services.edge_tts_service.edge_tts_service.synthesize",
        new=AsyncMock(),
    ) as mock_edge:
        res = await client.synthesize(text="नमस्कार", language_code="mr-IN", output_audio_codec="mp3")

    mock_edge.assert_not_called()
    assert sarvam_circuit_breaker.is_quota_exhausted is False
    assert res["provider"] == "static_cache"
    assert res["is_fallback"] is True
    assert res["status_code"] == status_code
    assert res["open_reason"] == "auth_error"


@pytest.mark.asyncio
async def test_7_missing_api_key_never_activates_edge_fallback(isolated_cache):
    client = SarvamTTSClient(api_key="")

    with patch(
        "backend.app.services.edge_tts_service.edge_tts_service.synthesize",
        new=AsyncMock(),
    ) as mock_edge:
        res = await client.synthesize(text="नमस्कार", language_code="mr-IN", output_audio_codec="mp3")

    mock_edge.assert_not_called()
    assert sarvam_circuit_breaker.is_quota_exhausted is False
    assert res["provider"] == "static_cache"
    assert res["is_fallback"] is True
    assert res["is_simulation"] is True
    assert res["error"] == "missing_api_key"


@pytest.mark.asyncio
async def test_8_generic_circuit_breaker_open_never_activates_edge_fallback(isolated_cache):
    client = SarvamTTSClient(api_key="valid_sarvam_key_12345")

    # Trip breaker via 503 server outage -> OPEN, NOT quota_exhausted
    sarvam_circuit_breaker.record_failure(status_code=503, error_message="Upstream 503")
    assert sarvam_circuit_breaker.state == CircuitState.OPEN
    assert sarvam_circuit_breaker.can_execute() is False
    assert sarvam_circuit_breaker.is_quota_exhausted is False

    with patch("httpx.AsyncClient.post", new=AsyncMock()) as mock_http, patch(
        "backend.app.services.edge_tts_service.edge_tts_service.synthesize",
        new=AsyncMock(),
    ) as mock_edge:
        res = await client.synthesize(text="तांत्रिक अडचण", language_code="mr-IN", output_audio_codec="mp3")

    mock_http.assert_not_called()
    mock_edge.assert_not_called()
    assert res["provider"] == "static_cache"
    assert res["circuit_open"] is True
    assert res["quota_exhausted"] is False


@pytest.mark.asyncio
async def test_9_and_10_confirmed_quota_subsequent_calls_use_edge_until_reset(isolated_cache):
    client = SarvamTTSClient(api_key="valid_sarvam_key_12345")
    resp_402 = SimpleNamespace(
        status_code=402,
        text='{"detail": "Payment Required - Credits Exhausted"}',
        json=lambda: {"detail": "Payment Required - Credits Exhausted"},
    )
    edge_hi = b"EDGE_MADHUR_AUDIO_" + (b"\x30" * 240)
    edge_en = b"EDGE_PRABHAT_AUDIO_" + (b"\x31" * 240)
    sarvam_ok_audio = b"SARVAM_RECOVERED_" + (b"\x40" * 240)
    resp_200 = SimpleNamespace(
        status_code=200,
        json=lambda: {"audios": [base64.b64encode(sarvam_ok_audio).decode("ascii")], "request_id": "req_rec"},
        text="",
    )

    # First call hits 402 -> activates confirmed quota exhaustion + Edge fallback
    with patch("httpx.AsyncClient.post", new=AsyncMock(return_value=resp_402)), patch(
        "backend.app.services.edge_tts_service.edge_tts_service.synthesize",
        new=AsyncMock(return_value=edge_hi),
    ) as mock_edge1:
        r1 = await client.synthesize(text="पहली बस कब है?", language_code="hi-IN", output_audio_codec="mp3")
    assert r1["provider"] == "edge_tts"
    assert r1["voice"] == "hi-IN-MadhurNeural"
    mock_edge1.assert_awaited_once()

    # 9. Subsequent call while quota_exhausted=True uses Edge directly without calling Sarvam HTTP
    with patch("httpx.AsyncClient.post", new=AsyncMock()) as mock_http_skipped, patch(
        "backend.app.services.edge_tts_service.edge_tts_service.synthesize",
        new=AsyncMock(return_value=edge_en),
    ) as mock_edge2:
        r2 = await client.synthesize(text="Next bus schedule please.", language_code="en-IN", output_audio_codec="mp3")
    mock_http_skipped.assert_not_called()
    mock_edge2.assert_awaited_once()
    assert r2["provider"] == "edge_tts"
    assert r2["voice"] == "en-IN-PrabhatNeural"

    # 10. Quota reset / replenishment restores Sarvam as primary again
    client.reset_quota_state(reason="credits_topped_up")
    assert client.is_quota_exhausted is False
    assert sarvam_circuit_breaker.state == CircuitState.CLOSED

    with patch("httpx.AsyncClient.post", new=AsyncMock(return_value=resp_200)) as mock_http_restored, patch(
        "backend.app.services.edge_tts_service.edge_tts_service.synthesize",
        new=AsyncMock(),
    ) as mock_edge_blocked:
        r3 = await client.synthesize(text="सिटीलिंक बस सेवा पुन्हा सुरू आहे.", language_code="mr-IN", output_audio_codec="mp3")
    mock_http_restored.assert_awaited_once()
    mock_edge_blocked.assert_not_called()
    assert r3["provider"] == "sarvam"
    assert r3["voice"] == "shubh"
    assert r3["is_fallback"] is False


@pytest.mark.asyncio
async def test_11_edge_cache_is_never_read_while_sarvam_is_active(isolated_cache):
    text = "नाशिक ते निमाणी बस दर पंधरा मिनिटांनी आहे."
    edge_audio = b"CACHED_EDGE_SHOULD_NOT_BE_SERVED_" + (b"\x55" * 240)
    sarvam_audio = b"FRESH_SARVAM_SHUBH_" + (b"\x66" * 240)

    # Pre-populate Edge-TTS v2 cache entry from an earlier outage
    isolated_cache.put(
        text=text,
        language_code="mr-IN",
        speaker="mr-IN-ManoharNeural",
        model="edge-tts",
        codec="mp3",
        audio_bytes=edge_audio,
        provider="edge_tts",
        voice="mr-IN-ManoharNeural",
    )

    client = SarvamTTSClient(api_key="valid_sarvam_key_12345")
    assert sarvam_circuit_breaker.is_quota_exhausted is False

    # Even if Sarvam fails with 503 while quota_exhausted=False, Edge cache MUST NOT be read/served!
    resp_503 = SimpleNamespace(status_code=503, text="Service Unavailable", json=lambda: {})
    with patch("httpx.AsyncClient.post", new=AsyncMock(return_value=resp_503)), patch(
        "backend.app.services.edge_tts_service.edge_tts_service.synthesize",
        new=AsyncMock(),
    ) as mock_edge:
        res_outage = await client.synthesize(text=text, language_code="mr-IN", output_audio_codec="mp3")
    mock_edge.assert_not_called()
    assert res_outage["provider"] == "static_cache"
    assert res_outage["provider"] != "edge_tts"

    # When breaker resets and Sarvam succeeds, Sarvam is returned and cached under Sarvam identity
    sarvam_circuit_breaker.reset()
    resp_200 = SimpleNamespace(
        status_code=200,
        json=lambda: {"audios": [base64.b64encode(sarvam_audio).decode("ascii")], "request_id": "req_ok"},
        text="",
    )
    with patch("httpx.AsyncClient.post", new=AsyncMock(return_value=resp_200)):
        res_sarvam = await client.synthesize(text=text, language_code="mr-IN", output_audio_codec="mp3")
    assert res_sarvam["provider"] == "sarvam"
    assert base64.b64decode(res_sarvam["audio_base64"]) == sarvam_audio

    # Direct _try_edge_tts_fallback with require_quota_exhausted=True also refuses Edge cache read
    blocked = await client._try_edge_tts_fallback(
        text=text, language_code="mr-IN", codec="mp3", require_quota_exhausted=True
    )
    assert blocked is None


def test_12_existing_male_voice_mapping_preserved():
    assert MALE_EDGE_VOICES == {
        "mr-IN": "mr-IN-ManoharNeural",
        "hi-IN": "hi-IN-MadhurNeural",
        "en-IN": "en-IN-PrabhatNeural",
    }
    assert resolve_edge_voice("mr-IN") == "mr-IN-ManoharNeural"
    assert resolve_edge_voice("hi-IN") == "hi-IN-MadhurNeural"
    assert resolve_edge_voice("en-IN") == "en-IN-PrabhatNeural"


@pytest.mark.asyncio
async def test_extra_http_429_rate_limit_vs_confirmed_credit_exhaustion(isolated_cache):
    client = SarvamTTSClient(api_key="valid_sarvam_key_12345")

    # Plain 429 rate-limit MUST NOT activate Edge-TTS
    resp_rate_limit = SimpleNamespace(
        status_code=429,
        text='{"error":{"code":"rate_limit_exceeded","message":"Too Many Requests - slow down"}}',
        json=lambda: {"error": {"code": "rate_limit_exceeded", "message": "Too Many Requests - slow down"}},
    )
    with patch("httpx.AsyncClient.post", new=AsyncMock(return_value=resp_rate_limit)), patch(
        "backend.app.services.edge_tts_service.edge_tts_service.synthesize",
        new=AsyncMock(),
    ) as mock_edge_no:
        res_rl = await client.synthesize(text="चाचणी वाक्य", language_code="mr-IN", output_audio_codec="mp3")
    mock_edge_no.assert_not_called()
    assert sarvam_circuit_breaker.is_quota_exhausted is False
    assert sarvam_circuit_breaker.open_reason == "rate_limited"
    assert res_rl["provider"] == "static_cache"

    # Reset, then verify 429 WITH explicit exhausted credits activates Edge-TTS
    sarvam_circuit_breaker.reset()
    edge_audio = b"EDGE_429_QUOTA_" + (b"\x77" * 240)
    resp_429_quota = SimpleNamespace(
        status_code=429,
        text='{"error":{"code":"insufficient_quota","message":"You have exhausted your Sarvam credits"}}',
        json=lambda: {"error": {"code": "insufficient_quota", "message": "You have exhausted your Sarvam credits"}},
    )
    with patch("httpx.AsyncClient.post", new=AsyncMock(return_value=resp_429_quota)), patch(
        "backend.app.services.edge_tts_service.edge_tts_service.synthesize",
        new=AsyncMock(return_value=edge_audio),
    ) as mock_edge_yes:
        res_429q = await client.synthesize(text="चाचणी वाक्य", language_code="mr-IN", output_audio_codec="mp3")
    mock_edge_yes.assert_awaited_once()
    assert sarvam_circuit_breaker.is_quota_exhausted is True
    assert res_429q["provider"] == "edge_tts"


@pytest.mark.asyncio
async def test_extra_unverified_402_502_504_connect_error_and_malformed_empty_200(isolated_cache):
    client = SarvamTTSClient(api_key="valid_sarvam_key_12345")

    scenarios = [
        ("unverified_402", AsyncMock(return_value=SimpleNamespace(status_code=402, text="<html>Gateway Proxy Error</html>", json=lambda: {}))),
        ("http_502", AsyncMock(return_value=SimpleNamespace(status_code=502, text="Bad Gateway", json=lambda: {}))),
        ("http_504", AsyncMock(return_value=SimpleNamespace(status_code=504, text="Gateway Timeout", json=lambda: {}))),
        ("connect_error", AsyncMock(side_effect=httpx.ConnectError("DNS/TCP failure"))),
        ("malformed_json_200", AsyncMock(return_value=SimpleNamespace(status_code=200, text="not-json", json=lambda: (_ for _ in ()).throw(ValueError("bad json"))))),
        ("empty_audios_200", AsyncMock(return_value=SimpleNamespace(status_code=200, text="{}", json=lambda: {"audios": []}))),
    ]

    for label, mock_post in scenarios:
        sarvam_circuit_breaker.reset()
        with patch("httpx.AsyncClient.post", new=mock_post), patch(
            "backend.app.services.edge_tts_service.edge_tts_service.synthesize",
            new=AsyncMock(),
        ) as mock_edge:
            res = await client.synthesize(text="बस माहिती", language_code="mr-IN", output_audio_codec="mp3")
        mock_edge.assert_not_called(), f"Edge-TTS unexpectedly activated for {label}"
        assert sarvam_circuit_breaker.is_quota_exhausted is False, f"quota_exhausted leaked for {label}"
        assert res["provider"] == "static_cache", f"Expected static_cache for {label}, got {res}"
        assert res["is_fallback"] is True
