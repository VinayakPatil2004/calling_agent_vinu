"""
Regression tests for System Settings credential rotation, self-service password change,
and Calling Agent runtime/usage telemetry endpoints.
"""
from __future__ import annotations

import json
import os
import uuid

from fastapi.testclient import TestClient

from backend.app.api.admin import auth_users_routes
from backend.app.core.admin_auth import hash_password
from backend.app.core.config import settings
from backend.app.database.call_storage import call_storage
from backend.app.integrations.sarvam.stt import stt_client
from backend.app.integrations.sarvam.tts import tts_client
from backend.app.main import app
from backend.app.services.circuit_breaker import sarvam_circuit_breaker


def _create_user_and_login(client: TestClient, role: str) -> dict:
    uname = f"sys_{role.lower()}_{uuid.uuid4().hex[:6]}"
    pw = f"SysPass!{uuid.uuid4().hex[:6]}9"
    user = call_storage.create_admin_user(
        username=uname,
        password_hash=hash_password(pw),
        role=role,
        email=f"{uname}@citylinc.local",
        full_name=f"Settings Test {role}",
    )
    resp = client.post("/api/admin/auth/login", json={"username": uname, "password": pw})
    assert resp.status_code == 200
    return {
        "user": user,
        "username": uname,
        "password": pw,
        "headers": {"Authorization": f"Bearer {resp.json()['access_token']}"},
    }


def test_runtime_settings_returns_masked_key_pipeline_and_usage_telemetry(isolated_test_db, monkeypatch):
    monkeypatch.setattr(call_storage, "_pg_engine", None)
    monkeypatch.setattr(settings, "SARVAM_API_KEY", "sk_live_example_key_8899")
    client = TestClient(app)

    op = _create_user_and_login(client, "SYSTEM_OPERATOR")
    unauth = client.get("/api/admin/settings/runtime")
    assert unauth.status_code == 401

    resp = client.get("/api/admin/settings/runtime", headers=op["headers"])
    assert resp.status_code == 200
    assert "no-store" in (resp.headers.get("Cache-Control") or "").lower()
    body = resp.json()
    assert body["can_manage_credentials"] is False
    assert body["sarvam"]["configured"] is True
    assert body["sarvam"]["masked_key"] == "****8899"
    assert "sk_live_example_key_8899" not in resp.text
    assert body["agent_pipeline"]["helpline_number"] == "0253-2570000"
    assert body["agent_pipeline"]["pilot_mode_enabled"] is False
    assert body["agent_pipeline"]["voice_panel_blocked"] is True
    assert body["agent_pipeline"]["knowledge_base"]["timetables_count"] > 0
    assert "total_calls" in body["agent_usage"]
    assert "tts_cache_stats" in body["agent_usage"]


def test_sarvam_key_rotation_rbac_live_sync_env_persistence_and_no_secret_leak(
    isolated_test_db, monkeypatch, tmp_path
):
    monkeypatch.setattr(call_storage, "_pg_engine", None)
    monkeypatch.setattr(auth_users_routes, "BACKEND_DIR", tmp_path)
    monkeypatch.setattr(settings, "SARVAM_API_KEY", "")
    monkeypatch.setattr(stt_client, "api_key", "")
    monkeypatch.setattr(tts_client, "api_key", "")
    monkeypatch.setenv("SARVAM_API_KEY", "")

    fake_env = tmp_path / ".env"
    fake_env.write_text("ENVIRONMENT=development\nGROQ_API_KEY=gsk_keep_untouched\n", encoding="utf-8")

    # Simulate HTTP 402 exhausted breaker before rotating Sarvam key
    sarvam_circuit_breaker.record_failure(status_code=402, error_message="Quota exhausted")
    assert sarvam_circuit_breaker.is_quota_exhausted is True

    client = TestClient(app)
    sa = _create_user_and_login(client, "SUPER_ADMIN")
    mgr = _create_user_and_login(client, "OPERATIONS_MANAGER")

    new_secret = f"sk_test_rot_{uuid.uuid4().hex[:14]}Z9"

    # Non-SUPER_ADMIN forbidden
    r_forbidden = client.put(
        "/api/admin/settings/sarvam-key",
        headers=mgr["headers"],
        json={"sarvam_api_key": new_secret},
    )
    assert r_forbidden.status_code == 403

    # Placeholder rejected
    r_placeholder = client.put(
        "/api/admin/settings/sarvam-key",
        headers=sa["headers"],
        json={"sarvam_api_key": "your_sarvam_key_placeholder"},
    )
    assert r_placeholder.status_code in (400, 422)

    # SUPER_ADMIN updates live + .env + resets breaker
    r_ok = client.put(
        "/api/admin/settings/sarvam-key",
        headers=sa["headers"],
        json={"sarvam_api_key": f"  {new_secret}  ", "persist_to_env": True, "reset_circuit_breaker": True},
    )
    assert r_ok.status_code == 200
    data = r_ok.json()
    assert data["sarvam_configured"] is True
    assert data["masked_key"] == f"****{new_secret[-4:]}"
    assert data["circuit_state"] == "CLOSED"
    assert data["quota_exhausted"] is False
    assert data["persisted_to_env"] is True
    assert new_secret not in r_ok.text

    # Verify live clients synced and .env updated without clobbering unrelated vars
    assert settings.SARVAM_API_KEY == new_secret
    assert stt_client.api_key == new_secret
    assert tts_client.api_key == new_secret
    assert os.environ.get("SARVAM_API_KEY") == new_secret
    env_text = fake_env.read_text(encoding="utf-8")
    assert "ENVIRONMENT=development" in env_text
    assert "GROQ_API_KEY=gsk_keep_untouched" in env_text
    assert f"SARVAM_API_KEY={new_secret}" in env_text

    # Audit log recorded without plaintext key leakage
    logs = call_storage.query_audit_logs(action="SARVAM_API_KEY_UPDATED", limit=5)["items"]
    assert len(logs) == 1
    assert new_secret not in json.dumps(logs[0])
    assert new_secret[-4:] in (logs[0].get("details_json") or "")

    # Restore breaker state
    sarvam_circuit_breaker.reset()


def test_self_service_change_password_lifecycle_and_audit(isolated_test_db, monkeypatch):
    monkeypatch.setattr(call_storage, "_pg_engine", None)
    client = TestClient(app)
    op = _create_user_and_login(client, "COMPLAINT_OFFICER")

    # Wrong current password rejected
    r_wrong = client.post(
        "/api/admin/auth/change-password",
        headers=op["headers"],
        json={"current_password": "WrongPassword!99", "new_password": "ValidNewPassword!88"},
    )
    assert r_wrong.status_code == 400

    # Whitespace-padded short password rejected
    r_ws = client.post(
        "/api/admin/auth/change-password",
        headers=op["headers"],
        json={"current_password": op["password"], "new_password": "  abc   "},
    )
    assert r_ws.status_code in (400, 422)

    # Valid update succeeds
    new_pw = "RotatedOfficerPass!2026"
    r_ok = client.post(
        "/api/admin/auth/change-password",
        headers=op["headers"],
        json={"current_password": op["password"], "new_password": new_pw},
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["status"] == "password_updated"

    # Old password fails, new password logs in cleanly
    r_old_login = client.post("/api/admin/auth/login", json={"username": op["username"], "password": op["password"]})
    assert r_old_login.status_code == 401
    r_new_login = client.post("/api/admin/auth/login", json={"username": op["username"], "password": new_pw})
    assert r_new_login.status_code == 200

    logs = call_storage.query_audit_logs(action="ADMIN_PASSWORD_CHANGED", limit=5)["items"]
    assert len(logs) >= 1
    assert new_pw not in json.dumps(logs[0])
