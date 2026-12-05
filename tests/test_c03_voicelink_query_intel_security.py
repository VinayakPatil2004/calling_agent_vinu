"""
C-03 Remediation Security Tests: Legacy VoiceLink Query Intelligence APIs.

Verifies JWT authentication, 6-role RBAC enforcement, audit logging,
audit failure fail-loud behavior, duplicate/alternate route removal,
and Query Intelligence workflow preservation for /api/telephony/exotel/
evaluations* and corrections* endpoints.
"""
from __future__ import annotations

import secrets
import uuid
from datetime import timedelta
from typing import Dict
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from jose import jwt

from backend.app.core.admin_auth import ADMIN_ROLES, hash_password
from backend.app.core.config import settings
from backend.app.database.call_storage import call_storage
from backend.app.main import app
from backend.app.services.conversation_context import context_engine
from backend.app.services.timezone_utils import get_utc_now


def _seed_sample_data() -> Dict[str, str]:
    call_id = f"c03_call_{uuid.uuid4().hex[:8]}"
    call_storage.record_call(
        call_id=call_id,
        provider="exotel",
        from_number="+919822012345",
        status="completed",
        duration_seconds=35.0,
    )
    eval_id = call_storage.save_call_evaluation(
        call_id=call_id,
        overall_rating="NEEDS_IMPROVEMENT",
        satisfaction_score=2,
        summary="Caller +919822012345 asked pass renewal",
        breakdowns_count=1,
        eval_details={"turn": 1, "issue": "intent_mismatch"},
    )
    norm_phrase = f"c03_pass_query_{uuid.uuid4().hex[:6]}"
    corr_id = call_storage.save_semantic_correction(
        user_utterance=f"मला {norm_phrase} हवा",
        normalized_utterance=norm_phrase,
        detected_intent="general",
        corrected_intent="pass_inquiry",
        source_call_id=call_id,
        confidence=0.91,
        status="pending_approval",
    )
    return {"call_id": call_id, "eval_id": eval_id, "corr_id": corr_id, "norm_phrase": norm_phrase}


def _create_role_headers(client: TestClient) -> Dict[str, Dict[str, str]]:
    headers_by_role: Dict[str, Dict[str, str]] = {}
    for role in ADMIN_ROLES:
        uname = f"c03_{role.lower()}_{uuid.uuid4().hex[:4]}"
        pw = f"CityLinc@{role[:4]}2026!"
        call_storage.create_admin_user(
            username=uname,
            full_name=f"C03 {role}",
            password_hash=hash_password(pw),
            role=role,
            is_active=True,
        )
        resp = client.post("/api/admin/auth/login", json={"username": uname, "password": pw})
        assert resp.status_code == 200, resp.text
        headers_by_role[role] = {"Authorization": f"Bearer {resp.json()['access_token']}"}
    return headers_by_role


def test_c03_unauthenticated_requests_rejected_401():
    """1. Every affected VoiceLink Query Intelligence endpoint returns 401 without Bearer JWT."""
    sample = _seed_sample_data()
    client = TestClient(app)

    endpoints = [
        ("GET", "/api/telephony/exotel/evaluations"),
        ("GET", f"/api/telephony/exotel/evaluations/{sample['call_id']}"),
        ("GET", "/api/telephony/exotel/corrections"),
        ("GET", "/api/telephony/exotel/corrections?status=pending_approval"),
        ("GET", "/api/telephony/exotel/corrections/pending"),
        ("POST", f"/api/telephony/exotel/corrections/{sample['corr_id']}/approve"),
        ("POST", f"/api/telephony/exotel/corrections/{sample['corr_id']}/reject"),
        ("POST", "/api/telephony/exotel/corrections/reload"),
    ]
    for method, path in endpoints:
        resp = client.request(method, path)
        assert resp.status_code == 401, f"Expected 401 for unauthenticated {method} {path}, got {resp.status_code}"


def test_c03_invalid_expired_and_revoked_jwt_rejected_401():
    """2. Malformed, wrong-signature, expired, and DB-revoked JWTs return 401."""
    sample = _seed_sample_data()
    client = TestClient(app)
    role_headers = _create_role_headers(client)

    expired_token = jwt.encode(
        {
            "sub": str(uuid.uuid4()),
            "username": "expired_user",
            "role": "SUPER_ADMIN",
            "jti": str(uuid.uuid4()),
            "sid": str(uuid.uuid4()),
            "iat": int((get_utc_now() - timedelta(hours=2)).timestamp()),
            "exp": int((get_utc_now() - timedelta(minutes=5)).timestamp()),
        },
        settings.effective_admin_jwt_secret,
        algorithm=settings.ADMIN_JWT_ALGORITHM,
    )
    wrong_sig_token = jwt.encode(
        {
            "sub": str(uuid.uuid4()),
            "username": "forger",
            "role": "SUPER_ADMIN",
            "jti": str(uuid.uuid4()),
            "sid": str(uuid.uuid4()),
            "iat": int(get_utc_now().timestamp()),
            "exp": int((get_utc_now() + timedelta(hours=1)).timestamp()),
        },
        secrets.token_hex(32),
        algorithm=settings.ADMIN_JWT_ALGORITHM,
    )

    bad_headers = [
        {"Authorization": "Bearer not-a-jwt"},
        {"Authorization": f"Bearer {expired_token}"},
        {"Authorization": f"Bearer {wrong_sig_token}"},
        {"Authorization": "Basic dXNlcjpwYXNz"},
    ]
    target_endpoints = [
        ("GET", "/api/telephony/exotel/evaluations"),
        ("GET", f"/api/telephony/exotel/evaluations/{sample['call_id']}"),
        ("GET", "/api/telephony/exotel/corrections"),
        ("GET", "/api/telephony/exotel/corrections/pending"),
        ("POST", f"/api/telephony/exotel/corrections/{sample['corr_id']}/approve"),
        ("POST", f"/api/telephony/exotel/corrections/{sample['corr_id']}/reject"),
        ("POST", "/api/telephony/exotel/corrections/reload"),
    ]
    for hdrs in bad_headers:
        for method, path in target_endpoints:
            resp = client.request(method, path, headers=hdrs)
            assert resp.status_code == 401, f"Expected 401 on {method} {path}, got {resp.status_code}"

    # Logout (revoke session in DB) and confirm immediate 401
    reviewer_hdrs = role_headers["CALL_REVIEWER"]
    assert client.post("/api/admin/auth/logout", headers=reviewer_hdrs).status_code == 200
    for method, path in target_endpoints:
        resp = client.request(method, path, headers=reviewer_hdrs)
        assert resp.status_code == 401, f"Revoked session must get 401 on {method} {path}, got {resp.status_code}"


def test_c03_rbac_enforcement_across_all_six_roles():
    """3, 4, 5, 6. Enforces query_intelligence:read and query_intelligence:write across all 6 roles."""
    orig_cache = dict(getattr(context_engine, "semantic_corrections", {}))
    try:
        sample = _seed_sample_data()
        client = TestClient(app)
        role_headers = _create_role_headers(client)

        read_allowed = {"SUPER_ADMIN", "OPERATIONS_MANAGER", "CALL_REVIEWER", "AUDITOR_READ_ONLY"}
        write_allowed = {"SUPER_ADMIN", "OPERATIONS_MANAGER", "CALL_REVIEWER"}

        read_endpoints = [
            f"/api/telephony/exotel/evaluations",
            f"/api/telephony/exotel/evaluations/{sample['call_id']}",
            "/api/telephony/exotel/corrections",
            "/api/telephony/exotel/corrections/pending",
        ]
        write_endpoints = [
            f"/api/telephony/exotel/corrections/{sample['corr_id']}/approve",
            f"/api/telephony/exotel/corrections/{sample['corr_id']}/reject",
            "/api/telephony/exotel/corrections/reload",
        ]

        # Denied roles must get 403 and NEVER mutate correction state
        for role in ADMIN_ROLES:
            if role not in read_allowed:
                for path in read_endpoints:
                    r = client.get(path, headers=role_headers[role])
                    assert r.status_code == 403, f"{role} expected 403 on GET {path}, got {r.status_code}"
            if role not in write_allowed:
                for path in write_endpoints:
                    r = client.post(path, headers=role_headers[role])
                    assert r.status_code == 403, f"{role} expected 403 on POST {path}, got {r.status_code}"

        # Confirm still pending_approval after denied attempts
        row = call_storage.get_semantic_correction(sample["norm_phrase"])
        assert row is not None and row["status"] == "pending_approval"

        # Authorized read roles get 200 and masked evaluation summary
        for role in read_allowed:
            for path in read_endpoints:
                r = client.get(path, headers=role_headers[role])
                assert r.status_code == 200, f"{role} failed GET {path}: {r.status_code} {r.text}"
            detail = client.get(
                f"/api/telephony/exotel/evaluations/{sample['call_id']}",
                headers=role_headers[role],
            ).json()["evaluation"]
            assert "9822012345" not in str(detail.get("summary", ""))
            assert "9822012345" not in str(detail.get("caller_masked", ""))

        # Authorized write roles succeed for approve, reject, and reload
        for role in write_allowed:
            r_appr = client.post(
                f"/api/telephony/exotel/corrections/{sample['corr_id']}/approve",
                headers=role_headers[role],
            )
            assert r_appr.status_code == 200, f"{role} approve failed: {r_appr.text}"
            assert sample["norm_phrase"] in context_engine.semantic_corrections

            r_reload = client.post("/api/telephony/exotel/corrections/reload", headers=role_headers[role])
            assert r_reload.status_code == 200
            assert "loaded_count" in r_reload.json()

            r_rej = client.post(
                f"/api/telephony/exotel/corrections/{sample['corr_id']}/reject",
                headers=role_headers[role],
            )
            assert r_rej.status_code == 200
            assert call_storage.get_semantic_correction(sample["norm_phrase"])["status"] == "rejected"
    finally:
        if hasattr(context_engine, "semantic_corrections"):
            context_engine.semantic_corrections = orig_cache


def test_c03_audit_events_created_and_secrets_never_logged():
    """7. Sensitive evaluation view, approve, reject, and reload write append-only audit rows cleanly."""
    orig_cache = dict(getattr(context_engine, "semantic_corrections", {}))
    try:
        sample = _seed_sample_data()
        client = TestClient(app)
        role_headers = _create_role_headers(client)
        reviewer_hdrs = role_headers["CALL_REVIEWER"]
        auditor_hdrs = role_headers["AUDITOR_READ_ONLY"]

        assert (
            client.get(
                f"/api/telephony/exotel/evaluations/{sample['call_id']}",
                headers=reviewer_hdrs,
            ).status_code
            == 200
        )
        assert (
            client.post(
                f"/api/telephony/exotel/corrections/{sample['corr_id']}/approve",
                headers=reviewer_hdrs,
            ).status_code
            == 200
        )
        assert (
            client.post(
                "/api/telephony/exotel/corrections/reload",
                headers=reviewer_hdrs,
            ).status_code
            == 200
        )
        assert (
            client.post(
                f"/api/telephony/exotel/corrections/{sample['corr_id']}/reject",
                headers=reviewer_hdrs,
            ).status_code
            == 200
        )

        logs_resp = client.get(
            "/api/admin/audit-logs?resource_type=query_intelligence&limit=50",
            headers=auditor_hdrs,
        )
        assert logs_resp.status_code == 200
        rows = logs_resp.json()["items"]
        actions = {row["action"]: row for row in rows}

        for expected_action in (
            "CALL_EVALUATION_VIEWED",
            "QI_APPROVE",
            "QI_CACHE_RELOADED",
            "QI_REJECT",
        ):
            assert expected_action in actions, f"Missing audit event {expected_action}"
            entry = actions[expected_action]
            assert entry["actor_role"] == "CALL_REVIEWER"
            assert reviewer_hdrs["Authorization"] not in str(entry)
            assert settings.effective_admin_jwt_secret not in str(entry)
    finally:
        if hasattr(context_engine, "semantic_corrections"):
            context_engine.semantic_corrections = orig_cache


def test_c03_audit_logging_failure_fails_loudly_matching_project_policy():
    """8. Audit write errors propagate / return 500 (never silently swallowed) per project policy."""
    orig_cache = dict(getattr(context_engine, "semantic_corrections", {}))
    try:
        sample = _seed_sample_data()
        # Use TestClient with raise_server_exceptions=False to assert HTTP 500 rather than silent 200
        client = TestClient(app, raise_server_exceptions=False)
        role_headers = _create_role_headers(client)
        hdrs = role_headers["OPERATIONS_MANAGER"]

        with patch.object(call_storage, "append_audit_log", side_effect=RuntimeError("Audit disk full")):
            for method, path in (
                ("GET", f"/api/telephony/exotel/evaluations/{sample['call_id']}"),
                ("POST", f"/api/telephony/exotel/corrections/{sample['corr_id']}/approve"),
                ("POST", f"/api/telephony/exotel/corrections/{sample['corr_id']}/reject"),
                ("POST", "/api/telephony/exotel/corrections/reload"),
            ):
                resp = client.request(method, path, headers=hdrs)
                assert resp.status_code == 500, (
                    f"Expected 500 on audit log failure for {method} {path}, got {resp.status_code}"
                )
    finally:
        if hasattr(context_engine, "semantic_corrections"):
            context_engine.semantic_corrections = orig_cache


def test_c03_no_duplicate_routes_or_method_bypass_and_unrelated_routes_intact():
    """9 & 10. No shadowed routes or method bypasses exist; /api/admin/query-intelligence & carrier routes work."""
    sample = _seed_sample_data()
    client = TestClient(app)

    # Verify router registration (walking nested _IncludedRouter/router) has no duplicate/unprotected C-03 routes
    from backend.app.api.voicelink_routes import router as voicelink_router

    protected_prefixes = (
        "/api/telephony/exotel/evaluations",
        "/api/telephony/exotel/corrections",
    )

    def _collect_routes(entries):
        collected = []
        for entry in entries:
            sub_routes = getattr(entry, "routes", None)
            nested_router = getattr(entry, "router", None)
            if sub_routes is not None:
                collected.extend(_collect_routes(sub_routes))
            elif nested_router is not None and hasattr(nested_router, "routes"):
                collected.extend(_collect_routes(nested_router.routes))
            else:
                path = getattr(entry, "path", "")
                if path.startswith(protected_prefixes):
                    collected.append(entry)
        return collected

    vl_matches = _collect_routes(voicelink_router.routes)
    seen = [
        (tuple(sorted(getattr(r, "methods", set()) - {"HEAD", "OPTIONS"})), r.path)
        for r in vl_matches
    ]
    assert len(seen) == len(set(seen)), f"Duplicate C-03 route registrations found: {seen}"
    assert len(seen) == 7
    for r in vl_matches:
        assert getattr(r, "dependant", None) and r.dependant.dependencies, (
            f"Route {r.path} must declare authentication/RBAC dependency"
        )

    # Also verify app OpenAPI paths expose all 7 secured endpoints cleanly
    openapi_paths = {p for p in app.openapi().get("paths", {}) if p.startswith(protected_prefixes)}
    assert len(openapi_paths) == 7

    # Alternate HTTP methods must return 405, never 200
    for method, path in (
        ("POST", "/api/telephony/exotel/evaluations"),
        ("DELETE", f"/api/telephony/exotel/evaluations/{sample['call_id']}"),
        ("PUT", "/api/telephony/exotel/corrections"),
        ("GET", f"/api/telephony/exotel/corrections/{sample['corr_id']}/approve"),
        ("DELETE", f"/api/telephony/exotel/corrections/{sample['corr_id']}/reject"),
        ("GET", "/api/telephony/exotel/corrections/reload"),
    ):
        resp = client.request(method, path)
        assert resp.status_code in (401, 405), f"Unexpected status {resp.status_code} for {method} {path}"

    # Verify unrelated VoiceLink call/recording endpoints remain functional without regression
    calls_resp = client.get("/api/telephony/exotel/calls?limit=5")
    assert calls_resp.status_code == 200

    # Verify unified /api/admin/query-intelligence store workflow still works with legacy data
    role_headers = _create_role_headers(client)
    qi_resp = client.get("/api/admin/query-intelligence", headers=role_headers["CALL_REVIEWER"])
    assert qi_resp.status_code == 200
    assert any(it.get("item_id") == sample["corr_id"] for it in qi_resp.json().get("items", []))
