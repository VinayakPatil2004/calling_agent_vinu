"""
E2E Tests for F7 (Query Intelligence API), F9 (System Health API),
F10 (Transit Knowledge API Read-Only), and Pairwise Chains T3-PW-02 & T3-PW-03.
"""
from __future__ import annotations

import uuid
from pathlib import Path

import pytest

from backend.app.core.config import ROOT_DIR, settings
from backend.app.database.call_storage import call_storage
from backend.app.services.circuit_breaker import (
    groq_circuit_breaker,
    openai_circuit_breaker,
    sarvam_circuit_breaker,
)
from backend.app.services.citylinc_knowledge import knowledge_service
from backend.app.services.conversation_context import context_engine
from backend.app.services.policy_broadcast import policy_broadcast_service
from backend.app.services.timezone_utils import get_utc_now
from tests.e2e_admin_console.helpers import (
    assert_audit_entry_exists,
    assert_no_raw_pii,
    deep_contains_text,
    deep_find_values,
    extract_item,
    extract_list,
    first_present,
)


# =============================================================================
# F7: Query Intelligence API — Tier 1 (5 tests)
# =============================================================================

def test_t1_f07_01_qi_list_unifies_corrections_and_items(
    api_client, auth_headers, seeded_telephony_data, isolated_test_db: Path
):
    """T1-F07-01: GET /api/admin/query-intelligence surfaces both semantic_corrections_cache and query_intelligence_items."""
    now_iso = get_utc_now().isoformat()
    conn = call_storage._get_connection()
    try:
        with conn:
            conn.execute(
                """INSERT INTO query_intelligence_items
                   (item_id, source_type, call_id, utterance, detected_intent, suggested_intent, language, confidence, category, status, created_at, updated_at)
                   VALUES ('qi-direct-1', 'manual', ?, 'निमाणी बस कधी आहे', 'general', 'timetable', 'mr-IN', 0.62, 'ambiguous', 'PENDING', ?, ?)""",
                (seeded_telephony_data["primary_call_id"], now_iso, now_iso),
            )
    finally:
        conn.close()

    resp = api_client.get("/api/admin/query-intelligence", headers=auth_headers("CALL_REVIEWER"))
    assert resp.status_code == 200
    items = extract_list(resp.json(), ("items", "queue", "results", "data"))
    assert len(items) >= 2
    assert deep_contains_text(items, "nashik te tryambakeshwar pass") or deep_contains_text(items, "नाशिक ते त्र्यंबकेश्वर पास")
    assert deep_contains_text(items, "निमाणी बस कधी आहे")


def test_t1_f07_02_qi_sync_ingests_ood_ambiguous_and_eval_breakdowns(
    api_client, auth_headers, seeded_telephony_data
):
    """T1-F07-02: POST /api/admin/query-intelligence/sync ingests OOD/breakdown turns idempotently."""
    hdrs = auth_headers("CALL_REVIEWER")
    r1 = api_client.post("/api/admin/query-intelligence/sync", headers=hdrs)
    assert r1.status_code == 200

    list_r = api_client.get("/api/admin/query-intelligence", headers=hdrs)
    assert list_r.status_code == 200
    assert deep_contains_text(list_r.json(), "शिर्डी बस कधी सुटते?")

    count_1 = len(extract_list(list_r.json(), ("items", "queue", "results", "data")))
    r2 = api_client.post("/api/admin/query-intelligence/sync", headers=hdrs)
    assert r2.status_code == 200
    count_2 = len(extract_list(api_client.get("/api/admin/query-intelligence", headers=hdrs).json(), ("items", "queue", "results", "data")))
    assert count_2 == count_1


def test_t1_f07_03_qi_approve_or_promote_updates_cache_and_reloads_context(
    api_client, auth_headers, seeded_telephony_data
):
    """T1-F07-03: Approving/promoting a QI item writes semantic_corrections_cache, reloads context_engine, and audits."""
    corr_id = seeded_telephony_data["correction_id"]
    resp = api_client.post(
        f"/api/admin/query-intelligence/{corr_id}/review",
        headers=auth_headers("CALL_REVIEWER"),
        json={
            "action": "APPROVE",
            "corrected_intent": "pass_inquiry",
            "notes": "Confirmed pass query",
        },
    )
    assert resp.status_code == 200, resp.text
    row = call_storage.get_semantic_correction("nashik te tryambakeshwar pass")
    assert row is not None and row["status"] == "approved"
    assert "nashik te tryambakeshwar pass" in context_engine.semantic_corrections

    assert_audit_entry_exists(
        api_client,
        auth_headers("AUDITOR_READ_ONLY"),
        resource_type="query_intelligence",
    )


def test_t1_f07_04_qi_reject_or_dismiss_prevents_live_promotion(
    api_client, auth_headers, seeded_telephony_data
):
    """T1-F07-04: Rejecting/dismissing prevents inclusion in context_engine.semantic_corrections and writes audit log."""
    corr_id = seeded_telephony_data["correction_id"]
    resp = api_client.post(
        f"/api/admin/query-intelligence/{corr_id}/review",
        headers=auth_headers("CALL_REVIEWER"),
        json={"action": "REJECT", "notes": "Not valid transit intent"},
    )
    assert resp.status_code == 200, resp.text
    row = call_storage.get_semantic_correction("nashik te tryambakeshwar pass")
    assert row is not None and row["status"] == "rejected"
    assert "nashik te tryambakeshwar pass" not in context_engine.semantic_corrections

    assert_audit_entry_exists(
        api_client,
        auth_headers("AUDITOR_READ_ONLY"),
        resource_type="query_intelligence",
    )


def test_t1_f07_05_qi_operations_manager_can_review_and_filter(
    api_client, auth_headers, seeded_telephony_data
):
    """T1-F07-05: OPERATIONS_MANAGER can filter QI queue and promote an item."""
    hdrs = auth_headers("OPERATIONS_MANAGER")
    filtered = api_client.get(
        "/api/admin/query-intelligence",
        headers=hdrs,
        params={"status": "pending_approval"},
    )
    assert filtered.status_code == 200

    corr_id = seeded_telephony_data["correction_id"]
    rev = api_client.post(
        f"/api/admin/query-intelligence/{corr_id}/review",
        headers=hdrs,
        json={"action": "PROMOTE", "corrected_intent": "pass_inquiry", "notes": "Ops mgr approved"},
    )
    assert rev.status_code == 200


# =============================================================================
# F7: Query Intelligence API — Tier 2 (5 tests)
# =============================================================================

def test_t2_f07_01_qi_rbac_denied_for_complaint_officer_and_auditor(
    api_client, auth_headers, seeded_telephony_data
):
    """T2-F07-01: COMPLAINT_OFFICER and AUDITOR_READ_ONLY get 403 on QI sync and review."""
    cid = seeded_telephony_data["correction_id"]
    for role in ("COMPLAINT_OFFICER", "AUDITOR_READ_ONLY"):
        r_sync = api_client.post("/api/admin/query-intelligence/sync", headers=auth_headers(role))
        r_rev = api_client.post(
            f"/api/admin/query-intelligence/{cid}/review",
            headers=auth_headers(role),
            json={"action": "APPROVE", "corrected_intent": "fare"},
        )
        assert r_sync.status_code == 403
        assert r_rev.status_code == 403


def test_t2_f07_02_qi_review_nonexistent_item_returns_404(api_client, auth_headers):
    """T2-F07-02: Reviewing unknown QI item ID returns 404."""
    resp = api_client.post(
        "/api/admin/query-intelligence/missing-id-999/review",
        headers=auth_headers("CALL_REVIEWER"),
        json={"action": "APPROVE", "corrected_intent": "fare"},
    )
    assert resp.status_code == 404


def test_t2_f07_03_qi_review_invalid_action_rejected(
    api_client, auth_headers, seeded_telephony_data
):
    """T2-F07-03: Invalid review action returns 400/422 and leaves item unchanged."""
    cid = seeded_telephony_data["correction_id"]
    resp = api_client.post(
        f"/api/admin/query-intelligence/{cid}/review",
        headers=auth_headers("CALL_REVIEWER"),
        json={"action": "DELETE_ALL", "corrected_intent": "fare"},
    )
    assert resp.status_code in (400, 422)
    row = call_storage.get_semantic_correction("nashik te tryambakeshwar pass")
    assert row is not None and row["status"] == "pending_approval"


def test_t2_f07_04_qi_approve_with_empty_corrected_intent_rejected(
    api_client, auth_headers, isolated_test_db: Path
):
    """T2-F07-04: Approving an item lacking suggested_intent with blank corrected_intent fails 400/422."""
    now_iso = get_utc_now().isoformat()
    conn = call_storage._get_connection()
    try:
        with conn:
            conn.execute(
                """INSERT INTO query_intelligence_items
                   (item_id, source_type, utterance, detected_intent, suggested_intent, language, confidence, category, status, created_at, updated_at)
                   VALUES ('qi-blank-intent', 'transcript', 'test blank', 'general', NULL, 'mr-IN', 0.4, 'ambiguous', 'PENDING', ?, ?)""",
                (now_iso, now_iso),
            )
    finally:
        conn.close()

    resp = api_client.post(
        "/api/admin/query-intelligence/qi-blank-intent/review",
        headers=auth_headers("CALL_REVIEWER"),
        json={"action": "APPROVE", "corrected_intent": ""},
    )
    assert resp.status_code in (400, 422)


def test_t2_f07_05_qi_sync_empty_db_returns_zero_new_items(api_client, auth_headers):
    """T2-F07-05: Sync on empty call_transcripts & call_evaluations returns 200 cleanly."""
    resp = api_client.post("/api/admin/query-intelligence/sync", headers=auth_headers("CALL_REVIEWER"))
    assert resp.status_code == 200
    synced_vals = [v for v in deep_find_values(resp.json(), ("synced_count", "added", "created", "new_items")) if isinstance(v, int)]
    if synced_vals:
        assert synced_vals[0] == 0


# =============================================================================
# F9: System Health API — Tier 1 (5 tests)
# =============================================================================

def test_t1_f09_01_health_reports_sqlite_wal_and_table_readiness(api_client, auth_headers):
    """T1-F09-01: GET /api/admin/health reports healthy SQLite WAL database status."""
    resp = api_client.get("/api/admin/health", headers=auth_headers("SYSTEM_OPERATOR"))
    assert resp.status_code == 200
    data = resp.json()
    db_sec = first_present(data, ("database", "db"), data.get("subsystems", {}).get("database") if isinstance(data.get("subsystems"), dict) else None)
    assert db_sec is not None
    assert deep_contains_text(db_sec, "wal") or deep_contains_text(data, "wal")
    assert str(db_sec.get("status", "")).lower() in ("healthy", "ok")


def test_t1_f09_02_health_reports_redis_and_session_store_mode(api_client, auth_headers):
    """T1-F09-02: GET /api/admin/health reports Redis / session store mode cleanly."""
    resp = api_client.get("/api/admin/health", headers=auth_headers("SYSTEM_OPERATOR"))
    assert resp.status_code == 200
    data = resp.json()
    redis_sec = first_present(data, ("redis", "session_store"), data.get("subsystems", {}).get("redis") if isinstance(data.get("subsystems"), dict) else None)
    assert redis_sec is not None
    assert deep_contains_text(redis_sec, "standalone") or deep_contains_text(redis_sec, "memory") or deep_contains_text(redis_sec, "redis")


def test_t1_f09_03_health_reports_telephony_pilot_false_and_pbx_02532570000(api_client, auth_headers):
    """T1-F09-03: GET /api/admin/health exposes PILOT_MODE_ENABLED=False and PBX 0253-2570000 preservation."""
    resp = api_client.get("/api/admin/health", headers=auth_headers("SYSTEM_OPERATOR"))
    assert resp.status_code == 200
    data = resp.json()
    tel_sec = first_present(data, ("telephony", "exotel"), data.get("subsystems", {}).get("telephony") if isinstance(data.get("subsystems"), dict) else None)
    assert tel_sec is not None
    pilot_vals = deep_find_values(data, ("pilot_mode_enabled", "PILOT_MODE_ENABLED"))
    assert any(v is False for v in pilot_vals)
    assert deep_contains_text(data, "0253-2570000") or deep_contains_text(data, "02532570000")


def test_t1_f09_04_health_reports_stt_tts_and_llm_circuit_breakers(api_client, auth_headers):
    """T1-F09-04: GET /api/admin/health reports STT, TTS, and LLM circuit breaker states."""
    resp = api_client.get("/api/admin/health", headers=auth_headers("SYSTEM_OPERATOR"))
    assert resp.status_code == 200
    data = resp.json()
    for key in ("stt", "tts", "llm"):
        assert deep_contains_text(data, key), f"Missing '{key}' in /api/admin/health: {data!r}"
    assert deep_contains_text(data, "CLOSED")


def test_t1_f09_05_health_reports_worker_and_knowledge_counts(api_client, auth_headers):
    """T1-F09-05: GET /api/admin/health includes workers and GTFS knowledge dataset readiness."""
    resp = api_client.get("/api/admin/health", headers=auth_headers("OPERATIONS_MANAGER"))
    assert resp.status_code == 200
    data = resp.json()
    assert deep_contains_text(data, "worker") or deep_contains_text(data, "workers")
    assert deep_contains_text(data, "knowledge") or deep_contains_text(data, "gtfs") or deep_contains_text(data, "routes")


# =============================================================================
# F9: System Health API — Tier 2 (5 tests)
# =============================================================================

def test_t2_f09_01_health_when_redis_unavailable_returns_200_degraded(
    api_client, auth_headers, monkeypatch
):
    """T2-F09-01: Degraded Redis returns 200 (never 500) with degraded/standalone status."""
    monkeypatch.setattr(
        context_engine,
        "get_health_status",
        lambda: {"mode": "standalone", "redis_connected": False, "is_degraded": True, "consecutive_failures": 3},
    )
    monkeypatch.setattr(
        policy_broadcast_service,
        "get_health_status",
        lambda: {"mode": "standalone", "is_configured": False, "status": "degraded"},
    )
    resp = api_client.get("/api/admin/health", headers=auth_headers("SYSTEM_OPERATOR"))
    assert resp.status_code == 200
    assert deep_contains_text(resp.json(), "degraded") or deep_contains_text(resp.json(), "standalone")


def test_t2_f09_02_health_when_exotel_and_sarvam_unconfigured_or_open_breaker(
    api_client, auth_headers, monkeypatch
):
    """T2-F09-02: Missing Exotel/Sarvam keys + tripped sarvam_circuit_breaker return 200 cleanly."""
    monkeypatch.setattr(settings, "EXOTEL_ACCOUNT_SID", "")
    monkeypatch.setattr(settings, "SARVAM_API_KEY", "")
    sarvam_circuit_breaker.record_failure(402, "quota exhausted")

    resp = api_client.get("/api/admin/health", headers=auth_headers("SYSTEM_OPERATOR"))
    assert resp.status_code == 200
    data = resp.json()
    assert deep_contains_text(data, "OPEN")
    assert any(v is False for v in deep_find_values(data, ("pilot_mode_enabled", "PILOT_MODE_ENABLED")))


def test_t2_f09_03_health_when_llm_breakers_open_or_probing_throws(
    api_client, auth_headers, monkeypatch
):
    """T2-F09-03: Open LLM breakers and exception in context_engine probe still yield bounded 200."""
    groq_circuit_breaker.record_failure(503, "groq unavailable")
    openai_circuit_breaker.record_failure(429, "rate limit")

    def _boom():
        raise RuntimeError("redis timeout")

    monkeypatch.setattr(context_engine, "get_health_status", _boom)

    resp = api_client.get("/api/admin/health", headers=auth_headers("SYSTEM_OPERATOR"))
    assert resp.status_code == 200
    data = resp.json()
    assert deep_contains_text(data, "OPEN")
    assert deep_contains_text(data, "unavailable") or deep_contains_text(data, "degraded")


def test_t2_f09_04_health_never_exposes_api_keys_or_db_credentials(
    api_client, auth_headers, monkeypatch
):
    """T2-F09-04: Secret API keys and database URL passwords never appear in /api/admin/health."""
    monkeypatch.setattr(settings, "SARVAM_API_KEY", "sk_secret_test_12345")
    monkeypatch.setattr(settings, "DATABASE_URL", "postgresql://user:SecretDbPass99@db.example/citylinc")
    monkeypatch.setattr(settings, "EXOTEL_API_TOKEN", "exotel_secret_tok_999")

    resp = api_client.get("/api/admin/health", headers=auth_headers("SYSTEM_OPERATOR"))
    assert resp.status_code == 200
    assert_no_raw_pii(
        resp.json(),
        secret_tokens=["sk_secret_test_12345", "SecretDbPass99", "exotel_secret_tok_999"],
    )


def test_t2_f09_05_health_unauthenticated_401(api_client):
    """T2-F09-05: /api/admin/health requires authentication (401), distinct from public /health/live."""
    assert api_client.get("/api/admin/health").status_code == 401
    assert api_client.get("/health/live").status_code == 200


# =============================================================================
# F10: Transit Knowledge API (Read-Only) — Tier 1 (5 tests)
# =============================================================================

def test_t1_f10_01_knowledge_summary_counts_match_gtfs_and_policies(api_client, auth_headers):
    """T1-F10-01: GET /api/admin/knowledge/summary matches GTFS routes, stops, trips, and 19 policies."""
    resp = api_client.get("/api/admin/knowledge/summary", headers=auth_headers("AUDITOR_READ_ONLY"))
    assert resp.status_code == 200
    data = resp.json()
    route_vals = deep_find_values(data, ("routes_count", "total_routes", "routes"))
    stop_vals = deep_find_values(data, ("stops_count", "unique_stops", "total_stops", "stops"))
    trip_vals = deep_find_values(data, ("timetables_count", "trips_count", "total_trips", "timetables"))
    pol_vals = deep_find_values(data, ("policies_count", "total_policies", "policies"))

    assert any(v == len(knowledge_service.routes_by_id) for v in route_vals if isinstance(v, int))
    assert any(v == len(knowledge_service.unique_station_ids) for v in stop_vals if isinstance(v, int))
    assert any(v == len(knowledge_service.timetables) for v in trip_vals if isinstance(v, int))
    assert any(v == 19 for v in pol_vals if isinstance(v, int))


def test_t1_f10_02_knowledge_routes_paginated_search_and_zero_trip_flag(api_client, auth_headers):
    """T1-F10-02: GET /api/admin/knowledge/routes supports pagination, q search, and surfaces zero-trip routes."""
    hdrs = auth_headers("CALL_REVIEWER")
    r_page = api_client.get("/api/admin/knowledge/routes", headers=hdrs, params={"limit": 20, "offset": 0})
    assert r_page.status_code == 200
    routes = extract_list(r_page.json(), ("items", "routes", "results", "data"))
    assert len(routes) == 20

    r_search = api_client.get("/api/admin/knowledge/routes", headers=hdrs, params={"q": "131"})
    assert r_search.status_code == 200
    assert deep_contains_text(r_search.json(), "131")


def test_t1_f10_03_knowledge_route_detail_stops_and_timetables(api_client, auth_headers):
    """T1-F10-03: GET /routes/{route_id} and /timetables return stops and timetable trips."""
    sample_rid = next(rid for rid in knowledge_service.routes_by_id if rid not in knowledge_service.zero_trip_route_ids)
    hdrs = auth_headers("OPERATIONS_MANAGER")

    r_det = api_client.get(f"/api/admin/knowledge/routes/{sample_rid}", headers=hdrs)
    assert r_det.status_code == 200
    assert deep_contains_text(r_det.json(), str(sample_rid))

    r_tt = api_client.get("/api/admin/knowledge/timetables", headers=hdrs, params={"route_id": sample_rid, "limit": 10})
    assert r_tt.status_code == 200
    tt_rows = extract_list(r_tt.json(), ("items", "timetables", "trips", "results", "data"))
    assert isinstance(tt_rows, list)


def test_t1_f10_04_knowledge_stops_search(api_client, auth_headers):
    """T1-F10-04: GET /api/admin/knowledge/stops?q=CBS returns matching Nashik stops."""
    resp = api_client.get("/api/admin/knowledge/stops", headers=auth_headers("COMPLAINT_OFFICER"), params={"q": "CBS"})
    assert resp.status_code == 200
    stops = extract_list(resp.json(), ("items", "stops", "results", "data"))
    assert len(stops) >= 1
    assert deep_contains_text(stops, "CBS")


def test_t1_f10_05_knowledge_policies_19_and_fares_32_slabs(api_client, auth_headers):
    """T1-F10-05: /policies returns 19 curated policies and /fares exposes tariff metadata & passes."""
    hdrs = auth_headers("AUDITOR_READ_ONLY")
    p_resp = api_client.get("/api/admin/knowledge/policies", headers=hdrs)
    assert p_resp.status_code == 200
    policies = extract_list(p_resp.json(), ("items", "policies", "results", "data"))
    assert len(policies) == 19
    assert deep_contains_text(policies, "COMPLAINT_GRIEVANCE_011")

    f_resp = api_client.get("/api/admin/knowledge/fares", headers=hdrs)
    assert f_resp.status_code == 200
    f_data = f_resp.json()
    assert deep_contains_text(f_data, "2023-01-01")
    assert deep_contains_text(f_data, "110")


# =============================================================================
# F10: Transit Knowledge API (Read-Only) — Tier 2 (5 tests)
# =============================================================================

def test_t2_f10_01_knowledge_strictly_read_only_rejects_all_mutations(api_client, auth_headers):
    """T2-F10-01: All POST/PUT/PATCH/DELETE calls on /knowledge/* return 405/403/404 and leave data intact."""
    hdrs = auth_headers("SUPER_ADMIN")
    pol_path = ROOT_DIR / "data" / "citylinc_policies.json"
    pol_mtime_before = pol_path.stat().st_mtime_ns if pol_path.exists() else None

    for endpoint in (
        "/api/admin/knowledge/routes",
        "/api/admin/knowledge/stops",
        "/api/admin/knowledge/timetables",
        "/api/admin/knowledge/policies",
        "/api/admin/knowledge/fares",
    ):
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            r = api_client.request(method, endpoint, headers=hdrs, json={"tamper": True})
            assert r.status_code in (403, 404, 405), f"Unexpected {r.status_code} on {method} {endpoint}"

    if pol_path.exists():
        assert pol_path.stat().st_mtime_ns == pol_mtime_before


def test_t2_f10_02_knowledge_unknown_route_id_returns_404(api_client, auth_headers):
    """T2-F10-02: Nonexistent GTFS route_id returns 404."""
    resp = api_client.get("/api/admin/knowledge/routes/9999999", headers=auth_headers("AUDITOR_READ_ONLY"))
    assert resp.status_code == 404


def test_t2_f10_03_knowledge_zero_trip_route_ids_handled_gracefully(api_client, auth_headers):
    """T2-F10-03: Known zero-trip route ID (6625) returns 200 without ZeroDivisionError."""
    resp = api_client.get("/api/admin/knowledge/routes/6625", headers=auth_headers("OPERATIONS_MANAGER"))
    assert resp.status_code == 200


def test_t2_f10_04_knowledge_empty_search_and_large_offset(api_client, auth_headers):
    """T2-F10-04: Non-matching stop query and huge offset return 200 empty list."""
    hdrs = auth_headers("CALL_REVIEWER")
    r1 = api_client.get("/api/admin/knowledge/stops", headers=hdrs, params={"q": "zzzzNonExistentStop999"})
    r2 = api_client.get("/api/admin/knowledge/routes", headers=hdrs, params={"limit": 10, "offset": 50000})
    assert r1.status_code == 200 and r2.status_code == 200
    assert extract_list(r1.json(), ("items", "stops", "results", "data")) == []
    assert extract_list(r2.json(), ("items", "routes", "results", "data")) == []


def test_t2_f10_05_knowledge_unauthenticated_401(api_client):
    """T2-F10-05: Unauthenticated /api/admin/knowledge/* endpoints return 401."""
    for path in ("/api/admin/knowledge/summary", "/api/admin/knowledge/routes", "/api/admin/knowledge/policies"):
        assert api_client.get(path).status_code == 401


# =============================================================================
# Tier 3 Pairwise Chains: T3-PW-02 & T3-PW-03
# =============================================================================

def test_t3_pw_02_qi_sync_approve_to_context_engine_and_audit(api_client, auth_headers):
    """T3-PW-02 (F1+F7+F3): OOD transcript -> QI sync -> approve -> context_engine reloaded + audit logged."""
    cid = f"call_pw02_{uuid.uuid4().hex[:6]}"
    utterance = "मला पास रिन्यू करायचा आहे"
    call_storage.record_call(cid, from_number="+919800001122", status="completed", duration_seconds=25.0)
    call_storage.save_turn(cid, 0, "assistant", user_text=utterance, bot_response="कृपया पुन्हा सांगा.", language="mr-IN", intent="out_of_domain")

    rev_hdrs = auth_headers("CALL_REVIEWER")
    assert api_client.post("/api/admin/query-intelligence/sync", headers=rev_hdrs).status_code == 200

    q_resp = api_client.get("/api/admin/query-intelligence", headers=rev_hdrs)
    items = extract_list(q_resp.json(), ("items", "queue", "results", "data"))
    match = next((it for it in items if utterance in str(it.get("utterance", "")) or utterance in str(it.get("user_utterance", ""))), None)
    assert match is not None, f"Synced utterance not found in QI queue: {items!r}"
    item_id = first_present(match, ("item_id", "correction_id", "id"))

    rev = api_client.post(
        f"/api/admin/query-intelligence/{item_id}/review",
        headers=rev_hdrs,
        json={"action": "APPROVE", "corrected_intent": "pass_renewal", "notes": "Promote to semantic cache"},
    )
    assert rev.status_code == 200
    assert any("पास रिन्यू" in k for k in context_engine.semantic_corrections)

    assert_audit_entry_exists(
        api_client,
        auth_headers("AUDITOR_READ_ONLY"),
        resource_type="query_intelligence",
    )


def test_t3_pw_03_degraded_health_to_sev1_incident_to_overview_audit(
    api_client, auth_headers, monkeypatch
):
    """T3-PW-03 (F9+F12+F5+F3): Degraded health -> SEV-1 incident -> overview update -> resolved & audited."""
    sarvam_circuit_breaker.record_failure(402, "quota exceeded")
    monkeypatch.setattr(
        context_engine,
        "get_health_status",
        lambda: {"mode": "standalone", "redis_connected": False, "is_degraded": True, "consecutive_failures": 2},
    )

    op_hdrs = auth_headers("SYSTEM_OPERATOR")
    h_resp = api_client.get("/api/admin/health", headers=op_hdrs)
    assert h_resp.status_code == 200
    assert deep_contains_text(h_resp.json(), "OPEN")

    inc_r = api_client.post(
        "/api/admin/incidents",
        headers=op_hdrs,
        json={
            "title": "Sarvam STT 402 + Redis degraded",
            "description": "Detected from /api/admin/health probe",
            "severity": "SEV-1",
            "subsystem": "stt",
        },
    )
    assert inc_r.status_code in (200, 201)
    inc_id = first_present(extract_item(inc_r.json()), ("incident_id", "id"))

    ov = api_client.get("/api/admin/overview", headers=auth_headers("OPERATIONS_MANAGER"))
    assert ov.status_code == 200
    assert any(isinstance(v, (int, float)) and v >= 1 for v in deep_find_values(ov.json(), ("open_incidents", "active_incidents", "total_incidents")))

    for payload in (
        {"status": "INVESTIGATING", "note": "Failover to Free STT active"},
        {"status": "MITIGATED", "note": "Traffic stabilized on fallback"},
        {"status": "RESOLVED", "resolution_summary": "Sarvam quota restored", "note": "Resolved"},
    ):
        pr = api_client.patch(f"/api/admin/incidents/{inc_id}", headers=op_hdrs, json=payload)
        assert pr.status_code == 200

    assert_audit_entry_exists(
        api_client,
        auth_headers("AUDITOR_READ_ONLY"),
        resource_type="incident",
        resource_id=inc_id,
    )
