"""
Phase 12 — Production Security & Deployment Preflight Remediation Tests:
1. VoiceLink & Telephony webhook auth resolution, fail-closed production enforcement,
   local dev open behavior preservation, constant-time checks, and secret non-leakage.
2. Apache/cPanel reverse proxy documentation completeness check.
3. PostgreSQL optional replication preflight (no credential leakage, driver & SELECT 1 probe).
4. Preflight SQLite CALL_RECORDS_DB_PATH validation (no legacy data/citylinc.db dependency),
   .dockerignore **/node_modules exclusion, and Compose warning-free config check.
"""
from __future__ import annotations

import logging
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml
from fastapi.testclient import TestClient

from backend.app.core.config import ROOT_DIR, settings, validate_webhook_auth_token
from backend.app.main import app
from scripts.deployment_preflight import (
    check_environment_and_secrets,
    check_postgres_and_replication_config,
    check_required_files,
)


class TestTask1WebhookAuthSecurity:
    def test_validate_webhook_auth_token_rejects_blank_short_and_placeholders_without_leaking(self):
        for bad in ("", "   ", None, "short_123", "your_voicelink_token_12345", "change_me_secret_token_999"):
            ok, msg = validate_webhook_auth_token(bad)
            assert ok is False
            if bad and bad.strip():
                assert bad.strip() not in msg

        good = "vlnk_live_9f8e7d6c5b4a3210fedcba"
        ok_good, msg_good = validate_webhook_auth_token(good)
        assert ok_good is True
        assert good not in msg_good

    def test_voicelink_blank_falls_back_to_telephony_token(self, monkeypatch):
        monkeypatch.setattr(settings, "VOICELINK_AUTH_TOKEN", "")
        monkeypatch.setattr(settings, "TELEPHONY_AUTH_TOKEN", "shared_telephony_secret_987654")
        assert settings.effective_voicelink_auth_token == "shared_telephony_secret_987654"

        env = os.environ.copy()
        env["VOICELINK_AUTH_TOKEN"] = ""
        env["TELEPHONY_AUTH_TOKEN"] = "shared_telephony_env_secret_1234"
        env["ENVIRONMENT"] = "development"
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "from backend.app.core.config import settings; print(settings.VOICELINK_AUTH_TOKEN)",
            ],
            cwd=str(ROOT_DIR),
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        assert proc.stdout.strip() == "shared_telephony_env_secret_1234"

    def test_production_startup_fails_closed_without_valid_webhook_token_and_passes_when_valid(self):
        base_env = os.environ.copy()
        base_env["ENVIRONMENT"] = "production"
        base_env["SESSION_STORE_BACKEND"] = "redis"
        base_env["REDIS_URL"] = "redis://:SafeHexRedisPass123456@127.0.0.1:6379/0"
        base_env["POLICY_ADMIN_API_KEY"] = "PolicyAdminKey_9a8b7c6d5e4f3210"
        base_env["ADMIN_JWT_SECRET"] = "9a8b7c6d5e4f3210fedcba9876543210_JwtK9xQ"
        base_env["ALLOWED_ORIGINS"] = "https://callingagent.sarafoodsnsk.com"
        base_env["ALLOWED_HOSTS"] = "callingagent.sarafoodsnsk.com,127.0.0.1"
        base_env["DATABASE_URL"] = ""
        base_env.pop("WEBHOOK_AUTH_REQUIRED", None)

        for bad_tok in ("", "   ", "too_short", "placeholder_secret_token_99999"):
            env_bad = dict(base_env)
            env_bad["VOICELINK_AUTH_TOKEN"] = bad_tok
            env_bad["TELEPHONY_AUTH_TOKEN"] = ""
            proc = subprocess.run(
                [sys.executable, "-c", "import backend.app.main"],
                cwd=str(ROOT_DIR),
                env=env_bad,
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert proc.returncode != 0
            combined = proc.stdout + proc.stderr
            assert "Startup rejected: Missing or insecure telephony webhook token" in combined
            if bad_tok.strip():
                assert bad_tok.strip() not in combined

        valid_tok = "ProdVoiceLinkToken_9a8b7c6d5e4f3210"
        env_good = dict(base_env)
        env_good["VOICELINK_AUTH_TOKEN"] = valid_tok
        proc_ok = subprocess.run(
            [
                sys.executable,
                "-c",
                "import redis; redis.Redis.ping = lambda self: True; import backend.app.main; print('STARTUP_OK')",
            ],
            cwd=str(ROOT_DIR),
            env=env_good,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert proc_ok.returncode == 0, proc_ok.stderr
        assert "STARTUP_OK" in proc_ok.stdout
        assert valid_tok not in (proc_ok.stdout + proc_ok.stderr)

    def test_runtime_webhook_blank_missing_invalid_valid_in_production_vs_dev(self, monkeypatch, caplog):
        client = TestClient(app)
        caplog.set_level(logging.WARNING)
        strong_tok = "LiveWebhookSecret_9a8b7c6d5e4f3210"

        # 1. Production with blank configured token MUST fail closed (never permit unauthenticated webhook)
        monkeypatch.setattr(settings, "ENVIRONMENT", "production")
        monkeypatch.setattr(settings, "WEBHOOK_AUTH_REQUIRED", True)
        monkeypatch.setattr(settings, "VOICELINK_AUTH_TOKEN", "")
        monkeypatch.setattr(settings, "TELEPHONY_AUTH_TOKEN", "")

        r_blank_vl = client.post(
            "/api/telephony/exotel/incoming",
            json={"caller_id": "+919822011111", "call_id": "p12_blank_1"},
        )
        assert r_blank_vl.status_code == 401

        r_blank_tel = client.post(
            "/api/telephony/inbound",
            json={"From": "+919822011111", "CallSid": "p12_blank_2"},
        )
        assert r_blank_tel.status_code == 401

        # 2. Production with valid configured token: missing / blank / wrong -> 401; valid -> 200
        monkeypatch.setattr(settings, "VOICELINK_AUTH_TOKEN", strong_tok)
        assert client.post(
            "/api/telephony/exotel/incoming",
            json={"caller_id": "+919822011112", "call_id": "p12_missing"},
        ).status_code == 401
        assert client.post(
            "/api/telephony/exotel/incoming",
            json={"caller_id": "+919822011112", "call_id": "p12_ws_hdr"},
            headers={"Authorization": "Bearer    "},
        ).status_code == 401
        assert client.post(
            "/api/telephony/exotel/incoming",
            json={"caller_id": "+919822011112", "call_id": "p12_wrong"},
            headers={"Authorization": "Bearer wrong_secret_value"},
        ).status_code == 401

        r_ok = client.post(
            "/api/telephony/exotel/incoming",
            json={"caller_id": "+919822011112", "call_id": "p12_valid"},
            headers={"Authorization": f"Bearer {strong_tok}"},
        )
        assert r_ok.status_code == 200
        assert strong_tok not in caplog.text

        # 3. Local development with unset token preserves open local dev webhook behavior
        monkeypatch.setattr(settings, "ENVIRONMENT", "development")
        monkeypatch.setattr(settings, "WEBHOOK_AUTH_REQUIRED", False)
        monkeypatch.setattr(settings, "VOICELINK_AUTH_TOKEN", "")
        monkeypatch.setattr(settings, "TELEPHONY_AUTH_TOKEN", "")
        r_dev = client.post(
            "/api/telephony/exotel/incoming",
            json={"caller_id": "+919822011113", "call_id": "p12_dev_open"},
        )
        assert r_dev.status_code == 200


class TestTask2ApacheDocumentation:
    def test_apache_reference_and_guide_cover_modules_headers_ws_and_selinux(self):
        conf = (ROOT_DIR / "deploy" / "apache" / "citylinc.conf.example").read_text(encoding="utf-8")
        guide = (ROOT_DIR / "deploy" / "ALMALINUX_8_PRODUCTION_GUIDE.md").read_text(encoding="utf-8")
        combined = conf + "\n" + guide
        for required_item in (
            "mod_proxy",
            "mod_proxy_http",
            "mod_proxy_wstunnel",
            "ProxyPreserveHost On",
            'X-Forwarded-Proto "https"',
            "/api/telephony/exotel/stream",
            "ws://127.0.0.1:8000",
            "ProxyTimeout 300",
            "httpd_can_network_connect",
        ):
            assert required_item in combined, f"Missing Apache/cPanel guidance item: {required_item}"


class TestTask3And4PostgresAndPreflight:
    def test_postgres_preflight_distinguishes_authority_masks_secrets_and_probes_honestly(self, monkeypatch):
        secret_pw = "SuperSecretPostgresPass9988"
        pg_url = f"postgresql://citylinc_admin:{secret_pw}@db.example.internal:5432/postgres"

        # Empty optional DATABASE_URL succeeds cleanly and states SQLite is authoritative
        ok_empty, msg_empty = check_postgres_and_replication_config(database_url="", check_connectivity=False)
        assert ok_empty is True
        assert "SQLite is authoritative" in msg_empty

        # Unresolved placeholder fails
        ok_ph, _ = check_postgres_and_replication_config(
            database_url="postgresql://user:[YOUR-PASSWORD]@db.example.internal:5432/postgres",
            check_connectivity=False,
        )
        assert ok_ph is False

        # Configured offline preflight masks credentials & never claims live connectivity is verified
        ok_off, msg_off = check_postgres_and_replication_config(database_url=pg_url, check_connectivity=False)
        assert ok_off is True
        assert secret_pw not in msg_off
        assert "citylinc_admin" not in msg_off
        assert "NOT VERIFIED" in msg_off

        # Live connectivity probe success & failure both mask credentials
        mock_conn = MagicMock()
        mock_conn.execute.return_value.scalar.return_value = 1
        mock_eng = MagicMock()
        mock_eng.connect.return_value.__enter__.return_value = mock_conn
        with patch("sqlalchemy.create_engine", return_value=mock_eng):
            ok_live, msg_live = check_postgres_and_replication_config(database_url=pg_url, check_connectivity=True)
            assert ok_live is True
            assert "SELECT 1 verified" in msg_live
            assert secret_pw not in msg_live

        with patch("sqlalchemy.create_engine", side_effect=RuntimeError(f"auth failed for {secret_pw}")):
            ok_fail, msg_fail = check_postgres_and_replication_config(database_url=pg_url, check_connectivity=True)
            assert ok_fail is False
            assert secret_pw not in msg_fail

    def test_preflight_does_not_depend_on_legacy_citylinc_db_and_validates_webhook_token(self, tmp_path, monkeypatch):
        # Verify check_required_files succeeds even without data/citylinc.db
        real_exists = Path.exists

        def _hide_legacy_citylinc_db(self: Path) -> bool:
            if self.name == "citylinc.db":
                return False
            return real_exists(self)

        monkeypatch.setattr(Path, "exists", _hide_legacy_citylinc_db)
        ok_files, msg_files = check_required_files()
        assert ok_files is True, msg_files

        # Production preflight requires valid webhook token when WEBHOOK_AUTH_REQUIRED is True
        monkeypatch.setattr(settings, "ENVIRONMENT", "production")
        monkeypatch.setattr(settings, "WEBHOOK_AUTH_REQUIRED", True)
        monkeypatch.setattr(settings, "ADMIN_JWT_SECRET", "J" * 34 + "_x9K2mPqR")
        monkeypatch.setattr(settings, "POLICY_ADMIN_API_KEY", "K" * 20 + "_9mPq")
        monkeypatch.setattr(settings, "ALLOWED_ORIGINS", ["https://callingagent.sarafoodsnsk.com"])
        monkeypatch.setattr(settings, "ALLOWED_HOSTS", ["callingagent.sarafoodsnsk.com"])
        monkeypatch.setattr(settings, "ADMIN_BOOTSTRAP_PASSWORD", "BootstrapStrong#2026!")
        monkeypatch.setattr(settings, "SESSION_STORE_BACKEND", "redis")
        monkeypatch.setattr(settings, "REDIS_URL", "redis://:SafeHexPass1234abcd@citylinc-redis:6379/0")
        monkeypatch.setattr(settings, "DATABASE_URL", "")
        monkeypatch.setattr("backend.app.core.admin_auth.assert_no_default_bootstrap_credentials_in_restricted_env", lambda: None)

        monkeypatch.setattr(settings, "VOICELINK_AUTH_TOKEN", "")
        monkeypatch.setattr(settings, "TELEPHONY_AUTH_TOKEN", "")
        ok_bad, msg_bad = check_environment_and_secrets()
        assert ok_bad is False
        assert "webhook auth" in msg_bad.lower()

        good_wh = "ProdVoiceLinkToken_9a8b7c6d5e4f3210"
        monkeypatch.setattr(settings, "VOICELINK_AUTH_TOKEN", good_wh)
        ok_good, msg_good = check_environment_and_secrets()
        assert ok_good is True, msg_good
        assert good_wh not in msg_good

    def test_dockerignore_excludes_node_modules_and_staging_compose_has_no_obsolete_version(self):
        di = (ROOT_DIR / ".dockerignore").read_text(encoding="utf-8")
        assert "**/node_modules" in di

        stg = yaml.safe_load((ROOT_DIR / "docker-compose.staging.yml").read_text(encoding="utf-8"))
        assert "version" not in stg
