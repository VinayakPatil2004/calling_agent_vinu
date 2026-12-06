"""
Phase 4A regression suite: Cross-worker ConversationManager safety, REST /api/chat,
VoiceLink pre-warming/cleanup, and WebSocket persistence with independent
JSON-serialized store instances.
"""
from __future__ import annotations

import base64
import json
import sqlite3
import time
import uuid
from contextlib import ExitStack
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from backend.app.main import app
from backend.app.orchestrator.conversation_manager import ConversationManager
from backend.app.services.session_store import (
    SessionConflictError,
    SessionStoreInterface,
    SessionStoreUnavailableError,
    SharedSQLiteSessionStore,
    UnifiedSession,
)


class SharedJsonRedisLikeStore(SessionStoreInterface):
    """
    Simulated Redis-like SessionStoreInterface backed by an external shared JSON map.
    Multiple instances share `backing_records` to verify true cross-worker serialization
    via UnifiedSession.to_dict() / from_dict(). Not a substitute for live Redis E2E tests.
    """

    def __init__(self, backing_records: dict[str, dict]):
        self.backing_records = backing_records
        self.save_calls: list[dict] = []
        self.delete_calls: list[str] = []
        self.fail_get: bool = False
        self.fail_save: bool = False
        self.fail_save_on_call: int | None = None
        self.fail_delete: bool = False
        self.secret_error = (
            "redis://:top_secret_pwd@10.0.0.55:6379/0 ConnectionError: Redis unreachable"
        )

    def get(self, session_id: str) -> UnifiedSession | None:
        if self.fail_get:
            raise SessionStoreUnavailableError(self.secret_error)
        entry = self.backing_records.get(session_id)
        if not entry:
            return None
        if entry["expires_at"] <= time.time():
            del self.backing_records[session_id]
            return None
        session = UnifiedSession.from_dict(json.loads(entry["json"]))
        session.last_active = time.time()
        entry["expires_at"] = time.time() + 900.0
        return session

    def save(self, session: UnifiedSession) -> None:
        call_num = len(self.save_calls) + 1
        self.save_calls.append({"call": call_num, "session_id": session.session_id, "turn": session.current_turn_id})
        if self.fail_save or (self.fail_save_on_call is not None and call_num == self.fail_save_on_call):
            raise SessionStoreUnavailableError(self.secret_error)
        committed_ver = int(getattr(session, "state_version", 0) or 0) + 1
        committed_gen = str(getattr(session, "generation_id", "") or "") or uuid.uuid4().hex
        payload = session.to_dict()
        payload["state_version"] = committed_ver
        payload["generation_id"] = committed_gen
        self.backing_records[session.session_id] = {
            "json": json.dumps(payload),
            "expires_at": time.time() + 900.0,
        }
        session.state_version = committed_ver
        session.generation_id = committed_gen

    def save_cas(
        self,
        session: UnifiedSession,
        expected_version: int,
        expected_generation: str | None = None,
    ) -> int:
        exp_ver = int(expected_version)
        exp_gen = str(expected_generation if expected_generation is not None else getattr(session, "generation_id", "") or "")
        entry = self.backing_records.get(session.session_id)
        if not entry:
            if not (exp_ver == 0 and exp_gen != ""):
                raise SessionConflictError("missing session")
        else:
            existing = json.loads(entry["json"])
            curr_ver = int(existing.get("state_version", 0) or 0)
            curr_gen = str(existing.get("generation_id") or "")
            if exp_ver == 0 and exp_gen != "":
                raise SessionConflictError("already exists")
            if curr_ver != exp_ver or curr_gen != exp_gen:
                raise SessionConflictError("stale version or generation")
        session.state_version = exp_ver
        if exp_gen:
            session.generation_id = exp_gen
        self.save(session)
        return int(session.state_version)

    def delete(self, session_id: str) -> bool:
        self.delete_calls.append(session_id)
        if self.fail_delete:
            raise SessionStoreUnavailableError(self.secret_error)
        return self.backing_records.pop(session_id, None) is not None

    def cleanup_expired(self, ttl_seconds: float) -> int:
        # Matches RedisSessionStore behavior: native TTL handles shared expiration.
        return 0

    def count(self) -> int:
        return len(self.backing_records)

    def get_all_ids(self) -> list[str]:
        return list(self.backing_records.keys())

    def clear(self) -> None:
        self.backing_records.clear()


def _init_active_sessions_sqlite(db_path):
    conn = sqlite3.connect(str(db_path))
    with conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS active_sessions (
                session_id TEXT PRIMARY KEY,
                caller_phone TEXT,
                client_ip TEXT,
                language TEXT,
                session_data TEXT NOT NULL,
                last_active REAL NOT NULL,
                created_at REAL NOT NULL
            )
            """
        )
    conn.close()


def test_worker_a_stale_cache_never_deletes_worker_b_active_session():
    shared_records: dict[str, dict] = {}
    store_a = SharedJsonRedisLikeStore(shared_records)
    store_b = SharedJsonRedisLikeStore(shared_records)
    cm_a = ConversationManager(store=store_a)
    cm_b = ConversationManager(store=store_b)

    # Worker A creates session and ages its local cache beyond TTL
    s_a = cm_a.get_or_create_session("cross-worker-active-1", language="mr-IN")
    s_a.last_active = time.time() - 3600

    # Worker B actively mutates and persists the same session
    s_b = cm_b.get_or_create_session("cross-worker-active-1")
    cm_b.mutate_and_save(s_b, lambda s: s.add_user_message("बस १०१ कधी आहे?"))

    # Worker A sweeps expired local cache; must NOT delete Worker B's active session in shared store
    cm_a.cleanup_expired(ttl_seconds=900)

    assert "cross-worker-active-1" not in cm_a.sessions
    assert store_a.delete_calls == []
    assert "cross-worker-active-1" in shared_records

    live = cm_b.get_session("cross-worker-active-1")
    assert live is not None
    assert len(live.history) == 1
    assert live.history[0]["content"] == "बस १०१ कधी आहे?"


def test_expired_persistent_sqlite_sessions_cleaned_authoritatively(tmp_path):
    db_path = tmp_path / "phase4a_sessions.db"
    _init_active_sessions_sqlite(db_path)

    sqlite_a = SharedSQLiteSessionStore(db_path=db_path)
    sqlite_b = SharedSQLiteSessionStore(db_path=db_path)
    cm_a = ConversationManager(store=sqlite_a)
    cm_b = ConversationManager(store=sqlite_b)

    # Active session: stale in Worker A RAM, refreshed in Worker B DB
    s_active = cm_a.get_or_create_session("sql-active-1")
    s_active.last_active = time.time() - 500
    s_b = cm_b.get_or_create_session("sql-active-1")
    cm_b.save_session(s_b)

    # Truly expired session in SQLite
    s_expired = UnifiedSession(session_id="sql-expired-1")
    s_expired.last_active = time.time() - 500
    sqlite_a.save(s_expired)

    evicted = cm_a.cleanup_expired(ttl_seconds=60)
    assert evicted >= 1
    assert sqlite_b.get("sql-expired-1") is None
    assert sqlite_b.get("sql-active-1") is not None


def test_local_conversation_manager_cache_bounded_without_deleting_store():
    shared_records: dict[str, dict] = {}
    store = SharedJsonRedisLikeStore(shared_records)
    cm = ConversationManager(store=store, max_local_cache_size=3)

    for i in range(5):
        cm.get_or_create_session(f"bounded-sess-{i}")

    assert len(cm.sessions) == 3
    assert list(cm.sessions.keys()) == ["bounded-sess-2", "bounded-sess-3", "bounded-sess-4"]
    assert store.delete_calls == []
    assert store.get("bounded-sess-0") is not None
    assert store.get("bounded-sess-1") is not None


def test_rest_chat_persists_user_and_assistant_turns_across_workers():
    shared_records: dict[str, dict] = {}
    store_a = SharedJsonRedisLikeStore(shared_records)
    store_b = SharedJsonRedisLikeStore(shared_records)
    cm_a = ConversationManager(store=store_a)
    cm_b = ConversationManager(store=store_b)

    mock_llm = AsyncMock(side_effect=["पहिला उत्तर", "दुसरा उत्तर"])
    client = TestClient(app)

    # Worker A Turn 1
    with patch("backend.app.api.rest_routes.conversation_manager", cm_a), \
         patch("backend.app.api.rest_routes.llm_client.generate_response", mock_llm):
        r1 = client.post("/api/chat", json={
            "session_id": "rest-cross-1",
            "message": "पहिला प्रश्न",
            "language": "mr-IN",
        })
        assert r1.status_code == 200
        assert r1.json()["response"] == "पहिला उत्तर"

    persisted_after_t1 = store_b.get("rest-cross-1")
    assert persisted_after_t1 is not None
    assert persisted_after_t1.current_turn_id == 1
    assert [m["content"] for m in persisted_after_t1.history] == ["पहिला प्रश्न", "पहिला उत्तर"]

    # Worker B Turn 2 (independent ConversationManager + store instance)
    with patch("backend.app.api.rest_routes.conversation_manager", cm_b), \
         patch("backend.app.api.rest_routes.llm_client.generate_response", mock_llm):
        r2 = client.post("/api/chat", json={
            "session_id": "rest-cross-1",
            "message": "दुसरा प्रश्न",
            "language": "mr-IN",
        })
        assert r2.status_code == 200
        assert r2.json()["turn_id"] == 2
        assert r2.json()["response"] == "दुसरा उत्तर"

    persisted_after_t2 = store_a.get("rest-cross-1")
    assert len(persisted_after_t2.history) == 4
    assert [m["content"] for m in persisted_after_t2.history] == [
        "पहिला प्रश्न", "पहिला उत्तर", "दुसरा प्रश्न", "दुसरा उत्तर"
    ]
    # Second LLM call received history persisted from Worker A
    second_call_history = mock_llm.await_args_list[1].args[0]
    assert [m["content"] for m in second_call_history] == ["पहिला प्रश्न", "पहिला उत्तर", "दुसरा प्रश्न"]


def test_rest_chat_storage_failure_never_returns_false_success():
    shared_records: dict[str, dict] = {}
    store = SharedJsonRedisLikeStore(shared_records)
    cm = ConversationManager(store=store)
    mock_llm = AsyncMock(return_value="उत्तर")
    client = TestClient(app)

    # 1. Empty message rejected cleanly
    empty_resp = client.post("/api/chat", json={"session_id": "rest-empty", "message": "   "})
    assert empty_resp.status_code == 400

    # 2. User persistence failure -> 503, no LLM call, zero secret leak
    store.fail_save = True
    with patch("backend.app.api.rest_routes.conversation_manager", cm), \
         patch("backend.app.api.rest_routes.llm_client.generate_response", mock_llm):
        resp = client.post("/api/chat", json={"session_id": "rest-fail-u", "message": "बस माहिती"})
        assert resp.status_code == 503
        assert "top_secret_pwd" not in resp.text
        assert mock_llm.await_count == 0

    # 3. Assistant persistence failure (+1=create, +2=user save, +3=assistant save -> fail +3)
    store.fail_save = False
    store.fail_save_on_call = len(store.save_calls) + 3
    with patch("backend.app.api.rest_routes.conversation_manager", cm), \
         patch("backend.app.api.rest_routes.llm_client.generate_response", mock_llm):
        resp2 = client.post("/api/chat", json={"session_id": "rest-fail-a", "message": "बस १०१"})
        assert resp2.status_code == 503
        assert "top_secret_pwd" not in resp2.text
    assert mock_llm.await_count == 1
    saved = store.get("rest-fail-a")
    assert [m["role"] for m in saved.history] == ["user"]


def test_voicelink_prewarm_persists_metadata_across_independent_worker():
    shared_records: dict[str, dict] = {}
    store_a = SharedJsonRedisLikeStore(shared_records)
    store_b = SharedJsonRedisLikeStore(shared_records)
    cm_a = ConversationManager(store=store_a)
    cm_b = ConversationManager(store=store_b)

    uid = uuid.uuid4().hex[:8]
    call_sid = f"vl_p4a_{uid}"
    caller = f"+9198{int(uid, 16) % 100000000:08d}"

    client = TestClient(app)
    with patch("backend.app.orchestrator.conversation_manager.conversation_manager", cm_a), \
         patch("backend.app.api.voicelink_routes.conversation_manager", cm_a):
        resp = client.post("/api/telephony/exotel/incoming", json={"From": caller, "CallSid": call_sid})
        assert resp.status_code == 200

    reloaded_b = cm_b.get_session(call_sid)
    assert reloaded_b is not None
    assert reloaded_b.caller_phone == caller
    assert reloaded_b.metadata.get("caller_phone") == caller
    assert reloaded_b.metadata.get("provider_call_id") == call_sid
    assert "webhook_prewarmed_at" in reloaded_b.metadata


def test_voicelink_storage_failure_safe_on_prewarm_and_stream_cleanup():
    shared_records: dict[str, dict] = {}
    store = SharedJsonRedisLikeStore(shared_records)
    store.fail_save = True
    cm = ConversationManager(store=store)

    uid = uuid.uuid4().hex[:8]
    call_sid = f"vl_fail_{uid}"
    caller = f"+9198{int(uid, 16) % 100000000:08d}"
    client = TestClient(app)

    # Pre-warm failure must not fail Exotel webhook acknowledgement or expose secrets
    with patch("backend.app.orchestrator.conversation_manager.conversation_manager", cm), \
         patch("backend.app.api.voicelink_routes.conversation_manager", cm):
        resp = client.post("/api/telephony/exotel/incoming", json={"From": caller, "CallSid": call_sid})
        assert resp.status_code == 200
        assert resp.json()["action"] == "connect"
        assert "top_secret_pwd" not in resp.text

    # Stream cleanup must still clear context even when store.delete raises SessionStoreUnavailableError
    store.fail_save = False
    store.fail_delete = True
    clear_ctx_mock = MagicMock()
    with patch("backend.app.orchestrator.conversation_manager.conversation_manager", cm), \
         patch("backend.app.api.voicelink_routes.conversation_manager", cm), \
         patch("backend.app.api.voicelink_routes.context_engine.clear_context", clear_ctx_mock), \
         patch("backend.app.api.voicelink_routes.exotel_client", create=True):
        with client.websocket_connect(f"/api/telephony/exotel/stream?call_sid={call_sid}") as ws:
            ws.send_json({"event": "connected"})
            ws.send_json({"event": "stop"})
    assert clear_ctx_mock.call_count >= 1


def test_websocket_multi_turn_continuity_across_independent_store_instances():
    shared_records: dict[str, dict] = {}
    store_a = SharedJsonRedisLikeStore(shared_records)
    store_b = SharedJsonRedisLikeStore(shared_records)
    cm_a = ConversationManager(store=store_a)
    cm_b = ConversationManager(store=store_b)

    mock_tts = AsyncMock(return_value={"audio_base64": base64.b64encode(b"FAKEAUDIO").decode("ascii"), "format": "audio/mpeg"})
    mock_ctx = MagicMock()
    mock_ctx.process_turn.return_value = {
        "handled_deterministically": True,
        "response_text": "बस १०१ उपलब्ध आहे.",
        "speech_text": "बस १०१ उपलब्ध आहे.",
        "intent": "route_info",
    }
    mock_ctx.get_context.return_value = None

    client = TestClient(app)
    with patch("backend.app.api.websocket_routes.conversation_manager", cm_a), \
         patch("backend.app.api.websocket_routes.tts_client.synthesize", mock_tts), \
         patch("backend.app.api.websocket_routes.context_engine", mock_ctx):
        with client.websocket_connect("/ws/conversation") as ws:
            ready = ws.receive_json()
            sid = ready["session_id"]

            ws.send_json({"type": "text", "text": "बस १०१ कधी आहे?", "language": "mr-IN"})
            assert ws.receive_json()["role"] == "user"
            assert ws.receive_json()["status"] == "thinking"
            assert ws.receive_json()["role"] == "assistant"
            assert ws.receive_json()["status"] == "speaking"
            assert ws.receive_json()["type"] == "audio"

            # Verify independent Worker B store immediately reads Turn 1 from shared JSON store
            reloaded_mid = store_b.get(sid)
            assert reloaded_mid is not None
            assert reloaded_mid.current_turn_id == 1
            assert [m["content"] for m in reloaded_mid.history] == ["बस १०१ कधी आहे?", "बस १०१ उपलब्ध आहे."]

            # Interrupt persists to shared store
            ws.send_json({"type": "interrupt"})
            assert ws.receive_json()["type"] == "interrupted"
            assert store_b.get(sid).is_interrupted is True

            # Reset persists reset + clears context
            ws.send_json({"type": "reset"})
            assert ws.receive_json()["status"] == "idle"
            reloaded_reset = store_b.get(sid)
            assert reloaded_reset.history == []
            assert reloaded_reset.current_turn_id == 0
            mock_ctx.clear_context.assert_called_with(sid)


def test_websocket_storage_failure_controlled_and_cleanup_executes():
    shared_records: dict[str, dict] = {}
    store = SharedJsonRedisLikeStore(shared_records)
    cm = ConversationManager(store=store)
    clear_ctx_mock = MagicMock()
    mock_llm = AsyncMock(return_value="उत्तर")
    mock_tts = AsyncMock(return_value={"audio_base64": base64.b64encode(b"A").decode("ascii"), "format": "audio/mpeg"})
    client = TestClient(app)

    # Connect succeeds, then storage fails on mutations and cleanup delete
    with patch("backend.app.api.websocket_routes.conversation_manager", cm), \
         patch("backend.app.api.websocket_routes.context_engine.clear_context", clear_ctx_mock), \
         patch("backend.app.api.websocket_routes.llm_client.generate_response", mock_llm), \
         patch("backend.app.api.websocket_routes.tts_client.synthesize", mock_tts):
        with client.websocket_connect("/ws/conversation") as ws:
            sid = ws.receive_json()["session_id"]

            store.fail_save = True
            store.fail_delete = True

            # Text user persist failure -> controlled error, no transcript ack, no LLM/TTS
            ws.send_json({"type": "text", "text": "पहिला प्रश्न", "language": "mr-IN"})
            err = ws.receive_json()
            assert err == {"type": "error", "code": "SESSION_STORE_UNAVAILABLE", "message": "Session temporarily unavailable"}
            assert ws.receive_json() == {"type": "status", "status": "listening"}
            assert mock_llm.await_count == 0
            assert mock_tts.await_count == 0

            # Reset persistence failure -> error, context NOT cleared, no idle confirmation
            ws.send_json({"type": "reset"})
            err_r = ws.receive_json()
            assert err_r["code"] == "SESSION_STORE_UNAVAILABLE"
            assert ws.receive_json() == {"type": "status", "status": "listening"}
            assert clear_ctx_mock.call_count == 0

    # Finally cleanup must still clear context even though store.delete raised SessionStoreUnavailableError
    clear_ctx_mock.assert_called_with(sid)

    # Connect-time SessionStoreUnavailableError rejects cleanly with structured error frame
    store.fail_save = False
    store.fail_get = True
    with patch("backend.app.api.websocket_routes.conversation_manager", cm):
        with client.websocket_connect("/ws/conversation") as ws_fail:
            conn_err = ws_fail.receive_json()
            assert conn_err["code"] == "SESSION_STORE_UNAVAILABLE"
            assert "top_secret_pwd" not in json.dumps(conn_err)


def test_websocket_no_duplicate_or_partial_assistant_after_failed_save():
    shared_records: dict[str, dict] = {}
    store = SharedJsonRedisLikeStore(shared_records)
    cm = ConversationManager(store=store)

    mock_tts = AsyncMock(return_value={"audio_base64": base64.b64encode(b"FAKEAUDIO").decode("ascii"), "format": "audio/mpeg"})
    mock_ctx = MagicMock()
    mock_ctx.process_turn.return_value = {
        "handled_deterministically": True,
        "response_text": "उत्तर",
        "speech_text": "उत्तर",
        "intent": "route_info",
    }
    mock_ctx.get_context.return_value = None

    client = TestClient(app)
    with patch("backend.app.api.websocket_routes.conversation_manager", cm), \
         patch("backend.app.api.websocket_routes.tts_client.synthesize", mock_tts), \
         patch("backend.app.api.websocket_routes.context_engine", mock_ctx):
        with client.websocket_connect("/ws/conversation") as ws:
            sid = ws.receive_json()["session_id"]
            # Save 1=init, Save 2=client_ip (maybe), check dynamic count -> fail strictly on next save after user save!
            ws.send_json({"type": "text", "text": "पहिला प्रश्न", "language": "mr-IN"})
            # Allow turn 1 cleanly? No, let's set fail_save_on_call right after user persist via wrapper
            ws.receive_json()  # user
            ws.receive_json()  # thinking
            ws.receive_json()  # assistant
            ws.receive_json()  # speaking
            ws.receive_json()  # audio

            # Now set fail_save_on_call for Turn 2's assistant write (user write is next +1, assistant write is +2)
            store.fail_save_on_call = len(store.save_calls) + 2
            ws.send_json({"type": "text", "text": "दुसरा प्रश्न", "language": "mr-IN"})
            assert ws.receive_json()["role"] == "user"
            assert ws.receive_json()["status"] == "thinking"
            err = ws.receive_json()
            assert err["code"] == "SESSION_STORE_UNAVAILABLE"
            assert ws.receive_json() == {"type": "status", "status": "listening"}

            # Follow-up Turn 3 succeeds with zero stale/duplicate assistant messages from Turn 2
            store.fail_save_on_call = None
            ws.send_json({"type": "text", "text": "तिसरा प्रश्न", "language": "mr-IN"})
            assert ws.receive_json()["role"] == "user"
            assert ws.receive_json()["status"] == "thinking"
            assert ws.receive_json()["role"] == "assistant"
            assert ws.receive_json()["status"] == "speaking"
            assert ws.receive_json()["type"] == "audio"

            persisted = store.get(sid)
            assert [m["content"] for m in persisted.history] == [
                "पहिला प्रश्न",
                "उत्तर",
                "दुसरा प्रश्न",
                "तिसरा प्रश्न",
                "उत्तर",
            ]
            assert persisted.current_turn_id == 3


def test_websocket_audio_ambient_noise_never_writes_persistent_turn():
    shared_records: dict[str, dict] = {}
    store = SharedJsonRedisLikeStore(shared_records)
    cm = ConversationManager(store=store)

    b64_valid_webm = base64.b64encode(b"\x1a\x45\xdf\xa3" + b"\x00" * 2048).decode("ascii")
    mock_stt = AsyncMock(return_value={"transcript": "हॅलो आवाज", "language_code": "mr-IN"})
    mock_ctx = MagicMock()
    mock_ctx.process_turn.return_value = {
        "handled_deterministically": True,
        "intent": "ambient_noise",
        "ignore_playback": True,
        "response_text": "",
    }

    client = TestClient(app)
    with patch("backend.app.api.websocket_routes.conversation_manager", cm), \
         patch("backend.app.api.websocket_routes.stt_client.transcribe", mock_stt), \
         patch("backend.app.api.websocket_routes.context_engine", mock_ctx):
        with client.websocket_connect("/ws/conversation") as ws:
            sid = ws.receive_json()["session_id"]
            saves_before_audio = len(store.save_calls)

            ws.send_json({
                "type": "audio",
                "data": b64_valid_webm,
                "format": "audio/webm",
                "duration_ms": 1500,
                "language": "mr-IN",
            })
            assert ws.receive_json()["status"] == "thinking"
            assert ws.receive_json() == {"type": "status", "status": "listening"}
            assert len(store.save_calls) == saves_before_audio
            assert store.get(sid).history == []
