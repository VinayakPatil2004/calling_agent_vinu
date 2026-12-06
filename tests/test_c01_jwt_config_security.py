"""
Focused C-01 Remediation Verification Tests:
- No deterministic path-based ADMIN_JWT_SECRET fallback
- Fail-closed startup and token operations for missing, empty, or weak secrets
- Strict >= 32-character HS256 minimum & entropy/placeholder enforcement
- Unknown / misspelled ENVIRONMENT rejection
- Secret values never leaked in exception messages
- Valid JWT signing/verification & invalid signature 401 rejection
"""
import hashlib
import os
import secrets
import subprocess
import sys
import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from jose import jwt

from backend.app.core.admin_auth import (
    create_access_token,
    decode_access_token,
    hash_password,
)
from backend.app.core.config import ROOT_DIR, Settings, settings
from backend.app.database.call_storage import call_storage
from backend.app.main import app
from backend.app.services.timezone_utils import get_utc_now


def test_c01_missing_and_empty_secrets_fail_closed_across_all_environments():
    for env_name in ("development", "staging", "production", "test", "prod", "uat", ""):
        for empty_val in ("", "   ", "\t\n"):
            with patch.object(settings, "ENVIRONMENT", env_name), patch.object(
                settings, "ADMIN_JWT_SECRET", empty_val
            ):
                assert settings.is_insecure_admin_jwt_secret is True
                with pytest.raises(ValueError) as exc:
                    _ = settings.effective_admin_jwt_secret
                assert "Startup rejected" in str(exc.value)


def test_c01_weak_short_placeholder_entropy_and_legacy_digest_rejected():
    legacy_digest = hashlib.sha256(
        f"citylinc-dev-admin-jwt:{ROOT_DIR}".encode("utf-8")
    ).hexdigest()
    weak_candidates = [
        "short_key_16ch_x",
        "31_char_insufficient_length_xyz",
        "change_me_to_some_32_plus_char_value_here",
        "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        "abcdabcdabcdabcdabcdabcdabcdabcd",
        legacy_digest,
    ]
    for candidate in weak_candidates:
        with patch.object(settings, "ENVIRONMENT", "development"), patch.object(
            settings, "ADMIN_JWT_SECRET", candidate
        ):
            assert settings.is_insecure_admin_jwt_secret is True
            with pytest.raises(ValueError) as exc:
                _ = settings.effective_admin_jwt_secret
            msg = str(exc.value)
            assert candidate not in msg, "Secret value leaked in error message"


def test_c01_unknown_or_misspelled_environment_fails_closed():
    strong_secret = secrets.token_urlsafe(32)
    for bad_env in ("prod", "stage", "uat", "qa", "unknown", ""):
        with patch.object(settings, "ENVIRONMENT", bad_env), patch.object(
            settings, "ADMIN_JWT_SECRET", strong_secret
        ):
            assert settings.is_valid_environment is False
            with pytest.raises(ValueError) as exc:
                _ = settings.effective_admin_jwt_secret
            assert "Unrecognized ENVIRONMENT" in str(exc.value)
            assert strong_secret not in str(exc.value)


def test_c01_valid_secret_accepted_across_valid_environments():
    strong_secret = secrets.token_urlsafe(36)
    for ok_env in ("development", "staging", "production", "test"):
        with patch.object(settings, "ENVIRONMENT", ok_env), patch.object(
            settings, "ADMIN_JWT_SECRET", strong_secret
        ):
            assert settings.is_insecure_admin_jwt_secret is False
            assert settings.effective_admin_jwt_secret == strong_secret


def test_c01_app_startup_fails_closed_without_secret_and_never_generates_deterministic_fallback():
    clean_env = {k: v for k, v in os.environ.items() if k != "ADMIN_JWT_SECRET"}
    clean_env["ENVIRONMENT"] = "development"
    clean_env["CITYLINC_SKIP_DOTENV"] = "true"
    clean_env["ADMIN_JWT_SECRET"] = ""
    proc = subprocess.run(
        [sys.executable, "-c", "import backend.app.main"],
        cwd=str(ROOT_DIR),
        env=clean_env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode != 0
    assert "Missing or insecure ADMIN_JWT_SECRET" in proc.stderr

    misspelled_env = dict(clean_env)
    misspelled_env["ENVIRONMENT"] = "prod"
    misspelled_env["ADMIN_JWT_SECRET"] = secrets.token_urlsafe(36)
    proc2 = subprocess.run(
        [sys.executable, "-c", "import backend.app.main"],
        cwd=str(ROOT_DIR),
        env=misspelled_env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc2.returncode != 0
    assert "Unrecognized ENVIRONMENT" in proc2.stderr
    assert misspelled_env["ADMIN_JWT_SECRET"] not in proc2.stderr


def test_c01_valid_jwt_roundtrip_and_invalid_signature_rejected(isolated_test_db):
    strong_secret = secrets.token_urlsafe(36)
    wrong_secret = secrets.token_urlsafe(36)
    uid = str(uuid.uuid4())
    call_storage.create_admin_user(
        user_id=uid,
        username="c01_tester",
        full_name="C01 Tester",
        role="SUPER_ADMIN",
        password_hash=hash_password("CityLinc@C01Test!"),
        is_active=True,
    )

    with patch.object(settings, "ENVIRONMENT", "development"), patch.object(
        settings, "ADMIN_JWT_SECRET", strong_secret
    ):
        sid = str(uuid.uuid4())
        user = call_storage.get_admin_user_by_id(uid)
        token, jti, exp_iso = create_access_token(user, session_id=sid)
        call_storage.create_admin_session(
            session_id=sid,
            user_id=uid,
            token_jti=jti,
            expires_at=exp_iso,
        )
        decoded = decode_access_token(token)
        assert decoded["sub"] == uid
        assert decoded["sid"] == sid

        with TestClient(app) as client:
            ok_resp = client.get(
                "/api/admin/auth/me",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert ok_resp.status_code == 200
            assert ok_resp.json()["username"] == "c01_tester"

            forged = jwt.encode(
                {
                    "sub": uid,
                    "username": "c01_tester",
                    "role": "SUPER_ADMIN",
                    "jti": jti,
                    "sid": sid,
                    "iat": int(get_utc_now().timestamp()),
                    "exp": int((get_utc_now() + timedelta(minutes=15)).timestamp()),
                },
                wrong_secret,
                algorithm="HS256",
            )
            bad_resp = client.get(
                "/api/admin/auth/me",
                headers={"Authorization": f"Bearer {forged}"},
            )
            assert bad_resp.status_code == 401
