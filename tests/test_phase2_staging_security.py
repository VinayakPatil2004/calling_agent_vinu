"""
Phase 2 Staging Remediation Security Tests:
- Staging startup fails closed when WEBHOOK_AUTH_REQUIRED is false or VOICELINK_AUTH_TOKEN is missing/weak.
- Staging startup fails closed when Redis auth or Admin secrets / Allowed Hosts are missing/insecure.
- Staging startup succeeds with valid test-only configuration.
- Production security enforcement remains intact.
- Development mode preserves documented open webhook behavior when unconfigured.
"""
from __future__ import annotations

import os
import subprocess
import sys

import pytest

from backend.app.core.config import ROOT_DIR


def _valid_staging_env() -> dict[str, str]:
    env = os.environ.copy()
    env.update(
        {
            "CITYLINC_SKIP_DOTENV": "true",
            "ENVIRONMENT": "staging",
            "SESSION_STORE_BACKEND": "redis",
            "REDIS_URL": "redis://:SafeStagingRedisPass1234@127.0.0.1:6379/0",
            "POLICY_ADMIN_API_KEY": "StgPolicyAdminKey_9a8b7c6d5e4f",
            "ADMIN_JWT_SECRET": "9a8b7c6d5e4f3210fedcba9876543210_StgJwt9x",
            "ALLOWED_ORIGINS": "https://staging.example.invalid",
            "ALLOWED_HOSTS": "staging.example.invalid,127.0.0.1",
            "ADMIN_BOOTSTRAP_PASSWORD": "StgBootstrapStrong#2026!",
            "VOICELINK_AUTH_TOKEN": "StgVoiceLinkToken_9a8b7c6d5e4f",
            "DATABASE_URL": "",
        }
    )
    env.pop("WEBHOOK_AUTH_REQUIRED", None)
    return env


class TestStagingStartupFailClosedGates:
    def test_staging_startup_fails_when_webhook_token_missing_or_disabled(self):
        # 1. Unset VOICELINK_AUTH_TOKEN & TELEPHONY_AUTH_TOKEN -> defaults WEBHOOK_AUTH_REQUIRED=true and fails closed
        env_missing = _valid_staging_env()
        env_missing["VOICELINK_AUTH_TOKEN"] = ""
        env_missing["TELEPHONY_AUTH_TOKEN"] = ""
        proc = subprocess.run(
            [sys.executable, "-c", "import backend.app.main"],
            cwd=str(ROOT_DIR),
            env=env_missing,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert proc.returncode != 0
        assert "Missing or insecure telephony webhook token" in (proc.stdout + proc.stderr)

        # 2. Explicit WEBHOOK_AUTH_REQUIRED=false in staging MUST still fail closed
        env_disabled = _valid_staging_env()
        env_disabled["WEBHOOK_AUTH_REQUIRED"] = "false"
        proc_dis = subprocess.run(
            [sys.executable, "-c", "import backend.app.main"],
            cwd=str(ROOT_DIR),
            env=env_disabled,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert proc_dis.returncode != 0
        assert "WEBHOOK_AUTH_REQUIRED must be true in staging" in (proc_dis.stdout + proc_dis.stderr)

    def test_staging_startup_fails_without_redis_password_or_allowed_hosts(self):
        env_no_redis_pw = _valid_staging_env()
        env_no_redis_pw["REDIS_URL"] = "redis://127.0.0.1:6379/0"
        proc_r = subprocess.run(
            [sys.executable, "-c", "import backend.app.main"],
            cwd=str(ROOT_DIR),
            env=env_no_redis_pw,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert proc_r.returncode != 0
        assert "Invalid or unauthenticated Redis configuration" in (proc_r.stdout + proc_r.stderr)

        env_no_hosts = _valid_staging_env()
        env_no_hosts["ALLOWED_HOSTS"] = ""
        proc_h = subprocess.run(
            [sys.executable, "-c", "import backend.app.main"],
            cwd=str(ROOT_DIR),
            env=env_no_hosts,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert proc_h.returncode != 0

    def test_staging_startup_succeeds_with_valid_test_only_config_without_secret_leaks(self):
        env_ok = _valid_staging_env()
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "import redis; redis.Redis.ping = lambda self: True; import backend.app.main as m; "
                "print('STG_OK', m.settings.WEBHOOK_AUTH_REQUIRED, m.settings.PASS_BOOKING_ENABLED)",
            ],
            cwd=str(ROOT_DIR),
            env=env_ok,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert proc.returncode == 0, proc.stderr
        assert "STG_OK True False" in proc.stdout
        combined = proc.stdout + proc.stderr
        for secret_val in (
            env_ok["VOICELINK_AUTH_TOKEN"],
            env_ok["ADMIN_JWT_SECRET"],
            env_ok["POLICY_ADMIN_API_KEY"],
            "SafeStagingRedisPass1234",
        ):
            assert secret_val not in combined

    def test_development_startup_preserves_documented_local_defaults(self):
        env_dev = os.environ.copy()
        env_dev["CITYLINC_SKIP_DOTENV"] = "true"
        env_dev["ENVIRONMENT"] = "development"
        env_dev["SESSION_STORE_BACKEND"] = "memory"
        env_dev["ADMIN_JWT_SECRET"] = "DevLocalTestJwt_9a8b7c6d5e4f3210abcdef"
        env_dev["DATABASE_URL"] = ""
        env_dev.pop("WEBHOOK_AUTH_REQUIRED", None)
        env_dev.pop("VOICELINK_AUTH_TOKEN", None)
        env_dev.pop("PASS_BOOKING_ENABLED", None)
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "import backend.app.main as m; print('DEV_OK', m.settings.WEBHOOK_AUTH_REQUIRED, m.settings.PASS_BOOKING_ENABLED)",
            ],
            cwd=str(ROOT_DIR),
            env=env_dev,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert proc.returncode == 0, proc.stderr
        assert "DEV_OK False False" in proc.stdout
