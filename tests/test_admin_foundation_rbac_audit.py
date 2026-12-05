"""
Milestone M1 Automated Test Suite:
- SQLite WAL Schema & Additive Migrations (8 new tables + 7 existing tables preserved)
- scrypt Password Hashing, HS256 JWT & Session Revocation
- 6-Role RBAC Matrix & AUDITOR_READ_ONLY Strict Mutation Denial
- Append-Only Admin Audit Logs, Filtering & JSON/CSV Export
- PII Masking (preserving 0253-2570000 landline helpline)
- CORS PATCH/Vite Dev Origins, Security Gates & R3 Calling-Agent Non-Regression
"""
import csv
import io
import json
import sqlite3
import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from fastapi import APIRouter, Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.testclient import TestClient
from jose import jwt

from backend.app.core.admin_auth import (
    ADMIN_ROLES,
    ROLE_CATALOG,
    create_access_token,
    ensure_bootstrap_admin,
    hash_password,
    mask_caller_identifier,
    mask_pii_text,
    require_roles,
    sanitize_audit_details,
    verify_password,
)
from backend.app.core.config import settings
from backend.app.core.logging import clear_correlation_id, set_correlation_id
from backend.app.database.call_storage import CallStorageEngine, call_storage
from backend.app.main import app
from backend.app.services.timezone_utils import get_utc_now


def _login(client: TestClient, username: str, password: str):
    return client.post(
        "/api/admin/auth/login",
        json={"username": username, "password": password},
    )


def _auth_header(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


# =============================================================================
# 1. Database WAL, 8 New Tables, Existing Schema & Data Preservation
# =============================================================================

def test_db_wal_schema_and_existing_data_preservation(tmp_path):
    db_file = tmp_path / "migration_test.db"

    # Pre-seed an existing pre-admin database with the 4 core calling-agent tables
    conn = sqlite3.connect(str(db_file))
    conn.execute("PRAGMA journal_mode=WAL;")
    with conn:
        conn.execute("""
            CREATE TABLE call_records (
                record_id TEXT PRIMARY KEY,
                provider_call_id TEXT UNIQUE NOT NULL,
                caller_hash TEXT NOT NULL,
                caller_masked TEXT NOT NULL,
                ist_date TEXT NOT NULL,
                status TEXT NOT NULL,
                connected_at TEXT,
                disconnected_at TEXT,
                deadline_at TEXT,
                duration_seconds REAL DEFAULT 0.0,
                termination_reason TEXT,
                idempotency_key TEXT UNIQUE,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE call_transcripts (
                id TEXT PRIMARY KEY,
                call_id TEXT NOT NULL,
                turn_index INTEGER NOT NULL,
                role TEXT NOT NULL,
                user_text TEXT,
                bot_response TEXT,
                speech_text TEXT,
                language TEXT NOT NULL DEFAULT 'mr-IN',
                intent TEXT,
                latency_ms REAL DEFAULT 0.0,
                created_at TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE call_evaluations (
                evaluation_id TEXT PRIMARY KEY,
                call_id TEXT NOT NULL,
                overall_rating TEXT NOT NULL,
                satisfaction_score INTEGER NOT NULL,
                summary TEXT,
                breakdowns_count INTEGER DEFAULT 0,
                eval_details_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE semantic_corrections_cache (
                correction_id TEXT PRIMARY KEY,
                user_utterance TEXT NOT NULL,
                normalized_utterance TEXT NOT NULL UNIQUE,
                detected_intent TEXT,
                corrected_intent TEXT NOT NULL,
                corrected_slots_json TEXT DEFAULT '{}',
                source_call_id TEXT,
                confidence REAL DEFAULT 1.0,
                hit_count INTEGER DEFAULT 0,
                created_at TEXT NOT NULL,
                last_hit_at TEXT
            )
        """)
        conn.execute(
            "INSERT INTO call_records (record_id, provider_call_id, caller_hash, caller_masked, ist_date, status, created_at, updated_at) "
            "VALUES ('r1', 'call_legacy_1', 'hash1', '+91XXXXXX3210', '2026-11-29', 'completed', '2026-11-29T10:00:00+00:00', '2026-11-29T10:00:00+00:00')"
        )
        conn.execute(
            "INSERT INTO call_transcripts (id, call_id, turn_index, role, user_text, bot_response, created_at) "
            "VALUES ('t1', 'call_legacy_1', 1, 'user', 'CBS te Nashik Road', 'Route 101 available', '2026-11-29T10:00:05+00:00')"
        )
        conn.execute(
            "INSERT INTO call_evaluations (evaluation_id, call_id, overall_rating, satisfaction_score, summary, eval_details_json, created_at) "
            "VALUES ('e1', 'call_legacy_1', 'good', 5, 'Resolved', '{}', '2026-11-29T10:01:00+00:00')"
        )
        conn.execute(
            "INSERT INTO semantic_corrections_cache (correction_id, user_utterance, normalized_utterance, corrected_intent, created_at) "
            "VALUES ('c1', 'bus pass mahiti', 'bus pass mahiti', 'pass_info', '2026-11-29T10:02:00+00:00')"
        )
    conn.close()

    # Initialize CallStorageEngine repeatedly against the pre-existing DB
    engine = CallStorageEngine(db_path=db_file)
    engine._ensure_db_initialized()

    check_conn = engine._get_connection()
    try:
        jm = check_conn.execute("PRAGMA journal_mode;").fetchone()[0]
        fk = check_conn.execute("PRAGMA foreign_keys;").fetchone()[0]
        assert str(jm).lower() == "wal"
        assert int(fk) == 1

        tables = {
            row["name"]
            for row in check_conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        expected_tables = {
            "daily_call_counters",
            "call_records",
            "active_sessions",
            "call_transcripts",
            "call_analytics",
            "call_evaluations",
            "semantic_corrections_cache",
            "admin_users",
            "admin_sessions",
            "complaints",
            "complaint_history",
            "query_intelligence_items",
            "incidents",
            "incident_updates",
            "admin_audit_logs",
        }
        assert expected_tables.issubset(tables)

        # Verify pre-seeded legacy records survive untouched
        assert engine.get_call_record("call_legacy_1")["caller_masked"] == "+91XXXXXX3210"
        assert len(engine.get_call_transcripts("call_legacy_1")) == 1
        assert engine.get_call_evaluation("call_legacy_1")["overall_rating"] == "good"
        assert engine.get_semantic_correction("bus pass mahiti")["corrected_intent"] == "pass_info"
    finally:
        check_conn.close()


def test_prune_old_records_does_not_fail_fk_and_cascade_works(isolated_test_db):
    old_ts = (get_utc_now() - timedelta(days=90)).isoformat()
    conn = call_storage._get_connection()
    try:
        with conn:
            conn.execute(
                "INSERT INTO call_records (record_id, provider_call_id, caller_hash, caller_masked, ist_date, status, created_at, updated_at) "
                "VALUES ('old_rec', 'old_call_90d', 'h_old', '+91XXXXXX9999', '2026-08-01', 'completed', ?, ?)",
                (old_ts, old_ts),
            )
            conn.execute(
                "INSERT INTO complaints (complaint_id, ticket_number, call_id, category, status, title, description, sla_due_at, created_at, updated_at) "
                "VALUES ('cmp_1', 'CL-CMP-0001', 'old_call_90d', 'BUS_DELAY', 'NEW', 'Late bus', 'Delayed 30 mins', ?, ?, ?)",
                (old_ts, old_ts, old_ts),
            )
            conn.execute(
                "INSERT INTO complaint_history (history_id, complaint_id, to_status, action, created_at) "
                "VALUES ('hist_1', 'cmp_1', 'NEW', 'CREATED', ?)",
                (old_ts,),
            )
            conn.execute(
                "INSERT INTO query_intelligence_items (item_id, source_type, call_id, utterance, category, status, created_at, updated_at) "
                "VALUES ('qi_1', 'transcript', 'old_call_90d', 'unknown stop', 'UNRESOLVED', 'PENDING', ?, ?)",
                (old_ts, old_ts),
            )
    finally:
        conn.close()

    call_storage.append_audit_log(
        action="LOGIN_FAILED",
        resource_type="auth",
        method="POST",
        path="/api/admin/auth/login",
        status_code=401,
        actor_user_id=None,
        actor_username="unknown_actor",
    )

    pruned = call_storage.prune_old_records(days=60)
    assert pruned == 1

    # Verify CASCADE delete on complaint_history and admin_sessions
    user = call_storage.create_admin_user(
        username="cascade_user",
        full_name="Cascade User",
        password_hash=hash_password("Pass@12345"),
        role="SYSTEM_OPERATOR",
    )
    call_storage.create_admin_session(
        user_id=user["user_id"],
        token_jti="jti_cascade_1",
        expires_at=(get_utc_now() + timedelta(hours=1)).isoformat(),
        session_id="sid_cascade_1",
    )
    conn = call_storage._get_connection()
    try:
        with conn:
            conn.execute("DELETE FROM complaints WHERE complaint_id = 'cmp_1'")
            conn.execute("DELETE FROM admin_users WHERE user_id = ?", (user["user_id"],))
        assert conn.execute("SELECT COUNT(*) FROM complaint_history WHERE complaint_id = 'cmp_1'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM admin_sessions WHERE session_id = 'sid_cascade_1'").fetchone()[0] == 0
    finally:
        conn.close()


def test_bootstrap_never_overwrites_existing_users(isolated_test_db):
    custom = call_storage.create_admin_user(
        username="custom_root",
        full_name="Existing Admin",
        password_hash=hash_password("CustomSecret#2026"),
        role="SUPER_ADMIN",
        email="custom@citylinc.in",
    )
    seeded = ensure_bootstrap_admin()
    assert seeded is None
    assert call_storage.count_admin_users() == 1
    assert call_storage.get_admin_user_by_username("admin") is None
    assert call_storage.get_admin_user_by_id(custom["user_id"])["username"] == "custom_root"


# =============================================================================
# 2. Password Hashing, JWT Lifecycle & Session Revocation
# =============================================================================

def test_scrypt_password_hashing_and_verification():
    h1 = hash_password("CityLinc@Admin2026!")
    h2 = hash_password("CityLinc@Admin2026!")
    assert h1.startswith("scrypt$16384$8$1$")
    assert h1 != h2  # unique CSPRNG salt
    assert verify_password("CityLinc@Admin2026!", h1) is True
    assert verify_password("WrongPassword!", h1) is False
    assert verify_password("anything", "malformed_hash") is False
    assert verify_password("", h1) is False


def test_auth_login_me_logout_and_session_revocation(isolated_test_db):
    client = TestClient(app)  # Intentionally without context manager to verify lazy bootstrap

    # Unauthenticated /me returns 401
    assert client.get("/api/admin/auth/me").status_code == 401

    # Wrong password returns 401 and writes LOGIN_FAILED audit entry
    bad_resp = _login(client, settings.ADMIN_BOOTSTRAP_USERNAME, "WrongPass!123")
    assert bad_resp.status_code == 401

    # Valid bootstrap login returns JWT + user without password_hash
    login_resp = _login(
        client,
        settings.ADMIN_BOOTSTRAP_USERNAME,
        settings.get_effective_bootstrap_password(),
    )
    assert login_resp.status_code == 200
    body = login_resp.json()
    assert body["token_type"] == "bearer"
    assert body["expires_in"] == settings.ADMIN_TOKEN_EXPIRE_MINUTES * 60
    assert body["user"]["username"] == settings.ADMIN_BOOTSTRAP_USERNAME
    assert body["user"]["role"] == "SUPER_ADMIN"
    assert "password_hash" not in body["user"]

    token = body["access_token"]
    claims = jwt.decode(
        token,
        settings.effective_admin_jwt_secret,
        algorithms=[settings.ADMIN_JWT_ALGORITHM],
    )
    for claim in ("sub", "username", "role", "jti", "sid", "iat", "exp"):
        assert claim in claims

    # /me succeeds with valid bearer token
    me_resp = client.get("/api/admin/auth/me", headers=_auth_header(token))
    assert me_resp.status_code == 200
    assert me_resp.json()["username"] == settings.ADMIN_BOOTSTRAP_USERNAME
    assert "users:write" in me_resp.json()["permissions"]

    # Tampered token rejected
    assert client.get("/api/admin/auth/me", headers=_auth_header(token + "tamper")).status_code == 401

    # Expired token rejected
    expired_claims = dict(claims)
    expired_claims["exp"] = int((get_utc_now() - timedelta(minutes=5)).timestamp())
    expired_tok = jwt.encode(
        expired_claims,
        settings.effective_admin_jwt_secret,
        algorithm=settings.ADMIN_JWT_ALGORITHM,
    )
    assert client.get("/api/admin/auth/me", headers=_auth_header(expired_tok)).status_code == 401

    # Logout revokes session and blocks reuse of the token
    logout_resp = client.post("/api/admin/auth/logout", headers=_auth_header(token))
    assert logout_resp.status_code == 200
    assert logout_resp.json()["status"] == "logged_out"

    reuse_resp = client.get("/api/admin/auth/me", headers=_auth_header(token))
    assert reuse_resp.status_code == 401


def test_user_deactivation_and_role_change_revoke_active_sessions(isolated_test_db):
    client = TestClient(app)
    admin_tok = _login(
        client,
        settings.ADMIN_BOOTSTRAP_USERNAME,
        settings.get_effective_bootstrap_password(),
    ).json()["access_token"]

    create_resp = client.post(
        "/api/admin/users",
        headers=_auth_header(admin_tok),
        json={
            "username": "officer_1",
            "email": "officer1@citylinc.in",
            "full_name": "Complaint Officer One",
            "password": "OfficerPass@2026",
            "role": "COMPLAINT_OFFICER",
        },
    )
    assert create_resp.status_code == 201
    uid = create_resp.json()["user_id"]

    officer_tok = _login(client, "officer_1", "OfficerPass@2026").json()["access_token"]
    assert client.get("/api/admin/auth/me", headers=_auth_header(officer_tok)).status_code == 200

    # Role change revokes active session
    patch_role = client.patch(
        f"/api/admin/users/{uid}",
        headers=_auth_header(admin_tok),
        json={"role": "CALL_REVIEWER"},
    )
    assert patch_role.status_code == 200
    assert client.get("/api/admin/auth/me", headers=_auth_header(officer_tok)).status_code == 401

    # Re-login under new role, then deactivate user -> session revoked & login denied (403)
    reviewer_tok = _login(client, "officer_1", "OfficerPass@2026").json()["access_token"]
    assert client.get("/api/admin/auth/me", headers=_auth_header(reviewer_tok)).status_code == 200

    deactivate_resp = client.patch(
        f"/api/admin/users/{uid}",
        headers=_auth_header(admin_tok),
        json={"is_active": False},
    )
    assert deactivate_resp.status_code == 200
    assert deactivate_resp.json()["is_active"] is False
    assert client.get("/api/admin/auth/me", headers=_auth_header(reviewer_tok)).status_code == 401

    denied_login = _login(client, "officer_1", "OfficerPass@2026")
    assert denied_login.status_code == 403


# =============================================================================
# 3. 6-Role RBAC Matrix & AUDITOR_READ_ONLY Strict Mutation Denial
# =============================================================================

def test_rbac_all_six_roles_matrix_and_auditor_mutation_denial(isolated_test_db):
    client = TestClient(app)
    super_tok = _login(
        client,
        settings.ADMIN_BOOTSTRAP_USERNAME,
        settings.get_effective_bootstrap_password(),
    ).json()["access_token"]

    # Roles catalog lists exact 6 roles
    roles_resp = client.get("/api/admin/users/roles", headers=_auth_header(super_tok))
    assert roles_resp.status_code == 200
    role_names = [r["role"] for r in roles_resp.json()["roles"]]
    assert tuple(role_names) == ADMIN_ROLES
    assert len(role_names) == 6

    # Create one user per remaining role
    role_tokens = {"SUPER_ADMIN": super_tok}
    for role in ADMIN_ROLES:
        if role == "SUPER_ADMIN":
            continue
        uname = f"user_{role.lower()}"
        pwd = f"Pass_{role}_2026!"
        r = client.post(
            "/api/admin/users",
            headers=_auth_header(super_tok),
            json={
                "username": uname,
                "email": f"{uname}@citylinc.in",
                "full_name": f"Test {role}",
                "password": pwd,
                "role": role,
            },
        )
        assert r.status_code == 201
        assert "password_hash" not in r.json()
        role_tokens[role] = _login(client, uname, pwd).json()["access_token"]

    # Duplicate username/email returns 409
    dup_user = client.post(
        "/api/admin/users",
        headers=_auth_header(super_tok),
        json={
            "username": "user_operations_manager",
            "email": "unique_new@citylinc.in",
            "full_name": "Dup",
            "password": "StrongPass@2026",
            "role": "CALL_REVIEWER",
        },
    )
    assert dup_user.status_code == 409

    dup_email = client.post(
        "/api/admin/users",
        headers=_auth_header(super_tok),
        json={
            "username": "brand_new_user",
            "email": "user_operations_manager@citylinc.in",
            "full_name": "Dup Email",
            "password": "StrongPass@2026",
            "role": "CALL_REVIEWER",
        },
    )
    assert dup_email.status_code == 409

    # Guard against self-deactivation and last SUPER_ADMIN removal
    super_me = client.get("/api/admin/auth/me", headers=_auth_header(super_tok)).json()
    assert client.patch(
        f"/api/admin/users/{super_me['user_id']}",
        headers=_auth_header(super_tok),
        json={"is_active": False},
    ).status_code == 400
    assert client.patch(
        f"/api/admin/users/{super_me['user_id']}",
        headers=_auth_header(super_tok),
        json={"role": "OPERATIONS_MANAGER"},
    ).status_code == 400

    # Endpoint RBAC Matrix checks across all 6 roles
    read_users_allowed = {"SUPER_ADMIN", "OPERATIONS_MANAGER", "AUDITOR_READ_ONLY"}
    for role, tok in role_tokens.items():
        expected_get = 200 if role in read_users_allowed else 403
        assert client.get("/api/admin/users", headers=_auth_header(tok)).status_code == expected_get
        assert client.get("/api/admin/audit-logs", headers=_auth_header(tok)).status_code == expected_get
        assert client.get("/api/admin/audit-logs/export?format=json", headers=_auth_header(tok)).status_code == expected_get

        # Only SUPER_ADMIN may create/update users
        expected_write = 201 if role == "SUPER_ADMIN" else 403
        create_attempt = client.post(
            "/api/admin/users",
            headers=_auth_header(tok),
            json={
                "username": f"probe_{role.lower()}",
                "full_name": "Probe",
                "password": "ProbePass@2026",
                "role": "CALL_REVIEWER",
            },
        )
        assert create_attempt.status_code == expected_write

        if role != "SUPER_ADMIN":
            assert client.patch(
                f"/api/admin/users/{super_me['user_id']}",
                headers=_auth_header(tok),
                json={"full_name": "Tampered"},
            ).status_code == 403

    # Verify AUDITOR_READ_ONLY defense-in-depth on require_roles for non-GET methods
    probe_app = FastAPI()
    probe_router = APIRouter(prefix="/probe")

    @probe_router.get("/read")
    async def _probe_read(user=Depends(require_roles("AUDITOR_READ_ONLY", "SUPER_ADMIN"))):
        return {"ok": True, "role": user["role"]}

    @probe_router.post("/mutate")
    async def _probe_mutate(user=Depends(require_roles("AUDITOR_READ_ONLY", "SUPER_ADMIN"))):
        return {"ok": True, "role": user["role"]}

    probe_app.include_router(probe_router)
    probe_client = TestClient(probe_app)
    assert probe_client.get("/probe/read", headers=_auth_header(role_tokens["AUDITOR_READ_ONLY"])).status_code == 200
    assert probe_client.post("/probe/mutate", headers=_auth_header(role_tokens["AUDITOR_READ_ONLY"])).status_code == 403
    assert probe_client.post("/probe/mutate", headers=_auth_header(role_tokens["SUPER_ADMIN"])).status_code == 200

    # AUDITOR_READ_ONLY can still log out cleanly
    assert client.post(
        "/api/admin/auth/logout",
        headers=_auth_header(role_tokens["AUDITOR_READ_ONLY"]),
    ).status_code == 200


# =============================================================================
# 4. Append-Only Audit Logs, Filtering, Export & Zero Mutation Routes
# =============================================================================

def test_audit_logs_append_only_filtering_and_exports(isolated_test_db):
    client = TestClient(app)

    # Assert zero POST/PUT/PATCH/DELETE routes exist under /api/admin/audit-logs*
    for route in app.routes:
        path = getattr(route, "path", "")
        if path.startswith("/api/admin/audit-logs"):
            methods = set(getattr(route, "methods", set()))
            assert methods.isdisjoint({"POST", "PUT", "PATCH", "DELETE"}), (
                f"Audit log route {path} must be strictly read-only, found {methods}"
            )

    # Assert CallStorageEngine has no update/delete methods for audit logs
    audit_mutators = [
        m for m in dir(call_storage)
        if "audit" in m.lower() and any(w in m.lower() for w in ("update", "delete", "remove", "purge", "clear"))
    ]
    assert audit_mutators == []

    set_correlation_id("corr-m1-audit-test")
    try:
        tok = _login(
            client,
            settings.ADMIN_BOOTSTRAP_USERNAME,
            settings.get_effective_bootstrap_password(),
        ).json()["access_token"]

        client.post(
            "/api/admin/users",
            headers=_auth_header(tok),
            json={
                "username": "audit_target",
                "full_name": "Audit Target",
                "password": "TargetSecret@2026",
                "role": "COMPLAINT_OFFICER",
            },
        )
    finally:
        clear_correlation_id()

    # Query with filters
    logs_resp = client.get(
        "/api/admin/audit-logs?action=USER_CREATED&resource_type=admin_user&actor=admin",
        headers=_auth_header(tok),
    )
    assert logs_resp.status_code == 200
    logs_data = logs_resp.json()
    assert logs_data["total"] >= 1
    created_entry = logs_data["items"][0]
    assert created_entry["action"] == "USER_CREATED"
    assert created_entry["correlation_id"] == "corr-m1-audit-test"
    assert "TargetSecret@2026" not in created_entry["details_json"]

    # Date filter (today UTC)
    today_utc = get_utc_now().date().isoformat()
    date_resp = client.get(
        f"/api/admin/audit-logs?date_from={today_utc}&date_to={today_utc}",
        headers=_auth_header(tok),
    )
    assert date_resp.status_code == 200
    assert date_resp.json()["total"] >= 2

    # Export JSON
    exp_json = client.get(
        "/api/admin/audit-logs/export?format=json&action=USER_CREATED",
        headers=_auth_header(tok),
    )
    assert exp_json.status_code == 200
    assert "attachment" in exp_json.headers.get("content-disposition", "")
    parsed_json = exp_json.json()
    assert parsed_json["total"] >= 1

    # Export CSV
    exp_csv = client.get(
        "/api/admin/audit-logs/export?format=csv",
        headers=_auth_header(tok),
    )
    assert exp_csv.status_code == 200
    assert "text/csv" in exp_csv.headers.get("content-type", "")
    assert "attachment" in exp_csv.headers.get("content-disposition", "")
    reader = list(csv.DictReader(io.StringIO(exp_csv.text)))
    assert len(reader) >= 2
    assert "audit_id" in reader[0]
    assert "action" in reader[0]


# =============================================================================
# 5. PII Masking & Helpline Landline Preservation
# =============================================================================

def test_pii_masking_and_helpline_preservation():
    assert mask_caller_identifier("+919876543210") == "+91XXXXXX3210"
    assert mask_caller_identifier("9876543210") == "+91XXXXXX3210"
    assert mask_caller_identifier("09876543210") == "+91XXXXXX3210"
    assert mask_caller_identifier(None) == "<anonymous>"
    assert mask_caller_identifier("web_caller") == "web_caller"
    assert mask_caller_identifier("+91XXXXXX3210") == "+91XXXXXX3210"

    # Scrub mobile numbers (contiguous, spaced, hyphenated), emails, and tokens,
    # while keeping CityLinc PBX helpline 0253-2570000 completely intact
    raw_text = (
        "Caller +91 98765 43210 or 98765-43210 emailed citizen.nashik@example.com "
        "with Bearer abcdef1234567890xyz; helpline is 0253-2570000."
    )
    scrubbed = mask_pii_text(raw_text)
    assert "9876543210" not in scrubbed
    assert "98765 43210" not in scrubbed
    assert "98765-43210" not in scrubbed
    assert "citizen.nashik@example.com" not in scrubbed
    assert "abcdef1234567890xyz" not in scrubbed
    assert "***REDACTED_SECRET***" in scrubbed
    assert "0253-2570000" in scrubbed

    sanitized = sanitize_audit_details({
        "password": "MySecretPassword",
        "token": "eyJhbGciOiJIUzI1NiJ9.payload.sig",
        "nested": {"note": "Call from 9822112233", "api_key": "sk_live_123456789012"},
    })
    assert sanitized["password"] == "***REDACTED***"
    assert sanitized["token"] == "***REDACTED***"
    assert sanitized["nested"]["api_key"] == "***REDACTED***"
    assert "9822112233" not in sanitized["nested"]["note"]


# =============================================================================
# 6. CORS, Security Gates & R3 Calling-Agent Non-Regression
# =============================================================================

def test_cors_security_gates_and_calling_agent_non_regression(isolated_test_db):
    cors_mw = [m for m in app.user_middleware if m.cls is CORSMiddleware]
    assert len(cors_mw) == 1
    opts = cors_mw[0].kwargs
    assert "PATCH" in opts["allow_methods"]
    assert "http://localhost:5173" in opts["allow_origins"]
    assert "http://127.0.0.1:5173" in opts["allow_origins"]

    # Production/staging secret & bootstrap password fail-closed gates
    with patch.object(settings, "ENVIRONMENT", "production"), \
         patch.object(settings, "ADMIN_JWT_SECRET", ""):
        assert settings.is_insecure_admin_jwt_secret is True
        with pytest.raises(ValueError):
            _ = settings.effective_admin_jwt_secret
        assert settings.get_effective_bootstrap_password() is None

    with patch.object(settings, "ENVIRONMENT", "staging"), \
         patch.object(settings, "ADMIN_JWT_SECRET", "change_me_insecure_123"):
        assert settings.is_insecure_admin_jwt_secret is True
        assert settings.get_effective_bootstrap_password() is None

    # R3 governance invariants untouched
    assert settings.PILOT_MODE_ENABLED is False
    assert settings.PILOT_DID == "02532990001"

    # Existing calling-agent & health routes unaffected
    client = TestClient(app)
    assert client.get("/").status_code == 200
    assert client.get("/health").status_code == 200
    assert client.get("/health/live").status_code == 200
    assert client.get("/health/ready").status_code == 200
    deps = client.get("/health/dependencies")
    assert deps.status_code == 200
    assert "password" not in deps.text.lower()
    assert "secret" not in deps.text.lower()

    assert client.get("/api/status").status_code == 200
    incoming = client.post(
        "/api/telephony/exotel/incoming",
        json={"From": "+919876543210", "CallSid": f"m1_nonreg_{uuid.uuid4().hex[:8]}"},
    )
    assert incoming.status_code == 200
    assert incoming.json()["action"] == "connect"
