"""
C-02 API Contract Regression Tests: Complaints & Incidents Wrapped Responses & Transitions.

Verifies backend API endpoints preserve the exact wrapped contracts:
- { "complaint": {...}, "history": [...] }
- { "incident": {...}, "updates": [...] }
plus strict stage transitions, 400 invalid transitions, 403 RBAC rejections,
401 unauthenticated rejections, and list+detail persistence.
"""
from __future__ import annotations

from fastapi.testclient import TestClient

from backend.app.core.admin_auth import hash_password
from backend.app.database.call_storage import call_storage
from backend.app.main import app


def _login_role(client: TestClient, username: str, role: str) -> dict[str, str]:
    pw = f"CityLinc@{role[:4]}2026!"
    call_storage.create_admin_user(
        username=username,
        full_name=f"C02 {role}",
        password_hash=hash_password(pw),
        role=role,
        is_active=True,
    )
    resp = client.post("/api/admin/auth/login", json={"username": username, "password": pw})
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def test_c02_complaint_wrapped_contract_transitions_and_rbac():
    client = TestClient(app)
    officer_hdrs = _login_role(client, "c02_cmp_officer", "COMPLAINT_OFFICER")
    auditor_hdrs = _login_role(client, "c02_auditor", "AUDITOR_READ_ONLY")
    sysop_hdrs = _login_role(client, "c02_sysop", "SYSTEM_OPERATOR")

    assert client.get("/api/admin/complaints").status_code == 401

    create_resp = client.post(
        "/api/admin/complaints",
        headers=officer_hdrs,
        json={
            "category": "bus_delay",
            "priority": "HIGH",
            "title": "Route 131 afternoon delay",
            "description": "Bus delayed 30 mins at Nimani",
            "route_number": "131",
            "stop_name": "Nimani",
        },
    )
    assert create_resp.status_code == 201, create_resp.text
    create_body = create_resp.json()
    assert set(create_body.keys()) == {"complaint", "history"}
    cmp_id = create_body["complaint"]["complaint_id"]
    assert create_body["complaint"]["status"] == "NEW"
    assert len(create_body["history"]) >= 1

    detail_resp = client.get(f"/api/admin/complaints/{cmp_id}", headers=auditor_hdrs)
    assert detail_resp.status_code == 200
    assert set(detail_resp.json().keys()) == {"complaint", "history"}
    assert detail_resp.json()["complaint"]["ticket_number"] == create_body["complaint"]["ticket_number"]

    # Invalid skip transition NEW -> RESOLVED must return 400
    invalid_tr = client.patch(
        f"/api/admin/complaints/{cmp_id}/transition",
        headers=officer_hdrs,
        json={"to_status": "RESOLVED"},
    )
    assert invalid_tr.status_code == 400

    # Unauthorized roles must receive 403
    for denied_hdrs in (auditor_hdrs, sysop_hdrs):
        assert (
            client.patch(
                f"/api/admin/complaints/{cmp_id}/transition",
                headers=denied_hdrs,
                json={"to_status": "UNDER_REVIEW"},
            ).status_code
            == 403
        )

    # Valid transition NEW -> UNDER_REVIEW returns wrapped { complaint, history }
    tr_resp = client.patch(
        f"/api/admin/complaints/{cmp_id}/transition",
        headers=officer_hdrs,
        json={"to_status": "UNDER_REVIEW", "notes": "Reviewed ticket"},
    )
    assert tr_resp.status_code == 200, tr_resp.text
    tr_body = tr_resp.json()
    assert set(tr_body.keys()) == {"complaint", "history"}
    assert tr_body["complaint"]["status"] == "UNDER_REVIEW"
    assert len(tr_body["history"]) >= 2

    # Comment returns wrapped { complaint, history }
    cmt_resp = client.post(
        f"/api/admin/complaints/{cmp_id}/comments",
        headers=officer_hdrs,
        json={"notes": "Dispatch alerted"},
    )
    assert cmt_resp.status_code == 201
    assert set(cmt_resp.json().keys()) == {"complaint", "history"}

    # List reflects updated status
    list_resp = client.get("/api/admin/complaints", headers=officer_hdrs)
    assert list_resp.status_code == 200
    matched = [r for r in list_resp.json()["items"] if r["complaint_id"] == cmp_id]
    assert len(matched) == 1 and matched[0]["status"] == "UNDER_REVIEW"


def test_c02_incident_wrapped_contract_transitions_and_rbac():
    client = TestClient(app)
    sysop_hdrs = _login_role(client, "c02_inc_sysop", "SYSTEM_OPERATOR")
    auditor_hdrs = _login_role(client, "c02_inc_auditor", "AUDITOR_READ_ONLY")
    officer_hdrs = _login_role(client, "c02_inc_officer", "COMPLAINT_OFFICER")

    assert client.get("/api/admin/incidents").status_code == 401

    create_resp = client.post(
        "/api/admin/incidents",
        headers=sysop_hdrs,
        json={
            "title": "STT timeout burst",
            "description": "Sarvam STT timeouts observed in staging probe",
            "severity": "SEV-2",
            "subsystem": "stt",
        },
    )
    assert create_resp.status_code == 201, create_resp.text
    create_body = create_resp.json()
    assert set(create_body.keys()) == {"incident", "updates"}
    inc_id = create_body["incident"]["incident_id"]
    assert create_body["incident"]["status"] == "OPEN"
    assert len(create_body["updates"]) >= 1

    detail_resp = client.get(f"/api/admin/incidents/{inc_id}", headers=auditor_hdrs)
    assert detail_resp.status_code == 200
    assert set(detail_resp.json().keys()) == {"incident", "updates"}

    # Invalid skip transition OPEN -> RESOLVED must return 400
    invalid_upd = client.patch(
        f"/api/admin/incidents/{inc_id}",
        headers=sysop_hdrs,
        json={"status": "RESOLVED"},
    )
    assert invalid_upd.status_code == 400

    # Unauthorized roles must receive 403
    for denied_hdrs in (auditor_hdrs, officer_hdrs):
        assert (
            client.patch(
                f"/api/admin/incidents/{inc_id}",
                headers=denied_hdrs,
                json={"status": "INVESTIGATING"},
            ).status_code
            == 403
        )

    # Valid transition OPEN -> INVESTIGATING returns wrapped { incident, updates }
    upd_resp = client.patch(
        f"/api/admin/incidents/{inc_id}",
        headers=sysop_hdrs,
        json={"status": "INVESTIGATING", "note": "Investigating logs"},
    )
    assert upd_resp.status_code == 200, upd_resp.text
    upd_body = upd_resp.json()
    assert set(upd_body.keys()) == {"incident", "updates"}
    assert upd_body["incident"]["status"] == "INVESTIGATING"
    assert len(upd_body["updates"]) >= 2

    # Timeline note returns wrapped { incident, updates }
    note_resp = client.post(
        f"/api/admin/incidents/{inc_id}/updates",
        headers=sysop_hdrs,
        json={"note": "Circuit breaker healthy"},
    )
    assert note_resp.status_code == 201
    assert set(note_resp.json().keys()) == {"incident", "updates"}

    # List reflects updated status
    list_resp = client.get("/api/admin/incidents", headers=sysop_hdrs)
    assert list_resp.status_code == 200
    matched = [r for r in list_resp.json()["items"] if r["incident_id"] == inc_id]
    assert len(matched) == 1 and matched[0]["status"] == "INVESTIGATING"
