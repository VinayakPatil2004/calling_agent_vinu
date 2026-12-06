"""
Phase 2 — Redis Configuration, Precedence, Credential Safety & Preflight Regression Suite.

Covers all 10 Phase 2 requirements cleanly offline with zero live production secrets:
1. Production Compose explicitly sets SESSION_STORE_BACKEND=redis & REDIS_URL & healthcheck.
2. Staging Compose explicitly sets SESSION_STORE_BACKEND=redis & staging environment.
3. Production environment cannot silently use memory.
4. Staging environment cannot silently use memory.
5. Empty REDIS_URL is rejected in production/staging & preflight.
6. Missing REDIS_PASSWORD is detected safely in host-Compose preflight.
7. Environment precedence: production/staging process env is authoritative over dotenv; dev preserves override=True.
8. Preflight detects invalid backend configuration.
9. Preflight handles Compose-injected REDIS_URL cleanly on host without host-level REDIS_URL.
10. Secrets and bad credential strings never appear in error messages or preflight output.
"""
from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from backend.app.core.config import (
    ROOT_DIR,
    load_environment_files,
    settings,
    validate_redis_password_safety,
    validate_redis_url_safety,
)
from backend.app.services.session_store import create_session_store
from scripts.deployment_preflight import check_environment_and_secrets, check_redis_and_session_config


def _parse_service_env(compose_path: Path, service_name: str) -> dict[str, str]:
    data = yaml.safe_load(compose_path.read_text(encoding="utf-8")) or {}
    env_cfg = ((data.get("services") or {}).get(service_name) or {}).get("environment") or {}
    result: dict[str, str] = {}
    if isinstance(env_cfg, dict):
        for k, v in env_cfg.items():
            result[str(k)] = "" if v is None else str(v)
    elif isinstance(env_cfg, list):
        for item in env_cfg:
            if isinstance(item, str) and "=" in item:
                k, v = item.split("=", 1)
                result[k.strip()] = v.strip()
    return result


class TestComposeAndExampleDefinitions:
    def test_production_compose_explicitly_selects_redis_and_hardening(self):
        compose_path = ROOT_DIR / "docker-compose.prod.yml"
        data = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
        backend_env = _parse_service_env(compose_path, "citylinc-backend")

        assert backend_env["ENVIRONMENT"] == "production"
        assert backend_env["SESSION_STORE_BACKEND"] == "redis"
        assert "REDIS_PASSWORD" in backend_env["REDIS_URL"]
        assert "@citylinc-redis:6379/0" in backend_env["REDIS_URL"]

        redis_svc = data["services"]["citylinc-redis"]
        assert "--requirepass" in str(redis_svc["command"])
        assert "ports" not in redis_svc
        assert data["services"]["citylinc-backend"]["depends_on"]["citylinc-redis"]["condition"] == "service_healthy"

    def test_staging_compose_explicitly_selects_redis(self):
        compose_path = ROOT_DIR / "docker-compose.staging.yml"
        data = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
        backend_env = _parse_service_env(compose_path, "citylinc-backend")

        assert backend_env["ENVIRONMENT"] == "staging"
        assert backend_env["SESSION_STORE_BACKEND"] == "redis"
        assert "REDIS_PASSWORD" in backend_env["REDIS_URL"]
        assert "ports" not in data["services"]["citylinc-redis"]

    def test_env_examples_explicitly_declare_redis_without_real_secrets(self):
        from dotenv import dotenv_values

        prod_ex = dotenv_values(ROOT_DIR / ".env.production.example")
        assert prod_ex.get("ENVIRONMENT") == "production"
        assert prod_ex.get("SESSION_STORE_BACKEND") == "redis"
        assert (prod_ex.get("REDIS_PASSWORD") or "") == ""

        stg_ex = dotenv_values(ROOT_DIR / ".env.staging.example")
        assert stg_ex.get("ENVIRONMENT") == "staging"
        assert stg_ex.get("SESSION_STORE_BACKEND") == "redis"


class TestProductionStagingFailClosedAndPrecedence:
    @pytest.mark.parametrize("restricted_env", ["production", "staging"])
    def test_restricted_environments_reject_memory_and_empty_url(self, restricted_env: str):
        with pytest.raises(ValueError):
            create_session_store(backend="memory", environment=restricted_env, redis_url="redis://:SafeHex1234abcd@localhost:6379/0")
        with pytest.raises(ValueError):
            create_session_store(backend="redis", environment=restricted_env, redis_url="")

    def test_environment_precedence_prod_and_staging_process_env_authoritative(
        self, tmp_path: Path, monkeypatch
    ):
        b_env = tmp_path / "backend.env"
        r_env = tmp_path / "root.env"
        b_env.write_text(
            "ENVIRONMENT=development\nSESSION_STORE_BACKEND=memory\nREDIS_URL=\nCUSTOM_LOCAL_VAR=from_backend\n",
            encoding="utf-8",
        )
        r_env.write_text("CUSTOM_ROOT_VAR=from_root\nSESSION_STORE_BACKEND=sqlite\n", encoding="utf-8")

        for restricted in ("production", "staging"):
            monkeypatch.setenv("ENVIRONMENT", restricted)
            monkeypatch.setenv("SESSION_STORE_BACKEND", "redis")
            monkeypatch.setenv("REDIS_URL", "redis://:SentinelPass1234@citylinc-redis:6379/0")
            monkeypatch.delenv("CUSTOM_LOCAL_VAR", raising=False)

            resolved = load_environment_files(backend_env_path=b_env, root_env_path=r_env)
            assert resolved == restricted
            assert os.environ["ENVIRONMENT"] == restricted
            assert os.environ["SESSION_STORE_BACKEND"] == "redis"
            assert os.environ["REDIS_URL"] == "redis://:SentinelPass1234@citylinc-redis:6379/0"
            # Unset vars in process still load cleanly without clobbering Compose env
            assert os.environ["CUSTOM_LOCAL_VAR"] == "from_backend"

    def test_environment_precedence_preserves_local_development_override(
        self, tmp_path: Path, monkeypatch
    ):
        b_env = tmp_path / "backend.env"
        r_env = tmp_path / "root.env"
        b_env.write_text("ENVIRONMENT=development\nLOCAL_DEV_TEST_KEY=from_backend_env\n", encoding="utf-8")
        r_env.write_text("LOCAL_DEV_TEST_KEY=from_root_env\n", encoding="utf-8")

        monkeypatch.setenv("ENVIRONMENT", "development")
        monkeypatch.setenv("LOCAL_DEV_TEST_KEY", "stale_shell_val")

        resolved = load_environment_files(backend_env_path=b_env, root_env_path=r_env)
        assert resolved == "development"
        assert os.environ["LOCAL_DEV_TEST_KEY"] == "from_backend_env"


class TestPreflightAndRedisCredentialSafety:
    def _set_valid_base_prod_settings(self, monkeypatch, env: str = "production"):
        monkeypatch.setattr(settings, "ENVIRONMENT", env)
        monkeypatch.setattr(settings, "ADMIN_JWT_SECRET", "J" * 34 + "_x9K2mPqR")
        monkeypatch.setattr(settings, "POLICY_ADMIN_API_KEY", "K" * 20 + "_9mPq")
        monkeypatch.setattr(settings, "ALLOWED_ORIGINS", ["https://voice.citylinc.in"])
        monkeypatch.setattr(settings, "ALLOWED_HOSTS", ["voice.citylinc.in"])
        monkeypatch.setattr(settings, "ADMIN_BOOTSTRAP_PASSWORD", "BootstrapStrong#2026!")

    def test_preflight_detects_invalid_backend_in_prod_and_staging(self, monkeypatch):
        for env in ("production", "staging"):
            self._set_valid_base_prod_settings(monkeypatch, env=env)
            monkeypatch.setattr(settings, "SESSION_STORE_BACKEND", "memory")
            monkeypatch.setattr(settings, "REDIS_URL", "redis://:SafeHexPass1234abcd@citylinc-redis:6379/0")
            monkeypatch.setattr("backend.app.core.admin_auth.assert_no_default_bootstrap_credentials_in_restricted_env", lambda: None)

            ok, details = check_environment_and_secrets()
            assert ok is False
            assert "redis" in details.lower()

    def test_preflight_handles_compose_injected_redis_url_and_detects_missing_password(
        self, tmp_path: Path, monkeypatch
    ):
        self._set_valid_base_prod_settings(monkeypatch, env="production")
        monkeypatch.setattr(settings, "SESSION_STORE_BACKEND", "redis")
        monkeypatch.setattr(settings, "REDIS_URL", "")
        monkeypatch.delenv("REDIS_PASSWORD", raising=False)
        monkeypatch.setattr("backend.app.core.admin_auth.assert_no_default_bootstrap_credentials_in_restricted_env", lambda: None)

        # Missing REDIS_PASSWORD must fail safely when REDIS_URL is not directly in host env
        missing_env_file = tmp_path / ".env.production.missing"
        ok_missing, msg_missing = check_redis_and_session_config(
            compose_file=ROOT_DIR / "docker-compose.prod.yml",
            env_file=missing_env_file,
        )
        assert ok_missing is False
        assert "REDIS_PASSWORD" in msg_missing

        # Valid URL-safe REDIS_PASSWORD in .env.production passes host preflight with Compose resolution
        valid_env_file = tmp_path / ".env.production"
        secret_pw = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
        valid_env_file.write_text(f"REDIS_PASSWORD={secret_pw}\n", encoding="utf-8")

        ok_valid, msg_valid = check_redis_and_session_config(
            compose_file=ROOT_DIR / "docker-compose.prod.yml",
            env_file=valid_env_file,
        )
        assert ok_valid is True
        assert secret_pw not in msg_valid

        # Verify full check_environment_and_secrets passes when host REDIS_PASSWORD is provided for Compose
        monkeypatch.setenv("REDIS_PASSWORD", secret_pw)
        ok_full, msg_full = check_environment_and_secrets()
        assert ok_full is True, msg_full
        assert secret_pw not in msg_full

    def test_url_unsafe_password_rejected_and_secrets_never_leaked(self, monkeypatch):
        bad_pw_sentinel = "Unsafe@Secret:Password/99#%"
        good_pw_sentinel = "9f8e7d6c5b4a3210fedcba9876543210"

        ok_bad, msg_bad = validate_redis_password_safety(bad_pw_sentinel)
        assert ok_bad is False
        assert bad_pw_sentinel not in msg_bad

        ok_good, msg_good = validate_redis_password_safety(good_pw_sentinel)
        assert ok_good is True
        assert good_pw_sentinel not in msg_good

        malformed_url = f"redis://:{bad_pw_sentinel}@citylinc-redis:6379/0"
        ok_url, msg_url = validate_redis_url_safety(malformed_url, require_password=True)
        assert ok_url is False
        assert bad_pw_sentinel not in msg_url
        assert malformed_url not in msg_url

        # Full preflight must fail without ever leaking bad password
        self._set_valid_base_prod_settings(monkeypatch, env="production")
        monkeypatch.setattr(settings, "SESSION_STORE_BACKEND", "redis")
        monkeypatch.setattr(settings, "REDIS_URL", malformed_url)
        monkeypatch.setattr("backend.app.core.admin_auth.assert_no_default_bootstrap_credentials_in_restricted_env", lambda: None)
        ok_pre, msg_pre = check_environment_and_secrets()
        assert ok_pre is False
        assert bad_pw_sentinel not in msg_pre
        assert malformed_url not in msg_pre
