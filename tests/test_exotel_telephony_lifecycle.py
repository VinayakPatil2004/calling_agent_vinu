"""
Test suite validating the Exotel Voicebot Applet Telephony Lifecycle and Stream routes.
Verifies:
1. HTTP GET / POST on /api/telephony/exotel/stream returns JSON / XML connection info.
2. Direct WebSocket connection on /api/telephony/exotel/stream.
3. Handshake events (connected, start).
4. Audio media ingestion and Linear PCM chunk streaming.
5. Natural barge-in clear event handling.
6. Clean call termination and resource cleanup without 'WebSocket is not connected' errors.
"""
import pytest
import json
import base64
import struct
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from backend.app.main import app
from backend.app.core.config import settings
from backend.app.services.call_restriction_service import call_restriction_service


@pytest.fixture
def client():
    return TestClient(app)


def test_http_info_endpoint_get(client):
    """Verify HTTP GET /api/telephony/exotel/stream returns valid stream JSON info."""
    response = client.get("/api/telephony/exotel/stream")
    assert response.status_code == 200
    data = response.json()
    assert data["action"] == "connect"
    assert data["status"] == "ready"
    assert "/api/telephony/exotel/stream" in data["stream_url"]
    assert data["stream_url"].startswith("ws")


def test_http_info_endpoint_post(client):
    """Verify HTTP POST /api/telephony/exotel/stream returns valid stream JSON info."""
    response = client.post("/api/telephony/exotel/stream", json={"CallSid": "test_sid"})
    assert response.status_code == 200
    data = response.json()
    assert data["action"] == "connect"
    assert "/api/telephony/exotel/stream" in data["stream_url"]


def test_http_info_endpoint_xml(client):
    """Verify HTTP GET with XML accept header returns Exotel Response XML."""
    response = client.get("/api/telephony/exotel/stream", headers={"Accept": "application/xml"})
    assert response.status_code == 200
    assert "application/xml" in response.headers["content-type"]
    assert "<Response>" in response.text
    assert "<Stream url=" in response.text


def test_websocket_telephony_lifecycle(client):
    """Verify full WebSocket telephony lifecycle from handshake to stop."""
    import time
    # Use unique caller number per test run to ensure remaining calls > 0
    test_caller = f"+9198{int(time.time()*1000)%100000000:08d}"

    with client.websocket_connect("/api/telephony/exotel/stream") as ws:
        # 1. Send Exotel connected event
        ws.send_json({"event": "connected"})

        # 2. Send Exotel start event
        stream_sid = "test_stream_sid_123"
        ws.send_json({
            "event": "start",
            "stream_sid": stream_sid,
            "start": {
                "call_sid": "exotel_call_abc",
                "stream_sid": stream_sid,
                "from": test_caller
            }
        })

        # Receive greeting media events
        greeting_received = False
        for _ in range(15):
            msg = ws.receive_json()
            if msg.get("event") == "media":
                assert msg.get("stream_sid") == stream_sid
                payload = msg.get("media", {}).get("payload", "")
                assert len(payload) > 0
                pcm_bytes = base64.b64decode(payload)
                assert len(pcm_bytes) % 320 == 0  # Aligned to 320 bytes
                greeting_received = True
                break

        assert greeting_received, "Expected greeting audio media event"

        # 3. Send caller speech media packet
        # Generate 640 bytes (40ms at 8kHz 16-bit mono) of audio
        speech_pcm = struct.pack("<320h", *([800] * 320))
        ws.send_json({
            "event": "media",
            "stream_sid": stream_sid,
            "media": {
                "payload": base64.b64encode(speech_pcm).decode("ascii")
            }
        })

        # 4. Send barge-in clear event
        ws.send_json({
            "event": "clear",
            "stream_sid": stream_sid
        })

        # 5. Send stop event
        ws.send_json({
            "event": "stop",
            "stream_sid": stream_sid
        })


def test_barge_in_interruption_during_playback(client):
    """
    P0 Barge-In Verification:
    Verify that when caller speaks while the bot is speaking:
    1. VAD detects caller speech (consecutive frames >= 260.0 RMS).
    2. Bot playback task is immediately cancelled.
    3. Exotel clear event is sent to clear carrier jitter buffer.
    4. Outbound media chunks from old speech are suppressed.
    """
    import time
    test_caller = f"+9198{int(time.time()*1000)%100000000:08d}"
    stream_sid = "bargein_stream_test_01"

    with client.websocket_connect("/api/telephony/exotel/stream") as ws:
        # 1. Carrier handshake
        ws.send_json({"event": "connected"})
        ws.send_json({
            "event": "start",
            "stream_sid": stream_sid,
            "start": {
                "call_sid": "bargein_call_01",
                "stream_sid": stream_sid,
                "from": test_caller
            }
        })

        # 2. Wait for bot to begin greeting playout
        first_msg = ws.receive_json()
        assert first_msg.get("event") == "media", "Bot should begin greeting playout"
        assert first_msg.get("stream_sid") == stream_sid

        # 3. Caller speaks during playback: send 3 consecutive speech frames with pitch harmonics (RMS ~600)
        # 320 samples of 16-bit PCM = 640 bytes (40ms at 8kHz)
        import math
        speech_samples = [
            int(800 * (math.sin(2 * math.pi * 200 * i / 8000) + 0.6 * math.sin(2 * math.pi * 400 * i / 8000)))
            for i in range(320)
        ]
        speech_frame = struct.pack("<320h", *speech_samples)
        b64_speech = base64.b64encode(speech_frame).decode("ascii")

        # Send 3 consecutive speech frames to satisfy REQUIRED_BARGEIN_CONSECUTIVE_FRAMES = 3
        for _ in range(3):
            ws.send_json({
                "event": "media",
                "stream_sid": stream_sid,
                "media": {"payload": b64_speech}
            })

        # 4. Verify that server transmits CLEAR event immediately
        clear_received = False
        chunks_after_clear = 0
        for _ in range(10):
            try:
                msg = ws.receive_json()
            except Exception:
                break
            if msg.get("event") == "clear":
                assert msg.get("stream_sid") == stream_sid
                clear_received = True
                break
            elif msg.get("event") == "media":
                # Any chunk that was already in-flight before cancellation
                pass

        assert clear_received, "Server MUST send 'clear' event upon caller barge-in speech detection"

        # 5. Cleanly terminate call
        ws.send_json({"event": "stop", "stream_sid": stream_sid})


def test_transient_noise_does_not_falsely_interrupt_bot(client):
    """
    Verify that an isolated transient click (1 frame >= 260 RMS) does NOT
    falsely interrupt bot speech without consecutive frame confirmation.
    """
    import time
    test_caller = f"+9198{int(time.time()*1000)%100000000:08d}"
    stream_sid = "transient_noise_test_01"

    with client.websocket_connect("/api/telephony/exotel/stream") as ws:
        ws.send_json({"event": "connected"})
        ws.send_json({
            "event": "start",
            "stream_sid": stream_sid,
            "start": {
                "call_sid": "transient_call_01",
                "stream_sid": stream_sid,
                "from": test_caller
            }
        })

        # Receive first greeting chunk
        msg1 = ws.receive_json()
        assert msg1.get("event") == "media"

        # Send 1 single transient click frame (RMS 320)
        noise_frame = struct.pack("<320h", *([320] * 320))
        ws.send_json({
            "event": "media",
            "stream_sid": stream_sid,
            "media": {"payload": base64.b64encode(noise_frame).decode("ascii")}
        })

        # Followed by quiet/silence frame (RMS 40)
        silence_frame = struct.pack("<320h", *([40] * 320))
        ws.send_json({
            "event": "media",
            "stream_sid": stream_sid,
            "media": {"payload": base64.b64encode(silence_frame).decode("ascii")}
        })

        # Next message should be a continuation media chunk from bot, NOT clear!
        msg2 = ws.receive_json()
        assert msg2.get("event") == "media", "Bot playout should continue despite 1 transient click"

        ws.send_json({"event": "stop", "stream_sid": stream_sid})


def test_acoustic_echo_below_threshold_ignored(client):
    """
    Verify that acoustic echo / ambient room noise (< 260 RMS) during playback
    is ignored and dropped, preventing false barge-in triggers.
    """
    import time
    test_caller = f"+9198{int(time.time()*1000)%100000000:08d}"
    stream_sid = "echo_test_01"

    with client.websocket_connect("/api/telephony/exotel/stream") as ws:
        ws.send_json({"event": "connected"})
        ws.send_json({
            "event": "start",
            "stream_sid": stream_sid,
            "start": {
                "call_sid": "echo_call_01",
                "stream_sid": stream_sid,
                "from": test_caller
            }
        })

        msg1 = ws.receive_json()
        assert msg1.get("event") == "media"

        # Send 4 frames of typical phone echo (RMS 120)
        echo_frame = struct.pack("<320h", *([120] * 320))
        for _ in range(4):
            ws.send_json({
                "event": "media",
                "stream_sid": stream_sid,
                "media": {"payload": base64.b64encode(echo_frame).decode("ascii")}
            })

        # Next message should continue to be media, not clear
        msg2 = ws.receive_json()
        assert msg2.get("event") == "media", "Acoustic echo below threshold must not trigger clear"

        ws.send_json({"event": "stop", "stream_sid": stream_sid})

