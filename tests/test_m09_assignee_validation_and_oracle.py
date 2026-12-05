"""
Focused regression & ID-oracle tests for M-09:
- Complaint creation, transition, and assignment reject inactive users and non-complaint-handling roles
- Incident creation and update reject inactive users and non-incident-handling roles
- Invalid, inactive, and wrong-role assignees return an identical generic error (no user-ID oracle leak)
"""
from __future__ import annotations

import uuid

from fastapi.testclient import TestClient

from backend.app.core.admin_auth import hash_password
from backend.app.database.call_storage import call_storage
from backend.app.main import app


def _create_and_login(client: TestClient, role: str, *, is_active: bool = True) -> dict:
    uname = f"m09_{role.lower()}_{uuid.uuid4().hex[:6]}"
    pw = "M09TestPass!123"
    user = call_storage.create_admin_user(
        username=uname,
        password_hash=hash_password(pw),
        role=role,
        email=f"{uname}@citylinc.local",
        full_name=f"M09 {role}",
        is_active=is_active,
    )
    if not is_active:
        return {"user": user, "headers": {}}
    resp = client.post("/api/admin/auth/login", json={"username": uname, "password": pw})
    assert resp.status_code == 200, f"Login failed for {role}: {resp.text}"
    return {"user": user, "headers": {"Authorization": f"Bearer {resp.json()['access_token']}"}}


def test_m09_complaints_reject_inactive_and_wrong_role_assignees_with_uniform_error(
    isolated_test_db, monkeypatch
):
    monkeypatch.setattr(call_storage, "_pg_engine", None)
    client = TestClient(app)

    officer = _create_and_login(client, "COMPLAINT_OFFICER")
    inactive_officer = _create_and_login(client, "COMPLAINT_OFFICER", is_active=False)
    auditor = _create_and_login(client, "AUDITOR_READ_ONLY")
    sys_op = _create_and_login(client, "SYSTEM_OPERATOR")
    eligible_mgr = _create_and_login(client, "OPERATIONS_MANAGER")

    # 1. Create complaint with ineligible / inactive / nonexistent assignee -> uniform 400
    invalid_targets = [
        f"missing-{uuid.uuid4().hex[:8]}",
        inactive_officer["user"]["user_id"],
        auditor["user"]["user_id"],
        sys_op["user"]["user_id"],
    ]
    create_details = set()
    for bad_uid in invalid_targets:
        r = client.post(
            "/api/admin/complaints",
            headers=officer["headers"],
            json={
                "category": "fare",
                "priority": "MEDIUM",
                "title": "Assignee check",
                "description": "Validation check",
                "assigned_to_user_id": bad_uid,
            },
        )
        assert r.status_code == 400
        detail = r.json()["detail"]
        create_details.add(detail)
        assert bad_uid not in detail
        assert "inactive" not in detail.lower()
        assert "does not exist" not in detail.lower()
    assert create_details == {"Invalid or ineligible assignee."}

    # 2. Create unassigned complaint, then test /assign and /transition reject same targets uniformly
    c_ok = client.post(
        "/api/admin/complaints",
        headers=officer["headers"],
        json={"category": "fare", "priority": "MEDIUM", "title": "Clean case", "description": "Valid"},
    )
    assert c_ok.status_code == 201
    cid = c_ok.json()["complaint"]["complaint_id"]

    assign_details = set()
    for bad_uid in invalid_targets:
        ra = client.post(
            f"/api/admin/complaints/{cid}/assign",
            headers=officer["headers"],
            json={"assigned_to_user_id": bad_uid},
        )
        assert ra.status_code == 400
        assign_details.add(ra.json()["detail"])
    assert assign_details == {"Invalid or ineligible assignee."}

    # Step UNDER_REVIEW -> ASSIGNED checks transition assignee validation too
    assert client.patch(
        f"/api/admin/complaints/{cid}/transition",
        headers=officer["headers"],
        json={"to_status": "UNDER_REVIEW"},
    ).status_code == 200
    rt_bad = client.patch(
        f"/api/admin/complaints/{cid}/transition",
        headers=officer["headers"],
        json={"to_status": "ASSIGNED", "assigned_to_user_id": auditor["user"]["user_id"]},
    )
    assert rt_bad.status_code == 400
    assert rt_bad.json()["detail"] == "Invalid or ineligible assignee."

    # 3. Valid eligible assignee (OPERATIONS_MANAGER / COMPLAINT_OFFICER) succeeds
    r_assign_ok = client.post(
        f"/api/admin/complaints/{cid}/assign",
        headers=officer["headers"],
        json={"assigned_to_user_id": eligible_mgr["user"]["user_id"]},
    )
    assert r_assign_ok.status_code == 200
    assert r_assign_ok.json()["complaint"]["assigned_to_user_id"] == eligible_mgr["user"]["user_id"]


def test_m09_incidents_reject_inactive_and_wrong_role_assignees_with_uniform_error(
    isolated_test_db, monkeypatch
):
    monkeypatch.setattr(call_storage, "_pg_engine", None)
    client = TestClient(app)

    sys_op = _create_and_login(client, "SYSTEM_OPERATOR")
    inactive_op = _create_and_login(client, "SYSTEM_OPERATOR", is_active=False)
    officer = _create_and_login(client, "COMPLAINT_OFFICER")
    auditor = _create_and_login(client, "AUDITOR_READ_ONLY")

    invalid_targets = [
        f"missing-{uuid.uuid4().hex[:8]}",
        inactive_op["user"]["user_id"],
        officer["user"]["user_id"],
        auditor["user"]["user_id"],
    ]

    for bad_uid in invalid_targets:
        ri = client.post(
            "/api/admin/incidents",
            headers=sys_op["headers"],
            json={
                "title": "Bad incident assignee",
                "description": "Validation check",
                "severity": "SEV-2",
                "subsystem": "stt",
                "assigned_to_user_id": bad_uid,
            },
        )
        assert ri.status_code == 400
        assert ri.json()["detail"] == "Invalid or ineligible assignee."

    inc_ok = client.post(
        "/api/admin/incidents",
        headers=sys_op["headers"],
        json={
            "title": "Valid incident",
            "description": "Validation check",
            "severity": "SEV-2",
            "subsystem": "stt",
        },
    )
    assert inc_ok.status_code == 201
    inc_id = inc_ok.json()["incident"]["incident_id"]

    patch_details = set()
    for bad_uid in invalid_targets:
        rp = client.patch(
            f"/api/admin/incidents/{inc_id}",
            headers=sys_op["headers"],
            json={"assigned_to_user_id": bad_uid},
        )
        assert rp.status_code == 400
        patch_details.add(rp.json()["detail"])
    assert patch_details == {"Invalid or ineligible assignee."}

    # Assigning to eligible active SYSTEM_OPERATOR succeeds cleanly
    rp_ok = client.patch(
        f"/api/admin/incidents/{inc_id}",
        headers=sys_op["headers"],
        json={"assigned_to_user_id": sys_op["user"]["user_id"]},
    )
    assert rp_ok.status_code == 200
    assert rp_ok.json()["incident"]["assigned_to_user_id"] == sys_op["user"]["user_id"]
