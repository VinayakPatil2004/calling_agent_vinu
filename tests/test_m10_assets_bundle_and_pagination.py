"""
Focused tests for M-10:
- GET /api/admin/knowledge/policies supports limit/offset pagination & preserves full 19-item default
- list_query_intelligence_items performs SQL-level filtering, counting, and pagination cleanly
"""
from __future__ import annotations

import uuid

from fastapi.testclient import TestClient

from backend.app.core.admin_auth import hash_password
from backend.app.database.call_storage import call_storage
from backend.app.main import app


def _login_auditor(client: TestClient) -> dict[str, str]:
    uname = f"m10_aud_{uuid.uuid4().hex[:6]}"
    pw = "M10TestPass!123"
    call_storage.create_admin_user(
        username=uname,
        password_hash=hash_password(pw),
        role="AUDITOR_READ_ONLY",
        email=f"{uname}@citylinc.local",
        full_name="M10 Auditor",
    )
    resp = client.post("/api/admin/auth/login", json={"username": uname, "password": pw})
    assert resp.status_code == 200
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def test_m10_knowledge_policies_pagination_and_backward_compatibility(isolated_test_db, monkeypatch):
    monkeypatch.setattr(call_storage, "_pg_engine", None)
    client = TestClient(app)
    hdrs = _login_auditor(client)

    r_all = client.get("/api/admin/knowledge/policies", headers=hdrs)
    assert r_all.status_code == 200
    body_all = r_all.json()
    assert body_all["total"] == len(body_all["items"]) >= 19
    assert body_all["limit"] == 50
    assert body_all["offset"] == 0

    r_p1 = client.get("/api/admin/knowledge/policies", headers=hdrs, params={"limit": 5, "offset": 0})
    r_p2 = client.get("/api/admin/knowledge/policies", headers=hdrs, params={"limit": 5, "offset": 5})
    assert r_p1.status_code == 200 and r_p2.status_code == 200
    assert len(r_p1.json()["items"]) == 5
    assert len(r_p2.json()["items"]) == 5
    assert r_p1.json()["total"] == body_all["total"]
    assert r_p1.json()["limit"] == 5 and r_p2.json()["offset"] == 5
    ids_p1 = {p["id"] for p in r_p1.json()["items"]}
    ids_p2 = {p["id"] for p in r_p2.json()["items"]}
    assert ids_p1.isdisjoint(ids_p2)


def test_m10_query_intelligence_sql_pagination_and_filters(isolated_test_db, monkeypatch):
    monkeypatch.setattr(call_storage, "_pg_engine", None)
    conn = call_storage._get_connection()
    try:
        with conn:
            for i in range(6):
                conn.execute(
                    """
                    INSERT INTO query_intelligence_items (
                        item_id, source_type, utterance, detected_intent, suggested_intent,
                        language, confidence, category, status, created_at, updated_at
                    ) VALUES (?, 'low_confidence', ?, 'unknown', 'fare_info', 'mr-IN', 0.4, 'low_confidence', ?, ?, ?)
                    """,
                    (
                        f"m10-qi-{i}",
                        f"Bus 10{i} fare % check",
                        "PENDING" if i % 2 == 0 else "APPROVED",
                        f"2026-01-0{i+1}T00:00:00Z",
                        f"2026-01-0{i+1}T00:00:00Z",
                    ),
                )
            conn.execute(
                """
                INSERT INTO semantic_corrections_cache (
                    correction_id, user_utterance, normalized_utterance,
                    detected_intent, corrected_intent, status, confidence, created_at
                ) VALUES ('m10-corr-1', 'Nashik road timetable', 'nashik road timetable', 'unknown', 'route_schedule', 'pending_approval', 0.95, '2026-01-09T00:00:00Z')
                """
            )
    finally:
        conn.close()

    # Pending filter unifies PENDING + pending_approval and returns exact total + bounded slice
    res_p1 = call_storage.list_query_intelligence_items(status="PENDING_APPROVAL", limit=2, offset=0)
    assert res_p1["total"] == 4
    assert len(res_p1["items"]) == 2
    assert res_p1["items"][0]["item_id"] == "m10-corr-1"

    res_p2 = call_storage.list_query_intelligence_items(status="PENDING_APPROVAL", limit=2, offset=2)
    assert res_p2["total"] == 4
    assert len(res_p2["items"]) == 2
    assert {x["item_id"] for x in res_p1["items"]}.isdisjoint({x["item_id"] for x in res_p2["items"]})

    # '%' literal escaping + language filter work accurately
    res_pct = call_storage.list_query_intelligence_items(q="fare % check", language="mr-IN", limit=10, offset=0)
    assert res_pct["total"] == 6
    assert len(res_pct["items"]) == 6
