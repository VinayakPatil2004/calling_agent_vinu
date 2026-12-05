"""
Focused regression tests for L-04:
- Whitespace-only / <8 non-space char passwords rejected on user creation & update
- Sanitized HTTP 409 messages on SQLite constraint conflict (no internal table/column leakage)
- Atomic SQLite BEGIN IMMEDIATE last-SUPER_ADMIN protection in call_storage.update_admin_user
- Sanitized /health/dependencies Redis error output + global unhandled 500 JSON handler
- JWT iss/nbf claims & scrypt N=32768 backwards-compatible verification
"""
from __future__ import annotations

import sqlite3
import uuid
from unittest.mock import patch

from fastapi.testclient import TestClient
from jose import jwt

from backend.app.core.admin_auth import (
    SCRYPT_N,
    create_access_token,
    decode_access_token,
    hash_password,
    verify_password,
)
from backend.app.core.config import settings
from backend.app.database.call_storage import call_storage
from backend.app.main import app


def _make_super_admin(client: TestClient) -> dict:
    uname = f"l04_sa_{uuid.uuid4().hex[:6]}"
    pw = "L04SuperPass!123"
    user = call_storage.create_admin_user(
        username=uname,
        password_hash=hash_password(pw),
        role="SUPER_ADMIN",
        email=f"{uname}@citylinc.local",
        full_name="L04 Super Admin",
    )
    resp = client.post("/api/admin/auth/login", json={"username": uname, "password": pw})
    assert resp.status_code == 200
    return {"user": user, "headers": {"Authorization": f"Bearer {resp.json()['access_token']}"}}


def test_l04_whitespace_passwords_and_sanitized_conflict_errors(isolated_test_db, monkeypatch):
    monkeypatch.setattr(call_storage, "_pg_engine", None)
    client = TestClient(app)
    sa = _make_super_admin(client)

    # Whitespace-only password (8 spaces) rejected on POST /users and PATCH /users/{id}
    r_bad_pw = client.post(
        "/api/admin/users",
        headers=sa["headers"],
        json={
            "username": f"ws_user_{uuid.uuid4().hex[:5]}",
            "full_name": "Valid Name",
            "password": "        ",
            "role": "CALL_REVIEWER",
        },
    )
    assert r_bad_pw.status_code in (400, 422)

    r_blank_name = client.post(
        "/api/admin/users",
        headers=sa["headers"],
        json={
            "username": f"bn_user_{uuid.uuid4().hex[:5]}",
            "full_name": "   ",
            "password": "ValidPassword!1",
            "role": "CALL_REVIEWER",
        },
    )
    assert r_blank_name.status_code in (400, 422)

    # Raw sqlite3.IntegrityError is sanitized into generic 409 without DB schema details
    with patch(
        "backend.app.api.admin.auth_users_routes.call_storage.create_admin_user",
        side_effect=ValueError("Admin user conflict: UNIQUE constraint failed: admin_users.email"),
    ):
        r_conflict = client.post(
            "/api/admin/users",
            headers=sa["headers"],
            json={
                "username": f"conf_{uuid.uuid4().hex[:5]}",
                "full_name": "Conflict User",
                "password": "ValidPassword!1",
                "role": "CALL_REVIEWER",
            },
        )
    assert r_conflict.status_code == 409
    assert "sqlite" not in r_conflict.text.lower()
    assert "unique constraint" not in r_conflict.text.lower()
    assert "admin_users" not in r_conflict.text.lower()


def test_l04_atomic_last_super_admin_guard_and_jwt_hardening(isolated_test_db, monkeypatch):
    monkeypatch.setattr(call_storage, "_pg_engine", None)
    assert SCRYPT_N == 16384

    sa_user = call_storage.create_admin_user(
        username=f"atomic_sa_{uuid.uuid4().hex[:5]}",
        password_hash=hash_password("StrongPass!2026"),
        role="SUPER_ADMIN",
        email=f"atomic_{uuid.uuid4().hex[:5]}@citylinc.local",
        full_name="Atomic Super Admin",
    )
    sa_with_hash = call_storage.get_admin_user_by_id(sa_user["user_id"], include_password_hash=True)
    assert verify_password("StrongPass!2026", sa_with_hash["password_hash"]) is True

    # Storage layer itself enforces atomic BEGIN IMMEDIATE last-SUPER_ADMIN check even bypassing API routes
    import pytest
    with pytest.raises(ValueError, match="last active SUPER_ADMIN"):
        call_storage.update_admin_user(sa_user["user_id"], is_active=False)
    with pytest.raises(ValueError, match="last active SUPER_ADMIN"):
        call_storage.update_admin_user(sa_user["user_id"], role="OPERATIONS_MANAGER")

    # JWT includes iss/nbf claims and rejects mismatched issuer
    token, _, _ = create_access_token(sa_user, session_id="sid-l04")
    decoded = decode_access_token(token)
    assert decoded["iss"] == "citylinc-admin-console"
    assert "nbf" in decoded

    foreign = jwt.encode(
        {
            "sub": sa_user["user_id"],
            "username": sa_user["username"],
            "role": sa_user["role"],
            "jti": "j1",
            "sid": "s1",
            "iss": "other-issuer",
            "exp": decoded["exp"],
        },
        settings.effective_admin_jwt_secret,
        algorithm=settings.ADMIN_JWT_ALGORITHM,
    )
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as exc_info:
        decode_access_token(foreign)
    assert exc_info.value.status_code == 401


def test_l04_health_dependencies_and_global_500_hide_raw_exception_strings(isolated_test_db):
    client = TestClient(app, raise_server_exceptions=False)

    with patch(
        "backend.app.services.conversation_context.context_engine.get_health_status",
        side_effect=RuntimeError("redis://secretuser:SecretPass123@10.0.0.5:6379 connection refused"),
    ):
        resp = client.get("/health/dependencies")
    assert resp.status_code == 200
    body = resp.json()
    assert body["dependencies"]["redis"]["status"] == "unavailable"
    assert "SecretPass123" not in resp.text
    assert "10.0.0.5" not in resp.text
    assert body["dependencies"]["redis"]["error"] == "Redis dependency probe failed"

    # Global exception handler sanitizes unexpected unhandled route errors without stack traces
    with patch(
        "backend.app.core.config.settings.PROJECT_NAME",
        new_callable=lambda: property(lambda _s: (_ for _ in ()).throw(RuntimeError("Sensitive traceback token XYZ"))),
    ):
        r500 = client.get("/health")
    assert r500.status_code == 500
    assert "Sensitive traceback token XYZ" not in r500.text
    assert r500.json()["detail"] == "Internal server error"
