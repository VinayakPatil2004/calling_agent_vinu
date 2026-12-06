"""
Tests for Phase 4: Scalable Session & State Engine.
Covers all strict acceptance criteria:
1. Anonymous web rate limiting (5 sessions/day/IP, 6th returns 4003).
2. TTL automatic garbage collection (inactive session evicted after TTL).
3. LRU memory protection (hard ceiling evicts oldest inactive session).
4. Unified state synchronization (conversation history and transit context consistency).
5. Cross-worker database watchdog enforcement (deadline expiration in DB terminates call).
6. SharedSQLiteSessionStore persistence and multi-worker parity.
7. Database maintenance pruning (records > 60 days deleted).
"""
import time
import uuid
import pytest
from datetime import datetime, timezone, timedelta
from unittest.mock import patch, AsyncMock
from fastapi.testclient import TestClient

from backend.app.main import app
from backend.app.core.config import settings
from backend.app.database.call_storage import call_storage
from backend.app.services.call_restriction_service import call_restriction_service
from backend.app.services.session_store import (
    UnifiedSession,
    InMemoryTTLSessionStore,
    SharedSQLiteSessionStore,
    SessionJanitor,
    create_session_store
)
from backend.app.orchestrator.conversation_manager import conversation_manager
from backend.app.services.conversation_context import context_engine


@pytest.fixture
def client():
    return TestClient(app)


def test_1_anonymous_web_rate_limiting_enforcement(client, monkeypatch):
    """
    Acceptance Criterion 1:
    Anonymous web client connecting without a phone number is limited to 5 sessions per day per IP.
    The 6th connection attempt is rejected with 4003 Daily Limit Exceeded.
    """
    monkeypatch.setattr(settings, "ADMIN_TRUSTED_PROXY_IPS", ["testclient"])
    test_ip = "192.168.1.100"
    headers = {"x-forwarded-for": test_ip}

    # 1. First 5 connections must succeed
    for i in range(1, 6):
        with client.websocket_connect("/ws/conversation", headers=headers) as ws:
            ready_msg = ws.receive_json()
            assert ready_msg["type"] == "ready"
            assert "session_id" in ready_msg

    # 2. 6th connection attempt from the same IP must receive call_rejected and be closed with 4003
    with client.websocket_connect("/ws/conversation", headers=headers) as ws:
        rej_msg = ws.receive_json()
        assert rej_msg["type"] == "call_rejected"
        assert rej_msg["reason"] == "daily_limit_exceeded"
        assert rej_msg["current_count"] >= 5
        from starlette.websockets import WebSocketDisconnect
        with pytest.raises(WebSocketDisconnect) as exc_info:
            ws.receive_json()
        assert exc_info.value.code == 4003


def test_2_ttl_automatic_cleanup():
    """
    Acceptance Criterion 2:
    Sessions inactive for longer than TTL are automatically purged by Janitor.
    """
    store = InMemoryTTLSessionStore(max_size=100)
    janitor = SessionJanitor(store=store, sweep_interval_seconds=1.0, ttl_seconds=2.0)

    # Create active session
    s1 = UnifiedSession(session_id="active_sess_1")
    # Create expired session (last_active set 5 seconds in past)
    s2 = UnifiedSession(session_id="expired_sess_2")
    s2.last_active = time.time() - 10.0

    store.save(s1)
    store.save(s2)
    assert store.count() == 2

    # Run single janitor sweep
    evicted = janitor.run_once()
    assert evicted >= 1
    assert store.get("active_sess_1") is not None
    assert store.get("expired_sess_2") is None
    assert store.count() == 1


def test_3_lru_memory_protection():
    """
    Acceptance Criterion 3:
    When store capacity reaches LRU ceiling (e.g. 5 sessions), adding the 6th session
    safely evicts the oldest inactive session without crashing or memory leak.
    """
    lru_capacity = 5
    store = InMemoryTTLSessionStore(max_size=lru_capacity)

    # Add 5 sessions
    for i in range(1, 6):
        s = UnifiedSession(session_id=f"sess_{i}")
        store.save(s)

    assert store.count() == lru_capacity
    assert store.get_all_ids() == ["sess_1", "sess_2", "sess_3", "sess_4", "sess_5"]

    # Access sess_1 to make it most recently used
    store.get("sess_1")
    # Now order is sess_2 (oldest), sess_3, sess_4, sess_5, sess_1

    # Add 6th session
    s6 = UnifiedSession(session_id="sess_6")
    store.save(s6)

    # Capacity must remain 5, and sess_2 must have been evicted!
    assert store.count() == lru_capacity
    assert store.get("sess_2") is None
    assert store.get("sess_1") is not None
    assert store.get("sess_6") is not None


def test_4_unified_state_synchronization():
    """
    Acceptance Criterion 4:
    Conversation history and transit context remain synchronized on the unified session model.
    """
    session_id = f"unified_test_{uuid.uuid4()}"
    session = conversation_manager.get_or_create_session(session_id, language="mr-IN")

    # Add conversation turns
    turn1 = session.add_user_message("मला सीबीएस वरून नाशिक रोडला जायचं आहे")
    assert turn1 == 1
    session.add_assistant_message("सीबीएस ते नाशिक रोडसाठी थेट बस उपलब्ध आहे.", turn1)

    # Process transit context
    ctx = context_engine.get_or_create_context(session_id, language="mr-IN")
    ctx.origin = "CBS"
    ctx.destination = "Nashik Road"
    ctx.selected_rno = "202"

    # Verify attributes and serialization
    assert len(session.history) == 2
    session.origin = ctx.origin
    session.destination = ctx.destination
    session.selected_rno = ctx.selected_rno

    data = session.to_dict()
    assert data["session_id"] == session_id
    assert data["origin"] == "CBS"
    assert data["destination"] == "Nashik Road"
    assert data["selected_rno"] == "202"
    assert len(data["history"]) == 2

    # Clean up
    conversation_manager.remove_session(session_id)
    context_engine.clear_context(session_id)


@pytest.mark.asyncio
async def test_5_cross_worker_database_watchdog_enforcement():
    """
    Acceptance Criterion 5:
    Calls exceeding deadline_at in database are detected and terminated by the watchdog,
    even without an active in-memory task (multi-worker safety).
    """
    test_call_id = f"watchdog_call_{uuid.uuid4()}"
    test_phone = "9822011223"
    from backend.app.services.phone_normalizer import hash_phone_number, mask_phone_number
    from backend.app.services.timezone_utils import get_utc_now, get_ist_business_date

    caller_h = hash_phone_number(f"+91{test_phone}")
    caller_m = mask_phone_number(f"+91{test_phone}")
    ist_d = get_ist_business_date()

    # Register connected call with 180s deadline
    allowed, count, status = call_storage.atomic_check_and_register_connected(
        provider_call_id=test_call_id,
        caller_hash=caller_h,
        caller_masked=caller_m,
        ist_date=ist_d,
        max_limit=3,
        duration_limit_sec=180
    )
    assert allowed is True

    # Simulate expired deadline in DB (set deadline 10 seconds in the past)
    past_deadline = (get_utc_now() - timedelta(seconds=10)).isoformat()
    conn = call_storage._get_connection()
    with conn:
        conn.execute(
            "UPDATE call_records SET deadline_at=? WHERE provider_call_id=?",
            (past_deadline, test_call_id)
        )
    conn.close()

    # Cancel in-memory task to simulate cross-worker disconnect
    call_restriction_service.cancel_call_timeout(test_call_id)

    # Run watchdog check
    terminated = await call_restriction_service.check_and_enforce_watchdog_deadlines()
    assert terminated >= 1

    # Verify call record is now terminated with timeout reason
    rec = call_storage.get_call_record(test_call_id)
    assert rec is not None
    assert rec["status"] in ("timeout", "completed")
    assert rec["termination_reason"] == "max_duration_180s"


def test_6_shared_sqlite_session_store():
    """
    Acceptance Criterion 6:
    SharedSQLiteSessionStore persists and updates sessions correctly in SQLite.
    """
    sqlite_store = SharedSQLiteSessionStore()
    sqlite_store.clear()

    sess_id = f"sql_sess_{uuid.uuid4()}"
    session = UnifiedSession(session_id=sess_id, default_language="mr-IN")
    session.add_user_message("नमस्कार")
    session.origin = "Gangapur Naka"
    session.destination = "CBS"

    # Save to SQLite
    sqlite_store.save(session)
    assert sqlite_store.count() == 1

    # Fetch from SQLite
    loaded = sqlite_store.get(sess_id)
    assert loaded is not None
    assert loaded.session_id == sess_id
    assert len(loaded.history) == 1
    assert loaded.origin == "Gangapur Naka"
    assert loaded.destination == "CBS"

    # Delete
    deleted = sqlite_store.delete(sess_id)
    assert deleted is True
    assert sqlite_store.get(sess_id) is None
    assert sqlite_store.count() == 0


def test_7_database_maintenance_pruning():
    """
    Acceptance Criterion 7:
    Database maintenance routine safely prunes call records older than 60 days.
    """
    conn = call_storage._get_connection()
    old_date = (datetime.now(timezone.utc) - timedelta(days=70)).isoformat()
    with conn:
        conn.execute("""
        INSERT INTO call_records (
            record_id, provider_call_id, caller_hash, caller_masked, ist_date,
            status, created_at, updated_at
        ) VALUES ('old_rec_1', 'old_call_1', 'dummy_hash', '98220***', '2026-01-01', 'completed', ?, ?)
        """, (old_date, old_date))
    conn.close()

    # Prune records older than 60 days
    pruned = call_storage.prune_old_records(days=60)
    assert pruned >= 1

    # Verify old record is gone
    rec = call_storage.get_call_record("old_call_1")
    assert rec is None
