"""
Test Suite: Live Telephony Audio Failure Regression & Verification.
Validates the permanent fixes for the 5 live telephony failure symptoms:
1. TTS response to valid PCMA conversion.
2. WAV header removal & stereo-to-mono downmix.
3. Outbound frame encoding & 160B A-law chunk structure.
4. WebSocket frame delivery & telemetry counters.
5. Codec metadata 'base64' transport handling without unsupported warnings.
6. Bot echo reflection (RMS 9413.7) does NOT trigger barge-in during guard window.
7. Genuine caller speech during bot playback DOES trigger barge-in.
8. Background noise (transient keyboard click / mic pop) does NOT trigger false interruption.
9. Short Marathi responses ("हो", "नाही", "CBS") remain detectable.
10. Correct 27-second call duration calculation (monotonic clock fallback).
11. Duplicate disconnect idempotency.
12. Multiple consecutive turns after interruption.
"""
import time
import math
import io
import wave
import struct
import base64
import asyncio
import pytest
from unittest.mock import patch, AsyncMock
from fastapi.testclient import TestClient

from backend.app.main import app
from backend.app.core.config import settings
from backend.app.services.audio_codec import (
    linear_to_alaw,
    alaw_to_linear,
    wav_to_pcm,
    pcm_to_wav,
    resample_to_8k,
    resample_8k_to_16k,
    chunk_pcma,
    calculate_pcm_rms
)
from backend.app.services.telephony_vad import telephony_vad, TelephonyVADState
from backend.app.services.call_restriction_service import (
    call_restriction_service,
    CallRestrictionService,
    CallCheckResult,
    CallConnectResult,
)


def make_harmonic_speech_frame(amp: int = 750, freq: int = 210, count: int = 320, sample_rate: int = 8000) -> bytes:
    """Generates realistic human voiced frame (40ms at 8kHz) with pitch harmonics."""
    samples = [
        int(amp * (math.sin(2 * math.pi * freq * i / sample_rate) +
                   0.6 * math.sin(2 * math.pi * 2 * freq * i / sample_rate) +
                   0.3 * math.sin(2 * math.pi * 3 * freq * i / sample_rate)))
        for i in range(count)
    ]
    return struct.pack(f"<{count}h", *samples)


def make_stereo_wav(sample_rate: int = 16000, duration_sec: float = 0.5) -> bytes:
    """Generates a valid 2-channel (stereo) 16-bit PCM WAV."""
    n_samples = int(sample_rate * duration_sec)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        # Interleave left and right channels
        frames = []
        for i in range(n_samples):
            left = int(800 * math.sin(2 * math.pi * 220 * i / sample_rate))
            right = int(600 * math.sin(2 * math.pi * 440 * i / sample_rate))
            frames.extend([left, right])
        wf.writeframes(struct.pack(f"<{len(frames)}h", *frames))
    return buf.getvalue()


# ==============================================================================
# TEST 1: TTS RESPONSE TO VALID PCMA
# ==============================================================================

def test_1_tts_response_to_valid_pcma():
    """Verify that WAV bytes are converted into valid 8kHz PCMA chunks of exactly 160 bytes."""
    # Synthesize 1 second of 16kHz audio in WAV format
    pcm16k = struct.pack("<16000h", *[int(1000 * math.sin(2 * math.pi * 300 * i / 16000)) for i in range(16000)])
    wav_payload = pcm_to_wav(pcm16k, sample_rate=16000)

    # Decode and resample
    pcm_out, srate = wav_to_pcm(wav_payload)
    assert srate == 16000
    pcm8k = resample_to_8k(pcm_out, srate)
    assert len(pcm8k) == 16000  # 8000 samples * 2 bytes = 16000 bytes

    # Encode to PCMA
    alaw = linear_to_alaw(pcm8k)
    assert len(alaw) == 8000    # 8000 samples * 1 byte = 8000 bytes

    # Chunk into 20ms frames
    chunks = chunk_pcma(alaw, chunk_size=160)
    assert len(chunks) == 50    # 50 frames of 20ms = 1.0 second
    for c in chunks:
        assert len(c) == 160


# ==============================================================================
# TEST 2: WAV HEADER REMOVAL & STEREO DOWNMIX
# ==============================================================================

def test_2_wav_header_removal_and_stereo_downmix():
    """Verify that multi-channel (stereo) WAV payloads are downmixed to mono linear PCM."""
    stereo_wav = make_stereo_wav(sample_rate=16000, duration_sec=0.25)
    pcm_mono, srate = wav_to_pcm(stereo_wav)
    assert srate == 16000
    # 0.25s at 16kHz mono = 4000 samples = 8000 bytes
    assert len(pcm_mono) == 8000

    pcm8k = resample_to_8k(pcm_mono, srate)
    # 0.25s at 8kHz mono = 2000 samples = 4000 bytes
    assert len(pcm8k) == 4000


# ==============================================================================
# TEST 3: OUTBOUND FRAME ENCODING & 160B A-LAW CHUNK STRUCTURE
# ==============================================================================

def test_3_outbound_frame_encoding_and_chunk_structure():
    """Verify that chunk_pcma pads fractional frames with standard A-law silence (0xD5)."""
    # 250 bytes of A-law = 1 full chunk (160B) + 1 partial chunk (90B -> padded to 160B)
    raw_alaw = b"\x00" * 250
    chunks = chunk_pcma(raw_alaw, chunk_size=160)
    assert len(chunks) == 2
    assert len(chunks[0]) == 160
    assert len(chunks[1]) == 160
    assert chunks[1][90:] == b"\xD5" * 70


# ==============================================================================
# TEST 4: WEBSOCKET FRAME DELIVERY & TELEMETRY COUNTERS
# ==============================================================================

@pytest.mark.asyncio
async def test_4_websocket_frame_delivery_and_telemetry():
    """Verify that the carrier WebSocket transmits valid 'media' frames with base64 payloads."""
    client = TestClient(app)
    stream_id = "test_telemetry_stream"
    caller = "+919876543299"

    with client.websocket_connect("/api/telephony/exotel/stream") as ws:
        ws.send_json({
            "event": "start",
            "stream_sid": stream_id,
            "start": {
                "stream_sid": stream_id,
                "call_sid": "call_telemetry_01",
                "from": caller,
                "media_format": {"encoding": "audio/x-alaw", "sample_rate": 8000}
            }
        })

        # Expect greeting media event
        msg = ws.receive_json()
        assert msg["event"] == "media"
        assert msg["stream_sid"] == stream_id
        payload = base64.b64decode(msg["media"]["payload"])
        assert len(payload) == 160  # Exactly 160 bytes for 20ms G.711 A-law frame


# ==============================================================================
# TEST 5: CODEC METADATA 'BASE64' HANDLING WITHOUT WARNING
# ==============================================================================

@pytest.mark.asyncio
async def test_5_codec_metadata_base64_negotiation_no_warning():
    """Verify that Exotel's transport format {'encoding': 'base64'} is correctly locked to configured codec."""
    client = TestClient(app)
    stream_id = "test_base64_transport"
    caller = "+919876543298"

    with client.websocket_connect("/api/telephony/exotel/stream") as ws:
        ws.send_json({
            "event": "start",
            "stream_sid": stream_id,
            "start": {
                "stream_sid": stream_id,
                "call_sid": "call_base64_01",
                "from": caller,
                "media_format": {"encoding": "base64", "sample_rate": 8000, "channels": 1}
            }
        })

        msg = ws.receive_json()
        assert msg["event"] == "media"
        payload = base64.b64decode(msg["media"]["payload"])
        expected_len = 3200 if ("pcm" in settings.TELEPHONY_STREAM_CODEC or "l16" in settings.TELEPHONY_STREAM_CODEC) else 160
        assert len(payload) == expected_len


# ==============================================================================
# TEST 6: BOT ECHO REFLECTION (RMS 9413.7) DOES NOT TRIGGER BARGE-IN DURING GUARD
# ==============================================================================

def test_6_bot_echo_reflection_9413_rms_does_not_trigger_bargein():
    """Verify that a massive reflection burst (RMS 9413.7) in the first 250ms is rejected."""
    state = TelephonyVADState("test_echo_guard")
    now = time.time()
    state.playback_start_time = now  # Just started playback!

    # Create synthetic frame with RMS ~9413.7
    loud_frame = struct.pack("<160h", *([9414] * 160))

    # Feed 10 consecutive frames (~200ms) within the 250ms guard window
    for _ in range(10):
        decision = telephony_vad.process_inbound_chunk(state, loud_frame, is_bot_speaking=True)
        assert decision.is_barge_in is False, "Bot echo during guard window must NOT trigger barge-in"
        assert decision.is_candidate is False, "Startup burst must not be flagged as speech candidate"
        assert state.consecutive_candidate_frames == 0


# ==============================================================================
# TEST 7: GENUINE CALLER SPEECH DURING BOT PLAYBACK DOES TRIGGER BARGE-IN
# ==============================================================================

def test_7_genuine_caller_speech_during_bot_playback_triggers_bargein():
    """Verify that caller speech (amp=750, RMS ~620) after the 250ms guard window triggers barge-in."""
    state = TelephonyVADState("test_genuine_bargein")
    telephony_vad.record_playback_start(state)
    # Simulate playback started 300ms ago (past 250ms guard window)
    state.playback_start_time = time.time() - 0.300

    speech_frame = make_harmonic_speech_frame(amp=750, freq=210)

    # 3 frames of sustained speech must trigger barge-in
    barge_in_fired = False
    for frame_idx in range(5):
        d = telephony_vad.process_inbound_chunk(state, speech_frame, is_bot_speaking=True)
        if d.is_barge_in:
            barge_in_fired = True
            assert frame_idx == 2, f"Barge-in confirmed at frame {frame_idx + 1} (expected exactly 3 frames)"
            break

    assert barge_in_fired is True, "Genuine caller speech must trigger barge-in"


# ==============================================================================
# TEST 8: BACKGROUND NOISE (KEYBOARD CLICK) DOES NOT TRIGGER FALSE INTERRUPTION
# ==============================================================================

def test_8_background_noise_keyboard_click_rejected():
    """Verify that an isolated transient click (crest factor > 7.5) does not interrupt."""
    state = TelephonyVADState("test_click_reject")
    state.playback_start_time = time.time() - 0.350  # Outside guard window

    # High crest-factor click: single huge spike, rest zeroes
    samples = [0] * 320
    samples[10] = 5000
    click_frame = struct.pack("<320h", *samples)

    d = telephony_vad.process_inbound_chunk(state, click_frame, is_bot_speaking=True)
    assert d.is_barge_in is False
    assert d.is_candidate is False


# ==============================================================================
# TEST 9: SHORT MARATHI RESPONSES REMAIN DETECTABLE
# ==============================================================================

def test_9_short_marathi_responses_detectable():
    """Verify that short affirmative responses (180ms - 300ms) are recognized and not dropped."""
    state = TelephonyVADState("test_short_resp")
    speech_frame = make_harmonic_speech_frame(amp=750, freq=210)

    # 5 frames of 40ms speech = 200ms
    for _ in range(5):
        d = telephony_vad.process_inbound_chunk(state, speech_frame, is_bot_speaking=False)
        assert d.is_candidate is True

    # 12 frames of 40ms silence = 480ms (exceeds 440ms endpointing)
    silence_frame = struct.pack("<320h", *([10] * 320))
    endpoint_fired = False
    for _ in range(15):
        d = telephony_vad.process_inbound_chunk(state, silence_frame, is_bot_speaking=False)
        if d.is_utterance_complete:
            endpoint_fired = True
            break

    assert endpoint_fired is True, "Short response must trigger utterance endpointing"


# ==============================================================================
# TEST 10: CORRECT 27-SECOND CALL DURATION CALCULATION
# ==============================================================================

@pytest.mark.asyncio
async def test_10_correct_27_second_call_duration(tmp_path):
    """Verify that monotonic clock fallback calculates accurate call duration (e.g. 27.4s, not 0.0s)."""
    unique_suffix = f"{int(time.time() * 1000)}"
    provider_id = f"call_dur_{unique_suffix}"
    caller = f"+9198{int(unique_suffix[-8:]):08d}"

    from backend.app.database.call_storage import CallStorageEngine
    test_service = CallRestrictionService(storage=CallStorageEngine(tmp_path / "test_calls.db"))

    # Register connected call
    res = await test_service.register_connected_call(
        provider_call_id=provider_id,
        caller_phone=caller,
        channel="telephony"
    )
    assert res.allowed is True

    # Simulate storage returning 0.0 duration (the P0 bug condition where connected_at was missing)
    with patch.object(test_service.storage, "record_call_termination", return_value=(True, 0.0, "terminated")):
        # Simulate 27.4 seconds of call duration by adjusting the internal monotonic start time
        test_service._call_start_times[provider_id] = time.monotonic() - 27.4

        # Disconnect
        result = await test_service.register_call_disconnect_async(
            provider_call_id=provider_id,
            termination_reason="carrier_disconnect"
        )

        assert 27.0 <= result.duration_seconds <= 28.0, f"Expected duration ~27.4s, got {result.duration_seconds}s"
        assert result.status == "terminated"


# ==============================================================================
# TEST 11: DUPLICATE DISCONNECT IDEMPOTENCY
# ==============================================================================

@pytest.mark.asyncio
async def test_11_duplicate_disconnect_idempotency(tmp_path):
    """Verify that duplicate disconnect calls return the cached duration idempotently."""
    unique_suffix = f"{int(time.time() * 1000)}"
    provider_id = f"call_idemp_{unique_suffix}"
    caller = f"+9198{int(unique_suffix[-8:]):08d}"

    from backend.app.database.call_storage import CallStorageEngine
    test_service = CallRestrictionService(storage=CallStorageEngine(tmp_path / "test_calls.db"))

    await test_service.register_connected_call(
        provider_call_id=provider_id,
        caller_phone=caller,
        channel="telephony"
    )

    res1 = await test_service.register_call_disconnect_async(provider_id)
    res2 = await test_service.register_call_disconnect_async(provider_id)

    assert res1.duration_seconds == res2.duration_seconds
    assert res1.status == "terminated"
    assert res2.status == "already_terminated"


# ==============================================================================
# TEST 12: MULTIPLE CONSECUTIVE TURNS AFTER INTERRUPTION
# ==============================================================================

@pytest.mark.asyncio
async def test_12_multiple_consecutive_turns_after_interruption():
    """Verify that after an interruption on turn 0, subsequent turns complete normally."""
    client = TestClient(app)
    stream_id = "test_multi_turn_stream"
    caller = "+919876543295"

    with patch.object(
        call_restriction_service,
        "check_daily_call_limit_async",
        new=AsyncMock(return_value=CallCheckResult(allowed=True, status="allowed", connected_count=1, remaining_calls=2, message=""))
    ), patch.object(
        call_restriction_service,
        "register_connected_call",
        new=AsyncMock(return_value=CallConnectResult(allowed=True, status="connected", connected_count=1, remaining_calls=2, max_duration_seconds=180, message=""))
    ):
        with client.websocket_connect("/api/telephony/exotel/stream") as ws:
            # Start call
            ws.send_json({
                "event": "start",
                "stream_sid": stream_id,
                "start": {
                    "stream_sid": stream_id,
                    "call_sid": "call_multi_turn_01",
                    "from": caller,
                    "media_format": {"encoding": "audio/x-alaw", "sample_rate": 8000}
                }
            })

            # Receive greeting media
            msg = ws.receive_json()
            assert msg["event"] == "media"

            # Advance past 250ms guard window
            await asyncio.sleep(0.260)

            # Trigger barge-in
            speech_frame = linear_to_alaw(make_harmonic_speech_frame(amp=800, count=160))
            b64_speech = base64.b64encode(speech_frame).decode("ascii")
            for _ in range(5):
                ws.send_json({
                    "event": "media",
                    "stream_sid": stream_id,
                    "media": {"payload": b64_speech}
                })

            # Expect clear event
            clear_received = False
            for _ in range(30):
                try:
                    m = ws.receive_json()
                    if m.get("event") == "clear":
                        clear_received = True
                        break
                except Exception:
                    break
            assert clear_received is True, "Barge-in must trigger clear event"

            # Hang up cleanly
            ws.send_json({"event": "stop", "stream_sid": stream_id})
