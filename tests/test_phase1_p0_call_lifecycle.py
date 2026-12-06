"""
Phase 1 — P0 Call Lifecycle Remediation Regression Suite.

Covers non-live, isolated verification for:
1. Pre-check rejection lifecycle (accepted, rejected, duplicate, concurrent).
2. Termination & disconnect handling (authenticated, anonymous public/loopback,
   repeated, unconnected, unknown-session no-phantom, concurrent).
3. Watchdog & SessionJanitor startup, repeated startup, shutdown cancellation, and exception recovery.
4. Timeout recovery & bounded duration correctness (stale overdue, recent active, sub-second,
   missing/invalid timestamps, negative-duration prevention, repeated & concurrent recovery).
"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import json
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from backend.app.database.call_storage import CallStorageEngine
from backend.app.main import app
from backend.app.services.call_restriction_service import (
    CallRestrictionService,
    call_restriction_service,
)
from backend.app.services.phone_normalizer import hash_phone_number, mask_phone_number
from backend.app.services.session_store import InMemoryTTLSessionStore, SessionJanitor, session_janitor
from backend.app.services.timezone_utils import get_ist_business_date, get_utc_now


@pytest.fixture()
def isolated_call_service(tmp_path: Path):
    """Provides a CallRestrictionService backed strictly by an isolated temporary SQLite DB."""
    db_file = tmp_path / "phase1_isolated.db"
    storage = CallStorageEngine(db_path=db_file)
    svc = CallRestrictionService(storage=storage)
    yield svc, storage
    svc.cancel_all_timeouts()
    svc.stop_watchdog_loop()


@pytest.fixture()
def patched_app_storage(tmp_path: Path):
    """
    Temporarily swaps the singleton call_restriction_service.storage to an isolated temp SQLite DB
    so HTTP/WebSocket endpoint tests never mutate data/call_records.db.
    """
    db_file = tmp_path / "phase1_app_isolated.db"
    temp_storage = CallStorageEngine(db_path=db_file)
    orig_storage = call_restriction_service.storage
    call_restriction_service.storage = temp_storage
    try:
        yield call_restriction_service, temp_storage
    finally:
        call_restriction_service.cancel_all_timeouts()
        call_restriction_service.storage = orig_storage


# ==============================================================================
# PHASE 1: PRE-CHECK REJECTION LIFECYCLE TESTS
# ==============================================================================


def test_precheck_accepted_vs_rejected_and_duplicate_voicelink(patched_app_storage):
    _, storage = patched_app_storage
    client = TestClient(app)
    caller = "+919876511101"
    ch = hash_phone_number(caller)
    cm = mask_phone_number(caller)
    today = get_ist_business_date()

    # 1. Accepted attempt logs 'initiated' (counter remains 0)
    resp_ok = client.post(
        "/api/telephony/exotel/incoming",
        json={"CallSid": "p1_ok_call_1", "CallFrom": caller},
    )
    assert resp_ok.status_code == 200
    assert resp_ok.json()["action"] == "connect"
    rec_ok = storage.get_call_record("p1_ok_call_1")
    assert rec_ok is not None
    assert rec_ok["status"] == "initiated"
    assert storage.get_connected_count(ch, today) == 0

    # Reach daily limit (3)
    for idx in range(3):
        allowed, _, _ = storage.atomic_check_and_register_connected(
            f"p1_seed_{idx}", ch, cm, today, max_limit=3, duration_limit_sec=180
        )
        assert allowed is True

    # 2. Rejected pre-check on /api/telephony/exotel/incoming MUST NOT stay 'initiated'
    resp_rej = client.post(
        "/api/telephony/exotel/incoming",
        json={"CallSid": "p1_rej_call_4", "CallFrom": caller},
    )
    assert resp_rej.status_code == 200
    assert resp_rej.json()["action"] == "reject"
    rec_rej = storage.get_call_record("p1_rej_call_4")
    assert rec_rej is not None
    assert rec_rej["status"] == "rejected_limit"
    assert rec_rej["termination_reason"] == "daily_limit_exceeded"
    assert rec_rej["duration_seconds"] == 0.0

    # 3. Duplicate incoming webhook for same rejected CallSid remains rejected_limit
    resp_dup = client.post(
        "/api/telephony/exotel/incoming",
        json={"CallSid": "p1_rej_call_4", "CallFrom": caller},
    )
    assert resp_dup.status_code == 200
    assert storage.get_call_record("p1_rej_call_4")["status"] == "rejected_limit"

    # 4. Rejected pre-check on /api/telephony/inbound MUST also write 'rejected_limit'
    resp_tel_rej = client.post(
        "/api/telephony/inbound",
        json={"CallSid": "p1_tel_rej_5", "From": caller},
    )
    assert resp_tel_rej.status_code == 200
    assert resp_tel_rej.json()["action"] == "reject"
    rec_tel = storage.get_call_record("p1_tel_rej_5")
    assert rec_tel is not None
    assert rec_tel["status"] == "rejected_limit"

    # 5. Late atomic_check_and_register_connected with already rejected CallSid must stay rejected
    late_allowed, _, late_status = storage.atomic_check_and_register_connected(
        "p1_rej_call_4", ch, cm, today, max_limit=10, duration_limit_sec=180
    )
    assert late_allowed is False
    assert late_status == "daily_limit_exceeded"


def test_precheck_rejection_concurrent_attempts_safe(isolated_call_service):
    _, storage = isolated_call_service
    caller = "+919876511102"
    ch = hash_phone_number(caller)
    cm = mask_phone_number(caller)
    today = get_ist_business_date()

    def _reject_call(idx: int) -> bool:
        return storage.record_precheck_rejection(
            provider_call_id="p1_conc_rej_same" if idx % 2 == 0 else f"p1_conc_rej_{idx}",
            caller_hash=ch,
            caller_masked=cm,
            ist_date=today,
            termination_reason="daily_limit_exceeded",
            status="rejected_limit",
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_reject_call, range(12)))

    assert all(results)
    rec_same = storage.get_call_record("p1_conc_rej_same")
    assert rec_same is not None
    assert rec_same["status"] == "rejected_limit"


# ==============================================================================
# PHASE 2: CALL TERMINATION & DISCONNECT HANDLING TESTS
# ==============================================================================


def test_anonymous_and_authenticated_websocket_disconnect_handling(patched_app_storage, monkeypatch):
    _, storage = patched_app_storage
    monkeypatch.setattr("backend.app.core.config.settings.ADMIN_TRUSTED_PROXY_IPS", ["testclient"])
    client = TestClient(app)

    # 1. Anonymous browser with public IP -> creates 'connected' row and MUST close on disconnect
    with client.websocket_connect(
        "/ws/conversation",
        headers={"x-forwarded-for": "203.0.113.42"},
    ) as ws_anon:
        ready = ws_anon.receive_json()
        assert ready["type"] == "ready"
        anon_sid = ready["session_id"]
        rec_mid = storage.get_call_record(anon_sid)
        assert rec_mid is not None
        assert rec_mid["status"] == "connected"

    rec_after = storage.get_call_record(anon_sid)
    assert rec_after is not None
    assert rec_after["status"] == "completed"
    assert rec_after["termination_reason"] == "client_disconnect"
    assert rec_after["disconnected_at"] is not None

    # 2. Anonymous loopback browser -> no DB row created during or after disconnect (no phantom calls)
    with client.websocket_connect("/ws/conversation") as ws_local:
        ready_local = ws_local.receive_json()
        local_sid = ready_local["session_id"]
        assert storage.get_call_record(local_sid) is None
    assert storage.get_call_record(local_sid) is None

    # 3. Authenticated caller WebSocket -> closes cleanly as 'completed'
    auth_phone = "+919876511103"
    with client.websocket_connect(f"/ws/conversation?caller_id={auth_phone}") as ws_auth:
        ready_auth = ws_auth.receive_json()
        auth_sid = ready_auth["session_id"]
        assert storage.get_call_record(auth_sid)["status"] == "connected"

    rec_auth_after = storage.get_call_record(auth_sid)
    assert rec_auth_after["status"] == "completed"
    assert rec_auth_after["termination_reason"] == "client_disconnect"


def test_voicelink_ws_prestart_rejection_and_disconnect_lifecycle(patched_app_storage):
    _, storage = patched_app_storage
    client = TestClient(app)
    caller = "+919876511104"
    ch = hash_phone_number(caller)
    cm = mask_phone_number(caller)
    today = get_ist_business_date()

    # Pre-seed an 'initiated' record via incoming webhook
    resp = client.post(
        "/api/telephony/exotel/incoming",
        json={"CallSid": "p1_ws_prestart", "CallFrom": caller},
    )
    assert resp.status_code == 200
    assert storage.get_call_record("p1_ws_prestart")["status"] == "initiated"

    # Connect WS and disconnect immediately before sending 'start' event
    with client.websocket_connect(f"/api/telephony/exotel/stream?call_sid=p1_ws_prestart&caller={caller}"):
        pass

    rec = storage.get_call_record("p1_ws_prestart")
    assert rec["status"] == "abandoned"
    assert rec["termination_reason"] == "pre_start_disconnect"
    assert rec["duration_seconds"] == 0.0

    # Pre-seed initiated call, then exhaust quota before WS 'start' runs -> closes 4003 as 'rejected_limit'
    client.post("/api/telephony/exotel/incoming", json={"CallSid": "p1_ws_late_rej", "CallFrom": caller})
    for i in range(3):
        storage.atomic_check_and_register_connected(f"p1_s_{i}", ch, cm, today, max_limit=3, duration_limit_sec=180)

    with patch("backend.app.api.voicelink_routes.tts_client.synthesize", return_value={"audio_base64": ""}):
        with client.websocket_connect(f"/api/telephony/exotel/stream?call_sid=p1_ws_late_rej&caller={caller}") as ws:
            ws.send_text(json.dumps({"event": "start", "start": {"call_sid": "p1_ws_late_rej", "from": caller}}))
            seen_stop = False
            for _ in range(200):
                msg = ws.receive_json()
                if msg.get("event") == "stop":
                    seen_stop = True
                    break
            assert seen_stop is True

    rec_late = storage.get_call_record("p1_ws_late_rej")
    assert rec_late["status"] == "rejected_limit"
    assert rec_late["termination_reason"] == "daily_limit_exceeded"


def test_termination_idempotency_no_phantoms_and_concurrency(isolated_call_service):
    svc, storage = isolated_call_service
    caller = "+919876511105"
    ch = hash_phone_number(caller)
    cm = mask_phone_number(caller)
    today = get_ist_business_date()

    # Unknown session never creates a phantom record
    ok_unk, dur_unk, code_unk = storage.record_call_termination("unknown_call_999", "normal_hangup")
    assert ok_unk is False
    assert dur_unk == 0.0
    assert code_unk == "call_not_found"
    assert storage.get_call_record("unknown_call_999") is None

    # Rejected limit row must NOT be overwritten by a duplicate disconnect
    storage.record_precheck_rejection("call_perm_rej", ch, cm, today, "daily_limit_exceeded", "rejected_limit")
    ok_dup, _, code_dup = storage.record_call_termination("call_perm_rej", "normal_hangup")
    assert ok_dup is True
    assert code_dup == "already_terminated"
    assert storage.get_call_record("call_perm_rej")["status"] == "rejected_limit"

    # Unconnected carrier failure/busy on 'initiated' must become 'failed'/'abandoned', not 'completed'
    storage.record_incoming_attempt("call_busy_1", ch, cm, today)
    storage.record_call_termination("call_busy_1", "unconnected_busy")
    assert storage.get_call_record("call_busy_1")["status"] == "abandoned"

    storage.record_incoming_attempt("call_fail_1", ch, cm, today)
    storage.record_call_termination("call_fail_1", "unconnected_failed")
    assert storage.get_call_record("call_fail_1")["status"] == "failed"

    # Concurrent disconnect events on one active call -> strictly idempotent
    storage.atomic_check_and_register_connected("call_conc_disc", ch, cm, today, max_limit=3, duration_limit_sec=180)
    with ThreadPoolExecutor(max_workers=6) as pool:
        outcomes = list(
            pool.map(lambda _: svc.register_call_disconnect("call_conc_disc", "carrier_disconnect"), range(8))
        )
    terminated_cnt = sum(1 for o in outcomes if o.status == "terminated")
    already_cnt = sum(1 for o in outcomes if o.status == "already_terminated")
    assert terminated_cnt == 1
    assert already_cnt == 7
    assert storage.get_call_record("call_conc_disc")["status"] == "completed"


# ==============================================================================
# PHASE 3: WATCHDOG & SESSION JANITOR STARTUP/SHUTDOWN TESTS
# ==============================================================================


@pytest.mark.asyncio
async def test_watchdog_and_janitor_singleton_shutdown_and_recovery(isolated_call_service):
    svc, _ = isolated_call_service
    store = InMemoryTTLSessionStore(max_size=10)
    janitor = SessionJanitor(store=store, sweep_interval_seconds=0.05, ttl_seconds=60.0)

    # Repeated start must reuse single task
    svc.start_watchdog_loop(poll_interval_seconds=0.05)
    t_wd1 = svc._watchdog_task
    svc.start_watchdog_loop(poll_interval_seconds=0.05)
    assert svc._watchdog_task is t_wd1
    assert t_wd1 is not None and not t_wd1.done()

    janitor.start()
    t_jan1 = janitor._task
    janitor.start()
    assert janitor._task is t_jan1
    assert t_jan1 is not None and not t_jan1.done()

    # Transient iteration failures must not crash loops
    with patch.object(svc, "check_and_enforce_watchdog_deadlines", side_effect=RuntimeError("db_glitch")):
        await asyncio.sleep(0.12)
    assert svc._watchdog_running is True
    assert svc._watchdog_task is not None and not svc._watchdog_task.done()

    with patch.object(janitor, "run_once", side_effect=RuntimeError("sweep_glitch")):
        await asyncio.sleep(0.12)
    assert janitor._running is True
    assert janitor._task is not None and not janitor._task.done()

    # Graceful async shutdown cancels and drains tasks
    await svc.stop_watchdog_loop_async()
    await janitor.stop_async()
    assert svc._watchdog_running is False
    assert svc._watchdog_task is None
    assert janitor._running is False
    assert janitor._task is None


def test_app_lifespan_starts_and_stops_watchdog_and_janitor_repeatedly():
    for _ in range(2):
        with TestClient(app):
            assert call_restriction_service._watchdog_running is True
            assert call_restriction_service._watchdog_task is not None
            assert not call_restriction_service._watchdog_task.done()
            assert session_janitor._running is True
            assert session_janitor._task is not None
            assert not session_janitor._task.done()
        assert call_restriction_service._watchdog_running is False
        assert call_restriction_service._watchdog_task is None
        assert session_janitor._running is False
        assert session_janitor._task is None


def test_app_lifespan_handles_background_startup_exceptions_safely():
    with (
        patch.object(call_restriction_service, "start_watchdog_loop", side_effect=RuntimeError("wd_boom")),
        patch.object(session_janitor, "start", side_effect=RuntimeError("jan_boom")),
    ):
        with TestClient(app) as client:
            r = client.get("/health")
            assert r.status_code == 200


# ==============================================================================
# PHASE 4: TIMEOUT RECOVERY & BOUNDED DURATION CORRECTNESS TESTS
# ==============================================================================


@pytest.mark.asyncio
async def test_timeout_recovery_bounded_durations_and_timestamp_guards(isolated_call_service):
    svc, storage = isolated_call_service
    caller = "+919876511106"
    ch = hash_phone_number(caller)
    cm = mask_phone_number(caller)
    today = get_ist_business_date()
    now_utc = get_utc_now()

    # 1. Stale overdue call (connected 48h ago, 180s deadline) -> duration MUST clamp to 180.0s, NOT 172800s
    storage.atomic_check_and_register_connected("call_stale_48h", ch, cm, today, max_limit=10, duration_limit_sec=180)
    conn_48h = (now_utc - timedelta(hours=48)).isoformat()
    dead_48h = (now_utc - timedelta(hours=48) + timedelta(seconds=180)).isoformat()

    # 2. Recent active call with sub-second remaining (0.6s) -> reschedules > 0 without truncating to 0
    storage.atomic_check_and_register_connected("call_subsec", ch, cm, today, max_limit=10, duration_limit_sec=180)
    conn_sub = (now_utc - timedelta(seconds=179.4)).isoformat()
    dead_sub = (now_utc + timedelta(seconds=0.6)).isoformat()

    # 3. Missing deadline_at with old connected_at -> synthesizes connected_at + 180s and bounds to 180.0s
    storage.atomic_check_and_register_connected("call_no_deadline", ch, cm, today, max_limit=10, duration_limit_sec=180)

    # 4. Invalid / unparseable timestamps -> terminates cleanly with 0.0s duration (no negative/crash)
    storage.atomic_check_and_register_connected("call_bad_ts", ch, cm, today, max_limit=10, duration_limit_sec=180)

    # 5. Clock skew future connected_at -> non-negative duration (0.0s)
    storage.atomic_check_and_register_connected("call_future_conn", ch, cm, today, max_limit=10, duration_limit_sec=180)
    conn_fut = (now_utc + timedelta(minutes=10)).isoformat()
    dead_past = (now_utc - timedelta(minutes=1)).isoformat()

    with storage._get_connection() as conn:
        conn.execute(
            "UPDATE call_records SET connected_at=?, deadline_at=? WHERE provider_call_id='call_stale_48h'",
            (conn_48h, dead_48h),
        )
        conn.execute(
            "UPDATE call_records SET connected_at=?, deadline_at=? WHERE provider_call_id='call_subsec'",
            (conn_sub, dead_sub),
        )
        conn.execute(
            "UPDATE call_records SET connected_at=?, deadline_at=NULL WHERE provider_call_id='call_no_deadline'",
            (conn_48h,),
        )
        conn.execute(
            "UPDATE call_records SET connected_at='not-a-date', deadline_at='bad-iso' WHERE provider_call_id='call_bad_ts'"
        )
        conn.execute(
            "UPDATE call_records SET connected_at=?, deadline_at=? WHERE provider_call_id='call_future_conn'",
            (conn_fut, dead_past),
        )

    recovered = svc.recover_active_call_timeouts()
    assert recovered == 5

    r_stale = storage.get_call_record("call_stale_48h")
    assert r_stale["status"] == "timeout"
    assert r_stale["duration_seconds"] == pytest.approx(180.0, abs=0.5)

    r_nodead = storage.get_call_record("call_no_deadline")
    assert r_nodead["status"] == "timeout"
    assert r_nodead["duration_seconds"] == pytest.approx(180.0, abs=0.5)

    r_bad = storage.get_call_record("call_bad_ts")
    assert r_bad["status"] == "timeout"
    assert r_bad["duration_seconds"] == 0.0

    r_fut = storage.get_call_record("call_future_conn")
    assert r_fut["status"] == "timeout"
    assert r_fut["duration_seconds"] == 0.0

    # Active sub-second call was rescheduled (not immediately marked completed/timeout at 0s)
    assert "call_subsec" in svc._active_timeouts

    # Repeated and concurrent recovery must not double-recover or duplicate timers
    with ThreadPoolExecutor(max_workers=4) as pool:
        rep_counts = list(pool.map(lambda _: svc.recover_active_call_timeouts(), range(4)))
    assert all(c == 0 for c in rep_counts)
    svc.cancel_call_timeout("call_subsec")


def test_expire_stale_initiated_calls_only_targets_old_records(isolated_call_service):
    _, storage = isolated_call_service
    caller = "+919876511107"
    ch = hash_phone_number(caller)
    cm = mask_phone_number(caller)
    today = get_ist_business_date()

    storage.record_incoming_attempt("init_old", ch, cm, today)
    storage.record_incoming_attempt("init_fresh", ch, cm, today)
    old_iso = (get_utc_now() - timedelta(minutes=30)).isoformat()
    with storage._get_connection() as conn:
        conn.execute("UPDATE call_records SET created_at=? WHERE provider_call_id='init_old'", (old_iso,))

    expired = storage.expire_stale_initiated_calls(max_age_seconds=900)
    assert expired == 1
    assert storage.get_call_record("init_old")["status"] == "abandoned"
    assert storage.get_call_record("init_old")["termination_reason"] == "stale_initiated_timeout"
    assert storage.get_call_record("init_fresh")["status"] == "initiated"
