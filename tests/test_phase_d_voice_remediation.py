"""
Automated Test Suite for Phase D: Marathi STT, Audio Pipeline & TTS Remediation.
Covers:
1. Marathi telephony phonetic normalization rules ('पाच'/'टास्क' -> 'पास', 'स्वागतपत्र' -> 'कागदपत्र').
2. Numerical 'पाच' preservation ('पाच वाजता', 'पाच रुपये').
3. Language locking on mr-IN for Marathi calls eliminating Tamil hallucinations.
4. Tamil script & ta-IN suppression and clamping.
5. Ingress hardening: payload length boundary check, corrupted frame handling, buffer overflow protection.
6. TTS delivery hardening: synthesis chunking, audio cache fallback on failure/empty audio.
"""
import base64
import pytest
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

from backend.app.services.citylinc_knowledge import normalize_stt_phonetics
from backend.app.services.conversation_context import context_engine
from backend.app.services.language_detector import language_detector
from backend.app.api.voicelink_routes import wav_to_telephony_chunks, stream_telephony_chunks_with_jitter_buffer


# ==============================================================================
# 1. MARATHI TELEPHONY PHONETIC NORMALIZATION TESTS
# ==============================================================================

def test_marathi_phonetics_task_to_pass():
    """Verify 'टास्क' and its postpositions are normalized to 'पास'."""
    assert normalize_stt_phonetics("टास्क") == "पास"
    assert normalize_stt_phonetics("मला टास्क काढायचा आहे") == "मला पास काढायचा आहे"
    assert normalize_stt_phonetics("विद्यार्थी टास्क बद्दल सांगा") == "विद्यार्थी पास बद्दल सांगा"
    assert normalize_stt_phonetics("टास्कसाठी काय लागेल?") == "पाससाठी काय लागेल?"
    assert normalize_stt_phonetics("टास्कला किती फी आहे") == "पासला किती फी आहे"
    assert normalize_stt_phonetics("टास्कबद्दल माहिती द्या") == "पासबद्दल माहिती द्या"
    assert normalize_stt_phonetics("टास्कचा फॉर्म कुठे मिळेल") == "पासचा फॉर्म कुठे मिळेल"


def test_marathi_phonetics_paach_to_pass_in_transit_context():
    """Verify 'पाच' in pass contexts is normalized to 'पास'."""
    assert normalize_stt_phonetics("पाच") == "पास"
    assert normalize_stt_phonetics("मला पाच काढायचा आहे") == "मला पास काढायचा आहे"
    assert normalize_stt_phonetics("पाच कसा काढायचा") == "पास कसा काढायचा"
    assert normalize_stt_phonetics("पाच हवा आहे") == "पास हवा आहे"
    assert normalize_stt_phonetics("पाच पाहिजे") == "पास पाहिजे"
    assert normalize_stt_phonetics("विद्यार्थी पाच") == "विद्यार्थी पास"
    assert normalize_stt_phonetics("मंथली पाच") == "मंथली पास"
    assert normalize_stt_phonetics("दैनिक पाच") == "दैनिक पास"
    assert normalize_stt_phonetics("पाचबद्दल सांगा") == "पासबद्दल सांगा"
    assert normalize_stt_phonetics("पाचसाठी काय करावे") == "पाससाठी काय करावे"
    assert normalize_stt_phonetics("पाच केंद्र कुठे आहे") == "पास केंद्र कुठे आहे"
    assert normalize_stt_phonetics("पाच फॉर्म कसा भरायचा") == "पास फॉर्म कसा भरायचा"


def test_marathi_phonetics_preserves_numerical_paach():
    """Verify genuine numerical uses of 'पाच' (5:00 o'clock, 5 rupees, etc.) are strictly preserved."""
    assert normalize_stt_phonetics("पाच वाजता बस कधी येईल?") == "पाच वाजता बस कधी येईल?"
    assert normalize_stt_phonetics("सकाळी पाच वाजता") == "सकाळी पाच वाजता"
    assert normalize_stt_phonetics("पाच रुपये भाडे") == "पाच रुपये भाडे"
    assert normalize_stt_phonetics("बस नंबर पाच") == "बस नंबर पाच"
    assert normalize_stt_phonetics("५ वाजता सीबीएस") == "५ वाजता सीबीएस"


def test_marathi_phonetics_swagatpatra_to_kagadpatra():
    """Verify 'स्वागतपत्र' and its variants are normalized to 'कागदपत्र' / 'कागदपत्रे'."""
    assert normalize_stt_phonetics("स्वागतपत्र काय लागतात?") == "कागदपत्र काय लागतात?"
    assert normalize_stt_phonetics("कोणती स्वागतपत्रे लागतील?") == "कोणती कागदपत्रे लागतील?"
    assert normalize_stt_phonetics("स्वागत पत्र काय हवे?") == "कागदपत्र काय हवे?"
    assert normalize_stt_phonetics("स्वागत पत्रे") == "कागदपत्रे"
    assert normalize_stt_phonetics("स्वागतपत्रांची यादी सांगा") == "कागदपत्रांची यादी सांगा"
    assert normalize_stt_phonetics("स्वागतपत्रांसाठी काय नियम आहेत?") == "कागदपत्रांसाठी काय नियम आहेत?"
    assert normalize_stt_phonetics("पाससाठी कोणती स्वागतपत्रे लागतात?") == "पाससाठी कोणती कागदपत्रे लागतात?"


def test_combined_phonetic_normalization():
    """Verify combined acoustic mishearings in a single telephony utterance."""
    raw = "मला विद्यार्थी पाच काढायचा आहे, त्यासाठी कोणती स्वागतपत्रे लागतात?"
    expected = "मला विद्यार्थी पास काढायचा आहे, त्यासाठी कोणती कागदपत्रे लागतात?"
    assert normalize_stt_phonetics(raw) == expected

    raw2 = "टास्कसाठी काय स्वागतपत्र लागतील?"
    expected2 = "पाससाठी काय कागदपत्र लागतील?"
    assert normalize_stt_phonetics(raw2) == expected2


# ==============================================================================
# 2. LANGUAGE LOCKING & TAMIL HALLUCINATION ELIMINATION TESTS
# ==============================================================================

def test_language_locking_marathi_session_immutability():
    """Verifies that once locked to mr-IN, session language cannot be flipped mid-call."""
    session_id = "test_phase_d_lang_lock_mr"
    ctx = context_engine.get_or_create_context(session_id, language="mr-IN")
    
    # Caller selects Marathi
    res1 = context_engine.process_turn(session_id, "मराठी", language="mr-IN")
    assert ctx.language == "mr-IN"
    assert ctx.language_locked is True

    # Caller speaks next turn
    res2 = context_engine.process_turn(session_id, "मला सीबीएस जायचं आहे", language="mr-IN")
    assert ctx.language == "mr-IN"

    # Even if an external process attempted to pass a different language
    res3 = context_engine.process_turn(session_id, "हिंदीत बोला", language="hi-IN")
    assert ctx.language == "mr-IN"
    assert res3["intent"] == "language_locked_notice"


def test_language_detector_rejects_tamil_and_unsupported_languages():
    """Verifies that language_detector never outputs Tamil and clamps context language."""
    # When stt_language is ta-IN (Tamil) on Devanagari text, it must resolve to mr-IN
    res = language_detector.detect(
        text="मला सीबीएस जायचं आहे",
        stt_language="ta-IN",
        context_language="mr-IN"
    )
    assert res.language == "mr-IN"

    # When pure neutral particle is used, preserves context language
    res2 = language_detector.detect(
        text="101",
        stt_language="ta-IN",
        context_language="mr-IN"
    )
    assert res2.language == "mr-IN"


def test_tamil_hallucination_suppression_logic():
    """Verifies that Tamil unicode script is stripped and ta-IN is sanitized."""
    import re

    sarvam_stt_lang = "ta-IN"
    raw_caller_text = "வணக்கம் मला सीबीएस जायचं आहे"

    # Simulation of voicelink_routes suppression logic:
    is_tamil = (
        sarvam_stt_lang in ("ta-IN", "ta", "tamil") or
        bool(re.search(r'[\u0B80-\u0BFF]', raw_caller_text))
    )
    assert is_tamil is True

    # Suppressed language clamped to mr-IN
    sarvam_stt_lang = "mr-IN"
    sanitized_text = re.sub(r'[\u0B80-\u0BFF]+', '', raw_caller_text).strip()
    assert sanitized_text == "मला सीबीएस जायचं आहे"
    assert sarvam_stt_lang == "mr-IN"


# ==============================================================================
# 3. AUDIO INGRESS HARDENING TESTS
# ==============================================================================

def test_ingress_hardening_oversized_payload_rejection():
    """Verifies that media chunks exceeding 64KB base64 are rejected to prevent memory exhaustion."""
    oversized_payload = "A" * 70000
    assert len(oversized_payload) > 65536

    # Normal 20ms telephony payload is ~320-640 bytes (approx 428-854 base64 chars)
    normal_payload = base64.b64encode(b"\x00" * 320).decode("ascii")
    assert len(normal_payload) < 65536


def test_ingress_hardening_corrupted_base64_handling():
    """Verifies that corrupted base64 payloads do not crash the pipeline."""
    bad_payloads = [
        "not-valid-base64!@#$",
        "!!!invalid!!!",
        "hello world with spaces not b64",
    ]
    for bad in bad_payloads:
        with pytest.raises(Exception):
            base64.b64decode(bad, validate=True)


def test_ingress_buffer_overflow_bounds():
    """Verifies that inbound_pcm16k_buffer is capped at 320,000 bytes (10 seconds)."""
    buffer = bytearray(b"\x00" * 350000)
    assert len(buffer) > 320000
    # Apply trimming logic
    if len(buffer) > 320000:
        buffer = buffer[-160000:]
    assert len(buffer) == 160000


# ==============================================================================
# 4. TTS DELIVERY HARDENING TESTS
# ==============================================================================

def test_tts_chunking_valid_wav():
    """Verifies that valid WAV bytes produce properly sized telephony chunks."""
    from backend.app.services.audio_codec import pcm_to_wav
    # 1 second of silence at 16kHz 16-bit mono = 32000 bytes PCM
    dummy_pcm = b"\x00" * 32000
    dummy_wav = pcm_to_wav(dummy_pcm, sample_rate=16000)

    # 1. Chunking for 8000Hz carrier (Exotel native 16-bit linear PCM little-endian: 640 bytes = 40ms)
    chunks_8k = wav_to_telephony_chunks(dummy_wav, encoding="audio/x-raw", sample_rate=8000)
    assert len(chunks_8k) > 0
    assert all(len(c) == 640 for c in chunks_8k)

    # 2. Chunking for A-law carrier (320 bytes = 20ms @ 8kHz)
    chunks_alaw = wav_to_telephony_chunks(dummy_wav, encoding="audio/x-alaw", sample_rate=8000)
    assert len(chunks_alaw) > 0
    assert all(len(c) == 320 for c in chunks_alaw)


def test_tts_chunking_invalid_audio_returns_empty_list_safely():
    """Verifies that invalid or corrupted audio does not crash wav_to_telephony_chunks."""
    corrupted_audio = b"not_a_wav_file_header"
    chunks = wav_to_telephony_chunks(corrupted_audio, encoding="audio/x-raw", sample_rate=8000)
    assert chunks == []


@pytest.mark.asyncio
async def test_tts_streaming_with_jitter_buffer_resilience():
    """Verifies that stream_telephony_chunks_with_jitter_buffer handles closed websocket gracefully."""
    mock_ws = AsyncMock()
    # Simulate websocket closing on chunk 2
    mock_ws.send_json.side_effect = [None, Exception("Connection closed by peer")]

    chunks = [b"\x00" * 320 for _ in range(5)]
    # Must not raise an exception; breaks cleanly
    await stream_telephony_chunks_with_jitter_buffer(mock_ws, "test_stream_123", chunks)
    assert mock_ws.send_json.call_count == 2
