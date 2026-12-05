"""
Focused tests for L-01:
- /api/admin/complaints/export honors 'q' search filter parameter
- /api/admin/complaints/export exposes X-Export-Truncated & X-Total-Count headers cleanly
"""
from __future__ import annotations

import uuid

from fastapi.testclient import TestClient

from backend.app.core.admin_auth import hash_password
from backend.app.database.call_storage import call_storage
from backend.app.main import app


def _login_officer(client: TestClient) -> dict[str, str]:
    uname = f"l01_officer_{uuid.uuid4().hex[:6]}"
    pw = "L01TestPass!123"
    call_storage.create_admin_user(
        username=uname,
        password_hash=hash_password(pw),
        role="COMPLAINT_OFFICER",
        email=f"{uname}@citylinc.local",
        full_name="L01 Officer",
    )
    resp = client.post("/api/admin/auth/login", json={"username": uname, "password": pw})
    assert resp.status_code == 200
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def test_l01_complaints_export_supports_q_filter_and_truncation_headers(isolated_test_db, monkeypatch):
    monkeypatch.setattr(call_storage, "_pg_engine", None)
    client = TestClient(app)
    hdrs = _login_officer(client)

    for title in ("UniqueAlphaNeedle ticket", "BetaOther ticket", "GammaAlphaNeedle ticket"):
        r = client.post(
            "/api/admin/complaints",
            headers=hdrs,
            json={"category": "fare", "priority": "MEDIUM", "title": title, "description": f"Details for {title}"},
        )
        assert r.status_code == 201

    r_q = client.get("/api/admin/complaints/export", headers=hdrs, params={"format": "json", "q": "AlphaNeedle"})
    assert r_q.status_code == 200
    body_q = r_q.json()
    assert body_q["total"] == 2
    assert body_q["total_matching"] == 2
    assert body_q["truncated"] is False
    assert r_q.headers.get("X-Export-Truncated") == "false"
    assert r_q.headers.get("X-Total-Count") == "2"
    assert all("AlphaNeedle" in item["title"] for item in body_q["items"])

    r_trunc = client.get("/api/admin/complaints/export", headers=hdrs, params={"format": "csv", "limit": 2})
    assert r_trunc.status_code == 200
    assert r_trunc.headers.get("X-Export-Truncated") == "true"
    assert r_trunc.headers.get("X-Total-Count") == "3"
