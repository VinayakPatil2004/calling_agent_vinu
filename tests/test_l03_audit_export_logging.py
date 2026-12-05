"""
Focused regression tests for L-03:
GET /api/admin/audit-logs/export records an append-only AUDIT_LOGS_EXPORTED entry.
"""
from __future__ import annotations

import uuid

from fastapi.testclient import TestClient

from backend.app.core.admin_auth import hash_password
from backend.app.database.call_storage import call_storage
from backend.app.main import app


def _login_role(client: TestClient, role: str) -> dict[str, str]:
    uname = f"l03_{role.lower()}_{uuid.uuid4().hex[:6]}"
    pw = "L03TestPass!123"
    call_storage.create_admin_user(
        username=uname,
        password_hash=hash_password(pw),
        role=role,
        email=f"{uname}@citylinc.local",
        full_name=f"L03 {role}",
    )
    resp = client.post("/api/admin/auth/login", json={"username": uname, "password": pw})
    assert resp.status_code == 200
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def test_l03_audit_logs_export_records_self_audit_entry(isolated_test_db, monkeypatch):
    monkeypatch.setattr(call_storage, "_pg_engine", None)
    client = TestClient(app)
    hdrs = _login_role(client, "AUDITOR_READ_ONLY")

    before = call_storage.query_audit_logs(action="AUDIT_LOGS_EXPORTED", limit=20)["items"]
    assert len(before) == 0

    r_csv = client.get(
        "/api/admin/audit-logs/export",
        headers=hdrs,
        params={"format": "csv", "resource_type": "complaint"},
    )
    assert r_csv.status_code == 200

    r_json = client.get(
        "/api/admin/audit-logs/export",
        headers=hdrs,
        params={"format": "json"},
    )
    assert r_json.status_code == 200

    after = call_storage.query_audit_logs(action="AUDIT_LOGS_EXPORTED", limit=20)["items"]
    assert len(after) == 2
    formats = {row["details"]["format"] for row in after}
    assert formats == {"csv", "json"}
