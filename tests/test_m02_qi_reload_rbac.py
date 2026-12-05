"""
Focused RBAC regression tests for M-02:
POST /api/admin/query-intelligence/reload must align strictly with ROLE_CATALOG
(only roles holding 'query_intelligence:write': SUPER_ADMIN, OPERATIONS_MANAGER, CALL_REVIEWER)
and deny SYSTEM_OPERATOR, COMPLAINT_OFFICER, and AUDITOR_READ_ONLY with 403.
"""
from __future__ import annotations

import uuid

from fastapi.testclient import TestClient

from backend.app.core.admin_auth import ADMIN_ROLES, ROLE_CATALOG, hash_password
from backend.app.database.call_storage import call_storage
from backend.app.main import app


def _login_role(client: TestClient, role: str) -> dict[str, str]:
    uname = f"m02_{role.lower()}_{uuid.uuid4().hex[:6]}"
    pw = "M02TestPass!123"
    call_storage.create_admin_user(
        username=uname,
        password_hash=hash_password(pw),
        role=role,
        email=f"{uname}@citylinc.local",
        full_name=f"M02 {role}",
    )
    resp = client.post("/api/admin/auth/login", json={"username": uname, "password": pw})
    assert resp.status_code == 200, f"Login failed for {role}: {resp.text}"
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def test_m02_query_intelligence_reload_rbac_matches_role_catalog(isolated_test_db, monkeypatch):
    monkeypatch.setattr(call_storage, "_pg_engine", None)
    client = TestClient(app)

    assert "query_intelligence:write" not in ROLE_CATALOG["SYSTEM_OPERATOR"]["permissions"]
    assert "query_intelligence" not in ROLE_CATALOG["SYSTEM_OPERATOR"]["write_modules"]

    hdrs_by_role = {}
    for role in ADMIN_ROLES:
        hdrs = _login_role(client, role)
        hdrs_by_role[role] = hdrs
        resp = client.post("/api/admin/query-intelligence/reload", headers=hdrs)
        has_qi_write = "query_intelligence:write" in ROLE_CATALOG[role]["permissions"]
        if has_qi_write:
            assert resp.status_code == 200, f"Expected 200 for {role}, got {resp.status_code}: {resp.text}"
        else:
            assert resp.status_code == 403, f"Expected 403 for {role}, got {resp.status_code}: {resp.text}"

    op_resp = client.post("/api/admin/query-intelligence/reload", headers=hdrs_by_role["SYSTEM_OPERATOR"])
    assert op_resp.status_code == 403
