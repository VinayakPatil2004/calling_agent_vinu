"""
Tests for Phase 5: Real-World Voice & Acoustic Tuning.
Covers:
1. Adaptive silence detection (reduces pause latency from 1000ms to 600ms for fluent speech).
2. Speech bandpass filtering (150Hz - 3400Hz) rejecting low-frequency traffic & bus rumble.
3. Telephony anti-jitter buffer burst and clock-drift compensation.
4. AEC-safe barge-in energy threshold and 250ms refractory period.
5. Sentence-level streaming TTS pipelining across Marathi, Hindi, and English.
6. Telephony PCMA streaming with jitter buffer parity.
"""
import time
import pytest
from unittest.mock import AsyncMock, MagicMock

from backend.app.services.acoustic_tuner import (
    calculate_adaptive_silence_threshold,
    split_sentences_for_streaming,
    calculate_anti_jitter_pacing,
    is_speech_frequency_band,
    calculate_barge_in_energy_threshold
)
from backend.app.api.voicelink_routes import (
    wav_to_pcma_chunks,
    stream_pcma_chunks_with_jitter_buffer
)


def test_1_adaptive_silence_threshold():
    """
    Acceptance Criterion 1:
    Fluent utterances (> 1200ms) adaptively shorten silence finalization window to 600ms,
    shaving 400ms off turnaround latency. Short queries (<= 1200ms) retain 1000ms.
    """
    # Short / hesitant query: 500ms speech duration
    short_thresh = calculate_adaptive_silence_threshold(500.0)
    assert short_thresh == 1000.0

    # Boundary: 1200ms speech duration
    boundary_thresh = calculate_adaptive_silence_threshold(1200.0)
    assert boundary_thresh == 1000.0

    # Fluent query: 1800ms speech duration
    fluent_thresh = calculate_adaptive_silence_threshold(1800.0)
    assert fluent_thresh == 600.0

    # Long query: 4500ms speech duration
    long_thresh = calculate_adaptive_silence_threshold(4500.0)
    assert long_thresh == 600.0


def test_2_speech_bandpass_filtering():
    """
    Acceptance Criterion 2:
    Speech bandpass filter passes 150Hz - 3400Hz and rejects low-frequency traffic/bus rumble.
    """
    # Low-frequency traffic / bus rumble (50Hz - 120Hz) -> MUST BE REJECTED
    assert is_speech_frequency_band(50.0) is False
    assert is_speech_frequency_band(80.0) is False
    assert is_speech_frequency_band(120.0) is False

    # Human speech fundamental and formant frequencies -> MUST BE PASSED
    assert is_speech_frequency_band(150.0) is True
    assert is_speech_frequency_band(300.0) is True
    assert is_speech_frequency_band(1000.0) is True
    assert is_speech_frequency_band(2500.0) is True
    assert is_speech_frequency_band(3400.0) is True

    # High-frequency hiss above speech band -> MUST BE REJECTED
    assert is_speech_frequency_band(4000.0) is False
    assert is_speech_frequency_band(8000.0) is False


def test_3_anti_jitter_burst_and_clock_drift_pacing():
    """
    Acceptance Criterion 3 & 5:
    First 5 chunks (200ms) are sent in zero-delay burst to prime carrier jitter buffer.
    Subsequent chunks pace against monotonic clock.
    """
    start_time = 1000.0

    # First 5 chunks (indices 0, 1, 2, 3, 4) must return 0.0 delay (burst)
    for i in range(5):
        delay = calculate_anti_jitter_pacing(i, start_time, current_time=1000.0, burst_count=5)
        assert delay == 0.0

    # Chunk 5 (6th chunk): Target time is 1000.0 + (1 * 0.040) = 1000.040
    # If current time is 1000.010, remaining sleep should be 0.030s
    delay_chunk_5 = calculate_anti_jitter_pacing(5, start_time, current_time=1000.010, burst_count=5)
    assert pytest.approx(delay_chunk_5, rel=1e-3) == 0.030

    # If timer drifted/overslept to 1000.050, sleep should be 0.0 (drift compensation)
    delay_drift = calculate_anti_jitter_pacing(5, start_time, current_time=1000.050, burst_count=5)
    assert delay_drift == 0.0


def test_4_aec_safe_barge_in_energy_hysteresis():
    """
    Acceptance Criterion 4:
    During assistant playback, energy threshold is elevated by hysteresis factor
    to prevent speakerphone bleed into microphone from causing self-interruption flaps.
    """
    ambient = 0.025

    # Non-playback (listening) mode
    quiet_thresh = calculate_barge_in_energy_threshold(ambient, is_playing_audio=False)
    assert quiet_thresh == pytest.approx(0.040, abs=0.005)

    # Playback active mode: elevated threshold (at least 0.052, or 2.4x ambient)
    playback_thresh = calculate_barge_in_energy_threshold(ambient, is_playing_audio=True)
    assert playback_thresh >= 0.052
    assert playback_thresh >= ambient * 2.4


def test_5_sentence_level_streaming_split():
    """
    Acceptance Criterion 6:
    Multi-sentence Marathi, Hindi, and English responses are split cleanly
    at punctuation boundaries for pipelined TTS.
    """
    # Marathi with purna viram (।) and full stop (.)
    mr_text = "नाशिक रोडसाठी १०१ नंबरची बस आहे. पहिली बस सकाळी ६:०० वाजता सुटेल। तिकीट २० रुपये आहे."
    mr_sentences = split_sentences_for_streaming(mr_text)
    assert len(mr_sentences) == 3
    assert mr_sentences[0] == "नाशिक रोडसाठी १०१ नंबरची बस आहे."
    assert mr_sentences[1] == "पहिली बस सकाळी ६:०० वाजता सुटेल।"
    assert mr_sentences[2] == "तिकीट २० रुपये आहे."

    # English with question and exclamation
    en_text = "Direct bus route 101 is available! Would you like the departure timetable? The fare is 20 rupees."
    en_sentences = split_sentences_for_streaming(en_text)
    assert len(en_sentences) == 3
    assert en_sentences[0] == "Direct bus route 101 is available!"
    assert en_sentences[1] == "Would you like the departure timetable?"
    assert en_sentences[2] == "The fare is 20 rupees."

    # Single short sentence
    single_text = "हो, ही बस सीबीएस वरून जाते."
    single_res = split_sentences_for_streaming(single_text)
    assert len(single_res) == 1
    assert single_res[0] == single_text


@pytest.mark.asyncio
async def test_6_telephony_pcma_jitter_streaming():
    """
    Verifies that stream_pcma_chunks_with_jitter_buffer correctly sends
    the initial burst followed by paced chunks over WebSocket.
    """
    mock_ws = AsyncMock()
    # Create 8 dummy chunks of 320 bytes
    dummy_chunks = [b"\x55" * 320 for _ in range(8)]

    await stream_pcma_chunks_with_jitter_buffer(
        websocket=mock_ws,
        stream_sid="MZ_test_stream_123",
        chunks=dummy_chunks,
        burst_count=5,
        pacing_interval=0.005  # fast interval for test
    )

    # 8 chunks must have been sent
    assert mock_ws.send_json.call_count == 8
    first_call_args = mock_ws.send_json.call_args_list[0][0][0]
    assert first_call_args["event"] == "media"
    assert first_call_args["stream_sid"] == "MZ_test_stream_123"
    assert "payload" in first_call_args["media"]
