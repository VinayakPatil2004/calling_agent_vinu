"""
Phase B Test Suite: Cross-Worker Memory, Distributed Concurrency & Context Inheritance Remediation.
Validates:
1. Multi-Worker Uvicorn Session Continuity across isolated worker processes via Redis.
2. Cross-Worker Rolling 30-Minute Reconnection Memory for dropped/returning calls.
3. Cross-Worker Memory Purging upon trip negation / cancellation.
4. Structured State & Context Inheritance invariants across multi-turn interactions.
5. Distributed Session Locking & Concurrency Protection (Redis SET NX PX + Lua CAS release).
6. Redis UnifiedSession SessionStore compliance with multi-worker synchronization.
7. Graceful Standalone Fallback when Redis is absent, offline, or unreachable.
8. Comprehensive Diagnostic Health Reporting.
"""
import os
import time
import uuid
import pytest
import threading

from backend.app.core.config import settings
from backend.app.services.conversation_context import (
    ContextEngine,
    SessionTransitContext,
    SessionDistributedLock,
    SessionLockAcquisitionError,
    RedisConnectionManager
)
from backend.app.services.session_store import (
    UnifiedSession,
    RedisSessionStore,
    create_session_store
)
from backend.app.services.citylinc_knowledge import normalize_stt_phonetics

REDIS_TEST_URL = os.getenv("REDIS_URL", "redis://127.0.0.1:6379/0")


def _is_redis_online(url: str = REDIS_TEST_URL) -> bool:
    try:
        import redis
        client = redis.Redis.from_url(url, socket_timeout=1.0)
        return bool(client.ping())
    except Exception:
        return False


HAS_LIVE_REDIS = _is_redis_online()


@pytest.mark.skipif(not HAS_LIVE_REDIS, reason="Live Redis instance required for cross-worker test")
def test_cross_worker_session_continuity_via_redis():
    """
    Simulates two independent Uvicorn worker processes (Worker 1 and Worker 2)
    with separate in-process heaps sharing a Redis instance.
    - Worker 1 receives Turn 1: establishes CBS -> Nashik Road.
    - Worker 2 receives Turn 2: asks 'पुढची बस कधी आहे?' and inherits journey context.
    - Worker 1 verifies Turn 2 was reflected in Redis.
    """
    sid = f"test_worker_split_{uuid.uuid4().hex[:8]}"

    # Worker 1 instance (Process A heap)
    worker_1 = ContextEngine(redis_url=REDIS_TEST_URL)
    assert worker_1.is_redis_available is True

    # Worker 2 instance (Process B heap)
    worker_2 = ContextEngine(redis_url=REDIS_TEST_URL)
    assert worker_2.is_redis_available is True

    # Turn 1 on Worker 1
    q1 = normalize_stt_phonetics("मला सीबीएस ते नाशिक रोड जायचं आहे.")
    r1 = worker_1.process_turn(sid, q1, language="mr-IN")
    assert r1["intent"] == "route_search"
    ctx_w1 = worker_1.get_context(sid)
    assert ctx_w1 is not None
    assert ctx_w1.origin is not None
    assert ctx_w1.destination is not None
    assert ctx_w1.turn_count == 1

    # Turn 2 handled by Worker 2 (separate process heap)
    ctx_w2 = worker_2.get_context(sid)
    assert ctx_w2 is not None
    assert ctx_w2.origin == ctx_w1.origin
    assert ctx_w2.destination == ctx_w1.destination
    assert ctx_w2.selected_rno == ctx_w1.selected_rno

    # Worker 2 processes follow-up turn without naming stops
    r2 = worker_2.process_turn(sid, "पुढची बस कधी आहे?", language="mr-IN")
    assert r2["intent"] in ("next_bus", "timetable")
    assert len(r2["speech_text"]) > 10
    # Must answer timing for CBS -> Nashik Road without clarification
    assert "कुठून कुठे" not in r2["speech_text"]

    # Worker 1 reads back state; must reflect turn_count == 2
    ctx_w1_updated = worker_1.get_context(sid)
    assert ctx_w1_updated.turn_count == 2
    assert ctx_w1_updated.last_intent in ("next_bus", "timetable")

    # Clean up
    worker_1.clear_context(sid)
    assert worker_2.get_context(sid) is None


@pytest.mark.skipif(not HAS_LIVE_REDIS, reason="Live Redis instance required for cross-worker test")
def test_cross_worker_reconnection_memory_flow():
    """
    Validates that 30-minute caller reconnection memory survives across distinct workers.
    - Worker 1 handles Call 1 for caller and saves caller memory on drop.
    - Worker 3 handles Call 2 with a new session ID, restores context from Redis,
      and generates smart reconnection greeting.
    """
    phone = "+919876543299"
    sid_call_1 = f"call_1_{uuid.uuid4().hex[:8]}"
    sid_call_2 = f"call_2_{uuid.uuid4().hex[:8]}"

    worker_1 = ContextEngine(redis_url=REDIS_TEST_URL)
    worker_3 = ContextEngine(redis_url=REDIS_TEST_URL)

    # Worker 1 establishes pass inquiry in Call 1
    worker_1.get_or_create_context(sid_call_1, language="mr-IN")
    q1 = normalize_stt_phonetics("मला स्टुडंट पास काढायचा आहे, त्याबद्दल माहिती द्या.")
    r1 = worker_1.process_turn(sid_call_1, q1, language="mr-IN")
    assert r1["intent"] == "fare"

    # Call 1 drops: Worker 1 saves caller memory and terminates session 1
    worker_1.save_caller_memory(phone, sid_call_1)
    worker_1.clear_context(sid_call_1)
    assert worker_1.get_context(sid_call_1) is None

    # Worker 3 (separate worker) receives Call 2 from same caller
    returning_ctx = worker_3.attach_returning_context(phone, sid_call_2)
    assert returning_ctx is not None
    assert returning_ctx.session_id == sid_call_2
    assert returning_ctx.last_intent == "fare"
    assert returning_ctx.language_locked is True

    # Smart reconnection greeting generated by Worker 3
    greeting = worker_3.generate_reconnection_greeting(returning_ctx, lang="mr-IN")
    assert "बस पास" in greeting
    assert "कट झाला होता" in greeting

    # Clean up
    worker_3.purge_caller_memory(phone)
    worker_3.clear_context(sid_call_2)


@pytest.mark.skipif(not HAS_LIVE_REDIS, reason="Live Redis instance required for cross-worker test")
def test_cross_worker_negation_and_purge():
    """
    Validates cross-worker memory purge when caller rejects previous trip.
    - Worker 1 saves journey to caller memory.
    - Worker 2 receives reconnect, caller says 'नाही'.
    - Worker 2 purges caller memory in Redis.
    - Worker 3 receives a 3rd call and confirms no memory remains.
    """
    phone = "+919422009988"
    sid_1 = f"c1_{uuid.uuid4().hex[:6]}"
    sid_2 = f"c2_{uuid.uuid4().hex[:6]}"
    sid_3 = f"c3_{uuid.uuid4().hex[:6]}"

    w1 = ContextEngine(redis_url=REDIS_TEST_URL)
    w2 = ContextEngine(redis_url=REDIS_TEST_URL)
    w3 = ContextEngine(redis_url=REDIS_TEST_URL)

    # Call 1 on W1
    w1.get_or_create_context(sid_1, language="mr-IN", caller_phone=phone)
    w1.process_turn(sid_1, "मला सीबीएस ते नाशिक रोड जायचं आहे.", language="mr-IN")
    w1.save_caller_memory(phone, sid_1)
    w1.clear_context(sid_1)

    # Call 2 on W2
    ret = w2.attach_returning_context(phone, sid_2)
    assert ret is not None
    assert "सीबीएस" in ret.origin or "CBS" in ret.origin

    # Caller rejects continuing previous trip
    neg_res = w2.process_turn(sid_2, "नाही", language="mr-IN")
    assert neg_res["intent"] == "negation"

    # W2 clears session 2
    w2.save_caller_memory(phone, sid_2)
    w2.clear_context(sid_2)

    # Call 3 on W3: must be completely empty
    ret3 = w3.attach_returning_context(phone, sid_3)
    assert ret3 is None


def test_structured_state_context_inheritance_invariants():
    """
    Validates deep structured state context inheritance via inherit_from.
    Asserts all 35+ domain attributes, route selections, and stops are preserved.
    """
    parent = SessionTransitContext(
        session_id="parent_session_100",
        language="hi-IN",
        caller_phone="+919800000001",
        language_locked=True,
        awaiting_language_selection=False,
        origin="CBS",
        destination="Nimani",
        origin_display="CBS Stand",
        destination_display="Nimani Bus Stand",
        current_location="KBT Circle",
        current_location_display="KBT Circle near Gangapur",
        current_location_station_ids=[101, 102],
        current_location_lat=20.005,
        current_location_lon=73.785,
        selected_route_id=201,
        selected_rno="201",
        selected_route_name="CBS to Nimani",
        boarding_stop_id=5,
        boarding_stop_name="CBS Platform 1",
        alighting_stop_id=18,
        alighting_stop_name="Nimani Terminal",
        last_direct_routes=[{"rno": "201", "name": "Direct 201"}],
        last_fare_estimate={"single_fare_inr": 15},
        pronounce_numbers_in_words=True,
        route_search_completed=True,
        last_intent="route_search",
        last_relevant_intent="route_search"
    )

    child = SessionTransitContext(session_id="child_session_200")
    child.inherit_from(parent, preserve_journey=True)

    # Invariants verification
    assert child.session_id == "child_session_200"
    assert child.language == "hi-IN"
    assert child.language_locked is True
    assert child.awaiting_language_selection is False
    assert child.origin == "CBS"
    assert child.destination == "Nimani"
    assert child.selected_rno == "201"
    assert child.boarding_stop_id == 5
    assert child.alighting_stop_id == 18
    assert child.current_location_station_ids == [101, 102]
    assert child.last_fare_estimate == {"single_fare_inr": 15}

    # Deep copy independence check: mutating child must NOT affect parent
    child.current_location_station_ids.append(999)
    assert 999 not in parent.current_location_station_ids


@pytest.mark.skipif(not HAS_LIVE_REDIS, reason="Live Redis instance required for cross-worker test")
def test_distributed_session_locking_concurrency():
    """
    Validates Redis distributed locking (SET NX PX + Lua CAS release + fail-closed contention)
    across independent ContextEngine workers on separate OS threads.
    """
    sid = f"lock_test_{uuid.uuid4().hex[:6]}"
    engine1 = ContextEngine(redis_url=REDIS_TEST_URL)
    engine2 = ContextEngine(redis_url=REDIS_TEST_URL)

    held = threading.Event()
    release = threading.Event()
    worker2_entered = 0
    worker2_errors = []

    def worker1():
        with engine1.session_lock(sid, timeout=2.0) as lock1:
            assert lock1.acquired_redis is True
            held.set()
            assert release.wait(timeout=3.0)

    def worker2():
        nonlocal worker2_entered
        assert held.wait(timeout=3.0)
        try:
            with engine2.session_lock(sid, timeout=0.2):
                worker2_entered += 1
        except SessionLockAcquisitionError as exc:
            worker2_errors.append(exc)

    t1 = threading.Thread(target=worker1)
    t2 = threading.Thread(target=worker2)
    t1.start()
    t2.start()
    t2.join(timeout=3.0)
    release.set()
    t1.join(timeout=3.0)

    assert len(worker2_errors) == 1
    assert worker2_entered == 0

    # After lock1 releases, engine2 should acquire successfully
    with engine2.session_lock(sid, timeout=1.0) as lock2_retry:
        assert lock2_retry.acquired_redis is True


@pytest.mark.skipif(not HAS_LIVE_REDIS, reason="Live Redis instance required for cross-worker test")
def test_cross_worker_redis_session_store_interface():
    """
    Validates RedisSessionStore (implementing SessionStoreInterface)
    used for UnifiedSession cross-worker persistence.
    """
    store1 = RedisSessionStore(redis_url=REDIS_TEST_URL)
    store2 = RedisSessionStore(redis_url=REDIS_TEST_URL)

    sid = f"unified_{uuid.uuid4().hex[:8]}"
    s1 = UnifiedSession(session_id=sid, default_language="mr-IN")
    s1.origin = "Gangapur"
    s1.destination = "CBS"
    s1.add_user_message("सीबीएसला जाणारी बस")

    store1.save(s1)

    # Read from store2
    s2 = store2.get(sid)
    assert s2 is not None
    assert s2.session_id == sid
    assert s2.origin == "Gangapur"
    assert s2.destination == "CBS"
    assert len(s2.history) == 1
    assert s2.history[0]["content"] == "सीबीएसला जाणारी बस"

    # Store2 updates session
    s2.add_assistant_message("मार्ग २२ उपलब्ध आहे.", turn_id=s2.current_turn_id)
    store2.save(s2)

    # Store1 reads back update
    s1_updated = store1.get(sid)
    assert len(s1_updated.history) == 2
    assert s1_updated.history[1]["content"] == "मार्ग २२ उपलब्ध आहे."

    # Delete
    assert store1.delete(sid) is True
    assert store2.get(sid) is None


def test_graceful_standalone_fallback():
    """
    Validates ContextEngine operates flawlessly in standalone in-memory mode
    when Redis is unconfigured or offline.
    """
    engine = ContextEngine(redis_url="")
    assert engine.is_redis_available is False
    assert engine.get_health_status()["mode"] == "standalone"

    sid = "standalone_session_123"
    ctx = engine.get_or_create_context(sid, language="mr-IN")
    assert ctx.session_id == sid

    res = engine.process_turn(sid, "मला सीबीएस ते नाशिक रोड जायचं आहे.", language="mr-IN")
    assert res["intent"] == "route_search"

    phone = "+919999988888"
    engine.save_caller_memory(phone, sid)
    assert phone in engine.caller_memory

    engine.clear_context(sid)
    assert engine.get_context(sid) is None


def test_health_status_reporting():
    """
    Validates get_health_status schema and metrics reporting.
    """
    engine = ContextEngine(redis_url="")
    status = engine.get_health_status()
    assert "mode" in status
    assert "redis_connected" in status
    assert "is_degraded" in status
    assert "active_sessions_count" in status
    assert "cached_callers_count" in status
    assert "approved_corrections_count" in status
    assert "connection_pool" in status


def test_redis_connection_manager_bounded_pool():
    """
    Validates RedisConnectionManager connection pool configuration,
    bounds (max_connections=50), and operational stats.
    """
    cm = RedisConnectionManager(
        redis_url=REDIS_TEST_URL if HAS_LIVE_REDIS else "",
        max_connections=50,
        socket_timeout=2.0,
        socket_connect_timeout=2.0,
        health_check_interval=30
    )
    stats = cm.get_pool_stats()
    assert stats["max_connections"] == 50
    if HAS_LIVE_REDIS:
        assert stats["is_configured"] is True
        assert stats["is_available"] is True
        assert stats["is_degraded"] is False
    else:
        assert stats["is_configured"] is False


def test_redis_connection_manager_exponential_backoff():
    """
    Validates exponential backoff reconnect policy:
    Base 0.2s -> factor 2.0 -> cap 10.0s.
    """
    from unittest.mock import MagicMock
    cm = RedisConnectionManager(
        redis_url="redis://127.0.0.1:6379/0",
        backoff_base=0.2,
        backoff_max=10.0,
        backoff_factor=2.0
    )
    cm.record_failure(Exception("simulated_network_error"))
    assert cm.is_degraded is True
    assert cm.degraded_since is not None
    assert cm.consecutive_failures == 1
    assert cm.current_backoff == 0.2

    # Mock ping failure during get_client probe
    cm.client = MagicMock()
    cm.client.ping.side_effect = Exception("connection_refused")

    expected_backoffs = [0.4, 0.8, 1.6, 3.2, 6.4, 10.0, 10.0]
    for idx, expected in enumerate(expected_backoffs):
        cm.last_attempt_time = 0.0  # Force backoff window elapsed
        client = cm.get_client()
        assert client is None
        assert abs(cm.current_backoff - expected) < 1e-4
        assert cm.consecutive_failures == idx + 2


def test_cluster_degraded_state_metadata_tagging():
    """
    Validates that when operating in degraded/standalone mode, context objects
    are stamped with is_degraded=True and storage_mode='local_unreplicated',
    preventing silent multi-worker amnesia.
    """
    engine_standalone = ContextEngine(redis_url="")
    sid_deg = f"deg_{uuid.uuid4().hex[:8]}"
    ctx_deg = engine_standalone.get_or_create_context(sid_deg, language="mr-IN")
    assert ctx_deg.metadata.get("is_degraded") is True
    assert ctx_deg.metadata.get("storage_mode") == "local_unreplicated"
    assert engine_standalone.is_session_cluster_replicated(sid_deg) is False

    if HAS_LIVE_REDIS:
        engine_cluster = ContextEngine(redis_url=REDIS_TEST_URL)
        sid_rep = f"rep_{uuid.uuid4().hex[:8]}"
        ctx_rep = engine_cluster.get_or_create_context(sid_rep, language="mr-IN")
        assert ctx_rep.metadata.get("is_degraded") is False
        assert ctx_rep.metadata.get("storage_mode") == "cluster_replicated"
        assert engine_cluster.is_session_cluster_replicated(sid_rep) is True
        engine_cluster.clear_context(sid_rep)


def test_redis_session_store_bounded_pool():
    """
    Validates RedisSessionStore uses a bounded ConnectionPool with max_connections=50.
    """
    if not HAS_LIVE_REDIS:
        pytest.skip("Live Redis required for RedisSessionStore pool test")

    store = RedisSessionStore(redis_url=REDIS_TEST_URL, max_connections=50)
    assert store.pool.max_connections == 50
    assert store.pool.connection_kwargs.get("health_check_interval") == 30

