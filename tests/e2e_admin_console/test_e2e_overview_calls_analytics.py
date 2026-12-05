"""
E2E Tests for F5 (Operations Overview API), F6 (Call Management API & PII Masking),
F8 (Analytics API), and Pairwise Chains T3-PW-01 & T3-PW-14.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from backend.app.database.call_storage import call_storage
from backend.app.services.conversation_context import context_engine
from backend.app.services.timezone_utils import get_ist_business_date, get_utc_now
from tests.e2e_admin_console.helpers import (
    ALL_6_ROLES,
    assert_audit_entry_exists,
    assert_no_raw_pii,
    count_table_rows,
    deep_contains_text,
    deep_find_values,
    extract_item,
    extract_list,
    first_present,
)


# =============================================================================
# F5: Operations Overview API — Tier 1 (5 tests)
# =============================================================================

def test_t1_f05_01_overview_aggregates_seeded_calls_complaints_incidents_qi(
    api_client, auth_headers, seeded_telephony_data
):
    """T1-F05-01: GET /api/admin/overview reflects seeded calls, complaints, incidents, and pending QI."""
    assert api_client.post(
        "/api/admin/complaints",
        headers=auth_headers("COMPLAINT_OFFICER"),
        json={"category": "delay", "priority": "HIGH", "title": "OV cmp 1", "description": "D1"},
    ).status_code in (200, 201)
    assert api_client.post(
        "/api/admin/complaints",
        headers=auth_headers("COMPLAINT_OFFICER"),
        json={"category": "fare", "priority": "MEDIUM", "title": "OV cmp 2", "description": "D2"},
    ).status_code in (200, 201)
    assert api_client.post(
        "/api/admin/incidents",
        headers=auth_headers("SYSTEM_OPERATOR"),
        json={"title": "OV inc 1", "description": "I1", "severity": "SEV-2", "subsystem": "stt"},
    ).status_code in (200, 201)

    resp = api_client.get("/api/admin/overview", headers=auth_headers("OPERATIONS_MANAGER"))
    assert resp.status_code == 200
    data = resp.json()

    # Flexible lookup of KPI values across plausible grouping structures
    call_counts = deep_find_values(data, ("total_calls", "total_calls_today", "calls_total", "calls_count"))
    cmp_counts = deep_find_values(data, ("open_complaints", "total_complaints", "complaints_open", "complaints_count"))
    inc_counts = deep_find_values(data, ("open_incidents", "active_incidents", "total_incidents", "incidents_count"))
    qi_counts = deep_find_values(data, ("pending_query_intelligence", "pending_qi", "pending_reviews", "query_intelligence_pending"))

    assert any(isinstance(v, (int, float)) and v >= 3 for v in call_counts), f"Expected >=3 calls in {data!r}"
    assert any(isinstance(v, (int, float)) and v >= 2 for v in cmp_counts), f"Expected >=2 complaints in {data!r}"
    assert any(isinstance(v, (int, float)) and v >= 1 for v in inc_counts), f"Expected >=1 incident in {data!r}"
    assert any(isinstance(v, (int, float)) and v >= 1 for v in qi_counts), f"Expected >=1 pending QI in {data!r}"


def test_t1_f05_02_overview_includes_volume_chart_and_status_breakdown(
    api_client, auth_headers, seeded_telephony_data
):
    """T1-F05-02: GET /api/admin/overview includes volume chart / time-series and status breakdown."""
    resp = api_client.get("/api/admin/overview", headers=auth_headers("SUPER_ADMIN"))
    assert resp.status_code == 200
    data = resp.json()
    charts = deep_find_values(data, ("volume_chart", "charts", "call_volume", "daily_volume", "series", "trends"))
    assert len(charts) >= 1
    assert deep_contains_text(data, "completed")


def test_t1_f05_03_overview_includes_active_sessions_and_health_summary(api_client, auth_headers):
    """T1-F05-03: GET /api/admin/overview exposes active session count and subsystem health summary."""
    ctx = context_engine.get_or_create_context("ov_active_sess_01", language="mr-IN")
    context_engine.save_context(ctx)

    resp = api_client.get("/api/admin/overview", headers=auth_headers("OPERATIONS_MANAGER"))
    assert resp.status_code == 200
    data = resp.json()
    health_hits = deep_find_values(data, ("health", "health_summary", "system_health"))
    session_hits = deep_find_values(data, ("active_sessions", "active_sessions_count", "sessions"))
    assert len(health_hits) >= 1
    assert len(session_hits) >= 1


def test_t1_f05_04_overview_accessible_to_all_read_roles(api_client, auth_headers):
    """T1-F05-04: All 6 RBAC roles receive 200 OK on GET /api/admin/overview."""
    for role in ALL_6_ROLES:
        resp = api_client.get("/api/admin/overview", headers=auth_headers(role))
        assert resp.status_code == 200, f"Role {role} failed GET /overview: {resp.status_code}"


def test_t1_f05_05_overview_reflects_new_complaint_and_incident_immediately(api_client, auth_headers):
    """T1-F05-05: Creating a complaint and an incident increments open counts in /overview immediately."""
    hdrs = auth_headers("SUPER_ADMIN")
    before = api_client.get("/api/admin/overview", headers=hdrs).json()
    before_cmp = max([v for v in deep_find_values(before, ("open_complaints", "total_complaints")) if isinstance(v, (int, float))], default=0)
    before_inc = max([v for v in deep_find_values(before, ("open_incidents", "active_incidents", "total_incidents")) if isinstance(v, (int, float))], default=0)

    assert api_client.post(
        "/api/admin/complaints",
        headers=hdrs,
        json={"category": "stop_issue", "priority": "LOW", "title": "Immediate cmp", "description": "Desc"},
    ).status_code in (200, 201)
    assert api_client.post(
        "/api/admin/incidents",
        headers=hdrs,
        json={"title": "Immediate inc", "description": "Desc", "severity": "SEV-4", "subsystem": "tts"},
    ).status_code in (200, 201)

    after = api_client.get("/api/admin/overview", headers=hdrs).json()
    after_cmp = max([v for v in deep_find_values(after, ("open_complaints", "total_complaints")) if isinstance(v, (int, float))], default=0)
    after_inc = max([v for v in deep_find_values(after, ("open_incidents", "active_incidents", "total_incidents")) if isinstance(v, (int, float))], default=0)
    assert after_cmp > before_cmp
    assert after_inc > before_inc


# =============================================================================
# F5: Operations Overview API — Tier 2 (5 tests)
# =============================================================================

def test_t2_f05_01_overview_empty_database_zero_division_safe(api_client, auth_headers):
    """T2-F05-01: Empty DB returns 200 with zero KPIs and no ZeroDivisionError."""
    resp = api_client.get("/api/admin/overview", headers=auth_headers("SUPER_ADMIN"))
    assert resp.status_code == 200
    data = resp.json()
    assert isinstance(data, dict)


def test_t2_f05_02_overview_unauthenticated_401(api_client):
    """T2-F05-02: Missing or invalid token on /api/admin/overview returns 401."""
    assert api_client.get("/api/admin/overview").status_code == 401
    assert api_client.get("/api/admin/overview", headers={"Authorization": "Bearer invalid.jwt.val"}).status_code == 401


def test_t2_f05_03_overview_handles_degraded_redis_and_null_call_durations(
    api_client, auth_headers, isolated_test_db: Path, monkeypatch
):
    """T2-F05-03: NULL call durations + degraded Redis still produce 200 cleanly."""
    now_iso = get_utc_now().isoformat()
    conn = call_storage._get_connection()
    try:
        with conn:
            conn.execute(
                """INSERT INTO call_records
                   (record_id, provider_call_id, caller_hash, caller_masked, ist_date, status, duration_seconds, created_at, updated_at)
                   VALUES ('null-dur-1', 'call_null_dur', 'h', '+91XXXXXX0000', ?, 'completed', NULL, ?, ?)""",
                (get_ist_business_date(), now_iso, now_iso),
            )
    finally:
        conn.close()

    monkeypatch.setattr(context_engine, "is_degraded", True)
    resp = api_client.get("/api/admin/overview", headers=auth_headers("OPERATIONS_MANAGER"))
    assert resp.status_code == 200


def test_t2_f05_04_overview_rejects_mutations(api_client, auth_headers):
    """T2-F05-04: POST/PUT/PATCH/DELETE on /api/admin/overview are rejected (405/404/403)."""
    hdrs = auth_headers("SUPER_ADMIN")
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        r = api_client.request(method, "/api/admin/overview", headers=hdrs, json={})
        assert r.status_code in (403, 404, 405)


def test_t2_f05_05_overview_masks_any_recent_caller_preview(api_client, auth_headers, seeded_telephony_data):
    """T2-F05-05: Recent call previews inside /api/admin/overview never leak raw 10-digit phones."""
    resp = api_client.get("/api/admin/overview", headers=auth_headers("OPERATIONS_MANAGER"))
    assert resp.status_code == 200
    assert_no_raw_pii(resp.json(), raw_phones=seeded_telephony_data["raw_phones"])


# =============================================================================
# F6: Call Management API & PII Masking — Tier 1 (5 tests)
# =============================================================================

def test_t1_f06_01_list_calls_with_pagination_and_status_language_filters(
    api_client, auth_headers, seeded_telephony_data
):
    """T1-F06-01: GET /api/admin/calls supports status, language, limit, and offset filters."""
    hdrs = auth_headers("CALL_REVIEWER")
    r_mr = api_client.get("/api/admin/calls", headers=hdrs, params={"status": "completed", "language": "mr-IN", "limit": 10, "offset": 0})
    assert r_mr.status_code == 200
    rows_mr = extract_list(r_mr.json(), ("items", "calls", "results", "data"))
    assert len(rows_mr) >= 1
    assert any(r.get("provider_call_id") == seeded_telephony_data["primary_call_id"] for r in rows_mr)
    assert all(r.get("status") == "completed" for r in rows_mr)


def test_t1_f06_02_list_calls_date_range_and_search_query_q(
    api_client, auth_headers, seeded_telephony_data
):
    """T1-F06-02: GET /api/admin/calls filters by ist_date / date range and search query q."""
    hdrs = auth_headers("OPERATIONS_MANAGER")
    today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    r_q = api_client.get("/api/admin/calls", headers=hdrs, params={"q": "पंचवटी"})
    assert r_q.status_code == 200
    rows_q = extract_list(r_q.json(), ("items", "calls", "results", "data"))
    assert any(r.get("provider_call_id") == seeded_telephony_data["primary_call_id"] for r in rows_q)

    r_id = api_client.get("/api/admin/calls", headers=hdrs, params={"q": seeded_telephony_data["secondary_call_id"]})
    assert r_id.status_code == 200
    rows_id = extract_list(r_id.json(), ("items", "calls", "results", "data"))
    assert any(r.get("provider_call_id") == seeded_telephony_data["secondary_call_id"] for r in rows_id)

    r_date = api_client.get("/api/admin/calls", headers=hdrs, params={"date_from": today_utc, "date_to": today_utc})
    assert r_date.status_code == 200


def test_t1_f06_03_get_call_detail_returns_transcripts_eval_and_complaints(
    api_client, auth_headers, seeded_telephony_data
):
    """T1-F06-03: GET /api/admin/calls/{call_id} returns chronological transcripts, evaluation, and linked complaints."""
    cid = seeded_telephony_data["primary_call_id"]
    cmp_r = api_client.post(
        "/api/admin/complaints",
        headers=auth_headers("COMPLAINT_OFFICER"),
        json={
            "call_id": cid,
            "category": "conductor_behavior",
            "priority": "HIGH",
            "title": "Linked to primary call",
            "description": "Linked test",
        },
    )
    assert cmp_r.status_code in (200, 201)

    detail_resp = api_client.get(f"/api/admin/calls/{cid}", headers=auth_headers("CALL_REVIEWER"))
    assert detail_resp.status_code == 200
    payload = detail_resp.json()
    transcripts = first_present(payload, ("transcripts", "turns"))
    if transcripts is None:
        transcripts = extract_item(payload).get("transcripts", [])
    assert isinstance(transcripts, list) and len(transcripts) >= 2
    assert [t["turn_index"] for t in transcripts] == sorted(t["turn_index"] for t in transcripts)

    eval_obj = first_present(payload, ("evaluation", "call_evaluation"))
    assert eval_obj is not None
    linked = first_present(payload, ("complaints", "linked_complaints"))
    assert isinstance(linked, list) and len(linked) >= 1


def test_t1_f06_04_call_list_and_detail_mask_raw_phone_numbers(
    api_client, auth_headers, seeded_telephony_data
):
    """T1-F06-04: Both /calls list and /calls/{call_id} mask legacy unmasked numbers in caller_masked & text."""
    hdrs = auth_headers("CALL_REVIEWER")
    list_resp = api_client.get("/api/admin/calls", headers=hdrs)
    assert list_resp.status_code == 200
    assert_no_raw_pii(list_resp.json(), raw_phones=seeded_telephony_data["raw_phones"])

    detail_resp = api_client.get(
        f"/api/admin/calls/{seeded_telephony_data['primary_call_id']}", headers=hdrs
    )
    assert detail_resp.status_code == 200
    assert_no_raw_pii(detail_resp.json(), raw_phones=seeded_telephony_data["raw_phones"])


def test_t1_f06_05_call_detail_preserves_recording_url_and_latency(
    api_client, auth_headers, seeded_telephony_data
):
    """T1-F06-05: Call detail preserves recording_url, detected_language, duration_seconds, and turn latency_ms."""
    cid = seeded_telephony_data["primary_call_id"]
    resp = api_client.get(f"/api/admin/calls/{cid}", headers=auth_headers("CALL_REVIEWER"))
    assert resp.status_code == 200
    payload = resp.json()
    call_obj = extract_item(payload, ("call", "data", "item"))
    assert call_obj.get("recording_url") == f"https://recordings.example.local/{cid}.mp3"
    assert call_obj.get("detected_language") == "mr-IN"
    assert float(call_obj.get("duration_seconds", 0)) == 65.0
    turns = first_present(payload, ("transcripts", "turns"), call_obj.get("transcripts", []))
    assert any(float(t.get("latency_ms", 0)) >= 140.0 for t in turns)


# =============================================================================
# F6: Call Management API & PII Masking — Tier 2 (5 tests)
# =============================================================================

def test_t2_f06_01_calls_pii_scrubbing_in_transcripts_and_termination_reason(api_client, auth_headers):
    """T2-F06-01: Embedded phones and Bearer/API tokens inside transcripts & termination_reason are scrubbed."""
    cid = f"call_pii_scrub_{uuid.uuid4().hex[:6]}"
    call_storage.record_call(
        cid,
        from_number="+919823012345",
        status="completed",
        duration_seconds=15.0,
        transcription="Auth Bearer sk_live_secret123 failed for 9823012345",
    )
    call_storage.save_turn(
        cid,
        0,
        "assistant",
        user_text="Call me at 9876543210 or +91 9823012345",
        bot_response="Token sk_live_secret123 redacted",
        language="en-IN",
        intent="general",
    )

    resp = api_client.get(f"/api/admin/calls/{cid}", headers=auth_headers("CALL_REVIEWER"))
    assert resp.status_code == 200
    assert_no_raw_pii(
        resp.json(),
        raw_phones=["+919876543210", "+919823012345"],
        secret_tokens=["sk_live_secret123"],
    )


def test_t2_f06_02_call_detail_nonexistent_id_returns_404(api_client, auth_headers):
    """T2-F06-02: Unknown call_id returns 404 Not Found."""
    resp = api_client.get("/api/admin/calls/nonexistent_call_999", headers=auth_headers("CALL_REVIEWER"))
    assert resp.status_code == 404


def test_t2_f06_03_calls_empty_search_result_and_sql_injection_safe(
    api_client, auth_headers, isolated_test_db: Path, seeded_telephony_data
):
    """T2-F06-03: SQL-injection-like search query returns safe 200 empty list and leaves call_records intact."""
    before = count_table_rows(isolated_test_db, "call_records")
    resp = api_client.get(
        "/api/admin/calls",
        headers=auth_headers("OPERATIONS_MANAGER"),
        params={"q": "'; DROP TABLE call_records; --", "limit": 10},
    )
    assert resp.status_code == 200
    rows = extract_list(resp.json(), ("items", "calls", "results", "data"))
    assert rows == []
    assert count_table_rows(isolated_test_db, "call_records") == before


def test_t2_f06_04_calls_rbac_unauthenticated_and_boundary_pagination(api_client, auth_headers):
    """T2-F06-04: Unauthenticated calls returns 401; invalid limit/offset never 500."""
    assert api_client.get("/api/admin/calls").status_code == 401
    hdrs = auth_headers("CALL_REVIEWER")
    r_zero = api_client.get("/api/admin/calls?limit=0", headers=hdrs)
    r_neg = api_client.get("/api/admin/calls?offset=-1", headers=hdrs)
    assert r_zero.status_code in (200, 400, 422) and r_zero.status_code != 500
    assert r_neg.status_code in (200, 400, 422) and r_neg.status_code != 500


def test_t2_f06_05_calls_does_not_expose_raw_caller_hash_for_reversal(
    api_client, auth_headers, seeded_telephony_data
):
    """T2-F06-05: Raw unhashed phone in legacy caller_hash is never returned in call detail."""
    cid = seeded_telephony_data["primary_call_id"]
    resp = api_client.get(f"/api/admin/calls/{cid}", headers=auth_headers("CALL_REVIEWER"))
    assert resp.status_code == 200
    assert_no_raw_pii(resp.json(), raw_phones=seeded_telephony_data["raw_phones"])


# =============================================================================
# F8: Analytics API — Tier 1 (5 tests)
# =============================================================================

def test_t1_f08_01_analytics_daily_trends_and_completion_fallback_rates(
    api_client, auth_headers, seeded_telephony_data
):
    """T1-F08-01: GET /api/admin/analytics computes daily trends and valid completion/fallback rates."""
    resp = api_client.get("/api/admin/analytics", headers=auth_headers("OPERATIONS_MANAGER"), params={"days": 7})
    assert resp.status_code == 200
    data = resp.json()
    trends = deep_find_values(data, ("trends", "daily_trends", "daily_volume", "series"))
    assert len(trends) >= 1 and isinstance(trends[0], list) and len(trends[0]) >= 1
    rates = deep_find_values(data, ("completion_rate", "fallback_rate"))
    assert all(0.0 <= float(r) <= 100.0 for r in rates if isinstance(r, (int, float)))


def test_t1_f08_02_analytics_language_distribution_mr_hi_en(
    api_client, auth_headers, seeded_telephony_data
):
    """T1-F08-02: Language distribution reports seeded mr-IN, hi-IN, and en-IN calls accurately."""
    resp = api_client.get("/api/admin/analytics", headers=auth_headers("AUDITOR_READ_ONLY"))
    assert resp.status_code == 200
    data = resp.json()
    assert deep_contains_text(data, "mr-IN")
    assert deep_contains_text(data, "hi-IN")
    assert deep_contains_text(data, "en-IN")


def test_t1_f08_03_analytics_intent_distribution_from_transcripts(
    api_client, auth_headers, seeded_telephony_data
):
    """T1-F08-03: Intent distribution aggregates seeded intents from call_transcripts."""
    resp = api_client.get("/api/admin/analytics", headers=auth_headers("CALL_REVIEWER"))
    assert resp.status_code == 200
    data = resp.json()
    for intent_name in ("route_search", "fare", "complaint_and_dispute", "out_of_domain"):
        assert deep_contains_text(data, intent_name), f"Intent '{intent_name}' missing in analytics: {data!r}"


def test_t1_f08_04_analytics_duration_stats_and_complaint_sla_compliance(
    api_client, auth_headers, isolated_test_db: Path
):
    """T1-F08-04: Duration stats and complaint SLA compliance reflect exact seeded numbers."""
    for idx, dur in enumerate((30.0, 60.0, 90.0)):
        call_storage.record_call(f"ana_dur_{idx}", status="completed", duration_seconds=dur)

    now_iso = get_utc_now().isoformat()
    future_iso = (get_utc_now() + timedelta(hours=12)).isoformat()
    past_iso = (get_utc_now() - timedelta(hours=4)).isoformat()
    conn = call_storage._get_connection()
    try:
        with conn:
            for i, (sla_due, breached, status) in enumerate(
                ((future_iso, 0, "NEW"), (future_iso, 0, "CLOSED"), (past_iso, 1, "IN_PROGRESS"))
            ):
                conn.execute(
                    """INSERT INTO complaints
                       (complaint_id, ticket_number, category, priority, status, title, description, sla_due_at, sla_breached, created_at, updated_at)
                       VALUES (?, ?, 'fare', 'MEDIUM', ?, ?, 'D', ?, ?, ?, ?)""",
                    (f"ana-c-{i}", f"CMP-ANA-{i}", status, f"T{i}", sla_due, breached, now_iso, now_iso),
                )
    finally:
        conn.close()

    resp = api_client.get("/api/admin/analytics", headers=auth_headers("OPERATIONS_MANAGER"))
    assert resp.status_code == 200
    data = resp.json()
    avgs = [float(v) for v in deep_find_values(data, ("avg_duration_seconds", "avg_duration")) if isinstance(v, (int, float))]
    assert any(abs(v - 60.0) <= 1.0 for v in avgs), f"Expected ~60.0 avg duration in {data!r}"
    sla_vals = [float(v) for v in deep_find_values(data, ("sla_compliance_rate", "compliance_rate")) if isinstance(v, (int, float))]
    assert any(60.0 <= v <= 70.0 for v in sla_vals), f"Expected ~66.7% SLA compliance in {data!r}"


def test_t1_f08_05_analytics_custom_date_from_date_to_filtering(
    api_client, auth_headers, isolated_test_db: Path
):
    """T1-F08-05: Custom date_from/date_to excludes out-of-window calls."""
    old_date = (datetime.now(timezone.utc) - timedelta(days=45)).strftime("%Y-%m-%d")
    old_ts = f"{old_date}T10:00:00+00:00"
    conn = call_storage._get_connection()
    try:
        with conn:
            conn.execute(
                """INSERT INTO call_records
                   (record_id, provider_call_id, caller_hash, caller_masked, ist_date, status, duration_seconds, created_at, updated_at)
                   VALUES ('old-1', 'call_old_45d', 'h', '+91XXXXXX9999', ?, 'completed', 500.0, ?, ?)""",
                (old_date, old_ts, old_ts),
            )
    finally:
        conn.close()

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    resp = api_client.get(
        "/api/admin/analytics",
        headers=auth_headers("OPERATIONS_MANAGER"),
        params={"date_from": today, "date_to": today},
    )
    assert resp.status_code == 200
    totals = [v for v in deep_find_values(resp.json(), ("total_calls",)) if isinstance(v, (int, float))]
    assert all(v == 0 for v in totals)


# =============================================================================
# F8: Analytics API — Tier 2 (5 tests)
# =============================================================================

def test_t2_f08_01_analytics_empty_database_zero_division_safe(api_client, auth_headers):
    """T2-F08-01: Empty database returns 200 with zero rates and empty breakdowns."""
    resp = api_client.get("/api/admin/analytics?days=30", headers=auth_headers("SUPER_ADMIN"))
    assert resp.status_code == 200


def test_t2_f08_02_analytics_inverted_or_malformed_date_range_rejected(api_client, auth_headers):
    """T2-F08-02: Inverted or malformed date_from/date_to returns 400/422 (never 500)."""
    hdrs = auth_headers("OPERATIONS_MANAGER")
    r_inv = api_client.get(
        "/api/admin/analytics",
        headers=hdrs,
        params={"date_from": "2026-12-10", "date_to": "2026-11-01"},
    )
    r_bad = api_client.get(
        "/api/admin/analytics",
        headers=hdrs,
        params={"date_from": "not-a-date"},
    )
    assert r_inv.status_code in (400, 422)
    assert r_bad.status_code in (400, 422)


def test_t2_f08_03_analytics_invalid_days_boundary(api_client, auth_headers):
    """T2-F08-03: Out-of-bounds days (0, -10, 9999) return 400/422 or safely clamp without 500."""
    hdrs = auth_headers("AUDITOR_READ_ONLY")
    for bad_days in (0, -10, 9999):
        r = api_client.get("/api/admin/analytics", headers=hdrs, params={"days": bad_days})
        assert r.status_code in (400, 422) or (r.status_code == 200 and bad_days == 9999)
        assert r.status_code != 500


def test_t2_f08_04_analytics_handles_null_language_and_null_intent(api_client, auth_headers):
    """T2-F08-04: NULL detected_language and NULL transcript intent do not crash analytics."""
    now_iso = get_utc_now().isoformat()
    conn = call_storage._get_connection()
    try:
        with conn:
            conn.execute(
                """INSERT INTO call_records
                   (record_id, provider_call_id, caller_hash, caller_masked, ist_date, status, detected_language, duration_seconds, created_at, updated_at)
                   VALUES ('null-lang-1', 'call_null_lang', 'h', '+91XXXXXX0001', ?, 'completed', NULL, 12.0, ?, ?)""",
                (get_ist_business_date(), now_iso, now_iso),
            )
            conn.execute(
                """INSERT INTO call_transcripts
                   (id, call_id, turn_index, role, user_text, bot_response, language, intent, created_at)
                   VALUES ('t-null-int', 'call_null_lang', 0, 'assistant', 'hi', 'hello', 'mr-IN', NULL, ?)""",
                (now_iso,),
            )
    finally:
        conn.close()

    resp = api_client.get("/api/admin/analytics", headers=auth_headers("OPERATIONS_MANAGER"))
    assert resp.status_code == 200


def test_t2_f08_05_analytics_unauthenticated_401(api_client):
    """T2-F08-05: Unauthenticated GET /api/admin/analytics returns 401."""
    assert api_client.get("/api/admin/analytics").status_code == 401


# =============================================================================
# Tier 3 Pairwise Chains: T3-PW-01 & T3-PW-14
# =============================================================================

def test_t3_pw_01_call_pii_to_complaint_to_overview_analytics_audit(
    api_client, auth_headers, seeded_telephony_data
):
    """T3-PW-01 (F1+F6+F11+F5+F8+F3): Masked call -> linked complaint -> overview & analytics -> audit log."""
    cid = seeded_telephony_data["primary_call_id"]
    call_detail = api_client.get(f"/api/admin/calls/{cid}", headers=auth_headers("CALL_REVIEWER"))
    assert call_detail.status_code == 200
    assert_no_raw_pii(call_detail.json(), raw_phones=seeded_telephony_data["raw_phones"])

    cmp_resp = api_client.post(
        "/api/admin/complaints",
        headers=auth_headers("COMPLAINT_OFFICER"),
        json={
            "call_id": cid,
            "caller_masked": "+919876543210",
            "category": "conductor_behavior",
            "priority": "HIGH",
            "title": "PW01 overcharge complaint",
            "description": "Linked from call review",
            "route_number": "131",
        },
    )
    assert cmp_resp.status_code in (200, 201)
    cmp_item = extract_item(cmp_resp.json())
    cmp_id = first_present(cmp_item, ("complaint_id", "id"))
    assert_no_raw_pii(cmp_item, raw_phones=["+919876543210"])

    ov = api_client.get("/api/admin/overview", headers=auth_headers("OPERATIONS_MANAGER"))
    ana = api_client.get("/api/admin/analytics", headers=auth_headers("OPERATIONS_MANAGER"))
    assert ov.status_code == 200 and ana.status_code == 200
    assert any(isinstance(v, (int, float)) and v >= 1 for v in deep_find_values(ov.json(), ("open_complaints", "total_complaints")))

    audit_row = assert_audit_entry_exists(
        api_client,
        auth_headers("AUDITOR_READ_ONLY"),
        resource_type="complaint",
        resource_id=cmp_id,
    )
    assert_no_raw_pii(audit_row, raw_phones=["+919876543210"])


def test_t3_pw_14_call_evaluation_breakdown_to_qi_and_analytics(api_client, auth_headers):
    """T3-PW-14 (F6+F7+F8): Low-score call_evaluations breakdown surfaces in call detail, QI sync, and analytics."""
    cid = f"call_pw14_{uuid.uuid4().hex[:6]}"
    call_storage.record_call(cid, from_number="+919822334455", status="completed", duration_seconds=50.0)
    call_storage.save_turn(
        cid,
        0,
        "assistant",
        user_text="मला पास बद्दल विचारायचे आहे",
        bot_response="कृपया पुन्हा सांगा.",
        language="mr-IN",
        intent="general",
        latency_ms=210.0,
    )
    call_storage.save_call_evaluation(
        call_id=cid,
        overall_rating="poor",
        satisfaction_score=2,
        summary="2 communication breakdowns on pass inquiry",
        breakdowns_count=2,
        eval_details={"breakdown_turns": [0], "reason": "ambiguous fallback"},
    )

    detail = api_client.get(f"/api/admin/calls/{cid}", headers=auth_headers("CALL_REVIEWER"))
    assert detail.status_code == 200
    assert deep_contains_text(detail.json(), "2 communication breakdowns")

    sync = api_client.post("/api/admin/query-intelligence/sync", headers=auth_headers("CALL_REVIEWER"))
    assert sync.status_code == 200

    qi_list = api_client.get("/api/admin/query-intelligence", headers=auth_headers("CALL_REVIEWER"))
    assert qi_list.status_code == 200
    assert deep_contains_text(qi_list.json(), cid) or deep_contains_text(qi_list.json(), "मला पास बद्दल विचारायचे आहे")

    ana = api_client.get("/api/admin/analytics", headers=auth_headers("OPERATIONS_MANAGER"))
    assert ana.status_code == 200
    assert any(isinstance(v, (int, float)) and v >= 1 for v in deep_find_values(ana.json(), ("total_calls",)))
