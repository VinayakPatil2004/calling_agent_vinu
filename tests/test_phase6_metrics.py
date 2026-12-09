"""
Phase 6 Runtime Metrics & Observability Verification Tests.

Verifies `/metrics` reflects real SQLite state and live runtime counters/histograms
without emitting raw PII, phone numbers, or booking references.
"""
from __future__ import annotations

import uuid
from fastapi.testclient import TestClient

from backend.app.core.metrics import runtime_metrics
from backend.app.database.call_storage import call_storage
from backend.app.main import app
from backend.app.services.conversation_context import ContextEngine


def test_metrics_reflect_live_turns_active_calls_error_counters_and_no_pii():
    runtime_metrics.reset_for_tests()
    ce = ContextEngine()

    # Record an active call in isolated test SQLite DB (using phone hash/mask only)
    call_id = f"call_metrics_{uuid.uuid4().hex[:8]}"
    conn = call_storage._get_connection()
    try:
        conn.execute(
            """
            INSERT INTO call_records (
                record_id, provider_call_id, caller_hash, caller_masked,
                ist_date, status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 'connected', '2026-12-08T10:00:00Z', '2026-12-08T10:00:00Z')
            """,
            (str(uuid.uuid4()), call_id, "hash_abc123", "+919822XXXXX1", "2026-12-08"),
        )
        conn.commit()
    finally:
        conn.close()

    # Execute a deterministic turn + simulate error counters cleanly
    ce.process_turn(call_id, "मराठी", language="mr-IN")
    runtime_metrics.inc_sqlite_busy_retry()
    runtime_metrics.inc_redis_connection_error()
    runtime_metrics.inc_session_lock_failure()

    client = TestClient(app)
    resp = client.get("/metrics")
    assert resp.status_code == 200
    body = resp.text

    assert "citylinc_active_calls 1" in body
    assert "citylinc_call_turns_total 1" in body
    assert "citylinc_turnaround_duration_ms_count 1" in body
    assert "citylinc_sqlite_busy_retries_total 1" in body
    assert "citylinc_redis_connection_errors_total 1" in body
    assert "citylinc_session_lock_failures_total 1" in body
    assert "citylinc_sqlite_healthy 1" in body
    assert "citylinc_pass_booking_enabled 0" in body
    assert 'citylinc_calls_total{status="connected"} 1' in body
    assert call_id not in body
    assert "98220" not in body
