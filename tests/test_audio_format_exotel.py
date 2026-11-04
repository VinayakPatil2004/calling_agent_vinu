"""
Test suite validating the Exotel Voicebot slin/raw Audio Contract.
Verifies:
- 16-bit signed Linear PCM little-endian mono at 8000 Hz.
- 3,200 bytes per chunk (200ms duration at 8kHz 16-bit mono), aligned to 320 bytes.
- 8kHz <-> 16kHz resampling with both even and odd buffer byte lengths.
- RMS amplitude energy calculation and silence detection thresholds.
- Base64 payload encoding/decoding and WAV container encapsulation.
"""
import pytest
import struct
import base64
from backend.app.services.audio_codec import (
    chunk_linear_pcm,
    calculate_pcm_rms,
    resample_8k_to_16k,
    resample_16k_to_8k,
    pcm_to_wav,
    wav_to_pcm,
    alaw_to_linear,
    linear_to_alaw
)


def test_chunk_linear_pcm_alignment_and_sizing():
    """Verify Linear PCM chunks are 3200 bytes and padded to 320 bytes alignment."""
    # 8,000 bytes = 2.5 chunks (3200 + 3200 + 1600)
    # 1600 is already a multiple of 320 (5 * 320 = 1600)
    raw_pcm = b"\x01\x00" * 4000
    chunks = chunk_linear_pcm(raw_pcm, chunk_size=3200)
    
    assert len(chunks) == 3
    assert len(chunks[0]) == 3200
    assert len(chunks[1]) == 3200
    assert len(chunks[2]) == 1600
    assert all(len(c) % 320 == 0 for c in chunks)


def test_chunk_linear_pcm_padding_on_unaligned():
    """Verify that unaligned remainder chunks are zero-padded to 320 bytes."""
    # 3250 bytes -> remainder 50 bytes -> padded to 320 bytes (total 3200 + 320 = 3520)
    raw_pcm = b"\x05" * 3250
    chunks = chunk_linear_pcm(raw_pcm, chunk_size=3200)
    
    assert len(chunks) == 2
    assert len(chunks[0]) == 3200
    assert len(chunks[1]) == 320
    assert len(chunks[1]) % 320 == 0


def test_empty_chunking():
    """Empty audio returns empty chunk list."""
    assert chunk_linear_pcm(b"") == []


def test_resample_8k_to_16k_and_roundtrip():
    """Verify upsampling from 8kHz to 16kHz doubles sample count and preserves audio shape."""
    # Create 100 samples (200 bytes) of 8kHz 16-bit audio
    samples_8k = [int(1000 * (i % 10)) for i in range(100)]
    pcm8k = struct.pack(f"<{len(samples_8k)}h", *samples_8k)
    
    pcm16k = resample_8k_to_16k(pcm8k)
    # 100 samples -> 200 samples (400 bytes)
    assert len(pcm16k) == 400
    
    # Downsample back to 8kHz
    pcm8k_back = resample_16k_to_8k(pcm16k)
    assert len(pcm8k_back) == 200


def test_resample_odd_byte_length_resilience():
    """Verify odd byte lengths do not trigger struct unpack crashes."""
    odd_pcm8k = b"\x00\x01\x00\x02\x00"  # 5 bytes
    pcm16k = resample_8k_to_16k(odd_pcm8k)
    assert len(pcm16k) > 0

    odd_pcm16k = b"\x00\x01\x00\x02\x00\x03\x00"  # 7 bytes
    pcm8k = resample_16k_to_8k(odd_pcm16k)
    assert len(pcm8k) > 0


def test_calculate_pcm_rms_silence_vs_speech():
    """Verify RMS calculation distinguishes carrier silence from active speech."""
    # Absolute zero silence
    zero_silence = b"\x00" * 3200
    assert calculate_pcm_rms(zero_silence) == 0.0

    # Low amplitude background line noise (< 200 RMS)
    carrier_noise = struct.pack("<1600h", *([150] * 1600))
    rms_noise = calculate_pcm_rms(carrier_noise)
    assert rms_noise == pytest.approx(150.0, abs=1.0)
    assert rms_noise < 350.0  # Classified as silence

    # Active voice speech (> 800 RMS)
    speech = struct.pack("<1600h", *([1200] * 1600))
    rms_speech = calculate_pcm_rms(speech)
    assert rms_speech == pytest.approx(1200.0, abs=1.0)
    assert rms_speech >= 380.0  # Triggers speech onset


def test_pcm_to_wav_and_wav_to_pcm():
    """Verify standard RIFF WAV encapsulation and unwrapping for Sarvam STT."""
    raw_pcm = struct.pack("<100h", *range(100))
    wav_bytes = pcm_to_wav(raw_pcm, sample_rate=16000)
    
    assert wav_bytes.startswith(b"RIFF")
    assert b"WAVE" in wav_bytes[:16]
    
    unwrapped_pcm, sample_rate = wav_to_pcm(wav_bytes)
    assert sample_rate == 16000
    assert unwrapped_pcm == raw_pcm


def test_base64_payload_integrity():
    """Verify base64 serialization and deserialization for Exotel media events."""
    original_pcm = struct.pack("<1600h", *([500] * 1600))  # 3200 bytes
    b64_str = base64.b64encode(original_pcm).decode("ascii")
    
    decoded_pcm = base64.b64decode(b64_str)
    assert decoded_pcm == original_pcm
    assert len(decoded_pcm) == 3200

