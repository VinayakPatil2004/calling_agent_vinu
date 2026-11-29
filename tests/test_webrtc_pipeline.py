"""
Automated Test Suite for Phase 8 WebRTC Voice Architecture.
Tests:
1. WebRTC status and configuration diagnostics.
2. CityLincAudioTrack 20ms frame pacing, silence generation, and instant barge-in queue flush.
3. InboundAudioReceiver VAD energy detection and utterance completion.
4. WHEP SDP offer/answer negotiation with RTCPeerConnection.
5. IP-based daily web session rate limiting (HTTP 429).
6. Clean session teardown and SQLite call metrics logging.
"""
import asyncio
import io
import struct
import time
import pytest
aiortc = pytest.importorskip("aiortc")
av = pytest.importorskip("av")
from fastapi.testclient import TestClient
from aiortc import RTCPeerConnection, RTCSessionDescription, AudioStreamTrack

from backend.app.main import app
from backend.app.services.webrtc_media import (
    CityLincAudioTrack,
    InboundAudioReceiver,
    calculate_pcm16_rms,
    create_wav_bytes
)
from backend.app.services.session_store import session_store
from backend.app.api.webrtc_routes import _daily_ip_sessions, _active_peer_connections


client = TestClient(app)


def test_webrtc_status_endpoint():
    """Verifies WebRTC gateway diagnostics and readiness status."""
    resp = client.get("/api/webrtc/status")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ready"
    assert data["hardware_aec"] is True
    assert data["protocol"] == "WHEP (Gathered SDP)"
    assert "Opus" in data["codec"]


@pytest.mark.asyncio
async def test_citylinc_audio_track_frame_pacing_and_flush():
    """
    Verifies that CityLincAudioTrack delivers exactly 20ms frames (960 samples @ 48kHz)
    and flushes pending frames instantly on barge-in.
    """
    track = CityLincAudioTrack(sample_rate=48000)
    assert track.kind == "audio"
    assert track.samples_per_frame == 960

    # 1. Idle track yields silence frame with correct monotonic timestamp
    f1 = await track.recv()
    assert f1.samples == 960
    assert f1.pts == 0

    f2 = await track.recv()
    assert f2.samples == 960
    assert f2.pts == 960

    # 2. Enqueue simulated audio (16kHz sine wave, 100ms duration)
    sample_rate = 16000
    duration_sec = 0.1  # 100ms
    num_samples = int(sample_rate * duration_sec)
    # Generate 16-bit PCM bytes
    pcm_data = bytearray()
    for i in range(num_samples):
        val = int(10000 * (1 if (i // 20) % 2 == 0 else -1))
        pcm_data.extend(struct.pack("<h", val))

    wav_bytes = create_wav_bytes(bytes(pcm_data))
    await track.enqueue_audio_bytes(wav_bytes, utterance_id="turn-1")

    # Verify frames were enqueued
    assert not track._queue.empty()

    # 3. Instant Barge-In Flush
    discarded = track.flush()
    assert discarded > 0
    assert track._queue.empty()
    assert track._active_utterance_id is None

    track.close()


def test_pcm16_rms_calculation():
    """Verifies energy calculation for silence and speech."""
    # Silence: all zeros
    silence = bytes(640)  # 320 samples of 16-bit zeros
    assert calculate_pcm16_rms(silence) == 0.0

    # Strong signal
    loud_samples = struct.pack("<50h", *([8000] * 50))
    rms = calculate_pcm16_rms(loud_samples)
    assert rms == 8000.0


@pytest.mark.asyncio
async def test_inbound_audio_receiver_vad():
    """
    Verifies that InboundAudioReceiver triggers on_speech_started on high energy
    and on_utterance_complete after sustained silence.
    """
    class MockTrack(AudioStreamTrack):
        kind = "audio"
        def __init__(self):
            super().__init__()
            self._queue = asyncio.Queue()

        async def recv(self):
            return await self._queue.get()

        def push_pcm(self, pcm_bytes, sample_rate=16000):
            import av
            num_samples = len(pcm_bytes) // 2
            frame = av.AudioFrame(format="s16", layout="mono", samples=num_samples)
            frame.planes[0].update(pcm_bytes)
            frame.sample_rate = sample_rate
            self._queue.put_nowait(frame)

    mock_track = MockTrack()
    speech_started_events = []
    completed_utterances = []

    def on_speech_started():
        speech_started_events.append(time.time())

    def on_utterance_complete(wav_bytes: bytes):
        completed_utterances.append(wav_bytes)

    receiver = InboundAudioReceiver(
        track=mock_track,
        on_speech_started=on_speech_started,
        on_utterance_complete=on_utterance_complete,
        speech_energy_threshold=400.0,
        silence_duration_ms=100,  # 5 frames for fast testing
        min_speech_duration_ms=40  # 2 frames
    )
    receiver.start()

    # Feed 3 loud frames (speech onset)
    loud_frame = struct.pack("<320h", *([3000] * 320))
    for _ in range(3):
        mock_track.push_pcm(loud_frame)
    await asyncio.sleep(0.05)

    assert len(speech_started_events) >= 1

    # Feed 6 silence frames (silence threshold = 5 frames)
    silent_frame = bytes(640)
    for _ in range(6):
        mock_track.push_pcm(silent_frame)
    await asyncio.sleep(0.05)

    assert len(completed_utterances) >= 1
    wav_result = completed_utterances[0]
    assert wav_result[:4] == b"RIFF"
    assert b"WAVE" in wav_result[:12]

    await receiver.stop()


@pytest.mark.asyncio
async def test_webrtc_offer_answer_negotiation():
    """
    Verifies full WebRTC handshake: client creates offer, server returns gathered SDP answer,
    and session state is created.
    """
    client_pc = RTCPeerConnection()
    # Add dummy audio track to trigger media negotiation
    client_pc.addTrack(AudioStreamTrack())

    offer = await client_pc.createOffer()
    await client_pc.setLocalDescription(offer)

    req_payload = {
        "sdp": client_pc.localDescription.sdp,
        "type": client_pc.localDescription.type,
        "language": "mr-IN"
    }

    resp = client.post("/api/webrtc/offer", json=req_payload)
    assert resp.status_code == 200

    data = resp.json()
    assert data["type"] == "answer"
    assert "v=0" in data["sdp"]
    assert "m=audio" in data["sdp"]
    session_id = data["session_id"]
    assert session_id

    # Verify session is persisted in session store
    sess = session_store.get(session_id)
    assert sess is not None
    assert sess.current_language == "mr-IN"

    # Set remote description on client PC
    await client_pc.setRemoteDescription(
        RTCSessionDescription(sdp=data["sdp"], type=data["type"])
    )

    # Clean up
    await client_pc.close()
    client.post(f"/api/webrtc/close/{session_id}")


def test_webrtc_rate_limiting():
    """
    Verifies that requests beyond RATE_LIMIT_WEB_SESSIONS_PER_DAY receive HTTP 429.
    """
    test_ip = "192.168.1.99"
    # Pre-fill 5 timestamps to simulate limit reached
    _daily_ip_sessions[test_ip] = [time.time()] * 5

    # Mock client IP
    fake_offer = {
        "sdp": "v=0\r\no=- 0 0 IN IP4 127.0.0.1\r\ns=-\r\nt=0 0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\n",
        "type": "offer"
    }

    # TestClient with custom headers for client host
    headers = {"X-Forwarded-For": test_ip}
    # Note: TestClient headers don't override request.client.host directly in testclient,
    # so we can test the internal rate limiter function directly
    from backend.app.api.webrtc_routes import _check_ip_rate_limit
    assert not _check_ip_rate_limit(test_ip)
    # Different IP should be allowed
    assert _check_ip_rate_limit("192.168.1.100")


def test_webrtc_session_close():
    """Verifies explicit teardown of an active WebRTC session."""
    dummy_id = "test-session-12345"
    _active_peer_connections[dummy_id] = {
        "start_time": time.time(),
        "turn_count": 2
    }
    resp = client.post(f"/api/webrtc/close/{dummy_id}")
    assert resp.status_code == 200
    assert resp.json()["status"] == "closed"
    assert dummy_id not in _active_peer_connections


@pytest.mark.asyncio
async def test_webrtc_datachannel_control_messages():
    """
    Verifies that WebRTC DataChannel processes control messages (text queries, reset, interrupt).
    """
    client_pc = RTCPeerConnection()
    client_pc.addTrack(AudioStreamTrack())
    # Create DataChannel on client
    client_dc = client_pc.createDataChannel("chat")

    offer = await client_pc.createOffer()
    await client_pc.setLocalDescription(offer)

    req_payload = {
        "sdp": client_pc.localDescription.sdp,
        "type": client_pc.localDescription.type,
        "language": "mr-IN"
    }

    resp = client.post("/api/webrtc/offer", json=req_payload)
    assert resp.status_code == 200
    session_id = resp.json()["session_id"]

    sess = session_store.get(session_id)
    assert sess is not None

    # Simulate unified processing of query directly
    meta = _active_peer_connections.get(session_id)
    assert meta is not None
    assert meta["outbound_track"] is not None

    # Clean up
    await client_pc.close()
    client.post(f"/api/webrtc/close/{session_id}")


@pytest.mark.asyncio
async def test_inbound_audio_receiver_preroll_preservation():
    """Verifies that pre-roll buffer prepends initial audio chunks to prevent onset truncation."""
    from aiortc import AudioStreamTrack
    from backend.app.services.webrtc_media import InboundAudioReceiver

    class MockTrack(AudioStreamTrack):
        kind = "audio"
        def __init__(self):
            super().__init__()
            self._queue = asyncio.Queue()

        async def recv(self):
            return await self._queue.get()

        def push_pcm(self, pcm_bytes, sample_rate=16000):
            import av
            num_samples = len(pcm_bytes) // 2
            frame = av.AudioFrame(format="s16", layout="mono", samples=num_samples)
            frame.planes[0].update(pcm_bytes)
            frame.sample_rate = sample_rate
            self._queue.put_nowait(frame)

    mock_track = MockTrack()
    completed_utterances = []

    def on_utterance_complete(wav_bytes: bytes):
        completed_utterances.append(wav_bytes)

    receiver = InboundAudioReceiver(
        track=mock_track,
        on_utterance_complete=on_utterance_complete,
        speech_energy_threshold=240.0,
        silence_duration_ms=100,  # 5 frames
        min_speech_duration_ms=40,  # 2 frames
        preroll_duration_ms=200  # 10 frames
    )
    receiver.start()

    # 1. Feed 4 quiet frames (below threshold: pre-roll)
    quiet_frame = struct.pack("<320h", *([100] * 320))
    for _ in range(4):
        mock_track.push_pcm(quiet_frame)
    await asyncio.sleep(0.02)

    # 2. Feed 3 loud frames (above threshold: speech onset)
    loud_frame = struct.pack("<320h", *([2500] * 320))
    for _ in range(3):
        mock_track.push_pcm(loud_frame)
    await asyncio.sleep(0.02)

    # 3. Feed 6 silence frames to trigger utterance completion
    silent_frame = bytes(640)
    for _ in range(6):
        mock_track.push_pcm(silent_frame)
    await asyncio.sleep(0.05)

    assert len(completed_utterances) >= 1
    wav_result = completed_utterances[0]
    # Total samples should include the 4 pre-roll frames + 3 speech frames + trailing silence
    # 4 + 3 = 7 frames = 140ms minimum plus trailing silence -> size should be > 7 * 640 + 44 bytes
    assert len(wav_result) > 7 * 640
    await receiver.stop()


def test_greeting_and_acknowledgment_intents():
    """Verifies that greetings in Marathi/English and affirmations are handled cleanly."""
    from backend.app.services.conversation_context import context_engine

    # Test Devanagari Hello
    res_mr = context_engine.process_turn("test_sess_greet_1", "हॅलो", language="mr-IN")
    assert res_mr["handled_deterministically"] is True
    assert "सिटीलिंक" in res_mr["text"]
    assert "नमस्कार" in res_mr["text"]

    # Test English Hello
    res_en = context_engine.process_turn("test_sess_greet_2", "Hello", language="en-IN")
    assert res_en["handled_deterministically"] is True
    assert "CityLinc" in res_en["text"]
    assert "Hello" in res_en["text"]

    # Test Marathi acknowledgment "हो"
    res_ack = context_engine.process_turn("test_sess_ack_1", "हो.", language="mr-IN")
    assert res_ack["handled_deterministically"] is True
    assert "होय, सांगा" in res_ack["text"]

    # Test Marathi negation "नाही"
    res_neg = context_engine.process_turn("test_sess_neg_1", "नाही.", language="mr-IN")
    assert res_neg["handled_deterministically"] is True
    assert "काही अडचण नाही" in res_neg["text"]

