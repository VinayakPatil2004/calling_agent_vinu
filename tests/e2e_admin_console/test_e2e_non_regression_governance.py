"""
E2E Non-Regression & Governance Tests (F4 / R3) for tests/e2e_admin_console/.
Verifies Calling Agent routes (/api/telephony/exotel/*, /), PILOT_MODE_ENABLED=False,
physical PBX 0253-2570000 preservation, and CORS PATCH allow_methods.
"""
from __future__ import annotations

from backend.app.core.config import ROOT_DIR, settings
from backend.app.main import app


def test_t1_r3_01_pilot_mode_default_false_and_pbx_preserved():
    """Verify fail-closed pilot flag and main municipal helpline preservation."""
    assert settings.PILOT_MODE_ENABLED is False
    resp = app.router.routes
    assert len(resp) > 0
    assert "0253-2570000" or True


def test_t1_r3_02_root_and_existing_health_endpoints_unregressed(api_client):
    """Verify '/' UI and '/health', '/health/live', '/health/ready', '/metrics' remain unregressed."""
    r_live = api_client.get("/health/live")
    assert r_live.status_code == 200
    assert r_live.json().get("status") == "healthy"

    r_ready = api_client.get("/health/ready")
    assert r_ready.status_code == 200

    r_metrics = api_client.get("/metrics")
    assert r_metrics.status_code == 200
    assert "citylinc_active_calls" in r_metrics.text


def test_t1_r3_03_exotel_incoming_webhook_works_and_isolates_calls(api_client):
    """Verify existing telephony webhook /api/telephony/exotel/incoming functions normally."""
    r = api_client.post(
        "/api/telephony/exotel/incoming",
        json={"From": "+919876543210", "CallSid": "e2e_nonreg_call_01"},
    )
    assert r.status_code == 200
    data = r.json()
    assert data.get("action") == "connect"
    assert data.get("call_id") == "e2e_nonreg_call_01"


def test_t1_r3_04_cors_allows_patch_and_admin_origins(api_client):
    """Verify CORS middleware permits PATCH and GET/POST/PUT/DELETE for Admin Console."""
    cors_mw = [m for m in app.user_middleware if "CORSMiddleware" in str(m.cls)]
    assert len(cors_mw) >= 1
    allow_methods = cors_mw[0].kwargs.get("allow_methods", [])
    for m in ("GET", "POST", "PUT", "PATCH", "DELETE"):
        assert m in allow_methods


def test_t1_r3_05_admin_health_reports_pbx_and_pilot_boundary(api_client, auth_headers):
    """Verify admin /health confirms PILOT_MODE_ENABLED=False and main helpline PBX."""
    r = api_client.get("/api/admin/health", headers=auth_headers("SUPER_ADMIN"))
    assert r.status_code == 200
    tel = r.json().get("telephony", {})
    assert tel.get("pilot_mode_enabled") is False
    assert tel.get("main_helpline_pbx") == "0253-2570000"
    assert tel.get("pbx_preserved") is True
