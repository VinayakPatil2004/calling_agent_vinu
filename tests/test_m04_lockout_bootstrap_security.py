"""
Focused security regression tests for M-04:
- Break-glass loopback / configured ops IPs cannot be locked out by remote cross-IP account spraying
- Per-IP and per-(account, IP) limits remain enforced everywhere (including loopback)
- Non-prod default bootstrap password in DB or env fails closed in production/staging & preflight
"""
from __future__ import annotations

import time
import uuid

import pytest

from backend.app.core.admin_auth import (
    DEFAULT_NONPROD_BOOTSTRAP_PASSWORD,
    assert_no_default_bootstrap_credentials_in_restricted_env,
    ensure_bootstrap_admin,
    hash_password,
)
from backend.app.core.config import settings
from backend.app.core.login_rate_limiter import AdminLoginRateLimiter
from backend.app.database.call_storage import call_storage
from scripts.deployment_preflight import check_environment_and_secrets


def test_m04_breakglass_loopback_immune_to_remote_cross_ip_account_lockout_dos(
    isolated_test_db, monkeypatch
):
    monkeypatch.setattr(call_storage, "_pg_engine", None)
    monkeypatch.setattr(settings, "ADMIN_LOGIN_ACCOUNT_GLOBAL_MAX_ATTEMPTS", 5)
    monkeypatch.setattr(settings, "ADMIN_LOGIN_ACCOUNT_GLOBAL_LOCKOUT_SECONDS", 60)
    monkeypatch.setattr(settings, "ADMIN_LOGIN_ACCOUNT_IP_MAX_ATTEMPTS", 3)
    monkeypatch.setattr(settings, "ADMIN_LOGIN_IP_MAX_ATTEMPTS", 20)
    monkeypatch.setattr(settings, "ADMIN_LOGIN_BREAKGLASS_ALLOW_IPS", ["127.0.0.1", "::1"])

    limiter = AdminLoginRateLimiter()
    now_ts = 1_700_200_000.0
    target_user = "breakglass_admin"

    # External attacker triggers cross-IP global lockout on target_user
    for idx in range(5):
        limiter.record_failure(f"203.0.113.{10 + idx}", target_user, now_ts=now_ts)

    # Another untrusted external IP IS globally cooled down
    ext_decision = limiter.check_allowed("198.51.100.77", target_user, now_ts=now_ts + 1.0)
    assert ext_decision.allowed is False
    assert ext_decision.retry_after_seconds <= 60

    # Loopback break-glass operator is NOT locked out by remote cross-IP spray
    assert limiter.check_allowed("127.0.0.1", target_user, now_ts=now_ts + 1.0).allowed is True
    assert limiter.check_allowed("::1", target_user, now_ts=now_ts + 1.0).allowed is True

    # Loopback ITSELF is still protected by per-(account, IP) limits against local brute-force
    for _ in range(3):
        limiter.record_failure("127.0.0.1", target_user, now_ts=now_ts + 2.0)
    assert limiter.check_allowed("127.0.0.1", target_user, now_ts=now_ts + 3.0).allowed is False


def test_m04_preseeded_default_bootstrap_credential_rejected_in_prod_staging_and_preflight(
    isolated_test_db, monkeypatch
):
    monkeypatch.setattr(call_storage, "_pg_engine", None)
    # 1. Seed default dev user (like dev DB before upgrading to production/staging)
    monkeypatch.setattr(settings, "ENVIRONMENT", "development")
    monkeypatch.setattr(settings, "ADMIN_BOOTSTRAP_ENABLED", True)
    monkeypatch.setattr(settings, "ADMIN_BOOTSTRAP_PASSWORD", DEFAULT_NONPROD_BOOTSTRAP_PASSWORD)
    seeded = ensure_bootstrap_admin()
    assert seeded is not None

    # 2. Moving that DB to production or staging MUST fail closed at startup AND preflight
    strong_jwt = "S" * 40 + "_9xQ!" + uuid.uuid4().hex
    monkeypatch.setattr(settings, "ADMIN_JWT_SECRET", strong_jwt)
    monkeypatch.setattr(settings, "POLICY_ADMIN_API_KEY", "P" * 24)
    monkeypatch.setattr(settings, "ALLOWED_ORIGINS", ["https://admin.citylinc.in"])
    monkeypatch.setattr(settings, "ALLOWED_HOSTS", ["admin.citylinc.in"])
    monkeypatch.setattr(settings, "SESSION_STORE_BACKEND", "redis")
    monkeypatch.setattr(settings, "REDIS_URL", "redis://:M04SafeHexPass1234abcd@127.0.0.1:6379/0")
    monkeypatch.setattr(settings, "WEBHOOK_AUTH_REQUIRED", True)
    monkeypatch.setattr(settings, "VOICELINK_AUTH_TOKEN", "M04SafeVoiceLinkToken_123456")
    monkeypatch.setattr(settings, "ADMIN_BOOTSTRAP_PASSWORD", "RotatedStrongBootstrapPass#2026!")

    for restricted_env in ("production", "staging"):
        monkeypatch.setattr(settings, "ENVIRONMENT", restricted_env)
        with pytest.raises(ValueError, match="default bootstrap password"):
            assert_no_default_bootstrap_credentials_in_restricted_env()
        ok, msg = check_environment_and_secrets()
        assert ok is False
        assert "default bootstrap password" in msg.lower()

    # 3. Rotating password clears block and allows production/staging preflight to pass
    call_storage.update_admin_user(seeded["user_id"], password_hash=hash_password("UltraStrongRotated#2026!"))
    for restricted_env in ("production", "staging"):
        monkeypatch.setattr(settings, "ENVIRONMENT", restricted_env)
        assert_no_default_bootstrap_credentials_in_restricted_env()
        ok, msg = check_environment_and_secrets()
        assert ok is True, f"Preflight failed after password rotation: {msg}"
