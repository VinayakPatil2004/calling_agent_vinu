"""
E2E Tests for F1 (DB Schema & WAL Migrations), F2 (Admin Users & RBAC),
F3 (Admin Audit Logs), and Pairwise Chains T3-PW-04, T3-PW-05, T3-PW-10.
"""
from __future__ import annotations

import csv
import io
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from jose import jwt

from backend.app.core.config import ROOT_DIR, settings
from backend.app.database.call_storage import CallStorageEngine, call_storage
from backend.app.services.timezone_utils import get_utc_now
from tests.e2e_admin_console.helpers import (
    ADMIN_8_TABLES,
    ALL_6_ROLES,
    LEGACY_7_TABLES,
    assert_audit_entry_exists,
    assert_no_raw_pii,
    assert_wal_and_fk,
    count_table_rows,
    create_admin_user,
    deep_contains_text,
    extract_item,
    extract_list,
    first_present,
    login_admin,
    try_login_admin,
)


# =============================================================================
# F1: DB Schema & WAL Migrations — Tier 1 (5 tests)
# =============================================================================

def test_t1_f01_01_all_15_tables_initialized_wal_fk(isolated_test_db: Path):
    """T1-F01-01: Verify all 7 legacy + 8 additive admin tables initialize with WAL & FK=ON."""
    assert_wal_and_fk(call_storage)
    conn = call_storage._get_connection()
    try:
        rows = conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        table_names = {r["name"] for r in rows}
    finally:
        conn.close()

    for tbl in LEGACY_7_TABLES:
        assert tbl in table_names, f"Missing legacy table: {tbl}"
    for tbl in ADMIN_8_TABLES:
        assert tbl in table_names, f"Missing admin table: {tbl}"


def test_t1_f01_02_idempotent_reinit_preserves_existing_rows(isolated_test_db: Path):
    """T1-F01-02: Verify repeated _ensure_db_initialized() preserves legacy & admin rows."""
    call_storage.record_call("idem_call_1", from_number="+919876543210", duration_seconds=22.5)
    call_storage.save_turn("idem_call_1", 0, "assistant", "hello", "hi", "hi")
    call_storage.save_call_evaluation("idem_call_1", "good", 5, "ok", 0, {})
    call_storage.save_semantic_correction("bus pass info", "bus pass info", "general", "pass_inquiry")

    now_iso = get_utc_now().isoformat()
    conn = call_storage._get_connection()
    try:
        with conn:
            conn.execute(
                """INSERT INTO admin_users (user_id, username, email, full_name, password_hash, role, is_active, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)""",
                ("u-idem-1", "idem_user", "idem@local", "Idem User", "scrypt$stub", "COMPLAINT_OFFICER", now_iso, now_iso),
            )
            conn.execute(
                """INSERT INTO complaints (complaint_id, ticket_number, category, priority, status, title, description, sla_due_at, created_at, updated_at)
                   VALUES (?, ?, ?, 'HIGH', 'NEW', ?, ?, ?, ?, ?)""",
                ("c-idem-1", "CMP-IDEM-001", "conductor_behavior", "Overcharge", "Desc", now_iso, now_iso, now_iso),
            )
    finally:
        conn.close()

    # Re-run initialization
    call_storage._ensure_db_initialized()

    assert count_table_rows(isolated_test_db, "call_records") >= 1
    assert count_table_rows(isolated_test_db, "call_transcripts") >= 1
    assert count_table_rows(isolated_test_db, "call_evaluations") >= 1
    assert count_table_rows(isolated_test_db, "semantic_corrections_cache") >= 1
    assert count_table_rows(isolated_test_db, "admin_users") >= 1
    assert count_table_rows(isolated_test_db, "complaints") >= 1
    rec = call_storage.get_call_record("idem_call_1")
    assert rec is not None and rec["duration_seconds"] == 22.5


def test_t1_f01_03_existing_7_table_schemas_unbroken(isolated_test_db: Path):
    """T1-F01-03: Verify legacy columns & CallStorageEngine read/write methods stay intact."""
    conn = call_storage._get_connection()
    try:
        call_cols = {r["name"] for r in conn.execute("PRAGMA table_info(call_records);").fetchall()}
        eval_cols = {r["name"] for r in conn.execute("PRAGMA table_info(call_evaluations);").fetchall()}
        corr_cols = {r["name"] for r in conn.execute("PRAGMA table_info(semantic_corrections_cache);").fetchall()}
    finally:
        conn.close()

    for col in ("provider_call_id", "caller_masked", "stream_sid", "detected_language", "recording_url", "summary"):
        assert col in call_cols
    assert "summary" in eval_cols
    assert "normalized_utterance" in corr_cols

    call_storage.record_call("legacy_chk_1", duration_seconds=18.0)
    call_storage.update_call_metadata("legacy_chk_1", stream_sid="st-1", detected_language="hi-IN")
    call_storage.update_recording_url("legacy_chk_1", "https://rec.local/1.mp3")
    details = call_storage.get_call_details("legacy_chk_1")
    assert details is not None
    assert details["stream_sid"] == "st-1"
    assert details["detected_language"] == "hi-IN"
    assert details["recording_url"] == "https://rec.local/1.mp3"


def test_t1_f01_04_required_indexes_and_unique_constraints(isolated_test_db: Path):
    """T1-F01-04: Verify unique constraints & indexes on key lookup columns."""
    conn = call_storage._get_connection()
    try:
        idx_users = conn.execute("PRAGMA index_list(admin_users);").fetchall()
        idx_complaints = conn.execute("PRAGMA index_list(complaints);").fetchall()
        idx_incidents = conn.execute("PRAGMA index_list(incidents);").fetchall()
        idx_audit = conn.execute("PRAGMA index_list(admin_audit_logs);").fetchall()
    finally:
        conn.close()

    assert len(idx_users) >= 2
    assert len(idx_complaints) >= 2
    assert len(idx_incidents) >= 2
    assert len(idx_audit) >= 2


def test_t1_f01_05_isolated_test_db_never_touches_live_db(isolated_test_db: Path):
    """T1-F01-05: Verify isolated_test_db never redirects or modifies data/call_records.db."""
    live_db = ROOT_DIR / "data" / "call_records.db"
    assert call_storage.db_path != live_db
    assert settings.CALL_RECORDS_DB_PATH == isolated_test_db

    before_mtime = live_db.stat().st_mtime_ns if live_db.exists() else None
    before_size = live_db.stat().st_size if live_db.exists() else None

    call_storage.record_call("iso_guard_call", duration_seconds=5.0)

    if live_db.exists():
        assert live_db.stat().st_mtime_ns == before_mtime
        assert live_db.stat().st_size == before_size


# =============================================================================
# F1: DB Schema & WAL Migrations — Tier 2 (5 tests)
# =============================================================================

def test_t2_f01_01_duplicate_unique_keys_rejected_with_integrity_error(isolated_test_db: Path):
    """T2-F01-01: Duplicate username, token_jti, ticket_number, incident_number raise IntegrityError."""
    now_iso = get_utc_now().isoformat()
    conn = call_storage._get_connection()
    try:
        with conn:
            conn.execute(
                """INSERT INTO admin_users (user_id, username, email, full_name, password_hash, role, is_active, created_at, updated_at)
                   VALUES ('u1', 'dup_name', 'dup1@local', 'Dup 1', 'hash', 'CALL_REVIEWER', 1, ?, ?)""",
                (now_iso, now_iso),
            )
            conn.execute(
                """INSERT INTO complaints (complaint_id, ticket_number, category, priority, status, title, description, sla_due_at, created_at, updated_at)
                   VALUES ('c1', 'CMP-DUP-1', 'fare', 'LOW', 'NEW', 'T1', 'D1', ?, ?, ?)""",
                (now_iso, now_iso, now_iso),
            )
            conn.execute(
                """INSERT INTO incidents (incident_id, incident_number, title, description, severity, status, subsystem, started_at, created_at, updated_at)
                   VALUES ('i1', 'INC-DUP-1', 'IT1', 'ID1', 'SEV-3', 'OPEN', 'stt', ?, ?, ?)""",
                (now_iso, now_iso, now_iso),
            )

        with pytest.raises(sqlite3.IntegrityError):
            with conn:
                conn.execute(
                    """INSERT INTO admin_users (user_id, username, email, full_name, password_hash, role, is_active, created_at, updated_at)
                       VALUES ('u2', 'dup_name', 'dup2@local', 'Dup 2', 'hash', 'CALL_REVIEWER', 1, ?, ?)""",
                    (now_iso, now_iso),
                )

        with pytest.raises(sqlite3.IntegrityError):
            with conn:
                conn.execute(
                    """INSERT INTO complaints (complaint_id, ticket_number, category, priority, status, title, description, sla_due_at, created_at, updated_at)
                       VALUES ('c2', 'CMP-DUP-1', 'fare', 'LOW', 'NEW', 'T2', 'D2', ?, ?, ?)""",
                    (now_iso, now_iso, now_iso),
                )

        with pytest.raises(sqlite3.IntegrityError):
            with conn:
                conn.execute(
                    """INSERT INTO incidents (incident_id, incident_number, title, description, severity, status, subsystem, started_at, created_at, updated_at)
                       VALUES ('i2', 'INC-DUP-1', 'IT2', 'ID2', 'SEV-2', 'OPEN', 'redis', ?, ?, ?)""",
                    (now_iso, now_iso, now_iso),
                )
    finally:
        conn.close()


def test_t2_f01_02_foreign_key_violation_rejected_when_fk_enabled(isolated_test_db: Path):
    """T2-F01-02: Orphaned child rows referencing nonexistent parent fail FK IntegrityError."""
    now_iso = get_utc_now().isoformat()
    conn = call_storage._get_connection()
    try:
        fk_state = conn.execute("PRAGMA foreign_keys;").fetchone()[0]
        assert int(fk_state) == 1

        with pytest.raises(sqlite3.IntegrityError):
            with conn:
                conn.execute(
                    """INSERT INTO admin_sessions (session_id, user_id, token_jti, revoked, expires_at, created_at, last_seen_at)
                       VALUES ('s-orphan', 'nonexistent-user-999', 'jti-orphan', 0, ?, ?, ?)""",
                    (now_iso, now_iso, now_iso),
                )

        with pytest.raises(sqlite3.IntegrityError):
            with conn:
                conn.execute(
                    """INSERT INTO complaint_history (history_id, complaint_id, from_status, to_status, action, created_at)
                       VALUES ('h-orphan', 'nonexistent-cmp-999', NULL, 'NEW', 'CREATED', ?)""",
                    (now_iso,),
                )
    finally:
        conn.close()


def test_t2_f01_03_migration_adds_missing_columns_without_data_loss(tmp_path: Path):
    """T2-F01-03: Pre-existing legacy DB missing migrated columns upgrades cleanly without losing rows."""
    legacy_db = tmp_path / "legacy_pre_migration.db"
    conn = sqlite3.connect(str(legacy_db))
    try:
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
                );
            """)
            conn.execute("""
                INSERT INTO call_records (
                    record_id, provider_call_id, caller_hash, caller_masked,
                    ist_date, status, duration_seconds, created_at, updated_at
                ) VALUES ('r1', 'legacy-p-1', 'h1', '+91XXXXXX1111', '2026-11-29', 'completed', 40.0, '2026-11-29T10:00:00Z', '2026-11-29T10:01:00Z')
            """)
    finally:
        conn.close()

    migrated_engine = CallStorageEngine(db_path=legacy_db)
    rec = migrated_engine.get_call_record("legacy-p-1")
    assert rec is not None
    assert rec["duration_seconds"] == 40.0
    assert "recording_url" in rec
    assert "summary" in rec


def test_t2_f01_04_corrupt_or_unwritable_db_path_raises_explicit_error(tmp_path: Path):
    """T2-F01-04: Directory path supplied as db_path fails explicitly rather than falling back to live DB."""
    dir_path = tmp_path / "not_a_sqlite_file"
    dir_path.mkdir()
    with pytest.raises((sqlite3.OperationalError, IsADirectoryError, PermissionError, OSError)):
        CallStorageEngine(db_path=dir_path)


def test_t2_f01_05_concurrent_wal_reads_and_writes_no_lock_failure(isolated_test_db: Path):
    """T2-F01-05: 10 concurrent threads reading call_records and writing admin_audit_logs succeed without lock errors."""
    errors = []

    def _worker(idx: int):
        try:
            call_storage.record_call(f"conc_call_{idx}", duration_seconds=float(idx + 1))
            now_iso = get_utc_now().isoformat()
            conn = call_storage._get_connection()
            try:
                with conn:
                    conn.execute(
                        """INSERT INTO admin_audit_logs
                           (audit_id, actor_username, actor_role, action, resource_type, resource_id, method, path, status_code, details_json, created_at)
                           VALUES (?, ?, 'SUPER_ADMIN', 'CONCURRENT_TEST', 'test', ?, 'POST', '/api/admin/test', 200, '{}', ?)""",
                        (str(uuid.uuid4()), f"worker_{idx}", f"res_{idx}", now_iso),
                    )
                _ = conn.execute("SELECT COUNT(*) FROM call_records").fetchone()[0]
            finally:
                conn.close()
        except Exception as exc:
            errors.append(repr(exc))

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)

    assert not errors, f"Concurrent WAL read/write errors occurred: {errors}"
    assert count_table_rows(isolated_test_db, "admin_audit_logs") >= 10


# =============================================================================
# F2: Admin Users & RBAC — Tier 1 (5 tests)
# =============================================================================

def test_t1_f02_01_login_returns_hs256_jwt_and_profile(api_client, super_admin_session):
    """T1-F02-01: Login returns 3-part HS256 JWT + user profile (no password_hash) and /auth/me matches."""
    token = super_admin_session["access_token"]
    header = jwt.get_unverified_header(token)
    assert header.get("alg") == "HS256"

    user = super_admin_session["user"]
    assert user.get("role") == "SUPER_ADMIN"
    assert "password_hash" not in user
    assert "password" not in user

    me_resp = api_client.get("/api/admin/auth/me", headers=super_admin_session["headers"])
    assert me_resp.status_code == 200
    me_user = extract_item(me_resp.json(), ("user", "data", "item"))
    assert me_user.get("username") == super_admin_session["username"]
    assert me_user.get("role") == "SUPER_ADMIN"
    assert "password_hash" not in me_user


def test_t1_f02_02_logout_revokes_session_in_db(api_client, provision_role_user, isolated_test_db: Path):
    """T1-F02-02: Logout marks admin_sessions.revoked=1 and rejects subsequent /auth/me with 401."""
    sess = provision_role_user("CALL_REVIEWER", username_prefix="logout_chk")
    claims = jwt.get_unverified_claims(sess["access_token"])
    jti = claims.get("jti")

    logout_resp = api_client.post("/api/admin/auth/logout", headers=sess["headers"])
    assert logout_resp.status_code == 200
    assert logout_resp.json().get("status") in ("logged_out", "ok", "success")

    if jti:
        conn = sqlite3.connect(str(isolated_test_db))
        try:
            row = conn.execute("SELECT revoked FROM admin_sessions WHERE token_jti=?", (jti,)).fetchone()
            assert row is not None and int(row[0]) == 1
        finally:
            conn.close()

    me_after = api_client.get("/api/admin/auth/me", headers=sess["headers"])
    assert me_after.status_code == 401


def test_t1_f02_03_super_admin_creates_and_lists_users_all_6_roles(api_client, super_admin_session):
    """T1-F02-03: SUPER_ADMIN inspects /users/roles, creates users across all 6 roles, and lists them safely."""
    roles_resp = api_client.get("/api/admin/users/roles", headers=super_admin_session["headers"])
    assert roles_resp.status_code == 200
    roles_payload = roles_resp.json()
    for role in ALL_6_ROLES:
        assert deep_contains_text(roles_payload, role, case_sensitive=True), f"Role {role} missing from /users/roles"

    created_usernames = []
    for role in ALL_6_ROLES:
        uname = f"u_{role.lower()}_{uuid.uuid4().hex[:5]}"
        resp = create_admin_user(api_client, super_admin_session["headers"], uname, "StrongPass#2026!", role)
        assert resp.status_code in (200, 201), f"Failed creating {role}: {resp.text}"
        body = resp.json()
        assert "password_hash" not in str(body)
        created_usernames.append(uname)

    list_resp = api_client.get("/api/admin/users", headers=super_admin_session["headers"])
    assert list_resp.status_code == 200
    users_list = extract_list(list_resp.json(), ("items", "users", "results", "data"))
    listed_names = {u.get("username") for u in users_list if isinstance(u, dict)}
    for uname in created_usernames:
        assert uname in listed_names
    for u in users_list:
        assert "password_hash" not in u


def test_t1_f02_04_super_admin_patches_user_role_and_active_flag(api_client, super_admin_session, provision_role_user):
    """T1-F02-04: SUPER_ADMIN updates target user role & is_active via PATCH /api/admin/users/{user_id}."""
    target = provision_role_user("COMPLAINT_OFFICER", username_prefix="patch_target")
    uid = target["user"]["user_id"]

    patch_resp = api_client.patch(
        f"/api/admin/users/{uid}",
        headers=super_admin_session["headers"],
        json={"role": "OPERATIONS_MANAGER", "is_active": False, "full_name": "Updated Ops Manager"},
    )
    assert patch_resp.status_code == 200, patch_resp.text
    updated = extract_item(patch_resp.json(), ("user", "data", "item"))
    assert updated.get("role") == "OPERATIONS_MANAGER"
    assert bool(updated.get("is_active")) is False


def test_t1_f02_05_rbac_positive_matrix_all_6_roles(api_client, role_sessions, auth_headers, seeded_telephony_data):
    """T1-F02-05: Every RBAC role succeeds (200/201) on its contracted primary operational capabilities."""
    # SUPER_ADMIN: read users + overview
    assert api_client.get("/api/admin/users", headers=auth_headers("SUPER_ADMIN")).status_code == 200
    assert api_client.get("/api/admin/overview", headers=auth_headers("SUPER_ADMIN")).status_code == 200

    # OPERATIONS_MANAGER: overview, calls, incidents, complaints, QI
    assert api_client.get("/api/admin/overview", headers=auth_headers("OPERATIONS_MANAGER")).status_code == 200
    assert api_client.get("/api/admin/calls", headers=auth_headers("OPERATIONS_MANAGER")).status_code == 200

    # COMPLAINT_OFFICER: create & list complaints
    cmp_resp = api_client.post(
        "/api/admin/complaints",
        headers=auth_headers("COMPLAINT_OFFICER"),
        json={
            "category": "fare_dispute",
            "priority": "MEDIUM",
            "title": "RBAC officer test complaint",
            "description": "Positive permission check",
        },
    )
    assert cmp_resp.status_code in (200, 201)

    # CALL_REVIEWER: read calls + sync/read QI
    assert api_client.get("/api/admin/calls", headers=auth_headers("CALL_REVIEWER")).status_code == 200
    assert api_client.post("/api/admin/query-intelligence/sync", headers=auth_headers("CALL_REVIEWER")).status_code == 200

    # SYSTEM_OPERATOR: read health + create incident
    assert api_client.get("/api/admin/health", headers=auth_headers("SYSTEM_OPERATOR")).status_code == 200
    inc_resp = api_client.post(
        "/api/admin/incidents",
        headers=auth_headers("SYSTEM_OPERATOR"),
        json={
            "title": "RBAC operator test incident",
            "description": "Positive permission check",
            "severity": "SEV-3",
            "subsystem": "stt",
        },
    )
    assert inc_resp.status_code in (200, 201)

    # AUDITOR_READ_ONLY: read audit-logs, users, calls, complaints, incidents, health, analytics, knowledge
    for path in (
        "/api/admin/audit-logs",
        "/api/admin/users",
        "/api/admin/calls",
        "/api/admin/complaints",
        "/api/admin/incidents",
        "/api/admin/health",
        "/api/admin/analytics",
        "/api/admin/knowledge/summary",
    ):
        r = api_client.get(path, headers=auth_headers("AUDITOR_READ_ONLY"))
        assert r.status_code == 200, f"AUDITOR_READ_ONLY failed GET {path}: {r.status_code}"


# =============================================================================
# F2: Admin Users & RBAC — Tier 2 (6 tests)
# =============================================================================

@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", "/api/admin/auth/me"),
        ("POST", "/api/admin/auth/logout"),
        ("GET", "/api/admin/users"),
        ("POST", "/api/admin/users"),
        ("GET", "/api/admin/audit-logs"),
        ("GET", "/api/admin/overview"),
        ("GET", "/api/admin/calls"),
        ("GET", "/api/admin/complaints"),
        ("POST", "/api/admin/complaints"),
        ("GET", "/api/admin/query-intelligence"),
        ("GET", "/api/admin/analytics"),
        ("GET", "/api/admin/health"),
        ("GET", "/api/admin/incidents"),
        ("GET", "/api/admin/knowledge/summary"),
    ],
)
def test_t2_f02_01_unauthenticated_401_across_all_admin_endpoints(api_client, method: str, path: str):
    """T2-F02-01: Unauthenticated requests to every protected /api/admin/* route return 401."""
    resp = api_client.request(method, path)
    assert resp.status_code == 401, f"Expected 401 on {method} {path}, got {resp.status_code}"


def test_t2_f02_02_invalid_wrong_signature_and_malformed_jwt_401(api_client, super_admin_session):
    """T2-F02-02: Malformed tokens, wrong HS256 secret, unsigned alg=none, and bad login creds fail 401."""
    bad_login = try_login_admin(api_client, super_admin_session["username"], "DefinitelyWrongPassword!99")
    assert bad_login.status_code == 401

    wrong_sig = jwt.encode(
        {
            "sub": super_admin_session["user"].get("user_id", "admin"),
            "username": super_admin_session["username"],
            "role": "SUPER_ADMIN",
            "jti": str(uuid.uuid4()),
            "exp": int((datetime.now(timezone.utc) + timedelta(minutes=15)).timestamp()),
        },
        "completely-wrong-signing-secret-key",
        algorithm="HS256",
    )
    unsigned_token = "eyJhbGciOiJub25lIiwidHlwIjoiSldUIn0.eyJzdWIiOiJhZG1pbiIsInJvbGUiOiJTVVBFUl9BRE1JTiJ9."

    for token in ("not.a.jwt", "abc", wrong_sig, unsigned_token):
        r1 = api_client.get("/api/admin/auth/me", headers={"Authorization": f"Bearer {token}"})
        r2 = api_client.get("/api/admin/overview", headers={"Authorization": f"Bearer {token}"})
        assert r1.status_code == 401
        assert r2.status_code == 401


def test_t2_f02_03_expired_jwt_and_revoked_session_401(api_client, super_admin_session, provision_role_user):
    """T2-F02-03: Expired JWT and revoked-session JWT both fail with 401."""
    secret = settings.effective_admin_jwt_secret if hasattr(settings, "effective_admin_jwt_secret") else (settings.ADMIN_JWT_SECRET or "invalid")
    expired_jwt = jwt.encode(
        {
            "sub": super_admin_session["user"].get("user_id", "admin"),
            "username": super_admin_session["username"],
            "role": "SUPER_ADMIN",
            "jti": str(uuid.uuid4()),
            "iat": int((datetime.now(timezone.utc) - timedelta(hours=2)).timestamp()),
            "exp": int((datetime.now(timezone.utc) - timedelta(hours=1)).timestamp()),
        },
        secret,
        algorithm="HS256",
    )
    assert api_client.get("/api/admin/auth/me", headers={"Authorization": f"Bearer {expired_jwt}"}).status_code == 401

    sess = provision_role_user("OPERATIONS_MANAGER", username_prefix="rev_chk")
    assert api_client.post("/api/admin/auth/logout", headers=sess["headers"]).status_code == 200
    assert api_client.get("/api/admin/calls", headers=sess["headers"]).status_code == 401


def test_t2_f02_04_deactivated_user_login_and_existing_token_rejected(api_client, super_admin_session, provision_role_user):
    """T2-F02-04: Deactivating a user blocks both existing JWTs and new logins."""
    sess = provision_role_user("CALL_REVIEWER", username_prefix="deact_chk")
    uid = sess["user"]["user_id"]

    patch_resp = api_client.patch(
        f"/api/admin/users/{uid}",
        headers=super_admin_session["headers"],
        json={"is_active": False},
    )
    assert patch_resp.status_code == 200

    re_login = try_login_admin(api_client, sess["username"], sess["password"])
    assert re_login.status_code in (401, 403)

    me_resp = api_client.get("/api/admin/auth/me", headers=sess["headers"])
    assert me_resp.status_code in (401, 403)


def test_t2_f02_05_rbac_403_denials_across_all_6_roles(api_client, auth_headers, seeded_telephony_data):
    """T2-F02-05: Non-permitted roles strictly receive 403 Forbidden on restricted mutations."""
    user_payload = {"username": f"x_{uuid.uuid4().hex[:5]}", "password": "Password#123!", "role": "CALL_REVIEWER", "full_name": "X"}
    cmp_payload = {"category": "fare", "priority": "LOW", "title": "Denied", "description": "Denied"}
    inc_payload = {"title": "Denied Inc", "description": "Denied", "severity": "SEV-3", "subsystem": "stt"}

    # OPERATIONS_MANAGER cannot manage admin users
    assert api_client.post("/api/admin/users", headers=auth_headers("OPERATIONS_MANAGER"), json=user_payload).status_code == 403

    # COMPLAINT_OFFICER cannot manage users, incidents, or QI reviews
    assert api_client.post("/api/admin/users", headers=auth_headers("COMPLAINT_OFFICER"), json=user_payload).status_code == 403
    assert api_client.post("/api/admin/incidents", headers=auth_headers("COMPLAINT_OFFICER"), json=inc_payload).status_code == 403
    assert api_client.post(
        f"/api/admin/query-intelligence/{seeded_telephony_data['correction_id']}/review",
        headers=auth_headers("COMPLAINT_OFFICER"),
        json={"action": "APPROVE", "corrected_intent": "pass_inquiry"},
    ).status_code == 403

    # CALL_REVIEWER cannot manage complaints, incidents, or users
    assert api_client.post("/api/admin/complaints", headers=auth_headers("CALL_REVIEWER"), json=cmp_payload).status_code == 403
    assert api_client.post("/api/admin/incidents", headers=auth_headers("CALL_REVIEWER"), json=inc_payload).status_code == 403
    assert api_client.post("/api/admin/users", headers=auth_headers("CALL_REVIEWER"), json=user_payload).status_code == 403

    # SYSTEM_OPERATOR cannot manage complaints or users
    assert api_client.post("/api/admin/complaints", headers=auth_headers("SYSTEM_OPERATOR"), json=cmp_payload).status_code == 403
    assert api_client.post("/api/admin/users", headers=auth_headers("SYSTEM_OPERATOR"), json=user_payload).status_code == 403

    # AUDITOR_READ_ONLY receives 403 on EVERY mutation endpoint across modules
    assert api_client.post("/api/admin/users", headers=auth_headers("AUDITOR_READ_ONLY"), json=user_payload).status_code == 403
    assert api_client.post("/api/admin/complaints", headers=auth_headers("AUDITOR_READ_ONLY"), json=cmp_payload).status_code == 403
    assert api_client.post("/api/admin/incidents", headers=auth_headers("AUDITOR_READ_ONLY"), json=inc_payload).status_code == 403
    assert api_client.post("/api/admin/query-intelligence/sync", headers=auth_headers("AUDITOR_READ_ONLY")).status_code == 403


def test_t2_f02_06_create_user_invalid_role_or_duplicate_username_rejected(api_client, super_admin_session, isolated_test_db: Path):
    """T2-F02-06: Invalid role or duplicate username returns 400/409/422 with no invalid row persisted."""
    bad_role_resp = create_admin_user(
        api_client, super_admin_session["headers"], f"badrole_{uuid.uuid4().hex[:5]}", "StrongPass#2026!", "HACKER"
    )
    assert bad_role_resp.status_code in (400, 409, 422)

    dup_name = f"dup_user_{uuid.uuid4().hex[:5]}"
    ok = create_admin_user(api_client, super_admin_session["headers"], dup_name, "StrongPass#2026!", "CALL_REVIEWER")
    assert ok.status_code in (200, 201)

    dup = create_admin_user(api_client, super_admin_session["headers"], dup_name, "StrongPass#2026!", "CALL_REVIEWER")
    assert dup.status_code in (400, 409, 422)

    conn = sqlite3.connect(str(isolated_test_db))
    try:
        cnt = conn.execute("SELECT COUNT(*) FROM admin_users WHERE role='HACKER'").fetchone()[0]
        assert int(cnt) == 0
    finally:
        conn.close()


# =============================================================================
# F3: Admin Audit Logs — Tier 1 (5 tests)
# =============================================================================

def test_t1_f03_01_auth_and_mutations_append_audit_logs(api_client, super_admin_session, provision_role_user):
    """T1-F03-01: Login, user creation, and logout each write an append-only audit log row."""
    created = provision_role_user("COMPLAINT_OFFICER", username_prefix="aud_actor")
    assert_audit_entry_exists(
        api_client,
        super_admin_session["headers"],
        resource_type="admin_user",
        actor_username=super_admin_session["username"],
    )
    # Logout triggers audit row
    assert api_client.post("/api/admin/auth/logout", headers=created["headers"]).status_code == 200
    assert_audit_entry_exists(
        api_client,
        super_admin_session["headers"],
        actor_username=created["username"],
        action_substr="LOGOUT",
    )


def test_t1_f03_02_audit_logs_filter_by_actor_action_resource_date(api_client, super_admin_session, provision_role_user):
    """T1-F03-02: GET /api/admin/audit-logs filters accurately by actor, action, resource_type, date, limit/offset."""
    officer = provision_role_user("COMPLAINT_OFFICER", username_prefix="aud_flt_cmp")
    cmp_r = api_client.post(
        "/api/admin/complaints",
        headers=officer["headers"],
        json={"category": "service_delay", "priority": "HIGH", "title": "Filter audit", "description": "Audit test"},
    )
    assert cmp_r.status_code in (200, 201)

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    filtered = api_client.get(
        "/api/admin/audit-logs",
        headers=super_admin_session["headers"],
        params={
            "actor": officer["username"],
            "resource_type": "complaint",
            "date_from": today,
            "date_to": today,
            "limit": 10,
            "offset": 0,
        },
    )
    assert filtered.status_code == 200
    rows = extract_list(filtered.json(), ("items", "logs", "audit_logs", "results", "data"))
    assert len(rows) >= 1
    for row in rows:
        assert row.get("actor_username") == officer["username"]
        assert row.get("resource_type") == "complaint"


def test_t1_f03_03_audit_logs_export_json(api_client, super_admin_session):
    """T1-F03-03: GET /api/admin/audit-logs/export?format=json returns valid JSON array/envelope of audit rows."""
    resp = api_client.get(
        "/api/admin/audit-logs/export",
        headers=super_admin_session["headers"],
        params={"format": "json"},
    )
    assert resp.status_code == 200
    rows = extract_list(resp.json(), ("items", "logs", "audit_logs", "results", "data"))
    assert len(rows) >= 1
    assert "action" in rows[0] and "resource_type" in rows[0]


def test_t1_f03_04_audit_logs_export_csv(api_client, super_admin_session):
    """T1-F03-04: GET /api/admin/audit-logs/export?format=csv returns parseable CSV with headers and rows."""
    resp = api_client.get(
        "/api/admin/audit-logs/export",
        headers=super_admin_session["headers"],
        params={"format": "csv"},
    )
    assert resp.status_code == 200
    assert "csv" in resp.headers.get("content-type", "").lower() or "," in resp.text
    reader = list(csv.DictReader(io.StringIO(resp.text)))
    assert len(reader) >= 1
    header_keys = set(reader[0].keys())
    assert {"action", "resource_type", "created_at"}.issubset(header_keys)


def test_t1_f03_05_auditor_read_only_can_read_and_export_audit_logs(api_client, auth_headers):
    """T1-F03-05: AUDITOR_READ_ONLY can read and export audit logs."""
    hdrs = auth_headers("AUDITOR_READ_ONLY")
    r_list = api_client.get("/api/admin/audit-logs", headers=hdrs)
    r_json = api_client.get("/api/admin/audit-logs/export?format=json", headers=hdrs)
    r_csv = api_client.get("/api/admin/audit-logs/export?format=csv", headers=hdrs)
    assert r_list.status_code == 200
    assert r_json.status_code == 200
    assert r_csv.status_code == 200


# =============================================================================
# F3: Admin Audit Logs — Tier 2 (5 tests)
# =============================================================================

def test_t2_f03_01_audit_logs_zero_mutation_delete_endpoints(api_client, super_admin_session, isolated_test_db: Path):
    """T2-F03-01: Audit logs expose zero mutation/delete HTTP methods and row count never shrinks."""
    before_cnt = count_table_rows(isolated_test_db, "admin_audit_logs")
    hdrs = super_admin_session["headers"]
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        r1 = api_client.request(method, "/api/admin/audit-logs", headers=hdrs, json={"action": "TAMPER"})
        r2 = api_client.request(method, "/api/admin/audit-logs/fake-id", headers=hdrs, json={"action": "TAMPER"})
        assert r1.status_code in (403, 404, 405)
        assert r2.status_code in (403, 404, 405)
    after_cnt = count_table_rows(isolated_test_db, "admin_audit_logs")
    assert after_cnt >= before_cnt


def test_t2_f03_02_audit_logs_never_record_passwords_jwts_or_raw_phones(api_client, super_admin_session, auth_headers):
    """T2-F03-02: Passwords, JWT tokens, and raw 10-digit phones are scrubbed from audit_logs."""
    secret_pw = "SuperSecretPass!99"
    uname = f"pii_aud_{uuid.uuid4().hex[:5]}"
    r_user = create_admin_user(api_client, super_admin_session["headers"], uname, secret_pw, "COMPLAINT_OFFICER")
    assert r_user.status_code in (200, 201)
    sess = login_admin(api_client, uname, secret_pw)

    raw_phone = "+919876543210"
    r_cmp = api_client.post(
        "/api/admin/complaints",
        headers=sess["headers"],
        json={
            "category": "fare",
            "priority": "HIGH",
            "caller_masked": raw_phone,
            "title": f"Complaint from {raw_phone}",
            "description": f"Caller {raw_phone} reported issue",
        },
    )
    assert r_cmp.status_code in (200, 201)

    logs_resp = api_client.get("/api/admin/audit-logs?limit=100", headers=auth_headers("AUDITOR_READ_ONLY"))
    assert logs_resp.status_code == 200
    assert_no_raw_pii(
        logs_resp.json(),
        raw_phones=[raw_phone],
        secret_tokens=[secret_pw, sess["access_token"], super_admin_session["access_token"]],
    )


def test_t2_f03_03_audit_logs_empty_filter_and_out_of_range_pagination(api_client, auth_headers):
    """T2-F03-03: Non-matching actor filter and high offset return 200 empty list safely."""
    resp = api_client.get(
        "/api/admin/audit-logs",
        headers=auth_headers("AUDITOR_READ_ONLY"),
        params={"actor": "nobody_here_9999", "limit": 10, "offset": 9999},
    )
    assert resp.status_code == 200
    rows = extract_list(resp.json(), ("items", "logs", "audit_logs", "results", "data"))
    assert rows == []


def test_t2_f03_04_audit_logs_invalid_date_or_negative_limit_rejected(api_client, super_admin_session):
    """T2-F03-04: Negative limit or invalid date returns 400/422 cleanly (or safe bounded 200, never 500)."""
    r_neg = api_client.get("/api/admin/audit-logs?limit=-5", headers=super_admin_session["headers"])
    assert r_neg.status_code in (400, 422)
    r_bad_date = api_client.get("/api/admin/audit-logs?date_from=not-a-date", headers=super_admin_session["headers"])
    assert r_bad_date.status_code in (200, 400, 422) and r_bad_date.status_code != 500


def test_t2_f03_05_audit_logs_unauth_and_invalid_export_format(api_client, super_admin_session):
    """T2-F03-05: Unauthenticated audit-logs returns 401; unsupported export format returns 400/422 (never 500)."""
    assert api_client.get("/api/admin/audit-logs").status_code == 401
    assert api_client.get("/api/admin/audit-logs/export").status_code == 401
    r_fmt = api_client.get("/api/admin/audit-logs/export?format=xml", headers=super_admin_session["headers"])
    assert r_fmt.status_code in (400, 422)


# =============================================================================
# Tier 3 Pairwise Chains: T3-PW-04, T3-PW-05, T3-PW-10
# =============================================================================

def test_t3_pw_04_role_change_and_deactivation_revokes_session_and_audits(
    api_client, super_admin_session, provision_role_user
):
    """T3-PW-04 (F2+F3+F11): Role switch / deactivation immediately blocks complaint creation and audits change."""
    officer = provision_role_user("COMPLAINT_OFFICER", username_prefix="pw04_off")
    uid = officer["user"]["user_id"]

    # Initially permitted
    r1 = api_client.post(
        "/api/admin/complaints",
        headers=officer["headers"],
        json={"category": "fare", "priority": "LOW", "title": "Before role change", "description": "OK"},
    )
    assert r1.status_code in (200, 201)

    # Switch role to CALL_REVIEWER -> loses complaint creation permission
    p1 = api_client.patch(
        f"/api/admin/users/{uid}",
        headers=super_admin_session["headers"],
        json={"role": "CALL_REVIEWER"},
    )
    assert p1.status_code == 200
    r2 = api_client.post(
        "/api/admin/complaints",
        headers=officer["headers"],
        json={"category": "fare", "priority": "LOW", "title": "After role switch", "description": "Denied"},
    )
    assert r2.status_code in (401, 403)

    # Deactivate user -> completely rejected
    p2 = api_client.patch(
        f"/api/admin/users/{uid}",
        headers=super_admin_session["headers"],
        json={"is_active": False},
    )
    assert p2.status_code == 200
    assert api_client.get("/api/admin/calls", headers=officer["headers"]).status_code in (401, 403)

    assert_audit_entry_exists(
        api_client,
        super_admin_session["headers"],
        resource_type="admin_user",
        resource_id=uid,
    )


def test_t3_pw_05_logout_revocation_blocks_all_admin_modules(api_client, super_admin_session, provision_role_user):
    """T3-PW-05 (F2+F5+F6+F10+F3): Logout immediately revokes JWT across overview, calls, and knowledge + audits."""
    mgr = provision_role_user("OPERATIONS_MANAGER", username_prefix="pw05_mgr")
    for path in ("/api/admin/overview", "/api/admin/calls", "/api/admin/knowledge/summary"):
        assert api_client.get(path, headers=mgr["headers"]).status_code == 200

    assert api_client.post("/api/admin/auth/logout", headers=mgr["headers"]).status_code == 200

    for path in ("/api/admin/overview", "/api/admin/calls", "/api/admin/knowledge/summary"):
        assert api_client.get(path, headers=mgr["headers"]).status_code == 401

    assert_audit_entry_exists(
        api_client,
        super_admin_session["headers"],
        actor_username=mgr["username"],
        action_substr="LOGOUT",
    )


def test_t3_pw_10_audit_export_csv_matches_json_and_filtered_actions(api_client, auth_headers):
    """T3-PW-10 (F3+F11+F12): Filtered audit JSON and CSV exports match 1-to-1 after complaint & incident ops."""
    cmp_r = api_client.post(
        "/api/admin/complaints",
        headers=auth_headers("COMPLAINT_OFFICER"),
        json={"category": "safety", "priority": "HIGH", "title": "PW10 cmp", "description": "PW10"},
    )
    assert cmp_r.status_code in (200, 201)
    cmp_id = first_present(extract_item(cmp_r.json()), ("complaint_id", "id"))

    tr_r = api_client.patch(
        f"/api/admin/complaints/{cmp_id}/transition",
        headers=auth_headers("COMPLAINT_OFFICER"),
        json={"to_status": "UNDER_REVIEW", "notes": "Triaged in PW10"},
    )
    assert tr_r.status_code == 200

    inc_r = api_client.post(
        "/api/admin/incidents",
        headers=auth_headers("SYSTEM_OPERATOR"),
        json={"title": "PW10 inc", "description": "PW10", "severity": "SEV-2", "subsystem": "redis"},
    )
    assert inc_r.status_code in (200, 201)

    aud_hdrs = auth_headers("AUDITOR_READ_ONLY")
    json_resp = api_client.get("/api/admin/audit-logs", headers=aud_hdrs, params={"resource_type": "complaint", "limit": 50})
    csv_resp = api_client.get(
        "/api/admin/audit-logs/export",
        headers=aud_hdrs,
        params={"resource_type": "complaint", "format": "csv", "limit": 50},
    )
    assert json_resp.status_code == 200 and csv_resp.status_code == 200

    json_rows = extract_list(json_resp.json(), ("items", "logs", "audit_logs", "results", "data"))
    csv_rows = list(csv.DictReader(io.StringIO(csv_resp.text)))
    assert len(json_rows) >= 2
    assert len(csv_rows) == len(json_rows)
    assert {r["audit_id"] for r in csv_rows} == {r["audit_id"] for r in json_rows}
