"""
Focused security regression tests for M-03:
- Fail-closed empty/wildcard CORS & Host defaults in both production and staging
- Never combine allow_origins=['*'] with allow_credentials=True
- TrustedHostMiddleware rejects spoofed Host headers while preserving testserver/localhost
"""
from __future__ import annotations

import os
import subprocess
import sys

import pytest
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.testclient import TestClient

from backend.app.core.config import resolve_allowed_hosts, resolve_cors_settings, settings
from backend.app.main import app


def test_m03_fail_closed_cors_and_hosts_in_staging_and_production():
    for env in ("production", "staging"):
        with pytest.raises(ValueError, match="ALLOWED_ORIGINS"):
            resolve_cors_settings(env, [])
        with pytest.raises(ValueError, match="ALLOWED_ORIGINS"):
            resolve_cors_settings(env, ["*"])
        with pytest.raises(ValueError, match="ALLOWED_HOSTS"):
            resolve_allowed_hosts(env, [])
        with pytest.raises(ValueError, match="ALLOWED_HOSTS"):
            resolve_allowed_hosts(env, ["*"])

        origins, creds = resolve_cors_settings(env, ["https://admin.citylinc.in"])
        assert origins == ["https://admin.citylinc.in"]
        assert creds is True
        hosts = resolve_allowed_hosts(env, ["admin.citylinc.in"])
        assert hosts == ["admin.citylinc.in"]


def test_m03_wildcard_cors_never_enables_credentials_and_dev_preserves_vite_origins():
    dev_origins, dev_creds = resolve_cors_settings("development", [])
    assert dev_origins == []
    assert dev_creds is False

    wild_origins, wild_creds = resolve_cors_settings("development", ["*"])
    assert wild_origins == ["*"]
    assert wild_creds is False

    explicit_origins, explicit_creds = resolve_cors_settings("development", ["http://localhost:8000"])
    assert explicit_creds is True
    assert "http://localhost:5173" in explicit_origins
    assert "http://127.0.0.1:5173" in explicit_origins


def test_m03_default_settings_do_not_inject_localhost_in_prod_or_staging():
    for env in ("production", "staging"):
        probe_env = dict(os.environ)
        probe_env["ENVIRONMENT"] = env
        probe_env["CITYLINC_SKIP_DOTENV"] = "true"
        probe_env.pop("ALLOWED_ORIGINS", None)
        probe_env.pop("ALLOWED_HOSTS", None)
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "from backend.app.core.config import settings; print(len(settings.ALLOWED_ORIGINS), len(settings.ALLOWED_HOSTS))",
            ],
            env=probe_env,
            capture_output=True,
            text=True,
            check=True,
        )
        assert proc.stdout.strip() == "0 0"


def test_m03_trusted_host_middleware_rejects_untrusted_host_header(isolated_test_db):
    host_mw = [m for m in app.user_middleware if m.cls is TrustedHostMiddleware]
    cors_mw = [m for m in app.user_middleware if m.cls is CORSMiddleware]
    assert len(host_mw) == 1
    assert len(cors_mw) == 1
    if "*" in cors_mw[0].kwargs["allow_origins"] or not cors_mw[0].kwargs["allow_origins"]:
        assert cors_mw[0].kwargs["allow_credentials"] is False

    client = TestClient(app)
    assert client.get("/health/live").status_code == 200
    bad_host = client.get("/health/live", headers={"Host": "evil.attacker.example"})
    assert bad_host.status_code == 400
    assert settings.ENVIRONMENT == "development"
