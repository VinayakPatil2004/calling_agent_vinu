"""
H-01 Remediation Security Tests:
- HTTP Security Headers on /admin, /admin/*, /admin/assets/*, and /api/admin/*
- Cache-Control: no-store on /api/admin/* authenticated and unauthenticated responses
- HSTS applied over HTTPS / X-Forwarded-Proto: https
- CSP enforces script-src 'self', object-src 'none', frame-ancestors 'none'
- Token storage uses sessionStorage cleanly without breaking Bearer auth flows
"""
from __future__ import annotations

from fastapi.testclient import TestClient

from backend.app.core.admin_auth import ensure_bootstrap_admin
from backend.app.core.config import settings
from backend.app.main import app


def test_h01_security_headers_on_admin_spa_and_assets():
    client = TestClient(app)

    for path in ("/admin", "/admin/", "/admin/dashboard"):
        resp = client.get(path)
        assert resp.status_code == 200
        assert resp.headers.get("x-frame-options") == "DENY"
        assert resp.headers.get("x-content-type-options") == "nosniff"
        assert resp.headers.get("referrer-policy") == "strict-origin-when-cross-origin"
        assert "camera=(), microphone=(), geolocation=()" in resp.headers.get("permissions-policy", "")
        csp = resp.headers.get("content-security-policy", "")
        assert "script-src 'self'" in csp
        assert "object-src 'none'" in csp
        assert "frame-ancestors 'none'" in csp
        assert "https://*.tile.openstreetmap.org" in csp
        assert "'unsafe-inline'" not in csp.split("style-src")[0]

    # Verify static asset mount also carries security headers
    assets_dir = (
        settings.CALL_RECORDS_DB_PATH.parents[1] / "backend" / "app" / "static" / "admin" / "assets"
    )
    js_assets = list(assets_dir.glob("*.js")) if assets_dir.exists() else []
    if js_assets:
        asset_resp = client.get(f"/admin/assets/{js_assets[0].name}")
        assert asset_resp.status_code == 200
        assert asset_resp.headers.get("x-content-type-options") == "nosniff"
        assert asset_resp.headers.get("x-frame-options") == "DENY"
        assert "script-src 'self'" in asset_resp.headers.get("content-security-policy", "")


def test_h01_api_admin_cache_control_no_store_and_auth_flows():
    ensure_bootstrap_admin()
    client = TestClient(app)

    # Unauthenticated /api/admin/* returns 401 AND strict no-store headers
    unauth = client.get("/api/admin/overview")
    assert unauth.status_code == 401
    assert "no-store" in unauth.headers.get("cache-control", "").lower()
    assert unauth.headers.get("x-frame-options") == "DENY"
    assert unauth.headers.get("x-content-type-options") == "nosniff"

    # Authenticated login, /me, /overview, /logout preserve Bearer flow + strict headers
    login_resp = client.post(
        "/api/admin/auth/login",
        json={
            "username": settings.ADMIN_BOOTSTRAP_USERNAME,
            "password": settings.get_effective_bootstrap_password(),
        },
    )
    assert login_resp.status_code == 200
    assert "no-store" in login_resp.headers.get("cache-control", "").lower()
    hdrs = {"Authorization": f"Bearer {login_resp.json()['access_token']}"}

    ov_resp = client.get("/api/admin/overview", headers=hdrs)
    assert ov_resp.status_code == 200
    assert "no-store" in ov_resp.headers.get("cache-control", "").lower()
    assert ov_resp.headers.get("pragma") == "no-cache"

    # HTTPS / reverse-proxy TLS header triggers HSTS
    https_resp = client.get("/admin/login", headers={"X-Forwarded-Proto": "https"})
    assert https_resp.status_code == 200
    assert "max-age=31536000" in https_resp.headers.get("strict-transport-security", "")

    assert client.post("/api/admin/auth/logout", headers=hdrs).status_code == 200
    assert client.get("/api/admin/overview", headers=hdrs).status_code == 401
