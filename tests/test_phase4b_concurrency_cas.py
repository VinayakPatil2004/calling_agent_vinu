"""
Phase 4B regression suite: Atomic CAS session persistence across Redis (mock Lua evaluator),
SQLite (real BEGIN IMMEDIATE transactions), and in-memory backends, ConversationManager
bounded CAS retries, WebRTC connection ownership / in-flight cleanup serialization,
and concurrent REST + WebSocket mutation safety.

Note: Redis tests use deterministic mock Lua/JSON clients and do NOT claim live Redis server
multi-process execution when Redis is absent.
"""
from __future__ import annotations

import asyncio
import base64
import json
import sqlite3
import threading
import time
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import backend.app.api.webrtc_routes as webrtc_routes
from backend.app.main import app
from backend.app.orchestrator.conversation_manager import ConversationManager
from backend.app.services.session_store import (
    InMemoryTTLSessionStore,
    RedisSessionStore,
    SessionConflictError,
    SessionStoreUnavailableError,
    SharedSQLiteSessionStore,
    UnifiedSession,
)
from tests.test_phase4a_cross_worker_persistence import SharedJsonRedisLikeStore


class FakeLuaRedisClient:
    """
    Deterministic fake Redis client modeling RedisSessionStore._LUA_SAVE_CAS atomicity,
    SETEX TTL updates, and outage injection under a threading lock.
    """

    def __init__(self, shared_kv: dict[str, dict] | None = None):
        self.kv = shared_kv if shared_kv is not None else {}
        self._lock = threading.RLock()
        self.fail_eval_exc: Exception | None = None
        self.eval_calls: list[tuple] = []

    def ping(self) -> bool:
        return True

    def get(self, key: str):
        with self._lock:
            entry = self.kv.get(key)
            if not entry:
                return None
            if entry["expires_at"] <= time.time():
                del self.kv[key]
                return None
            return entry["value"]

    def expire(self, key: str, ttl: int) -> bool:
        with self._lock:
            entry = self.kv.get(key)
            if not entry:
                return False
            entry["expires_at"] = time.time() + ttl
            return True

    def setex(self, key: str, ttl: int, payload: str) -> bool:
        with self._lock:
            self.kv[key] = {"value": payload, "expires_at": time.time() + int(ttl)}
            return True

    def delete(self, *keys: str) -> int:
        with self._lock:
            removed = 0
            for k in keys:
                if k in self.kv:
                    del self.kv[k]
                    removed += 1
            return removed

    def eval(self, script: str, numkeys: int, key: str, ttl_str: str, exp_ver_str: str, exp_gen: str, payload: str):
        assert numkeys == 1
        assert "SETEX" in script and "state_version" in script
        self.eval_calls.append((key, ttl_str, exp_ver_str, exp_gen))
        if self.fail_eval_exc is not None:
            raise self.fail_eval_exc

        ttl = int(ttl_str)
        expected_ver = int(exp_ver_str)
        with self._lock:
            current_raw = self.get(key)
            if current_raw is None:
                if expected_ver == 0 and exp_gen != "":
                    self.kv[key] = {"value": payload, "expires_at": time.time() + ttl}
                    return "OK"
                return "CONFLICT_MISSING"

            try:
                current_data = json.loads(current_raw)
                if not isinstance(current_data, dict):
                    return "CONFLICT_CORRUPT"
            except Exception:
                return "CONFLICT_CORRUPT"

            curr_ver = int(current_data.get("state_version") or 0)
            curr_gen = str(current_data.get("generation_id") or "")
            if expected_ver == 0 and exp_gen != "":
                return "CONFLICT_EXISTS"
            if curr_ver != expected_ver or curr_gen != exp_gen:
                return "CONFLICT_STALE"

            self.kv[key] = {"value": payload, "expires_at": time.time() + ttl}
            return "OK"


def _make_redis_store(shared_kv: dict[str, dict] | None = None) -> tuple[RedisSessionStore, FakeLuaRedisClient]:
    store = RedisSessionStore(redis_url="redis://127.0.0.1:6379/0", ttl_seconds=600)
    fake_client = FakeLuaRedisClient(shared_kv=shared_kv)
    store.client = fake_client
    return store, fake_client


def _init_sqlite_db(db_path):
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


# ------------------------------------------------------------------------------
# 1–7: UnifiedSession & Redis CAS Semantics
# ------------------------------------------------------------------------------

def test_1_backward_compatible_unified_session_serialization():
    legacy_payload = {
        "session_id": "legacy-1",
        "current_language": "mr-IN",
        "history": [{"role": "user", "content": "नमस्कार"}],
        "current_turn_id": 1,
    }
    loaded = UnifiedSession.from_dict(legacy_payload)
    assert loaded.session_id == "legacy-1"
    assert loaded.state_version == 0
    assert loaded.generation_id == ""

    # Fresh UnifiedSession carries initial state_version=0 and unique generation_id
    fresh = UnifiedSession("fresh-1")
    assert fresh.state_version == 0
    assert len(fresh.generation_id) == 32
    dumped = fresh.to_dict()
    reloaded = UnifiedSession.from_dict(dumped)
    assert reloaded.state_version == 0
    assert reloaded.generation_id == fresh.generation_id


def test_2_state_version_increments_only_on_successful_save():
    store, client = _make_redis_store()
    s = UnifiedSession("ver-inc-1")
    assert s.state_version == 0

    client.fail_eval_exc = RuntimeError("timeout")
    with pytest.raises(SessionStoreUnavailableError):
        store.save_cas(s, expected_version=0, expected_generation=s.generation_id)
    assert s.state_version == 0

    client.fail_eval_exc = None
    v1 = store.save_cas(s, expected_version=0, expected_generation=s.generation_id)
    assert v1 == 1
    assert s.state_version == 1

    with pytest.raises(SessionConflictError):
        store.save_cas(s, expected_version=99, expected_generation=s.generation_id)
    assert s.state_version == 1


def test_3_redis_atomic_cas_success_and_ttl():
    shared_kv: dict[str, dict] = {}
    store, client = _make_redis_store(shared_kv)
    s = UnifiedSession("redis-ok-1")
    gen = s.generation_id

    v1 = store.save_cas(s, expected_version=0, expected_generation=gen)
    assert v1 == 1
    assert store.is_degraded is False

    s.add_user_message("बस १०१ कुठे जाते?")
    v2 = store.save_cas(s, expected_version=1, expected_generation=gen)
    assert v2 == 2

    reloaded = store.get("redis-ok-1")
    assert reloaded.state_version == 2
    assert reloaded.generation_id == gen
    assert len(reloaded.history) == 1
    assert shared_kv["citylinc:unified_session:redis-ok-1"]["expires_at"] > time.time()


def test_4_redis_stale_version_conflict():
    shared_kv: dict[str, dict] = {}
    store_a, _ = _make_redis_store(shared_kv)
    store_b, _ = _make_redis_store(shared_kv)

    s0 = UnifiedSession("redis-stale-1")
    store_a.save_cas(s0, expected_version=0, expected_generation=s0.generation_id)

    copy_a = store_a.get("redis-stale-1")
    copy_b = store_b.get("redis-stale-1")
    copy_a.add_user_message("worker a")
    assert store_a.save_cas(copy_a, expected_version=1, expected_generation=copy_a.generation_id) == 2

    copy_b.add_user_message("worker b")
    with pytest.raises(SessionConflictError):
        store_b.save_cas(copy_b, expected_version=1, expected_generation=copy_b.generation_id)
    assert store_b.is_degraded is False
    assert store_a.get("redis-stale-1").history[0]["content"] == "worker a"


def test_5_redis_generation_mismatch_conflict():
    shared_kv: dict[str, dict] = {}
    store, _ = _make_redis_store(shared_kv)
    s = UnifiedSession("redis-gen-1")
    store.save_cas(s, expected_version=0, expected_generation=s.generation_id)

    stale = UnifiedSession("redis-gen-1")
    stale.state_version = 1
    stale.generation_id = "wrong-generation"
    with pytest.raises(SessionConflictError):
        store.save_cas(stale, expected_version=1, expected_generation="wrong-generation")


def test_6_redis_missing_key_creation_race_and_no_resurrection():
    shared_kv: dict[str, dict] = {}
    store_a, _ = _make_redis_store(shared_kv)
    store_b, _ = _make_redis_store(shared_kv)

    s_a = UnifiedSession("redis-create-race")
    s_b = UnifiedSession("redis-create-race")

    assert store_a.save_cas(s_a, expected_version=0, expected_generation=s_a.generation_id) == 1
    with pytest.raises(SessionConflictError):
        store_b.save_cas(s_b, expected_version=0, expected_generation=s_b.generation_id)

    # Deleted key cannot be overwritten with stale update expectation (no resurrection)
    assert store_a.delete("redis-create-race") is True
    with pytest.raises(SessionConflictError):
        store_a.save_cas(s_a, expected_version=1, expected_generation=s_a.generation_id)
    assert store_a.get("redis-create-race") is None


def test_7_redis_outage_fails_closed():
    store, client = _make_redis_store()
    client.fail_eval_exc = ConnectionError("Redis EVAL blocked or unreachable")
    s = UnifiedSession("redis-outage-1")
    with pytest.raises(SessionStoreUnavailableError):
        store.save_cas(s, expected_version=0, expected_generation=s.generation_id)
    assert store.is_degraded is True


# ------------------------------------------------------------------------------
# 8–11: SQLite, InMemory, and Independent Store Wrapper CAS Parity
# ------------------------------------------------------------------------------

def test_8_sqlite_cas_concurrent_threads_preserve_all_updates(tmp_path):
    db_path = tmp_path / "cas_threads.db"
    _init_sqlite_db(db_path)

    setup_store = SharedSQLiteSessionStore(db_path=db_path)
    cm_init = ConversationManager(store=setup_store)
    cm_init.get_or_create_session("sqlite-conc-1")

    errors: list[Exception] = []
    barrier = threading.Barrier(6)

    def worker(idx: int):
        try:
            local_store = SharedSQLiteSessionStore(db_path=db_path)
            cm = ConversationManager(store=local_store)
            sess = cm.get_session("sqlite-conc-1")
            barrier.wait(timeout=5)
            cm.mutate_and_save(sess, lambda s: s.add_user_message(f"msg-{idx}"), max_retries=8)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert errors == []
    final = setup_store.get("sqlite-conc-1")
    assert final.state_version == 7  # 1 create + 6 concurrent user appends
    contents = {m["content"] for m in final.history}
    assert contents == {f"msg-{i}" for i in range(6)}


def test_9_sqlite_generation_mismatch_and_rollback(tmp_path):
    db_path = tmp_path / "cas_gen.db"
    _init_sqlite_db(db_path)
    store = SharedSQLiteSessionStore(db_path=db_path)

    s1 = UnifiedSession("sql-gen-1")
    s1.add_user_message("original")
    assert store.save_cas(s1, expected_version=0, expected_generation=s1.generation_id) == 1

    bad = UnifiedSession("sql-gen-1")
    bad.add_user_message("corrupted")
    with pytest.raises(SessionConflictError):
        store.save_cas(bad, expected_version=1, expected_generation="mismatched-gen")

    persisted = store.get("sql-gen-1")
    assert persisted.state_version == 1
    assert persisted.history == [{"role": "user", "content": "original"}]


def test_10_in_memory_cas_parity():
    store = InMemoryTTLSessionStore(max_size=10)
    s = UnifiedSession("mem-1")
    assert store.save_cas(s, expected_version=0, expected_generation=s.generation_id) == 1

    s_stale = store.get("mem-1")
    s_live = store.get("mem-1")
    s_live.add_user_message("first")
    assert store.save_cas(s_live, expected_version=1, expected_generation=s_live.generation_id) == 2

    # Unpersisted local mutation on detached copy cannot leak into store
    s_stale.add_user_message("should-fail")
    with pytest.raises(SessionConflictError):
        store.save_cas(s_stale, expected_version=1, expected_generation=s_stale.generation_id)
    assert [m["content"] for m in store.get("mem-1").history] == ["first"]


def test_11_two_independent_store_instances_cannot_lose_updates():
    shared_records: dict[str, dict] = {}
    store_a = SharedJsonRedisLikeStore(shared_records)
    store_b = SharedJsonRedisLikeStore(shared_records)

    init_s = UnifiedSession("indep-1")
    store_a.save_cas(init_s, expected_version=0, expected_generation=init_s.generation_id)

    copy_a = store_a.get("indep-1")
    copy_b = store_b.get("indep-1")
    copy_a.add_user_message("from-A")
    copy_b.add_user_message("from-B")

    assert store_a.save_cas(copy_a, expected_version=1, expected_generation=copy_a.generation_id) == 2
    with pytest.raises(SessionConflictError):
        store_b.save_cas(copy_b, expected_version=1, expected_generation=copy_b.generation_id)


# ------------------------------------------------------------------------------
# 12–18: ConversationManager CAS Retries, REST/WS Concurrency, & ABA Guards
# ------------------------------------------------------------------------------

def test_12_conversation_manager_bounded_retry_reapplies_mutator():
    shared_kv: dict[str, dict] = {}
    store_a, _ = _make_redis_store(shared_kv)
    store_b, _ = _make_redis_store(shared_kv)
    cm_a = ConversationManager(store=store_a)
    cm_b = ConversationManager(store=store_b)

    s_a = cm_a.get_or_create_session("retry-1")
    s_b = cm_b.get_session("retry-1")

    orig_save_cas = store_b.save_cas
    injected = {"done": False}

    def colliding_once(session, expected_version, expected_generation=None):
        if not injected["done"]:
            injected["done"] = True
            # Worker A commits while Worker B is in flight
            cm_a.mutate_and_save(s_a, lambda s: s.add_user_message("worker-A"))
        return orig_save_cas(session, expected_version, expected_generation)

    store_b.save_cas = colliding_once
    updated_b, turn_b = cm_b.mutate_and_save(s_b, lambda s: s.add_user_message("worker-B"), max_retries=4)

    assert turn_b == 2
    assert updated_b.state_version == 3
    assert [m["content"] for m in store_a.get("retry-1").history] == ["worker-A", "worker-B"]


def test_13_retry_exhaustion_raises_conflict_and_leaves_caller_clean():
    shared_kv: dict[str, dict] = {}
    store, _ = _make_redis_store(shared_kv)
    cm = ConversationManager(store=store)
    s = cm.get_or_create_session("exhaust-1")
    original_snapshot = s.to_dict()

    store.save_cas = MagicMock(side_effect=SessionConflictError("always conflicted"))
    with pytest.raises(SessionConflictError):
        cm.mutate_and_save(s, lambda x: x.add_user_message("should-not-persist"), max_retries=4)

    assert store.save_cas.call_count == 4
    assert s.history == []
    assert s.to_dict() == original_snapshot


def test_14_storage_outage_is_not_retried_as_conflict():
    store, client = _make_redis_store()
    cm = ConversationManager(store=store)
    s = cm.get_or_create_session("outage-no-retry")

    client.fail_eval_exc = ConnectionError("Redis dead")
    with pytest.raises(SessionStoreUnavailableError):
        cm.mutate_and_save(s, lambda x: x.add_user_message("turn"), max_retries=4)

    # Exactly 1 create + 1 failed mutate attempt (never retried 4x on SessionStoreUnavailableError)
    assert len(client.eval_calls) == 2


def test_15_rest_concurrent_same_session_turns_preserve_both():
    shared_kv: dict[str, dict] = {}
    store_init, _ = _make_redis_store(shared_kv)
    store_w1, _ = _make_redis_store(shared_kv)
    store_w2, _ = _make_redis_store(shared_kv)
    ConversationManager(store=store_init).get_or_create_session("rest-cas-1")

    cm_1 = ConversationManager(store=store_w1)
    cm_2 = ConversationManager(store=store_w2)
    orig_save_cas = store_w1.save_cas
    triggered = {"done": False}

    def inject_concurrent_rest_turn(sess, expected_version, expected_generation=None):
        if not triggered["done"]:
            triggered["done"] = True
            latest_w2 = cm_2.get_session("rest-cas-1")
            cm_2.mutate_and_save(latest_w2, lambda s: s.add_user_message("concurrent-turn-2"))
        return orig_save_cas(sess, expected_version, expected_generation)

    store_w1.save_cas = inject_concurrent_rest_turn
    mock_llm = AsyncMock(return_value="उत्तर")
    client = TestClient(app)

    with patch("backend.app.api.rest_routes.conversation_manager", cm_1), \
         patch("backend.app.api.rest_routes.llm_client.generate_response", mock_llm):
        resp = client.post("/api/chat", json={"session_id": "rest-cas-1", "message": "request-1", "language": "mr-IN"})
        assert resp.status_code == 200
        assert resp.json()["turn_id"] == 2

    final = store_w2.get("rest-cas-1")
    user_msgs = [m["content"] for m in final.history if m["role"] == "user"]
    assert user_msgs == ["concurrent-turn-2", "request-1"]


def test_16_websocket_and_rest_concurrent_writes_preserve_both():
    shared_kv: dict[str, dict] = {}
    store_ws, _ = _make_redis_store(shared_kv)
    store_rest, _ = _make_redis_store(shared_kv)
    cm_ws = ConversationManager(store=store_ws)
    cm_rest = ConversationManager(store=store_rest)

    mock_tts = AsyncMock(return_value={"audio_base64": base64.b64encode(b"AUDIO").decode("ascii"), "format": "audio/mpeg"})
    mock_llm = AsyncMock(return_value="REST उत्तर")
    mock_ctx = MagicMock()
    mock_ctx.process_turn.return_value = {
        "handled_deterministically": True,
        "response_text": "WS उत्तर",
        "speech_text": "WS उत्तर",
        "intent": "route_info",
    }
    mock_ctx.get_context.return_value = None

    client = TestClient(app)
    with patch("backend.app.api.websocket_routes.conversation_manager", cm_ws), \
         patch("backend.app.api.rest_routes.conversation_manager", cm_rest), \
         patch("backend.app.api.websocket_routes.tts_client.synthesize", mock_tts), \
         patch("backend.app.api.websocket_routes.context_engine", mock_ctx), \
         patch("backend.app.api.rest_routes.llm_client.generate_response", mock_llm):
        with client.websocket_connect("/ws/conversation") as ws:
            sid = ws.receive_json()["session_id"]

            # Simulate concurrent REST mutation against the live WebSocket session
            rest_resp = client.post("/api/chat", json={"session_id": sid, "message": "REST प्रश्न", "language": "mr-IN"})
            assert rest_resp.status_code == 200

            ws.send_json({"type": "text", "text": "WS प्रश्न", "language": "mr-IN"})
            assert ws.receive_json()["role"] == "user"
            assert ws.receive_json()["status"] == "thinking"
            assert ws.receive_json()["role"] == "assistant"
            assert ws.receive_json()["status"] == "speaking"
            assert ws.receive_json()["type"] == "audio"

            persisted = store_rest.get(sid)
            contents = [m["content"] for m in persisted.history]
            assert "REST प्रश्न" in contents
            assert "REST उत्तर" in contents
            assert "WS प्रश्न" in contents
            assert "WS उत्तर" in contents


def test_17_reset_versus_active_turn_aba_protection():
    shared_kv: dict[str, dict] = {}
    store, _ = _make_redis_store(shared_kv)
    cm = ConversationManager(store=store)

    s = cm.get_or_create_session("aba-reset-1")
    stale_snapshot, turn_1 = cm.mutate_and_save(s, lambda x: x.add_user_message("old-turn-1"))
    assert turn_1 == 1

    # Another worker resets session and then starts new turn 1 -> current_turn_id == 1 again!
    reset_s, _ = cm.mutate_and_save(s, lambda x: x.reset())
    after_reset_s, new_turn_1 = cm.mutate_and_save(reset_s, lambda x: x.add_user_message("fresh-turn-1"))
    assert new_turn_1 == 1

    # Stale turn attempts to save assistant reply via CAS expecting old state_version
    stale_snapshot.add_assistant_message("stale-assistant-reply", turn_id=turn_1)
    with pytest.raises(SessionConflictError):
        store.save_cas(
            stale_snapshot,
            expected_version=2,
            expected_generation=stale_snapshot.generation_id,
        )

    persisted = store.get("aba-reset-1")
    assert [m["content"] for m in persisted.history] == ["fresh-turn-1"]
    assert persisted.state_version == 4


def test_18_delete_and_recreate_same_id_rejects_old_generation():
    shared_kv: dict[str, dict] = {}
    store, _ = _make_redis_store(shared_kv)
    cm = ConversationManager(store=store)

    s_old = cm.get_or_create_session("recreate-1")
    old_gen = s_old.generation_id
    assert store.delete("recreate-1") is True

    s_new = cm.get_or_create_session("recreate-1")
    assert s_new.generation_id != old_gen

    # Stale worker still holding old incarnation cannot mutate or save over new incarnation
    with pytest.raises(SessionConflictError):
        cm.mutate_and_save(s_old, lambda x: x.add_user_message("zombie"))

    assert store.get("recreate-1").generation_id == s_new.generation_id
    assert store.get("recreate-1").history == []


# ------------------------------------------------------------------------------
# 19–22: WebRTC Cross-Worker Ownership, Cleanup & In-Flight Reconnect Serialization
# ------------------------------------------------------------------------------

@pytest.fixture
def webrtc_cas_harness(monkeypatch):
    """Dual-worker harness using two independent FakeLuaRedisClient-backed RedisSessionStores."""
    shared_kv: dict[str, dict] = {}
    store_a, client_a = _make_redis_store(shared_kv)
    store_b, client_b = _make_redis_store(shared_kv)

    webrtc_routes._active_peer_connections.clear()
    webrtc_routes._daily_ip_sessions.clear()

    class LocalPC:
        instances: list["LocalPC"] = []

        def __init__(self, configuration=None):
            self.connectionState = "new"
            self.iceGatheringState = "complete"
            self.localDescription = SimpleNamespace(sdp="v=0\r\nm=audio 9 UDP/TLS/RTP/SAVPF 111\r\n", type="answer")
            self.handlers: dict[str, list] = {}
            self.closed = False
            LocalPC.instances.append(self)

        def on(self, ev):
            def dec(fn):
                self.handlers.setdefault(ev, []).append(fn)
                return fn
            return dec

        def emit(self, ev, *args):
            for fn in self.handlers.get(ev, []):
                fn(*args)

        def addTrack(self, track):
            pass

        async def setRemoteDescription(self, offer):
            pass

        async def createAnswer(self):
            return self.localDescription

        async def setLocalDescription(self, ans):
            self.localDescription = ans

        async def close(self):
            self.closed = True
            self.connectionState = "closed"

    class LocalOutboundTrack:
        def __init__(self, sample_rate=48000):
            self.is_playing = False
            self.closed = False
            self.queued_duration_seconds = 0.0
            self.active_utterance_id = None

        def in_grace_period(self, s=1.2):
            return False

        def flush(self, force=False):
            return 0

        async def enqueue_audio_bytes(self, audio_bytes, utterance_id=None):
            pass

        def is_queue_empty(self):
            return True

        def close(self):
            self.closed = True

    class LocalReceiver:
        def __init__(self, track, on_speech_started, on_utterance_complete, **kwargs):
            self.on_speech_started = on_speech_started
            self.on_utterance_complete = on_utterance_complete
            self.stopped = False

        def start(self):
            pass

        async def stop(self):
            self.stopped = True

    class LocalDC:
        def __init__(self):
            self.label = "chat"
            self.readyState = "open"
            self.sent: list[dict] = []
            self.handlers: dict[str, list] = {}

        def on(self, ev):
            def dec(fn):
                self.handlers.setdefault(ev, []).append(fn)
                return fn
            return dec

        def send(self, txt: str):
            self.sent.append(json.loads(txt))

    recorded_calls: list[dict] = []
    fake_ctx = MagicMock()
    fake_ctx.process_turn.return_value = {
        "handled_deterministically": False,
        "intent": "general",
        "chat_text": "",
        "speech_text": "",
    }
    fake_ctx.get_context.return_value = None
    fake_tts = SimpleNamespace(synthesize=AsyncMock(return_value={"audio_bytes": b"AUD", "format": "audio/mp3"}))
    fake_llm = SimpleNamespace(generate_response=AsyncMock(return_value="उत्तर"))
    fake_live = SimpleNamespace(save_turn=lambda **kw: None)
    fake_calls = SimpleNamespace(record_call=lambda **kw: recorded_calls.append(kw))

    monkeypatch.setattr(webrtc_routes, "HAS_AIORTC", True)
    monkeypatch.setattr(webrtc_routes, "RTCPeerConnection", LocalPC)
    monkeypatch.setattr(webrtc_routes, "RTCSessionDescription", lambda sdp, type: SimpleNamespace(sdp=sdp, type=type))
    monkeypatch.setattr(webrtc_routes, "RTCConfiguration", lambda iceServers=None: SimpleNamespace(iceServers=iceServers))
    monkeypatch.setattr(webrtc_routes, "RTCIceServer", lambda urls=None: SimpleNamespace(urls=urls))
    monkeypatch.setattr(webrtc_routes, "CityLincAudioTrack", LocalOutboundTrack)
    monkeypatch.setattr(webrtc_routes, "InboundAudioReceiver", LocalReceiver)
    monkeypatch.setattr(webrtc_routes, "session_store", store_a)
    monkeypatch.setattr(webrtc_routes, "context_engine", fake_ctx)
    monkeypatch.setattr(webrtc_routes, "tts_client", fake_tts)
    monkeypatch.setattr(webrtc_routes, "llm_client", fake_llm)
    monkeypatch.setattr(webrtc_routes, "live_inspector", fake_live)
    monkeypatch.setattr(webrtc_routes, "call_storage", fake_calls)
    monkeypatch.setattr(webrtc_routes, "maybe_create_voice_complaint", lambda **kw: None)
    monkeypatch.setattr(webrtc_routes, "apply_voice_complaint_result", lambda r, s, c, l, f: (r, s))

    test_app = FastAPI()
    test_app.include_router(webrtc_routes.router)
    client = TestClient(test_app)

    yield {
        "client": client,
        "store_a": store_a,
        "client_a": client_a,
        "store_b": store_b,
        "client_b": client_b,
        "llm": fake_llm,
        "tts": fake_tts,
        "recorded_calls": recorded_calls,
        "LocalDC": LocalDC,
        "LocalPC": LocalPC,
    }

    for sid in list(webrtc_routes._active_peer_connections.keys()):
        client.post(f"/api/webrtc/close/{sid}")
    webrtc_routes._active_peer_connections.clear()


@pytest.mark.asyncio
async def test_19_worker_a_stale_webrtc_turn_cannot_commit_after_worker_b_reconnect(webrtc_cas_harness):
    h = webrtc_cas_harness
    llm_started = asyncio.Event()
    allow_finish = asyncio.Event()

    async def slow_llm(**kwargs):
        llm_started.set()
        await allow_finish.wait()
        return "जुने-WorkerA-उत्तर"

    h["llm"].generate_response = slow_llm

    # Worker A creates offer and starts Turn 1
    r_a = h["client"].post("/api/webrtc/offer", json={"sdp": "v=0", "type": "offer", "session_id": "rtc-takeover-1", "language": "mr-IN"})
    assert r_a.status_code == 200
    meta_a = webrtc_routes._active_peer_connections["rtc-takeover-1"]
    dc_a = h["LocalDC"]()
    meta_a["pc"].emit("datachannel", dc_a)
    turn_a_task = asyncio.create_task(meta_a["process_query"]("पहिला प्रश्न"))
    await asyncio.wait_for(llm_started.wait(), timeout=2.0)

    # Worker B handles reconnect /offer with same session_id, taking ownership of active_connection_id
    latest_for_b = h["store_b"].get("rtc-takeover-1")
    new_conn_id = "worker_b_conn_999"
    latest_for_b.extra_state["active_connection_id"] = new_conn_id
    latest_for_b.requested_language = "auto"
    h["store_b"].save_cas(
        latest_for_b,
        expected_version=latest_for_b.state_version,
        expected_generation=latest_for_b.generation_id,
    )
    version_after_b = h["store_b"].get("rtc-takeover-1").state_version

    # Worker A finishes LLM; ownership check rejects stale assistant persistence/TTS!
    allow_finish.set()
    await turn_a_task

    final = h["store_b"].get("rtc-takeover-1")
    assert final.state_version == version_after_b
    assert final.extra_state["active_connection_id"] == new_conn_id
    assert [m["role"] for m in final.history] == ["user"]
    assert h["tts"].synthesize.await_count == 0
    assert not any(m.get("type") == "transcript" and m.get("role") == "assistant" for m in dc_a.sent)


@pytest.mark.asyncio
async def test_20_old_cleanup_cannot_overwrite_new_worker_state(webrtc_cas_harness):
    h = webrtc_cas_harness
    r_a = h["client"].post("/api/webrtc/offer", json={"sdp": "v=0", "type": "offer", "session_id": "rtc-cleanup-race", "language": "mr-IN"})
    assert r_a.status_code == 200

    # Worker B reconnects and advances state to Turn 1 + active_connection_id = worker_b_conn
    b_sess = h["store_b"].get("rtc-cleanup-race")
    b_sess.extra_state["active_connection_id"] = "worker_b_conn"
    t = b_sess.add_user_message("worker-b-turn")
    b_sess.add_assistant_message("worker-b-reply", t)
    h["store_b"].save_cas(b_sess, expected_version=b_sess.state_version, expected_generation=b_sess.generation_id)
    v_before = h["store_b"].get("rtc-cleanup-race").state_version

    # Worker A later runs cleanup -> must skip touching storage, never overwrite Worker B, and still record metrics
    await webrtc_routes._cleanup_webrtc_session("rtc-cleanup-race")

    after = h["store_b"].get("rtc-cleanup-race")
    assert after.state_version == v_before
    assert after.extra_state["active_connection_id"] == "worker_b_conn"
    assert len(after.history) == 2
    assert len(h["recorded_calls"]) == 1


@pytest.mark.asyncio
async def test_21_same_worker_reconnect_waits_for_inflight_cleanup(webrtc_cas_harness):
    h = webrtc_cas_harness
    events: list[str] = []
    close_started = asyncio.Event()
    allow_close_finish = asyncio.Event()

    r1 = h["client"].post("/api/webrtc/offer", json={"sdp": "v=0", "type": "offer", "session_id": "rtc-reconn-wait", "language": "mr-IN"})
    assert r1.status_code == 200
    meta1 = webrtc_routes._active_peer_connections["rtc-reconn-wait"]
    orig_close = meta1["pc"].close

    async def slow_pc_close():
        events.append("cleanup_close_start")
        close_started.set()
        await allow_close_finish.wait()
        await orig_close()
        events.append("cleanup_close_end")

    meta1["pc"].close = slow_pc_close

    # Start cleanup directly on current event loop so _inflight_cleanups tracks it
    cleanup_task = asyncio.create_task(webrtc_routes._cleanup_webrtc_session("rtc-reconn-wait"))
    await asyncio.wait_for(close_started.wait(), timeout=2.0)

    # Start replacement /offer while cleanup is still blocking in slow_pc_close
    req = SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"))
    offer_req = webrtc_routes.WebRTCOfferRequest(sdp="v=0", type="offer", session_id="rtc-reconn-wait", language="hi-IN")
    offer_task = asyncio.create_task(webrtc_routes.handle_webrtc_offer(offer_req, req))
    await asyncio.sleep(0.05)

    # New offer must still be waiting on in-flight cleanup (not bound in _active_peer_connections yet)
    assert "rtc-reconn-wait" not in webrtc_routes._active_peer_connections

    allow_close_finish.set()
    await asyncio.wait_for(cleanup_task, timeout=2.0)
    ans = await asyncio.wait_for(offer_task, timeout=2.0)

    assert ans.status == "connected"
    assert events == ["cleanup_close_start", "cleanup_close_end"]
    assert "rtc-reconn-wait" in webrtc_routes._active_peer_connections
    assert h["store_a"].get("rtc-reconn-wait").requested_language == "hi-IN"


@pytest.mark.asyncio
async def test_22_redis_outage_during_cas_produces_no_false_success(webrtc_cas_harness):
    h = webrtc_cas_harness
    r1 = h["client"].post("/api/webrtc/offer", json={"sdp": "v=0", "type": "offer", "session_id": "rtc-cas-outage", "language": "mr-IN"})
    assert r1.status_code == 200
    meta = webrtc_routes._active_peer_connections["rtc-cas-outage"]
    dc = h["LocalDC"]()
    meta["pc"].emit("datachannel", dc)

    # Simulate Redis outage during Lua CAS eval
    h["client_a"].fail_eval_exc = ConnectionError("redis://:secret_pw@10.0.0.5:6379 down")
    await meta["process_query"]("बस १०१")

    assert h["tts"].synthesize.await_count == 0
    assert not any(m.get("type") == "transcript" for m in dc.sent)
    errors = [m for m in dc.sent if m.get("type") == "error"]
    assert len(errors) == 1
    assert errors[0]["code"] == "SESSION_STORE_UNAVAILABLE"
    assert "secret_pw" not in json.dumps(errors[0])
    assert dc.sent[-1] == {"type": "status", "status": "listening"}
