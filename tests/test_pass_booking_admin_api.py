"""
Phase 1 Admin Booking API, 6-Role RBAC, Audit Log, Export & SSE Verification Suite.

Covers Section 9.6:
- Unauthenticated 401 enforcement
- Full 6-role RBAC matrix (SUPER_ADMIN, OPERATIONS_MANAGER write; AUDITOR_READ_ONLY read-only;
  COMPLAINT_OFFICER, CALL_REVIEWER, SYSTEM_OPERATOR denied)
- Center / Slot / Booking API CRUD, filters, pagination & domain error contracts
- Idempotency-Key replay & conflict handling
- CSV & JSON export with formula-injection neutralization & PII masking
- Append-only admin_audit_logs verification with zero unmasked phone numbers
- Authenticated SSE /api/admin/bookings/stream smoke verification
"""
from __future__ import annotations

import csv
import io
import json
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from backend.app.core.admin_auth import ADMIN_ROLES
from backend.app.core.config import settings
from backend.app.main import app
from backend.app.services.timezone_utils import get_ist_business_date


def _future_date_str(days_ahead: int = 2) -> str:
    return (date.fromisoformat(get_ist_business_date()) + timedelta(days=days_ahead)).isoformat()


@pytest.fixture(autouse=True)
def _enable_booking_feature_for_api_suite(monkeypatch):
    """Enable PASS_BOOKING_ENABLED inside Phase 1 API functional suite; kill-switch tests live separately."""
    monkeypatch.setattr(settings, "PASS_BOOKING_ENABLED", True)


def _login_headers(client: TestClient, username: str, password: str) -> dict:
    resp = client.post("/api/admin/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def test_9_6_rbac_six_roles_matrix_on_booking_apis(isolated_test_db):
    client = TestClient(app)
    super_h = _login_headers(
        client,
        settings.ADMIN_BOOTSTRAP_USERNAME,
        settings.get_effective_bootstrap_password(),
    )

    role_headers = {"SUPER_ADMIN": super_h}
    for role in ADMIN_ROLES:
        if role == "SUPER_ADMIN":
            continue
        uname = f"bk_{role.lower()}"
        pwd = f"Pass_{role}_2026!"
        r = client.post(
            "/api/admin/users",
            headers=super_h,
            json={
                "username": uname,
                "email": f"{uname}@citylinc.in",
                "full_name": f"Test {role}",
                "password": pwd,
                "role": role,
            },
        )
        assert r.status_code == 201, r.text
        role_headers[role] = _login_headers(client, uname, pwd)

    # Unauthenticated requests must be rejected with 401
    for method, path in [
        ("GET", "/api/admin/pass-centers"),
        ("POST", "/api/admin/pass-centers"),
        ("GET", "/api/admin/pass-slots"),
        ("GET", "/api/admin/bookings"),
        ("POST", "/api/admin/bookings"),
        ("GET", "/api/admin/bookings/export"),
        ("GET", "/api/admin/bookings/stream"),
    ]:
        assert client.request(method, path).status_code == 401

    # Seed center & slots as SUPER_ADMIN
    d_str = _future_date_str(2)
    c_resp = client.post(
        "/api/admin/pass-centers",
        headers=super_h,
        json={
            "code": "API_CBS",
            "name": "API Test Center",
            "address": "Platform 1",
            "open_time": "09:00",
            "close_time": "11:00",
            "working_days": [0, 1, 2, 3, 4, 5, 6],
            "slot_duration_minutes": 60,
            "default_slot_capacity": 5,
        },
    )
    assert c_resp.status_code == 201, c_resp.text
    center_id = c_resp.json()["center"]["center_id"]

    g_resp = client.post(
        "/api/admin/pass-slots/generate",
        headers=super_h,
        json={"center_id": center_id, "date_from": d_str, "date_to": d_str},
    )
    assert g_resp.status_code == 201
    slot_id = g_resp.json()["items"][0]["slot_id"]

    # Read & Write RBAC checks across all 6 roles
    for role, hdr in role_headers.items():
        r_get = client.get("/api/admin/bookings", headers=hdr)
        r_centers = client.get("/api/admin/pass-centers", headers=hdr)
        r_slots = client.get("/api/admin/pass-slots", headers=hdr)
        r_export = client.get("/api/admin/bookings/export?format=json", headers=hdr)

        if role in ("SUPER_ADMIN", "OPERATIONS_MANAGER", "AUDITOR_READ_ONLY"):
            assert r_get.status_code == 200
            assert r_centers.status_code == 200
            assert r_slots.status_code == 200
            assert r_export.status_code == 200
        else:
            assert r_get.status_code == 403, f"Role {role} should be denied GET /bookings"
            assert r_centers.status_code == 403
            assert r_slots.status_code == 403
            assert r_export.status_code == 403

        # Mutation attempts by non-write roles MUST fail with 403
        r_mut = client.post(
            "/api/admin/bookings",
            headers=hdr,
            json={
                "center_id": center_id,
                "slot_id": slot_id,
                "applicant_name": f"Applicant {role}",
                "applicant_phone": f"98220010{list(role_headers.keys()).index(role):02d}",
                "pass_category": "student_pass",
            },
        )
        if role in ("SUPER_ADMIN", "OPERATIONS_MANAGER"):
            assert r_mut.status_code == 201, r_mut.text
        else:
            assert r_mut.status_code == 403, f"Role {role} unexpectedly mutated bookings"

    # AUDITOR_READ_ONLY denied on all other mutation routes as well
    aud_h = role_headers["AUDITOR_READ_ONLY"]
    assert client.post("/api/admin/pass-centers", headers=aud_h, json={"code": "X", "name": "X", "address": "X"}).status_code == 403
    assert client.patch(f"/api/admin/pass-centers/{center_id}", headers=aud_h, json={"name": "Nope"}).status_code == 403
    assert client.post("/api/admin/pass-slots/generate", headers=aud_h, json={"center_id": center_id, "date_from": d_str}).status_code == 403
    assert client.patch(f"/api/admin/pass-slots/{slot_id}", headers=aud_h, json={"is_blocked": True}).status_code == 403

    # Also verify non-booking roles receive 403 on SSE stream
    assert client.get("/api/admin/bookings/stream", headers=role_headers["CALL_REVIEWER"]).status_code == 403


def test_booking_api_crud_filters_export_audit_and_error_codes(isolated_test_db):
    client = TestClient(app)
    super_h = _login_headers(
        client,
        settings.ADMIN_BOOTSTRAP_USERNAME,
        settings.get_effective_bootstrap_password(),
    )

    d_str = _future_date_str(2)
    c_resp = client.post(
        "/api/admin/pass-centers",
        headers=super_h,
        json={
            "code": "E2E_CTR",
            "name": "E2E Counter",
            "address": "Main Bus Stand",
            "open_time": "10:00",
            "close_time": "12:00",
            "working_days": [0, 1, 2, 3, 4, 5, 6],
            "slot_duration_minutes": 60,
            "default_slot_capacity": 1,
        },
    )
    assert c_resp.status_code == 201
    center_id = c_resp.json()["center"]["center_id"]

    g_resp = client.post(
        "/api/admin/pass-slots/generate",
        headers=super_h,
        json={"center_id": center_id, "date_from": d_str, "date_to": d_str},
    )
    assert g_resp.status_code == 201
    slots = g_resp.json()["items"]
    slot1, slot2 = slots[0], slots[1]

    raw_phone_1 = "9876543210"
    raw_phone_2 = "9876501234"

    # Create booking with formula-like name to test CSV injection protection on export
    b1_resp = client.post(
        "/api/admin/bookings",
        headers={**super_h, "Idempotency-Key": "api-idem-1"},
        json={
            "center_id": center_id,
            "slot_id": slot1["slot_id"],
            "applicant_name": "=CMD|'/C calc'!A0",
            "applicant_phone": raw_phone_1,
            "pass_category": "student_pass",
            "notes": f"Call back {raw_phone_1}",
        },
    )
    assert b1_resp.status_code == 201, b1_resp.text
    b1 = b1_resp.json()["booking"]
    assert b1["phone_masked"] == "+91XXXXXX3210"
    assert raw_phone_1 not in json.dumps(b1)

    # Idempotency replay returns same booking without error
    b1_replay = client.post(
        "/api/admin/bookings",
        headers={**super_h, "Idempotency-Key": "api-idem-1"},
        json={
            "center_id": center_id,
            "slot_id": slot1["slot_id"],
            "applicant_name": "=CMD|'/C calc'!A0",
            "applicant_phone": raw_phone_1,
            "pass_category": "student_pass",
        },
    )
    assert b1_replay.status_code == 201
    assert b1_replay.json()["booking"]["booking_id"] == b1["booking_id"]
    assert b1_replay.json()["booking"]["idempotent_replay"] is True

    # Idempotency conflict returns 409 IDEMPOTENCY_CONFLICT
    b1_conflict = client.post(
        "/api/admin/bookings",
        headers={**super_h, "Idempotency-Key": "api-idem-1"},
        json={
            "center_id": center_id,
            "slot_id": slot2["slot_id"],
            "applicant_name": "=CMD|'/C calc'!A0",
            "applicant_phone": raw_phone_1,
            "pass_category": "student_pass",
        },
    )
    assert b1_conflict.status_code == 409
    assert b1_conflict.json()["code"] == "IDEMPOTENCY_CONFLICT"

    # Full slot error returns 409 SLOT_FULL + string detail
    full_resp = client.post(
        "/api/admin/bookings",
        headers=super_h,
        json={
            "center_id": center_id,
            "slot_id": slot1["slot_id"],
            "applicant_name": "Second Caller",
            "applicant_phone": raw_phone_2,
            "pass_category": "open_ended_pass",
        },
    )
    assert full_resp.status_code == 409
    assert full_resp.json()["code"] == "SLOT_FULL"
    assert isinstance(full_resp.json()["detail"], str)

    # Block slot2 -> reschedule into blocked slot rejected with SLOT_BLOCKED
    blk = client.patch(f"/api/admin/pass-slots/{slot2['slot_id']}", headers=super_h, json={"is_blocked": True})
    assert blk.status_code == 200
    resch_blk = client.post(
        f"/api/admin/bookings/{b1['booking_id']}/reschedule",
        headers=super_h,
        json={"new_slot_id": slot2["slot_id"]},
    )
    assert resch_blk.status_code == 409
    assert resch_blk.json()["code"] == "SLOT_BLOCKED"

    # Unblock & raise capacity on slot2 -> reschedule succeeds
    assert client.patch(
        f"/api/admin/pass-slots/{slot2['slot_id']}",
        headers=super_h,
        json={"is_blocked": False, "capacity": 4},
    ).status_code == 200
    resch_ok = client.post(
        f"/api/admin/bookings/{b1['booking_id']}/reschedule",
        headers=super_h,
        json={"new_slot_id": slot2["slot_id"], "notes": "Moved to afternoon"},
    )
    assert resch_ok.status_code == 200
    assert resch_ok.json()["booking"]["slot_id"] == slot2["slot_id"]

    # Check-in -> Complete lifecycle + invalid transition check
    assert client.patch(
        f"/api/admin/bookings/{b1['booking_id']}/status",
        headers=super_h,
        json={"to_status": "CHECKED_IN"},
    ).status_code == 200
    assert client.patch(
        f"/api/admin/bookings/{b1['booking_id']}/status",
        headers=super_h,
        json={"to_status": "COMPLETED"},
    ).status_code == 200
    bad_cancel = client.post(
        f"/api/admin/bookings/{b1['booking_id']}/cancel",
        headers=super_h,
        json={"reason": "Cannot cancel completed"},
    )
    assert bad_cancel.status_code == 409
    assert bad_cancel.json()["code"] == "INVALID_STATUS_TRANSITION"

    # List filters + KPIs check
    list_resp = client.get(
        f"/api/admin/bookings?center_id={center_id}&status=COMPLETED&pass_category=student_pass&q={b1['booking_ref']}",
        headers=super_h,
    )
    assert list_resp.status_code == 200
    ldata = list_resp.json()
    assert ldata["total"] == 1
    assert ldata["kpis"]["completed_appointments"] >= 1
    assert ldata["kpis"]["available_slots"] >= 4

    # History endpoint check
    hist_resp = client.get(f"/api/admin/bookings/{b1['booking_id']}/history", headers=super_h)
    assert hist_resp.status_code == 200
    assert [h["action"] for h in hist_resp.json()["items"]] == ["CREATED", "RESCHEDULED", "CHECKED_IN", "COMPLETED"]

    # CSV export neutralizes formula injection and preserves headers
    exp_csv = client.get("/api/admin/bookings/export?format=csv", headers=super_h)
    assert exp_csv.status_code == 200
    assert exp_csv.headers["X-Total-Count"] == "1"
    assert exp_csv.headers["X-Export-Truncated"] == "false"
    rows = list(csv.DictReader(io.StringIO(exp_csv.text)))
    assert len(rows) == 1
    assert rows[0]["applicant_name"].startswith("'=CMD")
    assert rows[0]["phone_masked"] == "'+91XXXXXX3210"
    assert raw_phone_1 not in exp_csv.text

    # Audit logs recorded without unmasked phone numbers
    aud_resp = client.get("/api/admin/audit-logs?resource_type=pass_booking&limit=50", headers=super_h)
    assert aud_resp.status_code == 200
    aud_items = aud_resp.json()["items"]
    actions = {a["action"] for a in aud_items}
    assert {"PASS_BOOKING_CREATED", "PASS_BOOKING_RESCHEDULED", "PASS_BOOKING_STATUS_UPDATED", "PASS_BOOKINGS_EXPORTED"}.issubset(actions)
    assert raw_phone_1 not in json.dumps(aud_items)
    assert raw_phone_2 not in json.dumps(aud_items)

    # Not-found returns 404 BOOKING_NOT_FOUND
    missing = client.get("/api/admin/bookings/nonexistent-id", headers=super_h)
    assert missing.status_code == 404
    assert missing.json()["code"] == "BOOKING_NOT_FOUND"


@pytest.mark.asyncio
async def test_booking_sse_stream_generator_emits_connected_and_updates(isolated_test_db):
    from backend.app.services.pass_booking_service import pass_booking_service
    from backend.app.api.admin.bookings_routes import stream_booking_events

    class _FakeReq:
        def __init__(self):
            self.calls = 0

        async def is_disconnected(self):
            self.calls += 1
            return self.calls >= 2

    req = _FakeReq()
    resp = await stream_booking_events(request=req, current_user={"user_id": "u1", "role": "SUPER_ADMIN"})
    gen = resp.body_iterator
    first_chunk = await gen.__anext__()
    assert "event: connected" in first_chunk
    assert '"kpis"' in first_chunk

    # Publish an event while connected and receive it immediately
    pass_booking_service.event_broker.publish("booking.created", {"booking_ref": "PAS-20261208-ABC123"})
    second_chunk = await gen.__anext__()
    assert "event: booking.created" in second_chunk
    assert "PAS-20261208-ABC123" in second_chunk
    await gen.aclose()
