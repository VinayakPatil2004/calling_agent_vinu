"""
Verifies MP3-to-WAV telephony decoding for Edge-TTS fallback and VoiceLink chunks.
"""
from __future__ import annotations

import base64
import io
import math
import struct
from unittest.mock import AsyncMock, patch

import pytest

from backend.app.api.voicelink_routes import wav_to_telephony_chunks
from backend.app.integrations.sarvam.tts import SarvamTTSClient
from backend.app.services.audio_codec import audio_bytes_to_wav, decode_audio_to_pcm16, pcm_to_wav


def _try_import_av():
    try:
        import av  # type: ignore
        return av
    except ImportError:
        return None


def _make_sample_mp3_bytes(duration_sec: float = 0.25, sample_rate: int = 24000) -> bytes:
    """Encodes a clean synthetic 440Hz sine tone into MP3 bytes using PyAV when available."""
    av = _try_import_av()
    if av is None:
        # Minimal ID3-tagged placeholder bytes to verify non-RIFF dispatch path when OS blocks PyAV DLL
        return b"ID3\x03\x00\x00\x00\x00\x00\x00" + (b"\xff\xfb\x90\x00" + b"\x00" * 124) * 3

    buf = io.BytesIO()
    container = av.open(buf, mode="w", format="mp3")
    stream = container.add_stream("libmp3lame", rate=sample_rate)
    stream.layout = "mono"

    num_samples = int(duration_sec * sample_rate)
    pcm_samples = [
        int(12000 * math.sin(2.0 * math.pi * 440.0 * (i / sample_rate)))
        for i in range(num_samples)
    ]
    raw_pcm = struct.pack(f"<{len(pcm_samples)}h", *pcm_samples)

    frame_samples = stream.codec_context.frame_size or 1152
    step = frame_samples * 2
    for offset in range(0, len(raw_pcm), step):
        chunk = raw_pcm[offset:offset + step]
        if len(chunk) < step:
            chunk = chunk + (b"\x00" * (step - len(chunk)))
        frame = av.AudioFrame(format="s16", layout="mono", samples=frame_samples)
        frame.sample_rate = sample_rate
        frame.planes[0].update(chunk)
        for packet in stream.encode(frame):
            container.mux(packet)

    for packet in stream.encode(None):
        container.mux(packet)
    container.close()
    return buf.getvalue()


def test_decode_mp3_to_pcm16_and_telephony_chunks():
    mp3_bytes = _make_sample_mp3_bytes()
    assert mp3_bytes[:4] != b"RIFF"

    av = _try_import_av()
    if av is not None:
        pcm, rate = decode_audio_to_pcm16(mp3_bytes, target_rate=16000)
        assert rate == 16000
        assert len(pcm) > 1000

        wav_bytes = audio_bytes_to_wav(mp3_bytes, target_rate=16000)
        assert wav_bytes[:4] == b"RIFF"

        raw_chunks = wav_to_telephony_chunks(mp3_bytes, encoding="audio/x-raw", sample_rate=8000)
        assert len(raw_chunks) > 0
        assert all(len(c) == 640 for c in raw_chunks)

        alaw_chunks = wav_to_telephony_chunks(mp3_bytes, encoding="audio/x-alaw", sample_rate=8000)
        assert len(alaw_chunks) > 0
        assert all(len(c) == 320 for c in alaw_chunks)
    else:
        sample_pcm16k = struct.pack("<640h", *([400] * 640))
        with patch(
            "backend.app.services.audio_codec.decode_audio_to_pcm16",
            return_value=(sample_pcm16k, 16000),
        ):
            wav_bytes = audio_bytes_to_wav(mp3_bytes, target_rate=16000)
            assert wav_bytes[:4] == b"RIFF"
        with patch(
            "backend.app.api.voicelink_routes.decode_audio_to_pcm16",
            return_value=(sample_pcm16k, 16000),
        ):
            raw_chunks = wav_to_telephony_chunks(mp3_bytes, encoding="audio/x-raw", sample_rate=8000)
            assert len(raw_chunks) > 0
            assert all(len(c) == 640 for c in raw_chunks)

            alaw_chunks = wav_to_telephony_chunks(mp3_bytes, encoding="audio/x-alaw", sample_rate=8000)
            assert len(alaw_chunks) > 0
            assert all(len(c) == 320 for c in alaw_chunks)


def test_decode_wav_fast_path_preserved():
    pcm_in = struct.pack("<320h", *([500] * 320))
    wav_in = pcm_to_wav(pcm_in, sample_rate=8000)
    pcm_out, rate = decode_audio_to_pcm16(wav_in, target_rate=16000)
    assert rate == 8000
    assert pcm_out == pcm_in


@pytest.mark.asyncio
async def test_edge_tts_fallback_returns_valid_riff_wav_when_wav_requested():
    mp3_bytes = _make_sample_mp3_bytes()
    client = SarvamTTSClient(api_key="")
    sample_wav = pcm_to_wav(struct.pack("<320h", *([250] * 320)), sample_rate=16000)

    with patch(
        "backend.app.services.edge_tts_service.edge_tts_service.synthesize",
        new=AsyncMock(return_value=mp3_bytes),
    ), patch(
        "backend.app.services.dynamic_tts_cache.dynamic_tts_cache.put"
    ) as mock_put, patch(
        "backend.app.services.audio_codec.audio_bytes_to_wav",
        return_value=sample_wav,
    ) as mock_norm:
        res = await client._try_edge_tts_fallback(
            text="नमस्कार",
            language_code="mr-IN",
            codec="wav",
            include_raw_bytes=True,
        )

    mock_norm.assert_called_once()
    assert res is not None
    assert res["provider"] == "edge_tts"
    decoded = base64.b64decode(res["audio_base64"])
    assert decoded[:4] == b"RIFF"
    assert res["audio_bytes"][:4] == b"RIFF"
    mock_put.assert_called_once()
    assert mock_put.call_args.kwargs["audio_bytes"][:4] == b"RIFF"
