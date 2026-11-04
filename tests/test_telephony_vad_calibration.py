"""
Phase 5 Comprehensive Test Matrix: Telephony VAD & Barge-in Calibration Suite.
Validates all 13 critical production scenarios:
1. Silence does not interrupt.
2. Very low background noise does not interrupt.
3. Isolated click/pop does not interrupt.
4. Bot acoustic echo does not interrupt.
5. Soft Marathi speech interrupts.
6. Normal Marathi speech interrupts.
7. Hindi speech interrupts.
8. English speech interrupts.
9. Caller speech during long TTS interrupts.
10. Multiple interruptions in one call work cleanly.
11. Initial syllables are preserved in the preroll buffer.
12. No duplicate STT submissions occur on noise.
13. VAD state does not leak between callers.
"""
import time
import math
import struct
import base64
import pytest
from unittest.mock import patch, AsyncMock
from fastapi.testclient import TestClient

from backend.app.main import app
from backend.app.services.telephony_vad import telephony_vad, TelephonyVADState
from scripts.telephony_vad_measurement import generate_synthesized_pcm


@pytest.fixture
def client():
    return TestClient(app)


def make_harmonic_speech_frame(amp=750, freq=210, count=320, sample_rate=8000) -> bytes:
    """Generates realistic human voiced frame (40ms at 8kHz) with pitch harmonics."""
    samples = [
        int(amp * (math.sin(2 * math.pi * freq * i / sample_rate) +
                   0.6 * math.sin(2 * math.pi * 2 * freq * i / sample_rate) +
                   0.3 * math.sin(2 * math.pi * 3 * freq * i / sample_rate)))
        for i in range(count)
    ]
    return struct.pack(f"<{count}h", *samples)


def make_noise_click_frame(amp=3500, count=320) -> bytes:
    """Generates an impulsive line pop / contact click (high crest, short duration)."""
    samples = [0] * count
    samples[10] = amp
    samples[11] = -amp // 2
    return struct.pack(f"<{count}h", *samples)


def make_ear_rub_thump_frame(count=320) -> bytes:
    """Generates low-frequency ear rub / friction thump (15 Hz wave, RMS ~6000)."""
    samples = [int(7500 * math.sin(2 * math.pi * 15 * i / 8000)) for i in range(count)]
    return struct.pack(f"<{count}h", *samples)


# ==============================================================================
# 1 - 4: NON-INTERRUPTION TESTS (FALSE POSITIVE REJECTION)
# ==============================================================================

def test_1_silence_does_not_interrupt():
    """Silence frames (RMS 0) must never trigger barge-in."""
    state = TelephonyVADState("test_silence")
    silence_frame = b"\x00" * 640  # 40ms silence
    for _ in range(10):
        decision = telephony_vad.process_inbound_chunk(state, silence_frame, is_bot_speaking=True)
        assert decision.is_barge_in is False
        assert decision.is_candidate is False


def test_2_very_low_background_noise_does_not_interrupt():
    """Quiet room / comfort noise (RMS ~35-50) must never trigger barge-in."""
    state = TelephonyVADState("test_quiet_bg")
    pcm = generate_synthesized_pcm("quiet_background", duration_sec=0.4, amplitude=1000.0)
    for offset in range(0, len(pcm), 640):
        chunk = pcm[offset:offset + 640]
        if len(chunk) == 640:
            decision = telephony_vad.process_inbound_chunk(state, chunk, is_bot_speaking=True)
            assert decision.is_barge_in is False


def test_3_isolated_click_pop_and_thump_do_not_interrupt():
    """Isolated clicks, plosives and ear rubs must never trigger barge-in."""
    state = TelephonyVADState("test_click_pop")

    # 1. Impulsive click
    click = make_noise_click_frame(amp=4000)
    d1 = telephony_vad.process_inbound_chunk(state, click, is_bot_speaking=True)
    assert d1.is_barge_in is False
    assert d1.metrics.is_physical_speech is False  # Rejected by crest factor

    # 2. Ear-rub thump (matches user log: RMS 7636.9)
    thump = make_ear_rub_thump_frame()
    d2 = telephony_vad.process_inbound_chunk(state, thump, is_bot_speaking=True)
    assert d2.is_barge_in is False
    assert d2.metrics.is_physical_speech is False  # Rejected by ZCR < 0.022


def test_4_bot_acoustic_echo_does_not_interrupt():
    """Bot's own playback leaking into phone mic (RMS 250-650) must not trigger barge-in."""
    state = TelephonyVADState("test_echo")
    # Simulate bot playing loud audio (RMS ~1200)
    outbound_chunk = struct.pack("<1600h", *([1200] * 1600))
    telephony_vad.record_playback_start(state)
    telephony_vad.record_outbound_chunk(state, outbound_chunk)

    # Inbound mic receives attenuated echo (RMS ~320, matching user log)
    echo_pcm = generate_synthesized_pcm("bot_acoustic_echo", duration_sec=0.5, amplitude=1000.0)
    for offset in range(0, len(echo_pcm), 640):
        chunk = echo_pcm[offset:offset + 640]
        if len(chunk) == 640:
            decision = telephony_vad.process_inbound_chunk(state, chunk, is_bot_speaking=True)
            assert decision.is_barge_in is False, "Bot acoustic echo must NOT trigger barge-in"


# ==============================================================================
# 5 - 8: GENUINE SPEECH INTERRUPTION TESTS (RECALL & MULTILINGUAL)
# ==============================================================================

def test_5_soft_marathi_speech_interrupts():
    """Soft Marathi speech (RMS ~280-360) after bot startup guard window must interrupt."""
    state = TelephonyVADState("test_soft_mr")
    state.playback_start_time = time.time() - 0.300  # 300ms after playback start (past guard)
    soft_frame = make_harmonic_speech_frame(amp=500, freq=190)

    interrupted = False
    for _ in range(5):
        d = telephony_vad.process_inbound_chunk(state, soft_frame, is_bot_speaking=True)
        if d.is_barge_in:
            interrupted = True
            break
    assert interrupted is True, "Soft Marathi speech must successfully trigger barge-in"


def test_6_normal_marathi_speech_interrupts():
    """Normal conversational Marathi speech (RMS ~500) must quickly interrupt within 3 frames (~120ms)."""
    state = TelephonyVADState("test_normal_mr")
    state.playback_start_time = time.time() - 0.300
    normal_frame = make_harmonic_speech_frame(amp=750, freq=210)

    interrupted = False
    frame_count = 0
    for _ in range(5):
        frame_count += 1
        d = telephony_vad.process_inbound_chunk(state, normal_frame, is_bot_speaking=True)
        if d.is_barge_in:
            interrupted = True
            break
    assert interrupted is True
    assert frame_count == 3, "Normal speech must confirm barge-in at exactly frame 3 (~120ms)"


def test_7_hindi_speech_interrupts():
    """Hindi conversational speech frequencies (170 Hz pitch) must cleanly interrupt."""
    state = TelephonyVADState("test_hindi")
    state.playback_start_time = time.time() - 0.300
    hi_frame = make_harmonic_speech_frame(amp=800, freq=170)

    interrupted = False
    for _ in range(5):
        d = telephony_vad.process_inbound_chunk(state, hi_frame, is_bot_speaking=True)
        if d.is_barge_in:
            interrupted = True
            break
    assert interrupted is True, "Hindi speech must trigger barge-in"


def test_8_english_speech_interrupts():
    """English speech pitch frequencies (140 Hz pitch) must cleanly interrupt."""
    state = TelephonyVADState("test_english")
    state.playback_start_time = time.time() - 0.300
    en_frame = make_harmonic_speech_frame(amp=800, freq=140)

    interrupted = False
    for _ in range(5):
        d = telephony_vad.process_inbound_chunk(state, en_frame, is_bot_speaking=True)
        if d.is_barge_in:
            interrupted = True
            break
    assert interrupted is True, "English speech must trigger barge-in"


# ==============================================================================
# 9 - 13: LIFECYCLE, PREROLL, MULTI-TURN & ISOLATION TESTS
# ==============================================================================

def test_9_caller_speech_during_long_tts_interrupts(client):
    """Verifies that on a real WebSocket stream, speech during long TTS playout sends CLEAR."""
    test_caller = f"+9198{int(time.time()*1000)%100000000:08d}"
    stream_sid = "long_tts_bargein_01"

    with client.websocket_connect("/api/telephony/exotel/stream") as ws:
        ws.send_json({"event": "connected"})
        ws.send_json({
            "event": "start",
            "stream_sid": stream_sid,
            "start": {
                "call_sid": "long_tts_call_01",
                "stream_sid": stream_sid,
                "from": test_caller
            }
        })

        # Wait for greeting playback to start
        msg = ws.receive_json()
        assert msg.get("event") == "media"

        # Advance past 220ms startup guard window
        time.sleep(0.250)

        # Send 3 speech frames
        speech_frame = make_harmonic_speech_frame(amp=800, freq=210)
        b64_speech = base64.b64encode(speech_frame).decode("ascii")
        for _ in range(3):
            ws.send_json({
                "event": "media",
                "stream_sid": stream_sid,
                "media": {"payload": b64_speech}
            })

        # Verify clear received
        clear_received = False
        for _ in range(30):
            try:
                m = ws.receive_json()
                if m.get("event") == "clear":
                    clear_received = True
                    break
            except Exception:
                break
        assert clear_received is True, "Server must transmit clear during long TTS"

        ws.send_json({"event": "stop", "stream_sid": stream_sid})


def test_10_multiple_interruptions_in_one_call_work():
    """Verifies that after first interruption and reset, subsequent interruptions succeed."""
    state = TelephonyVADState("test_multi_interrupt")
    state.playback_start_time = time.time() - 0.300
    speech = make_harmonic_speech_frame(amp=750, freq=210)

    # First interruption
    for _ in range(3):
        d1 = telephony_vad.process_inbound_chunk(state, speech, is_bot_speaking=True)
    assert d1.is_barge_in is True

    # Advance past 400ms cooldown and simulate new bot response
    state.last_interrupt_time = time.time() - 0.500
    state.playback_start_time = time.time() - 0.300

    # Second interruption
    for _ in range(3):
        d2 = telephony_vad.process_inbound_chunk(state, speech, is_bot_speaking=True)
    assert d2.is_barge_in is True, "Subsequent interruptions in same call must work cleanly"


def test_11_initial_syllables_are_preserved_in_preroll():
    """Preroll buffer returned upon barge-in must contain candidate speech frames."""
    state = TelephonyVADState("test_preroll")
    state.playback_start_time = time.time() - 0.300
    frame = make_harmonic_speech_frame(amp=750, freq=210)

    # Frame 1
    d1 = telephony_vad.process_inbound_chunk(state, frame, is_bot_speaking=True)
    assert d1.is_barge_in is False

    # Frame 2
    d2 = telephony_vad.process_inbound_chunk(state, frame, is_bot_speaking=True)
    assert d2.is_barge_in is False

    # Frame 3 (barge-in confirmed!)
    d3 = telephony_vad.process_inbound_chunk(state, frame, is_bot_speaking=True)
    assert d3.is_barge_in is True
    # Preroll buffer must contain the previous candidate frames upsampled to 16kHz
    assert len(d3.preroll_bytes_16k) > 0, "Preroll bytes must be preserved for STT"


def test_12_no_duplicate_stt_submissions_on_noise():
    """Trailing silence endpointing does not submit sub-threshold noise utterances."""
    state = TelephonyVADState("test_noise_stt")
    # Low energy noise frames
    noise_frame = struct.pack("<320h", *([30] * 320))
    for _ in range(20):
        d = telephony_vad.process_inbound_chunk(state, noise_frame, is_bot_speaking=False)
        assert d.is_utterance_complete is False


def test_13_vad_state_does_not_leak_between_callers():
    """VAD state (noise floor, consecutive frames) must remain completely isolated across sessions."""
    state_a = TelephonyVADState("caller_a")
    state_b = TelephonyVADState("caller_b")

    # Caller A receives noisy frames -> updates noise floor
    noise = struct.pack("<320h", *([140] * 320))
    for _ in range(15):
        telephony_vad.process_inbound_chunk(state_a, noise, is_bot_speaking=False)

    # Caller B remains in pristine quiet state
    assert state_a.noise_floor > state_b.noise_floor
    assert state_a.consecutive_candidate_frames == 0
    assert state_b.consecutive_candidate_frames == 0
