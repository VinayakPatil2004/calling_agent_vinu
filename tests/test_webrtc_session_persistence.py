"""
Phase 3 regression suite: WebRTC session persistence, concurrency serialization,
barge-in/reset state integrity, fail-closed SessionStoreUnavailableError handling,
disconnect cleanup, and multi-worker JSON handoff.
"""
from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import backend.app.api.webrtc_routes as webrtc_routes
from backend.app.services.session_store import SessionConflictError, SessionStoreUnavailableError, UnifiedSession


class FakePersistentSessionStore:
    """
    In-memory session store that round-trips UnifiedSession through JSON on every
    get/save so unpersisted in-memory mutations are immediately exposed.
    """

    def __init__(self):
        self.records: dict[str, str] = {}
        self.save_calls: list[dict] = []
        self.get_calls: list[str] = []
        self.fail_get: bool = False
        self.fail_save: bool = False
        self.fail_save_on_call: int | None = None
        self.secret_error_message = (
            "redis://:supersecret_redis_pwd@10.0.0.99:6379/0 ConnectionError: Traceback frame"
        )

    def get(self, session_id: str) -> UnifiedSession | None:
        self.get_calls.append(session_id)
        if self.fail_get:
            raise SessionStoreUnavailableError(self.secret_error_message)
        raw = self.records.get(session_id)
        if raw is None:
            return None
        return UnifiedSession.from_dict(json.loads(raw))

    def save(self, session: UnifiedSession) -> None:
        call_num = len(self.save_calls) + 1
        self.save_calls.append({"call": call_num, "session_id": session.session_id, "turn": session.current_turn_id})
        if self.fail_save or (self.fail_save_on_call is not None and call_num == self.fail_save_on_call):
            raise SessionStoreUnavailableError(self.secret_error_message)
        committed_ver = int(getattr(session, "state_version", 0) or 0) + 1
        committed_gen = str(getattr(session, "generation_id", "") or "")
        payload = session.to_dict()
        payload["state_version"] = committed_ver
        payload["generation_id"] = committed_gen
        self.records[session.session_id] = json.dumps(payload)
        session.state_version = committed_ver

    def save_cas(
        self,
        session: UnifiedSession,
        expected_version: int,
        expected_generation: str | None = None,
    ) -> int:
        exp_ver = int(expected_version)
        exp_gen = str(expected_generation if expected_generation is not None else getattr(session, "generation_id", "") or "")
        raw = self.records.get(session.session_id)
        if raw is None:
            if not (exp_ver == 0 and exp_gen != ""):
                raise SessionConflictError("missing session")
        else:
            existing = json.loads(raw)
            curr_ver = int(existing.get("state_version", 0) or 0)
            curr_gen = str(existing.get("generation_id") or "")
            if exp_ver == 0 and exp_gen != "":
                raise SessionConflictError("already exists")
            if curr_ver != exp_ver or curr_gen != exp_gen:
                raise SessionConflictError("version or generation mismatch")
        session.state_version = exp_ver
        if exp_gen:
            session.generation_id = exp_gen
        self.save(session)
        return int(session.state_version)

    def delete(self, session_id: str) -> None:
        self.records.pop(session_id, None)


class FakeDataChannel:
    """Minimal RTCDataChannel double recording emitted JSON payloads and firing callbacks."""

    def __init__(self, label: str = "chat"):
        self.label = label
        self.readyState = "open"
        self.sent_raw: list[str] = []
        self.handlers: dict[str, list] = {}

    def on(self, event: str):
        def decorator(fn):
            self.handlers.setdefault(event, []).append(fn)
            return fn
        return decorator

    def emit(self, event: str, *args):
        for fn in self.handlers.get(event, []):
            fn(*args)

    def send(self, payload: str) -> None:
        self.sent_raw.append(payload)

    @property
    def sent_messages(self) -> list[dict]:
        return [json.loads(item) for item in self.sent_raw]


class FakeInboundAudioTrack:
    """Minimal inbound audio MediaStreamTrack stub."""

    kind = "audio"


class FakePeerConnection:
    """Fast local RTCPeerConnection stub avoiding UDP/ICE socket delays."""

    instances: list["FakePeerConnection"] = []

    def __init__(self, configuration=None):
        self.configuration = configuration
        self.connectionState = "new"
        self.iceGatheringState = "complete"
        self.localDescription = SimpleNamespace(
            sdp="v=0\r\no=- 0 0 IN IP4 127.0.0.1\r\ns=-\r\nt=0 0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\n",
            type="answer",
        )
        self.remote_description = None
        self.added_tracks: list = []
        self.handlers: dict[str, list] = {}
        self.closed = False
        FakePeerConnection.instances.append(self)

    def on(self, event: str):
        def decorator(fn):
            self.handlers.setdefault(event, []).append(fn)
            return fn
        return decorator

    def emit(self, event: str, *args):
        results = []
        for fn in self.handlers.get(event, []):
            results.append(fn(*args))
        return results

    def addTrack(self, track) -> None:
        self.added_tracks.append(track)

    async def setRemoteDescription(self, offer) -> None:
        self.remote_description = offer

    async def createAnswer(self):
        return self.localDescription

    async def setLocalDescription(self, answer) -> None:
        self.localDescription = answer

    async def close(self) -> None:
        self.closed = True
        self.connectionState = "closed"


class FakeOutboundAudioTrack:
    """Minimal CityLincAudioTrack double supporting flush and enqueue tracking."""

    def __init__(self, sample_rate: int = 48000):
        self.sample_rate = sample_rate
        self.is_playing = False
        self.grace_period_active = False
        self.flush_discard_count = 0
        self.flush_calls = 0
        self.closed = False
        self.enqueued: list[tuple[bytes, str | None]] = []
        self.active_utterance_id: str | None = None
        self.queued_duration_seconds = 0.0

    def in_grace_period(self, seconds: float = 1.2) -> bool:
        return self.grace_period_active

    def flush(self, force: bool = False) -> int:
        self.flush_calls += 1
        self.active_utterance_id = None
        return self.flush_discard_count

    async def enqueue_audio_bytes(self, audio_bytes: bytes, utterance_id: str | None = None) -> None:
        self.enqueued.append((audio_bytes, utterance_id))
        self.active_utterance_id = utterance_id

    def is_queue_empty(self) -> bool:
        return True

    def close(self) -> None:
        self.closed = True


class FakeInboundReceiver:
    """Minimal InboundAudioReceiver double capturing VAD callbacks without background tasks."""

    def __init__(self, track, on_speech_started, on_utterance_complete, **kwargs):
        self.track = track
        self.on_speech_started = on_speech_started
        self.on_utterance_complete = on_utterance_complete
        self.started = False
        self.stopped = False

    def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True


@pytest.fixture
def webrtc_harness(monkeypatch):
    """Provides an isolated FastAPI WebRTC test app with patched external services."""
    FakePeerConnection.instances.clear()
    webrtc_routes._active_peer_connections.clear()
    webrtc_routes._daily_ip_sessions.clear()

    store = FakePersistentSessionStore()
    recorded_calls: list[dict] = []
    live_turns: list[dict] = []

    fake_context_engine = MagicMock()
    fake_context_engine.process_turn.return_value = {
        "handled_deterministically": True,
        "intent": "route_info",
        "chat_text": "बस क्रमांक १०१ पंचवटीहून निघते.",
        "speech_text": "बस क्रमांक १०१ पंचवटीहून निघते.",
        "map_action": None,
    }
    fake_context_engine.get_context.return_value = None
    fake_context_engine.clear_context.return_value = None

    fake_stt = SimpleNamespace(
        transcribe=AsyncMock(return_value={"transcript": "बस १०१ कुठे जाते?", "language_code": "mr-IN"})
    )
    fake_tts = SimpleNamespace(
        synthesize=AsyncMock(return_value={"audio_bytes": b"FAKEAudioBytes", "cached": False, "format": "audio/mp3"})
    )
    fake_llm = SimpleNamespace(
        generate_response=AsyncMock(return_value="बस क्रमांक १०१ पंचवटीवरून सुटते.")
    )
    fake_live_inspector = SimpleNamespace(save_turn=lambda **kwargs: live_turns.append(kwargs))
    fake_call_storage = SimpleNamespace(record_call=lambda **kwargs: recorded_calls.append(kwargs))

    monkeypatch.setattr(webrtc_routes, "HAS_AIORTC", True)
    monkeypatch.setattr(webrtc_routes, "RTCPeerConnection", FakePeerConnection)
    monkeypatch.setattr(webrtc_routes, "RTCSessionDescription", lambda sdp, type: SimpleNamespace(sdp=sdp, type=type))
    monkeypatch.setattr(webrtc_routes, "RTCConfiguration", lambda iceServers=None: SimpleNamespace(iceServers=iceServers))
    monkeypatch.setattr(webrtc_routes, "RTCIceServer", lambda urls=None: SimpleNamespace(urls=urls))
    monkeypatch.setattr(webrtc_routes, "CityLincAudioTrack", FakeOutboundAudioTrack)
    monkeypatch.setattr(webrtc_routes, "InboundAudioReceiver", FakeInboundReceiver)
    monkeypatch.setattr(webrtc_routes, "session_store", store)
    monkeypatch.setattr(webrtc_routes, "context_engine", fake_context_engine)
    monkeypatch.setattr(webrtc_routes, "stt_client", fake_stt)
    monkeypatch.setattr(webrtc_routes, "tts_client", fake_tts)
    monkeypatch.setattr(webrtc_routes, "llm_client", fake_llm)
    monkeypatch.setattr(webrtc_routes, "live_inspector", fake_live_inspector)
    monkeypatch.setattr(webrtc_routes, "call_storage", fake_call_storage)
    monkeypatch.setattr(webrtc_routes, "maybe_create_voice_complaint", lambda **kwargs: None)
    monkeypatch.setattr(
        webrtc_routes,
        "apply_voice_complaint_result",
        lambda resp, spoken, cmp_res, lang, fmt: (resp, spoken),
    )

    test_app = FastAPI()
    test_app.include_router(webrtc_routes.router)
    client = TestClient(test_app)

    yield {
        "client": client,
        "store": store,
        "context_engine": fake_context_engine,
        "stt": fake_stt,
        "tts": fake_tts,
        "llm": fake_llm,
        "recorded_calls": recorded_calls,
        "live_turns": live_turns,
    }

    for sid in list(webrtc_routes._active_peer_connections.keys()):
        client.post(f"/api/webrtc/close/{sid}")
    webrtc_routes._active_peer_connections.clear()


def _create_offer_session(client: TestClient, session_id: str | None = None, language: str = "mr-IN") -> tuple[str, dict, FakeDataChannel]:
    """Triggers /offer and binds a FakeDataChannel + FakeInboundAudioTrack on the session."""
    payload = {"sdp": "v=0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\n", "type": "offer", "language": language}
    if session_id is not None:
        payload["session_id"] = session_id

    resp = client.post("/api/webrtc/offer", json=payload)
    assert resp.status_code == 200
    sid = resp.json()["session_id"]
    meta = webrtc_routes._active_peer_connections[sid]
    dc = FakeDataChannel()
    meta["pc"].emit("datachannel", dc)
    dc.emit("open")
    meta["pc"].emit("track", FakeInboundAudioTrack())
    return sid, meta, dc


def test_offer_creates_and_persists_new_session(webrtc_harness):
    sid, meta, _ = _create_offer_session(webrtc_harness["client"], session_id="webrtc-new-1", language="hi-IN")
    persisted = webrtc_harness["store"].get(sid)
    assert persisted is not None
    assert persisted.session_id == "webrtc-new-1"
    assert persisted.current_language == "hi-IN"
    assert persisted.requested_language == "hi-IN"


def test_offer_reconnect_persists_updated_requested_language_and_cleans_prior_pc(webrtc_harness):
    store = webrtc_harness["store"]
    existing = UnifiedSession(session_id="webrtc-reconn-1", default_language="mr-IN", client_ip="127.0.0.1")
    existing.requested_language = "mr-IN"
    existing.add_user_message("आधीचा प्रश्न")
    existing.add_assistant_message("आधीचे उत्तर", 1)
    store.save(existing)

    sid, first_meta, _ = _create_offer_session(webrtc_harness["client"], session_id="webrtc-reconn-1", language="mr-IN")
    first_pc = first_meta["pc"]

    # Reconnect same session_id with updated requested_language
    sid2, second_meta, _ = _create_offer_session(webrtc_harness["client"], session_id="webrtc-reconn-1", language="auto")
    assert sid2 == sid
    assert first_pc.closed is True
    assert second_meta["pc"] is not first_pc

    reloaded = store.get(sid)
    assert reloaded is not None
    assert reloaded.requested_language == "auto"
    assert len(reloaded.history) == 2


def test_offer_returns_503_when_session_store_unavailable(webrtc_harness):
    webrtc_harness["store"].fail_save = True
    resp = webrtc_harness["client"].post(
        "/api/webrtc/offer",
        json={"sdp": "v=0", "type": "offer", "session_id": "webrtc-fail-503", "language": "mr-IN"},
    )
    assert resp.status_code == 503
    body = resp.text
    assert "supersecret_redis_pwd" not in body
    assert "10.0.0.99" not in body
    assert "Traceback" not in body
    assert "webrtc-fail-503" not in webrtc_routes._active_peer_connections


@pytest.mark.asyncio
async def test_user_and_assistant_messages_persisted_in_order(webrtc_harness):
    store = webrtc_harness["store"]
    save_snapshots: list[list[str]] = []
    orig_save = store.save

    def spy_save(sess: UnifiedSession):
        orig_save(sess)
        save_snapshots.append([f"{m['role']}:{m['content']}" for m in sess.history])

    store.save = spy_save

    sid, meta, dc = _create_offer_session(webrtc_harness["client"], session_id="turn-order-1")
    await meta["process_query"]("बस १०१ कुठे जाते?")

    persisted = store.get(sid)
    assert persisted is not None
    assert [m["role"] for m in persisted.history] == ["user", "assistant"]
    assert persisted.history[0]["content"] == "बस १०१ कुठे जाते?"
    assert persisted.history[1]["content"] == "बस क्रमांक १०१ पंचवटीहून निघते."
    assert persisted.current_turn_id == 1

    # Snapshot after /offer had 0 msgs, after user persist had 1 msg, after assistant persist had 2 msgs
    assert len(save_snapshots) >= 3
    assert save_snapshots[1] == ["user:बस १०१ कुठे जाते?"]
    assert save_snapshots[2] == ["user:बस १०१ कुठे जाते?", "assistant:बस क्रमांक १०१ पंचवटीहून निघते."]

    transcripts = [m for m in dc.sent_messages if m.get("type") == "transcript"]
    assert [m["role"] for m in transcripts] == ["user", "assistant"]


@pytest.mark.asyncio
async def test_ambient_noise_never_persisted(webrtc_harness):
    store = webrtc_harness["store"]
    webrtc_harness["context_engine"].process_turn.return_value = {
        "handled_deterministically": True,
        "intent": "ambient_noise",
        "ignore_playback": True,
        "text": "",
    }

    sid, meta, dc = _create_offer_session(webrtc_harness["client"], session_id="ambient-1")
    saves_before = len(store.save_calls)

    await meta["process_query"]("हॅलो आवाज")

    assert len(store.save_calls) == saves_before
    persisted = store.get(sid)
    assert persisted.history == []
    assert persisted.current_turn_id == 0
    assert not any(m.get("type") == "transcript" for m in dc.sent_messages)
    assert dc.sent_messages[-1] == {"type": "status", "status": "listening"}


@pytest.mark.asyncio
async def test_interrupted_turn_skips_assistant_persistence_and_delivery(webrtc_harness):
    store = webrtc_harness["store"]
    webrtc_harness["context_engine"].process_turn.return_value = {
        "handled_deterministically": False,
        "intent": "general",
        "chat_text": "",
        "speech_text": "",
    }

    llm_started = asyncio.Event()
    allow_llm_finish = asyncio.Event()

    async def slow_llm(**kwargs):
        llm_started.set()
        await allow_llm_finish.wait()
        return "उशिरा आलेले उत्तर"

    webrtc_harness["llm"].generate_response = slow_llm

    sid, meta, dc = _create_offer_session(webrtc_harness["client"], session_id="barge-in-1")
    turn_task = asyncio.create_task(meta["process_query"]("पंचवटी बस टाइमिंग"))
    await asyncio.wait_for(llm_started.wait(), timeout=2.0)

    # Client sends interrupt via DataChannel while LLM is still generating
    dc.emit("message", json.dumps({"type": "interrupt"}))
    await asyncio.sleep(0.05)

    allow_llm_finish.set()
    await turn_task

    persisted = store.get(sid)
    assert persisted.is_interrupted is True
    assert persisted.current_turn_id == 2
    assert len(persisted.history) == 1
    assert persisted.history[0]["role"] == "user"
    assert webrtc_harness["tts"].synthesize.call_count == 0
    assert not any(m.get("type") == "transcript" and m.get("role") == "assistant" for m in dc.sent_messages)


@pytest.mark.asyncio
async def test_datachannel_interrupt_and_user_speaking_persist_state(webrtc_harness):
    store = webrtc_harness["store"]
    sid, meta, dc = _create_offer_session(webrtc_harness["client"], session_id="dc-int-1")

    for msg_type in ("interrupt", "user_speaking"):
        dc.emit("message", json.dumps({"type": msg_type}))
        await asyncio.sleep(0.05)
        persisted = store.get(sid)
        assert persisted.is_interrupted is True
        assert meta["outbound_track"].flush_calls >= 1

    persisted = store.get(sid)
    assert persisted.current_turn_id == 2
    interrupted_events = [m for m in dc.sent_messages if m.get("type") == "interrupted"]
    assert len(interrupted_events) == 2


@pytest.mark.asyncio
async def test_vad_on_speech_started_persists_interrupt_when_audio_discarded(webrtc_harness):
    store = webrtc_harness["store"]
    sid, meta, dc = _create_offer_session(webrtc_harness["client"], session_id="vad-int-1")

    # Respects playback grace period
    meta["outbound_track"].is_playing = True
    meta["outbound_track"].grace_period_active = True
    meta["outbound_track"].flush_discard_count = 5
    await meta["inbound_receiver"].on_speech_started()
    assert store.get(sid).is_interrupted is False

    # Outside grace period with queued audio discarded -> interrupts and persists
    meta["outbound_track"].grace_period_active = False
    await meta["inbound_receiver"].on_speech_started()
    persisted = store.get(sid)
    assert persisted.is_interrupted is True
    assert persisted.current_turn_id == 1
    assert any(m.get("type") == "interrupted" for m in dc.sent_messages)


@pytest.mark.asyncio
async def test_datachannel_reset_persists_reset_and_clears_context(webrtc_harness):
    store = webrtc_harness["store"]
    sid, meta, dc = _create_offer_session(webrtc_harness["client"], session_id="reset-1")
    await meta["process_query"]("पहिला प्रश्न")
    assert len(store.get(sid).history) == 2

    # Force interrupted state to ensure session.reset() clears all counters
    dc.emit("message", json.dumps({"type": "interrupt"}))
    await asyncio.sleep(0.05)
    assert store.get(sid).is_interrupted is True

    dc.emit("message", json.dumps({"type": "reset"}))
    await asyncio.sleep(0.05)

    persisted = store.get(sid)
    assert persisted.history == []
    assert persisted.current_turn_id == 0
    assert persisted.is_interrupted is False
    assert persisted.consecutive_empty_count == 0
    webrtc_harness["context_engine"].clear_context.assert_called_with(sid)
    assert any(m.get("status") == "idle" and "reset" in m.get("message", "").lower() for m in dc.sent_messages)


@pytest.mark.asyncio
async def test_stt_language_switch_persists_current_language(webrtc_harness):
    store = webrtc_harness["store"]
    webrtc_harness["stt"].transcribe = AsyncMock(
        return_value={"transcript": "Where does bus 101 go?", "language_code": "en-IN"}
    )

    sid, meta, dc = _create_offer_session(webrtc_harness["client"], session_id="lang-switch-1", language="mr-IN")
    assert store.get(sid).current_language == "mr-IN"

    await meta["inbound_receiver"].on_utterance_complete(b"\x01\x02" * 500)

    persisted = store.get(sid)
    assert persisted.current_language == "en-IN"
    assert any(m.get("type") == "language_switched" and m.get("language") == "en-IN" for m in dc.sent_messages)


@pytest.mark.asyncio
async def test_user_persist_failure_aborts_before_llm_tts_and_emits_safe_error(webrtc_harness):
    store = webrtc_harness["store"]
    webrtc_harness["context_engine"].process_turn.return_value = {
        "handled_deterministically": False,
        "intent": "general",
        "chat_text": "",
        "speech_text": "",
    }
    sid, meta, dc = _create_offer_session(webrtc_harness["client"], session_id="fail-user-1")

    store.fail_save = True
    await meta["process_query"]("बस स्टॉप कुठे आहे?")

    assert webrtc_harness["llm"].generate_response.call_count == 0
    assert webrtc_harness["tts"].synthesize.call_count == 0
    assert not any(m.get("type") == "transcript" for m in dc.sent_messages)

    errors = [m for m in dc.sent_messages if m.get("type") == "error"]
    assert len(errors) == 1
    assert errors[0]["code"] == "SESSION_STORE_UNAVAILABLE"
    raw_errors = json.dumps(errors[0])
    assert "supersecret_redis_pwd" not in raw_errors
    assert "10.0.0.99" not in raw_errors
    assert "Traceback" not in raw_errors
    assert dc.sent_messages[-1] == {"type": "status", "status": "listening"}


@pytest.mark.asyncio
async def test_assistant_persist_failure_prevents_transcript_tts_and_recovers_ui(webrtc_harness):
    store = webrtc_harness["store"]
    sid, meta, dc = _create_offer_session(webrtc_harness["client"], session_id="fail-asst-1")
    # Save 1 = /offer, Save 2 = user message, Save 3 = assistant message -> fail Save 3
    store.fail_save_on_call = 3

    await meta["process_query"]("नाशिकरोड बस कधी आहे?")

    assert webrtc_harness["tts"].synthesize.call_count == 0
    assert webrtc_harness["live_turns"] == []
    assert not any(m.get("type") == "transcript" and m.get("role") == "assistant" for m in dc.sent_messages)

    errors = [m for m in dc.sent_messages if m.get("type") == "error"]
    assert len(errors) == 1
    assert errors[0] == {
        "type": "error",
        "code": "SESSION_STORE_UNAVAILABLE",
        "message": "Session temporarily unavailable",
    }
    assert dc.sent_messages[-1] == {"type": "status", "status": "listening"}


@pytest.mark.asyncio
async def test_datachannel_send_failure_during_error_emission_never_crashes(webrtc_harness):
    store = webrtc_harness["store"]
    sid, meta, dc = _create_offer_session(webrtc_harness["client"], session_id="dc-broken-1")
    dc.send = MagicMock(side_effect=RuntimeError("channel already closed"))
    store.fail_save = True

    # Should log safely and never raise into callers
    await meta["process_query"]("टेस्ट मेसेज")


@pytest.mark.asyncio
async def test_multi_turn_continuity_persists_full_history(webrtc_harness):
    store = webrtc_harness["store"]
    sid, meta, _ = _create_offer_session(webrtc_harness["client"], session_id="multi-turn-1")

    await meta["process_query"]("पहिला प्रश्न")
    await meta["process_query"]("दुसरा प्रश्न")

    persisted = store.get(sid)
    assert persisted.current_turn_id == 2
    assert persisted.history == [
        {"role": "user", "content": "पहिला प्रश्न"},
        {"role": "assistant", "content": "बस क्रमांक १०१ पंचवटीहून निघते."},
        {"role": "user", "content": "दुसरा प्रश्न"},
        {"role": "assistant", "content": "बस क्रमांक १०१ पंचवटीहून निघते."},
    ]


@pytest.mark.asyncio
async def test_concurrent_mutations_serialize_without_lost_updates(webrtc_harness):
    store = webrtc_harness["store"]
    sid, meta, dc = _create_offer_session(webrtc_harness["client"], session_id="concurrent-1")

    dc.emit("message", json.dumps({"type": "text", "text": "प्रश्न एक"}))
    dc.emit("message", json.dumps({"type": "text", "text": "प्रश्न दोन"}))
    await asyncio.sleep(0.1)

    persisted = store.get(sid)
    user_msgs = [m["content"] for m in persisted.history if m["role"] == "user"]
    assert "प्रश्न एक" in user_msgs
    assert "प्रश्न दोन" in user_msgs
    assert persisted.current_turn_id == 2


@pytest.mark.asyncio
async def test_disconnect_during_active_turn_cancels_tasks_and_completes_cleanup_on_store_failure(webrtc_harness):
    store = webrtc_harness["store"]
    webrtc_harness["context_engine"].process_turn.return_value = {
        "handled_deterministically": False,
        "intent": "general",
        "chat_text": "",
        "speech_text": "",
    }
    llm_started = asyncio.Event()
    turn_cancelled = asyncio.Event()

    async def blocking_llm(**kwargs):
        llm_started.set()
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            turn_cancelled.set()
            raise

    webrtc_harness["llm"].generate_response = blocking_llm
    sid, meta, dc = _create_offer_session(webrtc_harness["client"], session_id="cleanup-1")

    dc.emit("message", json.dumps({"type": "text", "text": "थांबलेला प्रश्न"}))
    await asyncio.wait_for(llm_started.wait(), timeout=2.0)

    # Fail storage during disconnect cleanup; cleanup must still cancel task & tear down media + SQLite metrics
    store.fail_get = True
    await webrtc_routes._cleanup_webrtc_session(sid)

    assert turn_cancelled.is_set() is True
    assert sid not in webrtc_routes._active_peer_connections
    assert meta["inbound_receiver"].stopped is True
    assert meta["outbound_track"].closed is True
    assert meta["pc"].closed is True
    assert len(webrtc_harness["recorded_calls"]) == 1
    assert webrtc_harness["recorded_calls"][0]["status"] == "completed"


@pytest.mark.asyncio
async def test_late_task_cannot_overwrite_state_after_reset(webrtc_harness):
    store = webrtc_harness["store"]
    webrtc_harness["context_engine"].process_turn.return_value = {
        "handled_deterministically": False,
        "intent": "general",
        "chat_text": "",
        "speech_text": "",
    }
    llm_started = asyncio.Event()
    allow_llm = asyncio.Event()

    async def controlled_llm(**kwargs):
        llm_started.set()
        try:
            await allow_llm.wait()
            return "जुने उत्तर"
        except asyncio.CancelledError:
            raise

    webrtc_harness["llm"].generate_response = controlled_llm
    sid, meta, dc = _create_offer_session(webrtc_harness["client"], session_id="stale-reset-1")

    dc.emit("message", json.dumps({"type": "text", "text": "जुना प्रश्न"}))
    await asyncio.wait_for(llm_started.wait(), timeout=2.0)

    dc.emit("message", json.dumps({"type": "reset"}))
    await asyncio.sleep(0.05)
    allow_llm.set()
    await asyncio.sleep(0.05)

    persisted = store.get(sid)
    assert persisted.history == []
    assert persisted.current_turn_id == 0


@pytest.mark.asyncio
async def test_multi_worker_session_continuity_after_reconnect(webrtc_harness):
    store = webrtc_harness["store"]
    client = webrtc_harness["client"]

    # Worker A creates session and handles Turn 1
    sid, meta_a, _ = _create_offer_session(client, session_id="worker-handoff-1", language="mr-IN")
    await meta_a["process_query"]("पंचवटी बस कितीला आहे?")
    assert len(store.get(sid).history) == 2

    # Simulate Worker A losing local RAM state completely while shared Redis store retains JSON state
    await webrtc_routes._cleanup_webrtc_session(sid)
    webrtc_routes._active_peer_connections.clear()
    webrtc_routes._session_locks.clear()

    # Worker B handles reconnect /offer with same session_id and Turn 2
    sid_b, meta_b, _ = _create_offer_session(client, session_id="worker-handoff-1", language="auto")
    assert sid_b == sid
    await meta_b["process_query"]("त्याचे तिकीट किती आहे?")

    reloaded = store.get(sid)
    assert reloaded is not None
    assert reloaded.requested_language == "auto"
    assert reloaded.current_turn_id == 2
    assert len(reloaded.history) == 4
    assert reloaded.history[0]["content"] == "पंचवटी बस कितीला आहे?"
    assert reloaded.history[2]["content"] == "त्याचे तिकीट किती आहे?"


@pytest.mark.asyncio
async def test_format_text_for_speech_works_without_name_error(webrtc_harness):
    store = webrtc_harness["store"]
    webrtc_harness["context_engine"].process_turn.return_value = {
        "handled_deterministically": True,
        "intent": "route_info",
        "chat_text": "बस क्रमांक 101 निघाली आहे.",
        "speech_text": "",
        "map_action": None,
    }

    sid, meta, dc = _create_offer_session(webrtc_harness["client"], session_id="fmt-speech-1")
    await meta["process_query"]("बस 101 कुठे आहे?")

    persisted = store.get(sid)
    assert len(persisted.history) == 2
    assert persisted.history[1]["role"] == "assistant"
    assert webrtc_harness["tts"].synthesize.await_count == 1


@pytest.mark.asyncio
async def test_reset_storage_failure_does_not_claim_reset_success(webrtc_harness):
    store = webrtc_harness["store"]
    sid, meta, dc = _create_offer_session(webrtc_harness["client"], session_id="reset-fail-1")
    await meta["process_query"]("पहिला प्रश्न")

    store.fail_save = True
    dc.emit("message", json.dumps({"type": "reset"}))
    await asyncio.sleep(0.08)

    assert not any("Conversation reset." in m.get("message", "") for m in dc.sent_messages)
    errors = [m for m in dc.sent_messages if m.get("type") == "error"]
    assert len(errors) == 1
    assert errors[0]["code"] == "SESSION_STORE_UNAVAILABLE"
    assert dc.sent_messages[-1] == {"type": "status", "status": "listening"}


@pytest.mark.asyncio
async def test_worker_thread_datachannel_callback_schedules_safely(webrtc_harness):
    import threading

    store = webrtc_harness["store"]
    sid, meta, dc = _create_offer_session(webrtc_harness["client"], session_id="thread-cb-1")
    meta["loop"] = asyncio.get_running_loop()

    callback_errors: list[Exception] = []

    def fire_from_worker_thread():
        try:
            dc.emit("message", json.dumps({"type": "text", "text": "थ्रेडवरून आलेला प्रश्न"}))
        except Exception as exc:
            callback_errors.append(exc)

    thread = threading.Thread(target=fire_from_worker_thread)
    thread.start()
    thread.join(timeout=2)
    await asyncio.sleep(0.1)

    assert callback_errors == []
    persisted = store.get(sid)
    assert any(m["role"] == "user" and m["content"] == "थ्रेडवरून आलेला प्रश्न" for m in persisted.history)


@pytest.mark.asyncio
async def test_reset_storage_failure_preserves_context_engine_state(webrtc_harness):
    store = webrtc_harness["store"]
    context_engine = webrtc_harness["context_engine"]

    context_state: dict[str, dict] = {}
    context_engine.clear_context.side_effect = lambda s_id: context_state.pop(s_id, None)

    sid, meta, dc = _create_offer_session(webrtc_harness["client"], session_id="reset-ctx-fail-1")
    await meta["process_query"]("पहिला प्रश्न")
    context_state[sid] = {"last_response_text": "बस क्रमांक १०१ पंचवटीहून निघते."}
    context_engine.clear_context.reset_mock()

    store.fail_save = True
    dc.emit("message", json.dumps({"type": "reset"}))
    await asyncio.sleep(0.08)

    assert sid in context_state
    assert context_state[sid]["last_response_text"] == "बस क्रमांक १०१ पंचवटीहून निघते."
    assert context_engine.clear_context.call_count == 0
    assert not any("Conversation reset." in m.get("message", "") for m in dc.sent_messages)

    errors = [m for m in dc.sent_messages if m.get("type") == "error"]
    assert len(errors) == 1
    assert errors[0]["code"] == "SESSION_STORE_UNAVAILABLE"
    assert dc.sent_messages[-1] == {"type": "status", "status": "listening"}
