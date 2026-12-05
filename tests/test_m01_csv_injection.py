"""
Focused security regression tests for M-01: CSV Formula Injection mitigation
across Admin CSV export endpoints (/complaints/export, /audit-logs/export, /analytics/export).
"""
from __future__ import annotations

import csv
import io
import uuid
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from backend.app.core.admin_auth import (
    hash_password,
    sanitize_csv_cell,
    sanitize_csv_row,
)
from backend.app.database.call_storage import call_storage
from backend.app.main import app


def _make_auth_headers(client: TestClient, role: str) -> dict[str, str]:
    uname = f"m01_{role.lower()}_{uuid.uuid4().hex[:6]}"
    pw = "M01TestPass!123"
    call_storage.create_admin_user(
        username=uname,
        password_hash=hash_password(pw),
        role=role,
        email=f"m01_{role.lower()}@citylinc.local",
        full_name=f"M01 {role}",
    )
    resp = client.post("/api/admin/auth/login", json={"username": uname, "password": pw})
    assert resp.status_code == 200, f"Login failed: {resp.text}"
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("=CMD|'/C calc'!A0", "'=CMD|'/C calc'!A0"),
        ("+SUM(A1:A2)", "'+SUM(A1:A2)"),
        ("-2+3*cmd|'/C calc'!A0", "'-2+3*cmd|'/C calc'!A0"),
        ("@SUM(1+1)*cmd", "'@SUM(1+1)*cmd"),
        ("\t=1+1", "'\t=1+1"),
        ("\r=1+1", "'\r=1+1"),
        ("  =HYPERLINK(\"http://evil\",\"click\")", "'  =HYPERLINK(\"http://evil\",\"click\")"),
        ("Normal complaint title", "Normal complaint title"),
        ("", ""),
        (None, None),
        (42, 42),
        (3.14, 3.14),
        (True, True),
    ],
)
def test_m01_sanitize_csv_cell_neutralizes_formulas_preserves_safe_values(raw, expected):
    assert sanitize_csv_cell(raw) == expected


def test_m01_sanitize_csv_row_handles_all_columns():
    row = {"title": "=1+1", "priority": "HIGH", "count": 5}
    assert sanitize_csv_row(row) == {"title": "'=1+1", "priority": "HIGH", "count": 5}
    assert row["title"] == "=1+1"  # does not mutate source row


def test_m01_complaints_export_neutralizes_formula_payloads(isolated_test_db, monkeypatch):
    monkeypatch.setattr(call_storage, "_pg_engine", None)
    client = TestClient(app)
    hdrs = _make_auth_headers(client, "COMPLAINT_OFFICER")

    r_create = client.post(
        "/api/admin/complaints",
        headers=hdrs,
        json={
            "category": "+fare",
            "priority": "HIGH",
            "title": "=CMD|'/C calc'!A0",
            "description": "Formula payload description",
            "route_number": "@SUM(1+1)",
            "stop_name": "-2+3 stop",
        },
    )
    assert r_create.status_code in (200, 201)

    r_exp = client.get("/api/admin/complaints/export?format=csv", headers=hdrs)
    assert r_exp.status_code == 200
    assert "text/csv" in r_exp.headers.get("content-type", "")

    rows = list(csv.DictReader(io.StringIO(r_exp.text)))
    matched = [r for r in rows if "CMD|" in r.get("title", "")]
    assert len(matched) == 1
    assert matched[0]["title"].startswith("'=")
    assert matched[0]["category"].startswith("'+")
    assert matched[0]["route_number"].startswith("'@")
    assert matched[0]["stop_name"].startswith("'-")


def test_m01_audit_logs_and_analytics_exports_neutralize_formula_payloads(isolated_test_db, monkeypatch):
    monkeypatch.setattr(call_storage, "_pg_engine", None)
    client = TestClient(app)
    aud_hdrs = _make_auth_headers(client, "AUDITOR_READ_ONLY")

    fake_audit = {
        "items": [
            {
                "audit_id": "aud-m01-1",
                "timestamp": "2026-01-01T00:00:00Z",
                "actor_username": "=HYPERLINK(\"http://bad\")",
                "actor_role": "SUPER_ADMIN",
                "action": "+INJECTED_ACTION",
                "resource_type": "complaint",
                "resource_id": "-cmp-1",
                "method": "POST",
                "path": "\t/api/admin/complaints",
                "status_code": 200,
                "ip_address": "@127.0.0.1",
                "correlation_id": "  =corr",
                "details": {"note": "ok"},
            }
        ],
        "total": 1,
    }
    with patch("backend.app.api.admin.auth_users_routes.call_storage.query_audit_logs", return_value=fake_audit):
        r_aud = client.get("/api/admin/audit-logs/export?format=csv", headers=aud_hdrs)
    assert r_aud.status_code == 200
    aud_rows = list(csv.DictReader(io.StringIO(r_aud.text)))
    assert len(aud_rows) == 1
    assert aud_rows[0]["actor_username"].startswith("'=")
    assert aud_rows[0]["action"].startswith("'+")
    assert aud_rows[0]["resource_id"].startswith("'-")
    assert aud_rows[0]["path"].startswith("'\t")
    assert aud_rows[0]["ip_address"].startswith("'@")
    assert aud_rows[0]["correlation_id"].startswith("'  =")
    assert aud_rows[0]["status_code"] == "200"

    fake_analytics = {
        "daily_trends": [
            {
                "date": "=CMD|'/C calc'!A0",
                "total_calls": 12,
                "completed_calls": 10,
                "failed_or_rejected_calls": 2,
                "avg_duration_seconds": 45.5,
            }
        ]
    }
    with patch("backend.app.api.admin.operations_routes.call_storage.get_admin_analytics", return_value=fake_analytics):
        r_ana = client.get("/api/admin/analytics/export?format=csv", headers=aud_hdrs)
    assert r_ana.status_code == 200
    ana_rows = list(csv.DictReader(io.StringIO(r_ana.text)))
    assert len(ana_rows) == 1
    assert ana_rows[0]["date"].startswith("'=")
    assert ana_rows[0]["total_calls"] == "12"
    assert ana_rows[0]["completed_calls"] == "10"
    assert ana_rows[0]["failed_or_rejected_calls"] == "2"
    assert ana_rows[0]["avg_duration_seconds"] == "45.5"
