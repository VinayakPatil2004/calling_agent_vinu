"""
E2E Tests for F11 (Complaint Management API), F12 (Incident Management API),
and Pairwise Chains T3-PW-08 & T3-PW-09.
"""
from __future__ import annotations

import uuid
from datetime import timedelta
from pathlib import Path

import pytest

from backend.app.database.call_storage import call_storage
from backend.app.services.timezone_utils import get_utc_now
from tests.e2e_admin_console.helpers import (
    COMPLAINT_STAGES,
    INCIDENT_SEVERITIES,
    INCIDENT_STAGES,
    assert_audit_entry_exists,
    assert_no_raw_pii,
    deep_contains_text,
    deep_find_values,
    extract_item,
    extract_list,
    first_present,
)


# =============================================================================
# F11: Complaint Management API — Tier 1 (5 tests)
# =============================================================================

def test_t1_f11_01_create_complaint_with_call_linkage_and_ticket(
    api_client, auth_headers, seeded_telephony_data, isolated_test_db: Path
):
    """T1-F11-01: Creating a complaint generates unique ticket_number, SLA, masked caller, history, and audit."""
    cid = seeded_telephony_data["primary_call_id"]
    resp = api_client.post(
        "/api/admin/complaints",
        headers=auth_headers("COMPLAINT_OFFICER"),
        json={
            "call_id": cid,
            "caller_masked": "+919876543210",
            "category": "conductor_behavior",
            "priority": "HIGH",
            "title": "Overcharge on Route 131",
            "description": "Citizen charged Rs 40 instead of Rs 23",
            "route_number": "131",
            "stop_name": "CBS",
        },
    )
    assert resp.status_code in (200, 201), resp.text
    cmp_item = extract_item(resp.json(), ("complaint", "item", "data"))
    cmp_id = first_present(cmp_item, ("complaint_id", "id"))
    assert cmp_id
    assert cmp_item.get("ticket_number")
    assert cmp_item.get("status") == "NEW"
    assert cmp_item.get("sla_due_at")
    assert cmp_item.get("call_id") == cid
    assert_no_raw_pii(cmp_item, raw_phones=["+919876543210"])

    det = api_client.get(f"/api/admin/complaints/{cmp_id}", headers=auth_headers("COMPLAINT_OFFICER"))
    assert det.status_code == 200
    history = first_present(det.json(), ("history", "complaint_history"), extract_item(det.json()).get("history", []))
    assert isinstance(history, list) and len(history) >= 1

    assert_audit_entry_exists(
        api_client,
        auth_headers("AUDITOR_READ_ONLY"),
        resource_type="complaint",
        resource_id=cmp_id,
    )


def test_t1_f11_02_complaint_full_6_stage_lifecycle(api_client, auth_headers):
    """T1-F11-02: Strict 6-stage lifecycle NEW -> UNDER_REVIEW -> ASSIGNED -> IN_PROGRESS -> RESOLVED -> CLOSED succeeds."""
    hdrs = auth_headers("COMPLAINT_OFFICER")
    c_resp = api_client.post(
        "/api/admin/complaints",
        headers=hdrs,
        json={"category": "bus_delay", "priority": "MEDIUM", "title": "6-stage lifecycle", "description": "Full walk"},
    )
    assert c_resp.status_code in (200, 201)
    cmp_id = first_present(extract_item(c_resp.json()), ("complaint_id", "id"))

    for next_stage in COMPLAINT_STAGES[1:]:
        payload = {"to_status": next_stage, "notes": f"Moving to {next_stage}"}
        if next_stage == "RESOLVED":
            payload["resolution_notes"] = "Refund issued to passenger"
        tr = api_client.patch(f"/api/admin/complaints/{cmp_id}/transition", headers=hdrs, json=payload)
        assert tr.status_code == 200, f"Transition to {next_stage} failed: {tr.status_code} -> {tr.text}"
        updated = extract_item(tr.json(), ("complaint", "item", "data"))
        assert updated.get("status") == next_stage

    det = api_client.get(f"/api/admin/complaints/{cmp_id}", headers=hdrs)
    assert det.status_code == 200
    det_payload = det.json()
    cmp_obj = extract_item(det_payload, ("complaint", "item", "data"))
    assert cmp_obj.get("status") == "CLOSED"
    assert cmp_obj.get("resolved_at")
    assert cmp_obj.get("closed_at")
    history = first_present(det_payload, ("history", "complaint_history"), cmp_obj.get("history", []))
    assert len(history) >= 5


def test_t1_f11_03_assign_complaint_and_add_comments(api_client, role_sessions, auth_headers):
    """T1-F11-03: Assigning a complaint and posting comments persist in complaint_history & audit logs."""
    hdrs = auth_headers("COMPLAINT_OFFICER")
    officer_uid = role_sessions["COMPLAINT_OFFICER"]["user"]["user_id"]

    c_resp = api_client.post(
        "/api/admin/complaints",
        headers=hdrs,
        json={"category": "cleanliness", "priority": "LOW", "title": "Assign & comment", "description": "Bus dirty"},
    )
    assert c_resp.status_code in (200, 201)
    cmp_id = first_present(extract_item(c_resp.json()), ("complaint_id", "id"))

    a_resp = api_client.post(
        f"/api/admin/complaints/{cmp_id}/assign",
        headers=hdrs,
        json={"assigned_to_user_id": officer_uid, "notes": "Assigned to shift officer"},
    )
    assert a_resp.status_code == 200, a_resp.text
    assigned_obj = extract_item(a_resp.json(), ("complaint", "item", "data"))
    assert assigned_obj.get("assigned_to_user_id") == officer_uid

    cm_resp = api_client.post(
        f"/api/admin/complaints/{cmp_id}/comments",
        headers=hdrs,
        json={"notes": "Depot supervisor contacted for cleaning"},
    )
    assert cm_resp.status_code in (200, 201), cm_resp.text

    det = api_client.get(f"/api/admin/complaints/{cmp_id}", headers=hdrs)
    assert det.status_code == 200
    assert deep_contains_text(det.json(), "Depot supervisor contacted for cleaning")


def test_t1_f11_04_list_complaints_filters_and_sla_breach_detection(
    api_client, auth_headers, isolated_test_db: Path
):
    """T1-F11-04: Filtering complaints by status, category, priority, and sla_breached returns accurate matches."""
    now_iso = get_utc_now().isoformat()
    past_due = (get_utc_now() - timedelta(hours=6)).isoformat()
    future_due = (get_utc_now() + timedelta(hours=24)).isoformat()

    conn = call_storage._get_connection()
    try:
        with conn:
            conn.execute(
                """INSERT INTO complaints
                   (complaint_id, ticket_number, category, priority, status, title, description, sla_due_at, sla_breached, created_at, updated_at)
                   VALUES ('cmp-breached-1', 'CMP-BR-001', 'safety', 'CRITICAL', 'IN_PROGRESS', 'Overdue safety', 'Urgent', ?, 0, ?, ?)""",
                (past_due, now_iso, now_iso),
            )
            conn.execute(
                """INSERT INTO complaints
                   (complaint_id, ticket_number, category, priority, status, title, description, sla_due_at, sla_breached, created_at, updated_at)
                   VALUES ('cmp-ontime-1', 'CMP-OK-001', 'fare', 'LOW', 'NEW', 'On time fare', 'Minor', ?, 0, ?, ?)""",
                (future_due, now_iso, now_iso),
            )
    finally:
        conn.close()

    hdrs = auth_headers("COMPLAINT_OFFICER")
    r_br = api_client.get("/api/admin/complaints", headers=hdrs, params={"sla_breached": "true"})
    assert r_br.status_code == 200
    br_items = extract_list(r_br.json(), ("items", "complaints", "results", "data"))
    assert any(c.get("complaint_id") == "cmp-breached-1" for c in br_items)
    assert all(c.get("complaint_id") != "cmp-ontime-1" for c in br_items)

    r_flt = api_client.get(
        "/api/admin/complaints",
        headers=hdrs,
        params={"status": "IN_PROGRESS", "category": "safety", "priority": "CRITICAL"},
    )
    assert r_flt.status_code == 200
    flt_items = extract_list(r_flt.json(), ("items", "complaints", "results", "data"))
    assert len(flt_items) == 1 and flt_items[0].get("complaint_id") == "cmp-breached-1"


def test_t1_f11_05_operations_manager_and_super_admin_can_manage_complaints(api_client, auth_headers):
    """T1-F11-05: Both OPERATIONS_MANAGER and SUPER_ADMIN can create and transition complaints."""
    for role in ("OPERATIONS_MANAGER", "SUPER_ADMIN"):
        hdrs = auth_headers(role)
        r = api_client.post(
            "/api/admin/complaints",
            headers=hdrs,
            json={"category": "schedule", "priority": "MEDIUM", "title": f"{role} cmp", "description": "Managed"},
        )
        assert r.status_code in (200, 201)
        cid = first_present(extract_item(r.json()), ("complaint_id", "id"))
        tr = api_client.patch(
            f"/api/admin/complaints/{cid}/transition",
            headers=hdrs,
            json={"to_status": "UNDER_REVIEW", "notes": f"Reviewed by {role}"},
        )
        assert tr.status_code == 200


# =============================================================================
# F11: Complaint Management API — Tier 2 (5 tests)
# =============================================================================

def test_t2_f11_01_complaint_invalid_transition_skipping_states_rejected(api_client, auth_headers):
    """T2-F11-01: Skipping complaint states (NEW -> RESOLVED or NEW -> CLOSED) is rejected 400/409/422."""
    hdrs = auth_headers("COMPLAINT_OFFICER")
    c_resp = api_client.post(
        "/api/admin/complaints",
        headers=hdrs,
        json={"category": "fare", "priority": "MEDIUM", "title": "Skip test", "description": "Skip"},
    )
    assert c_resp.status_code in (200, 201)
    cid = first_present(extract_item(c_resp.json()), ("complaint_id", "id"))

    for bad_stage in ("RESOLVED", "CLOSED", "IN_PROGRESS"):
        r = api_client.patch(
            f"/api/admin/complaints/{cid}/transition",
            headers=hdrs,
            json={"to_status": bad_stage, "notes": "Invalid jump"},
        )
        assert r.status_code in (400, 409, 422), f"Expected rejection jumping NEW->{bad_stage}, got {r.status_code}"

    det = api_client.get(f"/api/admin/complaints/{cid}", headers=hdrs)
    assert extract_item(det.json(), ("complaint", "item", "data")).get("status") == "NEW"


def test_t2_f11_02_complaint_backwards_and_closed_transitions_rejected(api_client, auth_headers):
    """T2-F11-02: Backwards transitions and mutating a CLOSED complaint are rejected 400/409/422."""
    hdrs = auth_headers("COMPLAINT_OFFICER")
    c_resp = api_client.post(
        "/api/admin/complaints",
        headers=hdrs,
        json={"category": "fare", "priority": "LOW", "title": "Backwards test", "description": "Back"},
    )
    cid = first_present(extract_item(c_resp.json()), ("complaint_id", "id"))

    for stage in ("UNDER_REVIEW", "ASSIGNED", "IN_PROGRESS", "RESOLVED"):
        assert api_client.patch(
            f"/api/admin/complaints/{cid}/transition", headers=hdrs, json={"to_status": stage}
        ).status_code == 200

    # Backwards RESOLVED -> NEW rejected
    r_back = api_client.patch(
        f"/api/admin/complaints/{cid}/transition", headers=hdrs, json={"to_status": "NEW"}
    )
    assert r_back.status_code in (400, 409, 422)

    # Close cleanly
    assert api_client.patch(
        f"/api/admin/complaints/{cid}/transition", headers=hdrs, json={"to_status": "CLOSED"}
    ).status_code == 200

    # Mutating CLOSED -> IN_PROGRESS rejected
    r_closed = api_client.patch(
        f"/api/admin/complaints/{cid}/transition", headers=hdrs, json={"to_status": "IN_PROGRESS"}
    )
    assert r_closed.status_code in (400, 409, 422)


def test_t2_f11_03_complaint_rbac_denials_for_reviewer_operator_auditor(api_client, auth_headers):
    """T2-F11-03: CALL_REVIEWER, SYSTEM_OPERATOR, and AUDITOR_READ_ONLY receive 403 on complaint writes."""
    c_resp = api_client.post(
        "/api/admin/complaints",
        headers=auth_headers("COMPLAINT_OFFICER"),
        json={"category": "fare", "priority": "LOW", "title": "RBAC deny", "description": "Deny"},
    )
    cid = first_present(extract_item(c_resp.json()), ("complaint_id", "id"))

    for role in ("CALL_REVIEWER", "SYSTEM_OPERATOR", "AUDITOR_READ_ONLY"):
        hdrs = auth_headers(role)
        assert api_client.post(
            "/api/admin/complaints",
            headers=hdrs,
            json={"category": "fare", "priority": "LOW", "title": "X", "description": "Y"},
        ).status_code == 403
        assert api_client.patch(
            f"/api/admin/complaints/{cid}/transition",
            headers=hdrs,
            json={"to_status": "UNDER_REVIEW"},
        ).status_code == 403
        assert api_client.post(
            f"/api/admin/complaints/{cid}/assign",
            headers=hdrs,
            json={"assigned_to_user_id": "someone"},
        ).status_code == 403


def test_t2_f11_04_complaint_missing_required_fields_or_invalid_assignee(api_client, auth_headers):
    """T2-F11-04: Blank title/description, invalid priority, or unknown assignee rejected 400/404/422."""
    hdrs = auth_headers("COMPLAINT_OFFICER")
    r_blank = api_client.post(
        "/api/admin/complaints",
        headers=hdrs,
        json={"category": "fare", "priority": "MEDIUM", "title": "", "description": ""},
    )
    assert r_blank.status_code in (400, 422)

    r_prio = api_client.post(
        "/api/admin/complaints",
        headers=hdrs,
        json={"category": "fare", "priority": "MEGA_URGENT", "title": "Valid", "description": "Valid"},
    )
    assert r_prio.status_code in (400, 422)

    ok = api_client.post(
        "/api/admin/complaints",
        headers=hdrs,
        json={"category": "fare", "priority": "MEDIUM", "title": "Assignee chk", "description": "Check"},
    )
    cid = first_present(extract_item(ok.json()), ("complaint_id", "id"))
    r_assign = api_client.post(
        f"/api/admin/complaints/{cid}/assign",
        headers=hdrs,
        json={"assigned_to_user_id": "nonexistent-user-999"},
    )
    assert r_assign.status_code in (400, 404, 422)


def test_t2_f11_05_complaint_nonexistent_id_and_raw_caller_phone_masking(api_client, auth_headers):
    """T2-F11-05: Missing complaint ID returns 404; raw phone supplied in caller_masked is masked on response."""
    hdrs = auth_headers("COMPLAINT_OFFICER")
    assert api_client.get("/api/admin/complaints/missing-cmp-id-999", headers=hdrs).status_code == 404

    r_create = api_client.post(
        "/api/admin/complaints",
        headers=hdrs,
        json={
            "category": "fare",
            "priority": "HIGH",
            "caller_masked": "+919876543210",
            "title": "Phone mask test",
            "description": "Ensure phone masked",
        },
    )
    assert r_create.status_code in (200, 201)
    assert_no_raw_pii(r_create.json(), raw_phones=["+919876543210"])


# =============================================================================
# F12: Incident Management API — Tier 1 (5 tests)
# =============================================================================

def test_t1_f12_01_create_incident_sev1_to_sev4(api_client, auth_headers):
    """T1-F12-01: SYSTEM_OPERATOR creates SEV-1..SEV-4 incidents with unique incident_number and audit trail."""
    hdrs = auth_headers("SYSTEM_OPERATOR")
    seen_numbers = set()
    for sev in INCIDENT_SEVERITIES:
        r = api_client.post(
            "/api/admin/incidents",
            headers=hdrs,
            json={
                "title": f"Test {sev} incident",
                "description": f"Automated check for {sev}",
                "severity": sev,
                "subsystem": "stt",
            },
        )
        assert r.status_code in (200, 201), f"Failed creating {sev}: {r.text}"
        inc = extract_item(r.json(), ("incident", "item", "data"))
        assert inc.get("severity") == sev
        assert inc.get("status") == "OPEN"
        assert inc.get("incident_number") not in seen_numbers
        seen_numbers.add(inc.get("incident_number"))


def test_t1_f12_02_incident_full_lifecycle_open_to_closed(api_client, auth_headers):
    """T1-F12-02: Stepping OPEN -> INVESTIGATING -> MITIGATED -> RESOLVED -> CLOSED populates all timestamps."""
    hdrs = auth_headers("SYSTEM_OPERATOR")
    r = api_client.post(
        "/api/admin/incidents",
        headers=hdrs,
        json={"title": "Lifecycle inc", "description": "Full flow", "severity": "SEV-2", "subsystem": "redis"},
    )
    assert r.status_code in (200, 201)
    inc_id = first_present(extract_item(r.json()), ("incident_id", "id"))

    for stage in INCIDENT_STAGES[1:]:
        payload = {"status": stage, "note": f"Transition to {stage}"}
        if stage == "RESOLVED":
            payload["resolution_summary"] = "Redis pool reconnected and verified"
        pr = api_client.patch(f"/api/admin/incidents/{inc_id}", headers=hdrs, json=payload)
        assert pr.status_code == 200, f"Incident transition to {stage} failed: {pr.text}"
        assert extract_item(pr.json(), ("incident", "item", "data")).get("status") == stage

    det = api_client.get(f"/api/admin/incidents/{inc_id}", headers=hdrs)
    assert det.status_code == 200
    det_payload = det.json()
    inc_obj = extract_item(det_payload, ("incident", "item", "data"))
    assert inc_obj.get("status") == "CLOSED"
    assert inc_obj.get("mitigated_at")
    assert inc_obj.get("resolved_at")
    assert inc_obj.get("closed_at")
    assert inc_obj.get("resolution_summary") == "Redis pool reconnected and verified"


def test_t1_f12_03_incident_assign_severity_change_and_updates_timeline(
    api_client, role_sessions, auth_headers
):
    """T1-F12-03: Updating severity, assignee, and posting timeline notes persists chronologically."""
    hdrs = auth_headers("OPERATIONS_MANAGER")
    op_uid = role_sessions["SYSTEM_OPERATOR"]["user"]["user_id"]

    r = api_client.post(
        "/api/admin/incidents",
        headers=hdrs,
        json={"title": "Escalation test", "description": "Initial SEV-2", "severity": "SEV-2", "subsystem": "telephony"},
    )
    inc_id = first_present(extract_item(r.json()), ("incident_id", "id"))

    p = api_client.patch(
        f"/api/admin/incidents/{inc_id}",
        headers=hdrs,
        json={"severity": "SEV-1", "assigned_to_user_id": op_uid, "note": "Escalated to SEV-1"},
    )
    assert p.status_code == 200
    updated = extract_item(p.json(), ("incident", "item", "data"))
    assert updated.get("severity") == "SEV-1"
    assert updated.get("assigned_to_user_id") == op_uid

    u = api_client.post(
        f"/api/admin/incidents/{inc_id}/updates",
        headers=hdrs,
        json={"note": "Carrier Exotel status ticket opened"},
    )
    assert u.status_code in (200, 201)

    det = api_client.get(f"/api/admin/incidents/{inc_id}", headers=hdrs)
    assert deep_contains_text(det.json(), "Carrier Exotel status ticket opened")


def test_t1_f12_04_list_incidents_filter_by_status_severity_subsystem(api_client, auth_headers):
    """T1-F12-04: Filtering /api/admin/incidents by status, severity, and subsystem returns exact matches."""
    hdrs = auth_headers("SYSTEM_OPERATOR")
    api_client.post(
        "/api/admin/incidents",
        headers=hdrs,
        json={"title": "STT issue", "description": "D", "severity": "SEV-1", "subsystem": "stt"},
    )
    api_client.post(
        "/api/admin/incidents",
        headers=hdrs,
        json={"title": "Redis issue", "description": "D", "severity": "SEV-3", "subsystem": "redis"},
    )

    resp = api_client.get(
        "/api/admin/incidents",
        headers=hdrs,
        params={"status": "OPEN", "severity": "SEV-1", "subsystem": "stt"},
    )
    assert resp.status_code == 200
    items = extract_list(resp.json(), ("items", "incidents", "results", "data"))
    assert len(items) >= 1
    assert all(i.get("severity") == "SEV-1" and i.get("subsystem") == "stt" for i in items)


def test_t1_f12_05_super_admin_incident_resolution_audit(api_client, auth_headers):
    """T1-F12-05: Resolving an incident writes an audit log referencing resource_type='incident' and incident_id."""
    hdrs = auth_headers("SUPER_ADMIN")
    r = api_client.post(
        "/api/admin/incidents",
        headers=hdrs,
        json={"title": "Audit inc", "description": "D", "severity": "SEV-2", "subsystem": "database"},
    )
    inc_id = first_present(extract_item(r.json()), ("incident_id", "id"))
    for st in ("INVESTIGATING", "MITIGATED", "RESOLVED"):
        assert api_client.patch(
            f"/api/admin/incidents/{inc_id}",
            headers=hdrs,
            json={"status": st, "resolution_summary": "Done" if st == "RESOLVED" else None},
        ).status_code == 200

    assert_audit_entry_exists(
        api_client,
        auth_headers("AUDITOR_READ_ONLY"),
        resource_type="incident",
        resource_id=inc_id,
    )


# =============================================================================
# F12: Incident Management API — Tier 2 (5 tests)
# =============================================================================

def test_t2_f12_01_incident_invalid_severity_rejected(api_client, auth_headers):
    """T2-F12-01: Invalid severities outside SEV-1..SEV-4 are rejected 400/422."""
    hdrs = auth_headers("SYSTEM_OPERATOR")
    for bad_sev in ("SEV-99", "CRITICAL", "P0"):
        r = api_client.post(
            "/api/admin/incidents",
            headers=hdrs,
            json={"title": "Bad sev", "description": "D", "severity": bad_sev, "subsystem": "stt"},
        )
        assert r.status_code in (400, 422)


def test_t2_f12_02_incident_invalid_or_backwards_status_transition_rejected(api_client, auth_headers):
    """T2-F12-02: Skipping OPEN->CLOSED or going backwards RESOLVED->OPEN is rejected 400/409/422."""
    hdrs = auth_headers("SYSTEM_OPERATOR")
    r = api_client.post(
        "/api/admin/incidents",
        headers=hdrs,
        json={"title": "Bad transition", "description": "D", "severity": "SEV-2", "subsystem": "stt"},
    )
    inc_id = first_present(extract_item(r.json()), ("incident_id", "id"))

    r_skip = api_client.patch(f"/api/admin/incidents/{inc_id}", headers=hdrs, json={"status": "CLOSED"})
    assert r_skip.status_code in (400, 409, 422)

    for st in ("INVESTIGATING", "MITIGATED", "RESOLVED"):
        assert api_client.patch(f"/api/admin/incidents/{inc_id}", headers=hdrs, json={"status": st}).status_code == 200

    r_back = api_client.patch(f"/api/admin/incidents/{inc_id}", headers=hdrs, json={"status": "OPEN"})
    assert r_back.status_code in (400, 409, 422)


def test_t2_f12_03_incident_rbac_denials_for_officer_reviewer_auditor(api_client, auth_headers):
    """T2-F12-03: COMPLAINT_OFFICER, CALL_REVIEWER, and AUDITOR_READ_ONLY receive 403 on incident writes."""
    r = api_client.post(
        "/api/admin/incidents",
        headers=auth_headers("SYSTEM_OPERATOR"),
        json={"title": "RBAC inc", "description": "D", "severity": "SEV-3", "subsystem": "tts"},
    )
    inc_id = first_present(extract_item(r.json()), ("incident_id", "id"))

    for role in ("COMPLAINT_OFFICER", "CALL_REVIEWER", "AUDITOR_READ_ONLY"):
        hdrs = auth_headers(role)
        assert api_client.post(
            "/api/admin/incidents",
            headers=hdrs,
            json={"title": "X", "description": "D", "severity": "SEV-3", "subsystem": "tts"},
        ).status_code == 403
        assert api_client.patch(
            f"/api/admin/incidents/{inc_id}",
            headers=hdrs,
            json={"status": "INVESTIGATING"},
        ).status_code == 403
        assert api_client.post(
            f"/api/admin/incidents/{inc_id}/updates",
            headers=hdrs,
            json={"note": "unauthorized"},
        ).status_code == 403


def test_t2_f12_04_incident_nonexistent_id_and_empty_note_rejected(api_client, auth_headers):
    """T2-F12-04: Missing incident ID returns 404; empty timeline note returns 400/422."""
    hdrs = auth_headers("SYSTEM_OPERATOR")
    assert api_client.get("/api/admin/incidents/missing-inc-999", headers=hdrs).status_code == 404

    r = api_client.post(
        "/api/admin/incidents",
        headers=hdrs,
        json={"title": "Note chk", "description": "D", "severity": "SEV-4", "subsystem": "llm"},
    )
    inc_id = first_present(extract_item(r.json()), ("incident_id", "id"))
    r_empty = api_client.post(f"/api/admin/incidents/{inc_id}/updates", headers=hdrs, json={"note": ""})
    assert r_empty.status_code in (400, 422)


def test_t2_f12_05_incident_delete_not_allowed(api_client, auth_headers):
    """T2-F12-05: DELETE /api/admin/incidents/{id} is disallowed (405/403/404) for audit retention."""
    hdrs = auth_headers("SUPER_ADMIN")
    r = api_client.post(
        "/api/admin/incidents",
        headers=hdrs,
        json={"title": "No delete", "description": "D", "severity": "SEV-3", "subsystem": "workers"},
    )
    inc_id = first_present(extract_item(r.json()), ("incident_id", "id"))
    d = api_client.delete(f"/api/admin/incidents/{inc_id}", headers=hdrs)
    assert d.status_code in (403, 404, 405)


# =============================================================================
# Tier 3 Pairwise Chains: T3-PW-08 & T3-PW-09
# =============================================================================

def test_t3_pw_08_complaint_sla_breach_propagates_overview_and_analytics(
    api_client, auth_headers, isolated_test_db: Path
):
    """T3-PW-08 (F11+F5+F8): Past-due unresolved complaint + closed on-time complaint yield 50% SLA compliance."""
    now_iso = get_utc_now().isoformat()
    past_due = (get_utc_now() - timedelta(hours=5)).isoformat()
    future_due = (get_utc_now() + timedelta(hours=10)).isoformat()

    conn = call_storage._get_connection()
    try:
        with conn:
            conn.execute(
                """INSERT INTO complaints
                   (complaint_id, ticket_number, category, priority, status, title, description, sla_due_at, sla_breached, created_at, updated_at)
                   VALUES ('pw08-br', 'CMP-PW08-1', 'delay', 'HIGH', 'IN_PROGRESS', 'Overdue', 'D', ?, 0, ?, ?)""",
                (past_due, now_iso, now_iso),
            )
            conn.execute(
                """INSERT INTO complaints
                   (complaint_id, ticket_number, category, priority, status, title, description, sla_due_at, sla_breached, created_at, updated_at)
                   VALUES ('pw08-ok', 'CMP-PW08-2', 'fare', 'LOW', 'CLOSED', 'On time', 'D', ?, 0, ?, ?)""",
                (future_due, now_iso, now_iso),
            )
    finally:
        conn.close()

    hdrs = auth_headers("OPERATIONS_MANAGER")
    br_list = api_client.get("/api/admin/complaints", headers=hdrs, params={"sla_breached": "true"})
    assert br_list.status_code == 200
    assert any(c.get("complaint_id") == "pw08-br" for c in extract_list(br_list.json(), ("items", "complaints", "results", "data")))

    ov = api_client.get("/api/admin/overview", headers=hdrs)
    ana = api_client.get("/api/admin/analytics", headers=hdrs)
    assert ov.status_code == 200 and ana.status_code == 200
    sla_vals = [float(v) for v in deep_find_values(ana.json(), ("sla_compliance_rate", "compliance_rate")) if isinstance(v, (int, float))]
    assert any(45.0 <= v <= 55.0 for v in sla_vals), f"Expected ~50% SLA compliance in {ana.json()!r}"


def test_t3_pw_09_knowledge_route_stop_cross_checked_with_complaint(api_client, auth_headers):
    """T3-PW-09 (F10+F11): Valid route/stop from read-only knowledge links cleanly into complaint creation."""
    r_routes = api_client.get("/api/admin/knowledge/routes", headers=auth_headers("COMPLAINT_OFFICER"), params={"q": "131"})
    r_stops = api_client.get("/api/admin/knowledge/stops", headers=auth_headers("COMPLAINT_OFFICER"), params={"q": "CBS"})
    assert r_routes.status_code == 200 and r_stops.status_code == 200
    routes = extract_list(r_routes.json(), ("items", "routes", "results", "data"))
    stops = extract_list(r_stops.json(), ("items", "stops", "results", "data"))
    assert len(routes) >= 1 and len(stops) >= 1

    rno = str(routes[0].get("rno") or routes[0].get("route_number") or "131")
    stop_name = str(stops[0].get("stop_name") or stops[0].get("name") or "CBS")

    c_resp = api_client.post(
        "/api/admin/complaints",
        headers=auth_headers("COMPLAINT_OFFICER"),
        json={
            "category": "stop_issue",
            "priority": "MEDIUM",
            "title": "Stop shelter maintenance",
            "description": "Cross-checked with GTFS route/stop",
            "route_number": rno,
            "stop_name": stop_name,
        },
    )
    assert c_resp.status_code in (200, 201)
    cmp_obj = extract_item(c_resp.json(), ("complaint", "item", "data"))
    assert cmp_obj.get("route_number") == rno
    assert cmp_obj.get("stop_name") == stop_name

    # Knowledge remains strictly read-only
    assert api_client.post("/api/admin/knowledge/routes", headers=auth_headers("SUPER_ADMIN"), json={}).status_code in (403, 404, 405)
