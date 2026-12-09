"""
Phase B — Fail-Closed Distributed Session Lock, Lease Renewal & API Recovery Tests.

Covers all 10 required lock/concurrency guarantees plus API recovery for:
- WebSocket (audio & text)
- WebRTC (_process_query_and_reply)
- VoiceLink / Exotel telephony (_handle_complete_utterance)
"""
from __future__ import annotations

import asyncio
import json
import threading
import time
import uuid
from typing import Any, Dict, List, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from backend.app.api import webrtc_routes
from backend.app.main import app
from backend.app.services.conversation_context import (
    ContextEngine,
    RedisConnectionManager,
    RedisStateMapping,
    SessionDistributedLock,
    SessionLockAcquisitionError,
    SessionTransitContext,
    context_engine as global_context_engine,
)
from backend.app.services.response_orchestrator import DEGRADED_TECHNICAL_ERROR_PROMPTS


class _MockLuaRedisServer:
    """Thread-safe shared mock Redis supporting atomic SET NX PX, TTLs, and Lua CAS scripts."""

    def __init__(self) -> None:
        self._mu = threading.Lock()
        self._store: Dict[str, tuple[str, float]] = {}
        self.set_calls: List[tuple[str, str, bool, Optional[int]]] = []
        self.eval_calls: List[tuple[str, str, tuple[Any, ...]]] = []
        self.fail_next_eval_renew = False
        self.return_zero_on_renew = False
        self.fail_set_exc: Optional[Exception] = None
        self.fail_commit_exc: Optional[Exception] = None
        self.return_zero_on_commit = False
        self.before_commit_hook: Optional[Any] = None

    def _evict_if_expired(self, key: str) -> None:
        rec = self._store.get(key)
        if rec is not None and rec[1] <= time.monotonic():
            self._store.pop(key, None)

    def ping(self) -> bool:
        return True

    def set(self, key: str, value: str, nx: bool = False, px: Optional[int] = None) -> bool:
        if self.fail_set_exc is not None:
            raise self.fail_set_exc
        with self._mu:
            self._evict_if_expired(key)
            self.set_calls.append((key, value, nx, px))
            if nx and key in self._store:
                return False
            exp = time.monotonic() + (px / 1000.0) if px else float("inf")
            self._store[key] = (value, exp)
            return True

    def setex(self, key: str, ttl_seconds: int, value: str) -> bool:
        with self._mu:
            self._store[key] = (value, time.monotonic() + float(ttl_seconds))
            return True

    def get(self, key: str) -> Optional[str]:
        with self._mu:
            self._evict_if_expired(key)
            rec = self._store.get(key)
            return rec[0] if rec else None

    def delete(self, *keys: str) -> int:
        with self._mu:
            deleted = 0
            for k in keys:
                if k in self._store:
                    del self._store[k]
                    deleted += 1
            return deleted

    def exists(self, key: str) -> int:
        with self._mu:
            self._evict_if_expired(key)
            return 1 if key in self._store else 0

    def eval(self, script: str, numkeys: int, *keys_and_args: Any) -> int:
        keys = keys_and_args[:numkeys]
        args = keys_and_args[numkeys:]
        key = keys[0]

        if numkeys == 2 and "setex" in script:
            if self.before_commit_hook is not None:
                hook = self.before_commit_hook
                self.before_commit_hook = None
                hook(keys, args)
            if self.fail_commit_exc is not None:
                raise self.fail_commit_exc
            with self._mu:
                self.eval_calls.append(("commit_with_lock", key, (keys[1], *args)))
                self._evict_if_expired(key)
                if self.return_zero_on_commit:
                    return 0
                rec = self._store.get(key)
                if rec is None or rec[0] != str(args[0]):
                    return 0
                ttl_s = float(args[1])
                payload = str(args[2])
                self._store[keys[1]] = (payload, time.monotonic() + ttl_s)
                return 1

        if numkeys == 2 and "KEYS[2]" in script and "del" in script:
            with self._mu:
                self.eval_calls.append(("delete_with_lock", key, (keys[1], *args)))
                self._evict_if_expired(key)
                rec = self._store.get(key)
                if rec is None or rec[0] != str(args[0]):
                    return 0
                self._store.pop(keys[1], None)
                return 1

        op = "pexpire" if "pexpire" in script else "del"
        if op == "pexpire" and self.fail_next_eval_renew:
            self.fail_next_eval_renew = False
            raise ConnectionError("Simulated Redis failure during lease renewal")
        if op == "pexpire" and self.return_zero_on_renew:
            return 0
        with self._mu:
            self.eval_calls.append((op, key, args))
            self._evict_if_expired(key)
            rec = self._store.get(key)
            if rec is None:
                return 0
            owner_token = str(args[0])
            if rec[0] != owner_token:
                return 0
            if op == "pexpire":
                new_px = int(args[1])
                self._store[key] = (rec[0], time.monotonic() + (new_px / 1000.0))
                return 1
            del self._store[key]
            return 1


def _make_worker_engine(server: _MockLuaRedisServer) -> ContextEngine:
    """Builds an independent ContextEngine worker backed by shared mock Redis."""
    eng = ContextEngine(redis_url="")
    eng.conn_manager = RedisConnectionManager(redis_url="")
    eng.conn_manager.client = server
    eng.conn_manager.is_configured = True
    eng.conn_manager.is_available = True
    eng.conn_manager.is_degraded = False
    eng.sessions = RedisStateMapping(
        prefix="citylinc:session:", ttl_seconds=1800, conn_manager=eng.conn_manager, enforce_active_lock=True
    )
    eng.caller_memory = RedisStateMapping(
        prefix="citylinc:caller:", ttl_seconds=1800, conn_manager=eng.conn_manager, enforce_active_lock=False
    )
    return eng


# ==============================================================================
# 1–10. CORE SESSION DISTRIBUTED LOCK & LEASE-RENEWAL TESTS
# ==============================================================================

def test_1_redis_healthy_acquires_and_releases_lock():
    server = _MockLuaRedisServer()
    eng = _make_worker_engine(server)
    sid = f"lock_ok_{uuid.uuid4().hex[:8]}"

    with eng.session_lock(sid, timeout=1.0, lock_ttl_ms=500) as lock:
        assert lock.acquired_thread is True
        assert lock.acquired_redis is True
        assert server.get(lock.lock_key) == lock.token

    assert server.get(f"citylinc:lock:session:{sid}") is None
    assert lock.acquired_redis is False
    assert lock.acquired_thread is False


def test_2_redis_configured_but_unavailable_degraded_or_errored_fails_closed():
    server = _MockLuaRedisServer()
    eng = _make_worker_engine(server)
    sid = f"lock_deg_{uuid.uuid4().hex[:8]}"

    # A. Degraded / offline Redis (get_client() returns None)
    eng.conn_manager.is_degraded = True
    eng.conn_manager.last_attempt_time = time.time()
    entered = False
    with pytest.raises(SessionLockAcquisitionError):
        with eng.session_lock(sid, timeout=0.5):
            entered = True
    assert entered is False
    # Verify thread lock was cleanly released after failure
    assert eng._thread_locks[sid].acquire(blocking=False) is True
    eng._thread_locks[sid].release()

    # B. Redis SET raises ConnectionError -> fails closed, marks degraded, releases thread lock
    eng.conn_manager.is_degraded = False
    server.fail_set_exc = ConnectionError("Redis reset by peer")
    entered = False
    with pytest.raises(SessionLockAcquisitionError):
        with eng.session_lock(sid, timeout=0.5):
            entered = True
    assert entered is False
    assert eng.conn_manager.is_degraded is True
    assert eng._thread_locks[sid].acquire(blocking=False) is True
    eng._thread_locks[sid].release()


def test_3_cross_worker_redis_contention_raises_and_blocks_critical_section():
    server = _MockLuaRedisServer()
    worker_a = _make_worker_engine(server)
    worker_b = _make_worker_engine(server)
    sid = f"lock_contend_{uuid.uuid4().hex[:8]}"

    held = threading.Event()
    release = threading.Event()
    b_entered = False
    b_errors: List[Exception] = []

    def run_a():
        with worker_a.session_lock(sid, timeout=1.0, lock_ttl_ms=1000) as lock_a:
            assert lock_a.acquired_redis is True
            held.set()
            assert release.wait(timeout=2.0)

    def run_b():
        nonlocal b_entered
        assert held.wait(timeout=2.0)
        try:
            with worker_b.session_lock(sid, timeout=0.12, lock_ttl_ms=1000):
                b_entered = True
        except SessionLockAcquisitionError as exc:
            b_errors.append(exc)

    ta = threading.Thread(target=run_a)
    tb = threading.Thread(target=run_b)
    ta.start()
    tb.start()
    tb.join(timeout=3.0)
    release.set()
    ta.join(timeout=3.0)

    assert len(b_errors) == 1
    assert b_entered is False

    # Subsequent acquisition succeeds once Worker A has exited
    with worker_b.session_lock(sid, timeout=0.5) as lock_b:
        assert lock_b.acquired_redis is True


def test_4_and_5_local_thread_contention_raises_and_standalone_mode_works():
    # Redis NOT configured -> standalone local RLock across real threads
    eng = ContextEngine(redis_url="")
    sid = f"lock_local_{uuid.uuid4().hex[:8]}"
    assert eng.conn_manager.is_configured is False

    held = threading.Event()
    release = threading.Event()
    concurrent_violations = 0
    errors: List[Exception] = []

    def holder():
        with eng.session_lock(sid, timeout=1.0) as lock1:
            assert lock1.acquired_thread is True
            assert lock1.acquired_redis is False
            held.set()
            assert release.wait(timeout=2.0)

    def contender():
        nonlocal concurrent_violations
        assert held.wait(timeout=2.0)
        try:
            with eng.session_lock(sid, timeout=0.1):
                concurrent_violations += 1
        except SessionLockAcquisitionError as exc:
            errors.append(exc)

    t1 = threading.Thread(target=holder)
    t2 = threading.Thread(target=contender)
    t1.start()
    t2.start()
    t2.join(timeout=3.0)
    release.set()
    t1.join(timeout=3.0)

    assert len(errors) == 1
    assert concurrent_violations == 0

    # After holder exits, standalone acquisition works normally again
    with eng.session_lock(sid, timeout=0.5) as lock_after:
        assert lock_after.acquired_thread is True
        assert lock_after.acquired_redis is False


def test_6_release_is_owner_token_safe_and_uses_retained_client():
    server = _MockLuaRedisServer()
    eng = _make_worker_engine(server)
    sid = f"lock_owner_{uuid.uuid4().hex[:8]}"

    # Worker A holds lock; conn_manager flips degraded before __exit__
    lock_key = f"citylinc:lock:session:{sid}"
    with eng.session_lock(sid, timeout=1.0, lock_ttl_ms=1000) as lock:
        assert server.get(lock_key) == lock.token
        # Even if conn_manager degrades before exit, retained _acquired_client releases it
        eng.conn_manager.is_degraded = True
        eng.conn_manager.last_attempt_time = time.time()

    assert server.get(lock_key) is None

    # Now verify wrong token never deletes another owner's lock
    eng.conn_manager.is_degraded = False
    with eng.session_lock(sid, timeout=1.0, lock_ttl_ms=1000) as lock2:
        original_token = lock2.token
        # Simulate another worker owning the key in Redis
        server._store[lock_key] = ("worker_other_9999", time.monotonic() + 10.0)
    # Lock exit attempted LUA_RELEASE with original_token, which must NOT delete other owner's key
    assert server.get(lock_key) == "worker_other_9999"
    assert original_token != "worker_other_9999"


def test_7_lease_renewal_prevents_other_worker_acquiring_during_long_critical_section():
    server = _MockLuaRedisServer()
    worker_a = _make_worker_engine(server)
    worker_b = _make_worker_engine(server)
    sid = f"lock_renew_{uuid.uuid4().hex[:8]}"

    b_errors: List[Exception] = []
    b_entered = False

    with worker_a.session_lock(sid, timeout=1.0, lock_ttl_ms=90) as lock_a:
        assert lock_a.acquired_redis is True
        # Hold critical section well past initial 90ms TTL (~260ms)
        time.sleep(0.16)
        assert lock_a.has_valid_ownership() is True
        assert server.get(lock_a.lock_key) == lock_a.token

        def try_worker_b():
            nonlocal b_entered
            try:
                with worker_b.session_lock(sid, timeout=0.06, lock_ttl_ms=90):
                    b_entered = True
            except SessionLockAcquisitionError as exc:
                b_errors.append(exc)

        tb = threading.Thread(target=try_worker_b)
        tb.start()
        tb.join(timeout=2.0)

        assert lock_a.has_valid_ownership() is True
        assert any(op == "pexpire" for op, _, _ in server.eval_calls)
        renew_thread = lock_a._renew_thread

    assert b_entered is False
    assert len(b_errors) == 1
    assert server.get(f"citylinc:lock:session:{sid}") is None
    # Verify renewal thread stopped cleanly
    assert renew_thread is None or not renew_thread.is_alive()


def test_8_lease_renewal_failure_prevents_context_persistence_after_ownership_loss():
    server = _MockLuaRedisServer()
    worker = _make_worker_engine(server)
    sid = f"lock_lost_{uuid.uuid4().hex[:8]}"

    # Seed authoritative context in Redis first
    seed = SessionTransitContext(session_id=sid, origin="CBS", destination="Nimani", turn_count=1)
    worker.save_context(seed)

    # A. Using session_lock directly + save_context after renewal returns 0 (ownership lost)
    server.return_zero_on_renew = True
    with pytest.raises(SessionLockAcquisitionError):
        with worker.session_lock(sid, timeout=1.0, lock_ttl_ms=60) as lock:
            # Wait long enough for renewal thread (interval ~20ms) to fail
            deadline = time.monotonic() + 0.5
            while not lock.ownership_lost and time.monotonic() < deadline:
                time.sleep(0.01)
            assert lock.ownership_lost is True
            # Attempting to persist state after ownership loss must refuse!
            mutated = seed.model_copy(deep=True)
            mutated.turn_count = 99
            worker.save_context(mutated)

    stored_after = worker.get_context(sid)
    assert stored_after is not None and stored_after.turn_count == 1

    # B. Using process_turn when renewal raises ConnectionError mid-turn -> rollback & no Redis write
    server.return_zero_on_renew = False
    server.fail_next_eval_renew = True
    orig_internal = worker._process_turn_internal

    def slow_internal(s_id, text, language="mr-IN"):
        res = orig_internal(s_id, text, language=language)
        time.sleep(0.14)  # Exceed 20ms renewal interval while lock_ttl_ms=60
        return res

    with patch.object(worker, "session_lock", side_effect=lambda s, timeout=5.0: SessionDistributedLock(
        s, worker.conn_manager, worker._thread_locks.setdefault(s, threading.RLock()), timeout=timeout, lock_ttl_ms=60
    )):
        with patch.object(worker, "_process_turn_internal", side_effect=slow_internal):
            with pytest.raises(SessionLockAcquisitionError):
                worker.process_turn(sid, "नाशिक रोडला जायचं आहे", language="mr-IN")

    # Authoritative state in Redis and local heap must remain untouched at turn_count=1
    after_turn = worker.get_context(sid)
    assert after_turn is not None
    assert after_turn.turn_count == 1
    assert after_turn.origin == "CBS"


def test_9_and_10_degraded_mapping_fallback_and_language_lock_preserved():
    # RedisStateMapping in degraded mode still stores locally tagged local_unreplicated
    bad_mgr = RedisConnectionManager(redis_url="redis://127.0.0.1:9999/0", socket_timeout=0.2, socket_connect_timeout=0.2)
    mapping = RedisStateMapping(prefix="citylinc:test:", conn_manager=bad_mgr)
    ctx = SessionTransitContext(session_id="deg_map_1", origin="CBS")
    mapping["deg_map_1"] = ctx
    assert mapping["deg_map_1"].metadata.get("is_degraded") is True
    assert mapping["deg_map_1"].metadata.get("storage_mode") == "local_unreplicated"

    # Standalone ContextEngine preserves language lock & cross-caller isolation
    standalone = ContextEngine(redis_url="")
    standalone.get_or_create_context("iso_mr", language="mr-IN")
    r_choice = standalone.process_turn("iso_mr", "मराठी", language="mr-IN")
    assert r_choice["intent"] == "language_choice_mr"
    r_switch = standalone.process_turn("iso_mr", "speak in english", language="en-IN")
    assert r_switch["intent"] == "language_locked_notice"
    assert standalone.get_context("iso_mr").language == "mr-IN"


# ==============================================================================
# API RECOVERY TESTS (WebSocket Audio/Text, WebRTC, VoiceLink)
# ==============================================================================

def test_websocket_audio_and_text_recover_gracefully_on_lock_error():
    client = TestClient(app)
    with patch("backend.app.api.websocket_routes.stt_client.transcribe", new_callable=AsyncMock) as mock_stt, \
         patch("backend.app.api.websocket_routes.tts_client.synthesize", new_callable=AsyncMock) as mock_tts, \
         patch("backend.app.api.websocket_routes.llm_client.generate_response", new_callable=AsyncMock) as mock_llm, \
         patch("backend.app.api.websocket_routes.context_engine.process_turn", side_effect=SessionLockAcquisitionError("contended")):
        mock_stt.return_value = {"transcript": "सीबीएस बस कधी आहे", "language_code": "mr-IN"}
        mock_tts.return_value = {"audio_base64": "AQID", "format": "audio/mpeg"}
        mock_llm.return_value = "should not run"

        with client.websocket_connect("/ws/conversation") as ws:
            ws.send_json({"type": "text", "text": "हॅलो", "language": "mr-IN"})
            frames_text = []
            for _ in range(8):
                msg = ws.receive_json()
                frames_text.append(msg)
                if msg.get("type") == "status" and msg.get("status") == "listening":
                    break

            assert any(f.get("type") == "error" and f.get("code") == "SESSION_LOCK_UNAVAILABLE" for f in frames_text)
            assert frames_text[-1] == {"type": "status", "status": "listening"}

            # Connection MUST still be open to handle subsequent audio chunk gracefully
            fake_wav = b"RIFF" + b"\x00\x01\x00\x00" + b"WAVE" + b"\x00" * 300
            import base64
            ws.send_json({
                "type": "audio",
                "data": base64.b64encode(fake_wav).decode("ascii"),
                "format": "audio/wav",
                "duration_ms": 800,
                "language": "mr-IN",
            })
            frames_audio = []
            for _ in range(8):
                msg = ws.receive_json()
                frames_audio.append(msg)
                if msg.get("type") == "status" and msg.get("status") == "listening":
                    break

            assert any(f.get("type") == "error" and f.get("code") == "SESSION_LOCK_UNAVAILABLE" for f in frames_audio)
            assert frames_audio[-1] == {"type": "status", "status": "listening"}

        mock_llm.assert_not_called()
        mock_tts.assert_not_called()


@pytest.mark.asyncio
async def test_webrtc_query_recovers_gracefully_on_lock_error(monkeypatch):
    from types import SimpleNamespace

    sent_payloads: List[Dict[str, Any]] = []

    class _FakeDC:
        readyState = "open"
        label = "citylinc-events"

        def __init__(self) -> None:
            self._handlers: Dict[str, Any] = {}

        def on(self, event: str):
            def _dec(fn):
                self._handlers[event] = fn
                return fn
            return _dec

        def send(self, raw: str) -> None:
            sent_payloads.append(json.loads(raw))

    class _FakePC:
        def __init__(self, configuration=None):
            self._handlers: Dict[str, Any] = {}
            self.localDescription = SimpleNamespace(sdp="v=0\r\n", type="answer")
            self.iceGatheringState = "complete"
            self.connectionState = "connected"

        def on(self, event: str):
            def _dec(fn):
                self._handlers[event] = fn
                return fn
            return _dec

        def addTrack(self, track) -> None:
            return None

        async def setRemoteDescription(self, desc) -> None:
            return None

        async def createAnswer(self):
            return SimpleNamespace(sdp="v=0\r\n", type="answer")

        async def setLocalDescription(self, desc) -> None:
            return None

        async def close(self) -> None:
            return None

    created_pcs: List[_FakePC] = []

    def _pc_factory(configuration=None):
        pc = _FakePC(configuration)
        created_pcs.append(pc)
        return pc

    monkeypatch.setattr(webrtc_routes, "HAS_AIORTC", True)
    monkeypatch.setattr(webrtc_routes, "RTCConfiguration", lambda iceServers=None: SimpleNamespace(iceServers=iceServers))
    monkeypatch.setattr(webrtc_routes, "RTCIceServer", lambda urls=None: SimpleNamespace(urls=urls))
    monkeypatch.setattr(webrtc_routes, "RTCSessionDescription", lambda sdp, type: SimpleNamespace(sdp=sdp, type=type))
    monkeypatch.setattr(webrtc_routes, "RTCPeerConnection", _pc_factory)
    monkeypatch.setattr(webrtc_routes, "_check_ip_rate_limit", lambda ip: True)

    sid = f"webrtc_lock_{uuid.uuid4().hex[:8]}"
    fake_req = SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"))
    offer_req = webrtc_routes.WebRTCOfferRequest(sdp="v=0\r\n", type="offer", session_id=sid, language="mr-IN")

    try:
        with patch("backend.app.api.webrtc_routes.context_engine.process_turn", side_effect=SessionLockAcquisitionError("redis degraded")), \
             patch("backend.app.api.webrtc_routes.llm_client.generate_response", new_callable=AsyncMock) as mock_llm, \
             patch("backend.app.api.webrtc_routes.tts_client.synthesize", new_callable=AsyncMock) as mock_tts:
            await webrtc_routes.handle_webrtc_offer(offer_req, fake_req)
            dc = _FakeDC()
            created_pcs[0]._handlers["datachannel"](dc)
            sent_payloads.clear()

            meta = webrtc_routes._active_peer_connections[sid]
            await meta["process_query"]("सीबीएस बस")

            mock_llm.assert_not_called()
            mock_tts.assert_not_called()
    finally:
        await webrtc_routes._cleanup_webrtc_session(sid)

    assert any(
        p.get("type") == "error" and p.get("code") == "SESSION_LOCK_UNAVAILABLE"
        for p in sent_payloads
    )
    assert sent_payloads[-1] == {"type": "status", "status": "listening"}


def test_voicelink_utterance_handles_lock_error_with_degraded_prompt(monkeypatch, caplog):
    client = TestClient(app)
    call_sid = f"vl_lock_api_{uuid.uuid4().hex[:8]}"
    raw_phone = "+919876543299"
    raw_transcript_phone = "9876543299"
    played_texts: List[str] = []
    greeting_stream_complete = threading.Event()

    async def fake_play_tts(text: str, language_code: str = "mr-IN", **kwargs):
        played_texts.append(text)
        return {"audio_base64": ""}

    async def fake_stream_chunks(websocket, stream_sid, chunks, **kwargs):
        greeting_stream_complete.set()
        return None

    monkeypatch.setattr("backend.app.core.config.settings.ENVIRONMENT", "development")
    monkeypatch.setattr("backend.app.core.config.settings.WEBHOOK_AUTH_REQUIRED", False)

    import base64 as _b64
    import math
    import struct

    # Deterministic voiced 8kHz PCM with a continuous 180Hz fundamental,
    # harmonics, and a slow amplitude envelope. Three onset frames are held
    # back by VAD hysteresis, so send enough audio to exceed the existing
    # 160ms voiced-audio requirement after onset confirmation.
    speech_payloads = []
    for frame_index in range(16):
        frame = bytearray()
        for sample_index in range(160):
            absolute_sample = frame_index * 160 + sample_index
            envelope = 0.8 + 0.2 * math.sin(2 * math.pi * 3 * absolute_sample / 8000)
            sample = int(
                envelope * (
                    6500 * math.sin(2 * math.pi * 180 * absolute_sample / 8000)
                    + 2600 * math.sin(2 * math.pi * 360 * absolute_sample / 8000)
                    + 1000 * math.sin(2 * math.pi * 540 * absolute_sample / 8000)
                )
            )
            frame.extend(struct.pack("<h", sample))
        speech_payloads.append(_b64.b64encode(frame).decode("ascii"))
    silent_pcm = _b64.b64encode(b"\x00\x00" * 160).decode("ascii")

    with patch("backend.app.api.voicelink_routes.stt_client.transcribe", new_callable=AsyncMock) as mock_stt, \
         patch("backend.app.api.voicelink_routes.tts_client.synthesize", side_effect=fake_play_tts), \
         patch("backend.app.api.voicelink_routes.stream_telephony_chunks_with_jitter_buffer", side_effect=fake_stream_chunks), \
         patch("backend.app.api.voicelink_routes.context_engine.process_turn", side_effect=SessionLockAcquisitionError("contended")) as mock_process_turn:
        mock_stt.return_value = {
            "transcript": f"सीबीएस बस, माझा नंबर {raw_transcript_phone}",
            "language_code": "mr-IN",
        }

        with client.websocket_connect(f"/api/telephony/exotel/stream?call_sid={call_sid}") as ws:
            ws.send_json({"event": "connected"})
            ws.send_json({
                "event": "start",
                "stream_sid": "strm_lock_1",
                "start": {
                    "stream_sid": "strm_lock_1",
                    "call_sid": call_sid,
                    "from": "+919876543299",
                    "media_format": {"encoding": "audio/x-raw", "sample_rate": 8000},
                },
            })
            # Wait for greeting audio to flush so bot_is_speaking is False before
            # feeding a caller utterance; this avoids a race with barge-in gating.
            assert greeting_stream_complete.wait(timeout=2.0)
            time.sleep(0.05)

            # Feed voiced frames (speech onset) + silence frames (EOS).
            for speech_pcm in speech_payloads:
                ws.send_json({"event": "media", "stream_sid": "strm_lock_1", "media": {"payload": speech_pcm}})
            for _ in range(25):
                ws.send_json({"event": "media", "stream_sid": "strm_lock_1", "media": {"payload": silent_pcm}})

            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                if any(DEGRADED_TECHNICAL_ERROR_PROMPTS["mr-IN"] in t for t in played_texts):
                    break
                time.sleep(0.05)

            ws.send_json({"event": "stop", "stream_sid": "strm_lock_1"})

    mock_stt.assert_awaited_once()
    mock_process_turn.assert_called_once()
    assert any(DEGRADED_TECHNICAL_ERROR_PROMPTS["mr-IN"] in t for t in played_texts)
    assert raw_phone not in caplog.text
    assert raw_transcript_phone not in caplog.text


# ==============================================================================
# ISSUE A — EARLY REDIS OUTAGE BEFORE FIRST RENEWAL TICK & ATOMIC COMMIT TESTS
# ==============================================================================

def test_issue_a1_early_redis_failure_before_first_renewal_fails_closed_and_rolls_back():
    """
    Reproduces early Redis outage immediately after lock acquisition (lock_ttl_ms=5000,
    renewal interval ~1667ms) BEFORE the first renewal tick fires.
    Verifies process_turn() fails closed, restores local snapshot, and leaves Redis unchanged.
    """
    server = _MockLuaRedisServer()
    worker = _make_worker_engine(server)
    verifier = _make_worker_engine(server)
    sid = f"early_outage_{uuid.uuid4().hex[:8]}"

    seed = SessionTransitContext(session_id=sid, origin="CBS", destination="Nimani", turn_count=1, version=1)
    worker.save_context(seed)
    server.eval_calls.clear()

    orig_internal = worker._process_turn_internal

    def fail_before_renewal_tick(s_id, text, language="mr-IN"):
        res = orig_internal(s_id, text, language=language)
        # No renewal tick has run yet (5000ms TTL -> ~1667ms interval); simulate immediate outage
        server.fail_commit_exc = ConnectionError("Redis outage immediately after lock acquisition")
        return res

    with patch.object(worker, "_process_turn_internal", side_effect=fail_before_renewal_tick):
        with pytest.raises(SessionLockAcquisitionError):
            worker.process_turn(sid, "नाशिक रोडला जायचं आहे", language="mr-IN")

    # Zero renewal evals happened before fail-closed abort
    assert not any(op == "pexpire" for op, _, _ in server.eval_calls)

    # Local heap rolled back cleanly; never mutated to degraded/local_unreplicated or new destination
    local_after = worker.sessions._local.get(sid)
    assert local_after is not None
    assert local_after.origin == "CBS"
    assert local_after.destination == "Nimani"
    assert local_after.turn_count == 1
    assert local_after.metadata.get("storage_mode") != "local_unreplicated"

    # Authoritative Redis session data remains completely unchanged
    server.fail_commit_exc = None
    persisted = verifier.get_context(sid)
    assert persisted is not None
    assert persisted.origin == "CBS"
    assert persisted.destination == "Nimani"
    assert persisted.turn_count == 1


def test_issue_a2_stolen_lock_before_first_renewal_aborts_atomic_lua_commit():
    """
    Simulates another worker taking over the Redis lock key right before the atomic Lua commit
    (before any renewal tick runs): Lua commit must return 0 and abort without updating Redis or _local.
    """
    server = _MockLuaRedisServer()
    worker = _make_worker_engine(server)
    verifier = _make_worker_engine(server)
    sid = f"stolen_pre_renew_{uuid.uuid4().hex[:8]}"

    worker.save_context(SessionTransitContext(session_id=sid, origin="CBS", turn_count=1, version=1))

    def steal_lock_before_commit(keys, args):
        # Replace lock owner token in Redis atomically right as commit executes
        with server._mu:
            server._store[keys[0]] = ("worker_thief_token", time.monotonic() + 10.0)

    orig_internal = worker._process_turn_internal

    def arm_steal_after_nlu(s_id, text, language="mr-IN"):
        res = orig_internal(s_id, text, language=language)
        server.before_commit_hook = steal_lock_before_commit
        return res

    with patch.object(worker, "_process_turn_internal", side_effect=arm_steal_after_nlu):
        with pytest.raises(SessionLockAcquisitionError):
            worker.process_turn(sid, "द्वारका ला जायचं आहे", language="mr-IN")

    assert worker.sessions._local[sid].origin == "CBS"
    assert worker.sessions._local[sid].destination is None
    assert worker.sessions._local[sid].turn_count == 1

    persisted = verifier.get_context(sid)
    assert persisted is not None
    assert persisted.origin == "CBS"
    assert persisted.destination is None
    assert persisted.turn_count == 1


def test_issue_a3_redis_write_failure_under_active_lock_never_commits_local_only():
    """
    Direct save_context / RedisStateMapping.__setitem__ inside an active configured-Redis lock
    must NEVER silently commit to _local if Redis write raises ConnectionError.
    """
    server = _MockLuaRedisServer()
    worker = _make_worker_engine(server)
    sid = f"no_local_fallback_{uuid.uuid4().hex[:8]}"

    initial = SessionTransitContext(session_id=sid, origin="CBS", turn_count=1)
    worker.save_context(initial)

    with pytest.raises(SessionLockAcquisitionError):
        with worker.session_lock(sid, timeout=1.0, lock_ttl_ms=5000):
            server.fail_commit_exc = ConnectionError("Write path disconnected")
            updated = initial.model_copy(deep=True)
            updated.destination = "Dwarka"
            updated.turn_count = 2
            worker.save_context(updated)

    # _local MUST still hold original initial state and MUST NOT have storage_mode=local_unreplicated
    local_ctx = worker.sessions._local[sid]
    assert local_ctx.destination is None
    assert local_ctx.turn_count == 1
    assert local_ctx.metadata.get("storage_mode") == "cluster_replicated"


def test_issue_a4_normal_atomic_commit_and_standalone_and_degraded_outside_lock_preserved():
    """
    Confirms:
    - Normal configured-Redis locked turn uses atomic commit and persists cluster_replicated.
    - Standalone (redis_url="") works under session_lock without Redis.
    - RedisStateMapping degraded fallback outside active lock still tags local_unreplicated.
    """
    server = _MockLuaRedisServer()
    worker = _make_worker_engine(server)
    reader = _make_worker_engine(server)
    sid = f"normal_commit_{uuid.uuid4().hex[:8]}"

    res = worker.process_turn(sid, "मला सीबीएस ते नाशिक रोडला जायचं आहे", language="mr-IN")
    assert res["handled_deterministically"] is True
    assert any(op == "commit_with_lock" for op, _, _ in server.eval_calls)

    stored = reader.get_context(sid)
    assert stored is not None
    assert stored.origin_display and "CBS" in stored.origin_display
    assert stored.metadata.get("storage_mode") == "cluster_replicated"
    assert stored.metadata.get("is_degraded") is False

    # Standalone without Redis still works
    standalone = ContextEngine(redis_url="")
    standalone_res = standalone.process_turn(f"std_{uuid.uuid4().hex[:6]}", "मराठी", language="mr-IN")
    assert standalone_res["intent"] == "language_choice_mr"

    # Outside active lock: degraded RedisStateMapping fallback preserved
    bad_mgr = RedisConnectionManager(redis_url="")
    bad_mgr.is_configured = True
    bad_mgr.is_available = False
    bad_mgr.is_degraded = True
    mapping = RedisStateMapping(prefix="citylinc:test:", conn_manager=bad_mgr)
    ctx_deg = SessionTransitContext(session_id="deg_outside", origin="Nimani")
    mapping["deg_outside"] = ctx_deg
    assert mapping["deg_outside"].metadata.get("is_degraded") is True
    assert mapping["deg_outside"].metadata.get("storage_mode") == "local_unreplicated"


# ==============================================================================
# ISSUE B — CONCURRENT POLICY METADATA UPDATE & NON-LOCKED GEMINI EXECUTION TESTS
# ==============================================================================

@pytest.mark.asyncio
async def test_issue_b_policy_metadata_update_preserves_concurrent_session_mutation(monkeypatch):
    """
    Deterministic concurrency test using threading.Event barriers:
    Worker A runs response_orchestrator.orchestrate() matching a Tier-1 policy template.
    While Worker A is paused just before metadata persistence (or holding stale local cache),
    Worker B commits a concurrent journey mutation (origin='CBS', destination='Nimani', turn_count=2)
    via Redis. Worker A's update_policy_metadata() must acquire session_lock, re-read the latest
    context, merge ONLY policy metadata, and preserve all of Worker B's session changes.
    Also verifies Tier-3 Gemini execution NEVER holds session_lock.
    """
    from backend.app.services import response_orchestrator as ro_mod
    from backend.app.services.hybrid_policy_engine import PolicyMatchResult

    server = _MockLuaRedisServer()
    worker_a = _make_worker_engine(server)
    worker_b = _make_worker_engine(server)
    sid = f"issue_b_{uuid.uuid4().hex[:8]}"

    # Seed initial state visible to both workers
    seed = SessionTransitContext(session_id=sid, language="mr-IN", origin=None, destination=None, turn_count=1, version=1)
    worker_a.save_context(seed)
    assert worker_b.get_context(sid) is not None

    monkeypatch.setattr("backend.app.services.conversation_context.context_engine", worker_a)

    # Synchronize deterministically: match runs first (reads stale active_cat=None), then Worker B commits before update_policy_metadata
    matched_event = threading.Event()
    b_committed_event = threading.Event()
    orig_match = ro_mod.hybrid_policy_engine.match

    def synchronized_match(query, **kwargs):
        # Simulate deterministic Tier-1 policy hit
        res = PolicyMatchResult(
            matched=True,
            policy_id="pass_001",
            intent="pass_info",
            category="pass_issuance",
            confidence=0.95,
            retrieval_score=0.95,
            answer_text="सिटीलिंक बस पास सीबीएस कार्यालयात मिळतो.",
            context_snippet=None,
            handled_deterministically=True,
        )
        matched_event.set()
        assert b_committed_event.wait(timeout=3.0)
        return res

    def run_worker_b():
        assert matched_event.wait(timeout=3.0)
        with worker_b.session_lock(sid, timeout=2.0):
            ctx_b = worker_b.get_context(sid)
            assert ctx_b is not None
            ctx_b.origin = "CBS"
            ctx_b.destination = "Nimani"
            ctx_b.turn_count = 2
            worker_b.save_context(ctx_b)
        b_committed_event.set()

    tb = threading.Thread(target=run_worker_b)
    tb.start()
    try:
        with patch.object(ro_mod.hybrid_policy_engine, "match", side_effect=synchronized_match):
            orch_res = await ro_mod.response_orchestrator.orchestrate(
                user_query="बस पास कसा काढायचा?",
                session_id=sid,
                language="mr-IN",
            )
    finally:
        tb.join(timeout=3.0)

    assert orch_res.handled_deterministically is True
    assert orch_res.policy_id == "pass_001"

    # Both Worker B's journey mutation AND Worker A's policy metadata must coexist in Redis!
    final_ctx = worker_b.get_context(sid)
    assert final_ctx is not None
    assert final_ctx.origin == "CBS"
    assert final_ctx.destination == "Nimani"
    assert final_ctx.turn_count == 2
    assert final_ctx.active_policy_category == "pass_issuance"
    assert final_ctx.active_domain_entities == ["pass_issuance", "pass_info"]

    # Also prove Tier-3 Gemini invocation never holds session_lock during LLM I/O
    lock_free_during_gemini = False

    async def verify_no_lock_gemini(**kwargs):
        nonlocal lock_free_during_gemini
        with worker_b.session_lock(sid, timeout=0.1) as lk:
            lock_free_during_gemini = lk.acquired_redis
        return "Gemini response"

    with patch.object(
        ro_mod.hybrid_policy_engine,
        "match",
        return_value=PolicyMatchResult(
            matched=False,
            policy_id=None,
            intent=None,
            category=None,
            confidence=0.0,
            retrieval_score=0.0,
            answer_text=None,
            context_snippet=None,
            handled_deterministically=False,
        ),
    ), \
         patch.object(ro_mod.knowledge_service, "answer_query_locally", return_value=None), \
         patch.object(ro_mod.response_orchestrator.gemini_client, "generate_response", side_effect=verify_no_lock_gemini):
        tier3_res = await ro_mod.response_orchestrator.orchestrate(
            user_query="सिटीलिंक बद्दल माहिती द्या",
            session_id=sid,
            language="mr-IN",
            conversation_history=[{"role": "user", "content": "hi"}],
        )

    assert tier3_res.response_source == "gemini_llm"
    assert lock_free_during_gemini is True
