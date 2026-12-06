"""
Phase 10 — Option A Persistent SQLite Storage Tests:
- Configurable CALL_RECORDS_DB_PATH resolution and backward-compatible default
- Fail-closed validation (directory creation, write permissions, orphaned WAL/SHM, missing expected DB)
- SharedSQLiteSessionStore inheritance of configured SQLite path
- Persistence across re-instantiation for all 16 tables (calls, daily counters, complaints, admin users, audit logs)
- WAL mode, busy_timeout, PRAGMA integrity_check, and VACUUM INTO backup/restore
- Dockerfile / Dockerfile.prod / docker-compose.* structural persistence guardrails
"""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
import yaml

from backend.app.core.config import (
    ROOT_DIR,
    resolve_call_records_db_path,
    settings,
    validate_sqlite_parent_dir,
    validate_sqlite_storage_path,
)
from backend.app.database.call_storage import CallStorageEngine
from backend.app.services.session_store import SharedSQLiteSessionStore

EXPECTED_16_TABLES = {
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
    "admin_login_rate_limits",
}


class TestConfigurableSqlitePathResolution:
    def test_default_path_preserved_when_unset_or_blank(self, monkeypatch):
        monkeypatch.delenv("CALL_RECORDS_DB_PATH", raising=False)
        assert resolve_call_records_db_path() == ROOT_DIR / "data" / "call_records.db"
        assert resolve_call_records_db_path("   ") == ROOT_DIR / "data" / "call_records.db"

    def test_explicit_absolute_and_relative_paths_resolve(self, tmp_path):
        explicit = tmp_path / "sqlite" / "custom_calls.db"
        assert resolve_call_records_db_path(str(explicit)) == explicit
        assert resolve_call_records_db_path("data/sqlite/call_records.db") == ROOT_DIR / "data" / "sqlite" / "call_records.db"

    def test_rejects_memory_and_directory_paths(self, tmp_path):
        with pytest.raises(ValueError, match="in-memory"):
            resolve_call_records_db_path(":memory:")
        with pytest.raises(ValueError, match="in-memory"):
            resolve_call_records_db_path("file::memory:?cache=shared")

        existing_dir = tmp_path / "sqlite_dir"
        existing_dir.mkdir()
        with pytest.raises(ValueError, match="directory"):
            resolve_call_records_db_path(str(existing_dir))


class TestFailClosedStorageValidation:
    def test_creates_nested_directory_and_passes_write_probe(self, tmp_path):
        target = tmp_path / "nested" / "sqlite" / "call_records.db"
        validated = validate_sqlite_storage_path(target, require_existing=False)
        assert validated == target
        assert target.parent.is_dir()

    def test_fails_when_path_is_a_directory_or_parent_is_a_file(self, tmp_path):
        existing_dir = tmp_path / "dir_as_db"
        existing_dir.mkdir()
        with pytest.raises(IsADirectoryError, match="directory"):
            validate_sqlite_parent_dir(existing_dir)

        file_as_dir = tmp_path / "not_a_dir"
        file_as_dir.write_text("occupied", encoding="utf-8")
        with pytest.raises(NotADirectoryError, match="not a directory"):
            validate_sqlite_parent_dir(file_as_dir / "call_records.db")

    def test_fails_when_directory_not_writable(self, tmp_path, monkeypatch):
        target = tmp_path / "ro_sqlite" / "call_records.db"

        def _deny_write(*args, **kwargs):
            raise PermissionError("read-only volume simulation")

        monkeypatch.setattr(tempfile, "NamedTemporaryFile", _deny_write)
        with pytest.raises(PermissionError, match="not writable"):
            validate_sqlite_storage_path(target)

    def test_refuses_empty_replacement_when_orphaned_wal_or_shm_exists(self, tmp_path):
        target = tmp_path / "sqlite" / "call_records.db"
        target.parent.mkdir(parents=True)
        (tmp_path / "sqlite" / "call_records.db-wal").write_bytes(b"orphaned-wal-bytes")

        with pytest.raises(RuntimeError, match="orphaned WAL/SHM"):
            CallStorageEngine(db_path=target)
        assert not target.exists()

    def test_require_existing_fails_closed_when_missing_or_zero_bytes(self, tmp_path):
        missing = tmp_path / "sqlite" / "missing.db"
        with pytest.raises(FileNotFoundError, match="unavailable"):
            CallStorageEngine(db_path=missing, require_existing=True)
        assert not missing.exists()

        zero_byte = tmp_path / "sqlite" / "empty.db"
        zero_byte.parent.mkdir(parents=True, exist_ok=True)
        zero_byte.write_bytes(b"")
        with pytest.raises(RuntimeError, match="0 bytes"):
            CallStorageEngine(db_path=zero_byte, require_existing=True)

    def test_runtime_connection_refuses_silently_recreating_missing_required_db(self, tmp_path):
        db_file = tmp_path / "sqlite" / "call_records.db"
        engine = CallStorageEngine(db_path=db_file, require_existing=False)
        engine.record_call(call_id="p10-pre-delete", status="completed")

        engine._require_existing_db = True
        db_file.unlink()

        with pytest.raises(FileNotFoundError, match="refusing to silently create"):
            engine.get_call_record("p10-pre-delete")
        assert not db_file.exists()


class TestSessionStoreAndPersistenceContracts:
    def test_shared_sqlite_session_store_inherits_configured_path(self, tmp_path):
        configured = tmp_path / "sqlite" / "configured_calls.db"
        env = os.environ.copy()
        env["CALL_RECORDS_DB_PATH"] = str(configured)
        env["ENVIRONMENT"] = "development"
        env["SESSION_STORE_BACKEND"] = "sqlite"
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "from backend.app.core.config import settings; "
                    "from backend.app.database.call_storage import call_storage; "
                    "from backend.app.services.session_store import session_store, SharedSQLiteSessionStore; "
                    "assert settings.CALL_RECORDS_DB_PATH == call_storage.db_path; "
                    "s = SharedSQLiteSessionStore(); "
                    "assert isinstance(session_store, SharedSQLiteSessionStore); "
                    "assert session_store.db_path == call_storage.db_path; "
                    "assert s.db_path == call_storage.db_path; "
                    "hc = s.health_check(); "
                    "assert hc['status'] == 'healthy' and hc['backend'] == 'sqlite'; "
                    "print(str(s.db_path))"
                ),
            ],
            cwd=str(ROOT_DIR),
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        assert Path(proc.stdout.strip()) == configured

    def test_all_16_tables_wal_busy_timeout_persistence_and_vacuum_restore(self, tmp_path):
        db_file = tmp_path / "sqlite" / "call_records.db"
        engine = CallStorageEngine(db_path=db_file)

        conn = sqlite3.connect(str(db_file))
        try:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
            }
            assert EXPECTED_16_TABLES.issubset(tables)
        finally:
            conn.close()

        conn_check = engine._get_connection()
        try:
            assert str(conn_check.execute("PRAGMA journal_mode;").fetchone()[0]).lower() == "wal"
            assert int(conn_check.execute("PRAGMA busy_timeout;").fetchone()[0]) == 30000
            assert str(conn_check.execute("PRAGMA integrity_check;").fetchone()[0]).lower() == "ok"
        finally:
            conn_check.close()

        # Persist records across core tables
        assert engine.record_call(
            call_id="p10-call-001",
            provider="webrtc",
            from_number="web_caller",
            to_number="citylinc",
            status="completed",
            duration_seconds=42.5,
            transcription="Panchavati bus timing",
        )
        allowed, cnt, _ = engine.atomic_check_and_register_connected(
            provider_call_id="p10-call-002",
            caller_hash="hash_p10_user_1",
            caller_masked="******7890",
            ist_date="2026-12-06",
            max_limit=3,
        )
        assert allowed is True and cnt == 1

        complaint = engine.create_complaint(
            category="delay",
            priority="high",
            title="Phase 10 persistent complaint",
            description="Synthetic persistence verification complaint",
            call_id="p10-call-001",
            route_number="101",
        )
        assert complaint["complaint_id"]

        admin = engine.create_admin_user(
            username="p10_verifier",
            full_name="Phase 10 Verifier",
            password_hash="synthetic_argon2_hash_value",
            role="SUPER_ADMIN",
            email="p10@citylinc.local",
        )
        assert admin["username"] == "p10_verifier"

        audit_id = engine.append_audit_log(
            action="PHASE10_VERIFY",
            resource_type="storage",
            method="POST",
            path="/api/admin/test",
            status_code=200,
            actor_user_id=admin["user_id"],
            actor_username=admin["username"],
            actor_role="SUPER_ADMIN",
        )
        assert audit_id

        # Simulate process/container restart with require_existing=True
        reopened = CallStorageEngine(db_path=db_file, require_existing=True)
        assert reopened.get_call_record("p10-call-001")["duration_seconds"] == pytest.approx(42.5)
        assert reopened.get_connected_count("hash_p10_user_1", "2026-12-06") == 1
        assert reopened.list_complaints(q="Phase 10 persistent")["total"] == 1
        assert reopened.get_admin_user_by_username("p10_verifier")["role"] == "SUPER_ADMIN"
        assert reopened.query_audit_logs(actor="p10_verifier")["total"] == 1

        # VACUUM INTO online backup + restore verification
        backup_file = tmp_path / "backups" / "call_records_backup.db"
        backup_file.parent.mkdir(parents=True, exist_ok=True)
        b_conn = reopened._get_connection()
        try:
            b_conn.execute(f"VACUUM INTO '{backup_file.as_posix()}'")
        finally:
            b_conn.close()

        restored_path = tmp_path / "restored" / "call_records.db"
        restored_path.parent.mkdir(parents=True, exist_ok=True)
        restored_path.write_bytes(backup_file.read_bytes())

        r_check = sqlite3.connect(str(restored_path))
        try:
            assert str(r_check.execute("PRAGMA integrity_check;").fetchone()[0]).lower() == "ok"
        finally:
            r_check.close()

        restored = CallStorageEngine(db_path=restored_path, require_existing=True)
        assert restored.get_call_record("p10-call-001") is not None
        assert restored.get_connected_count("hash_p10_user_1", "2026-12-06") == 1
        assert restored.query_audit_logs(actor="p10_verifier")["total"] == 1


class TestDockerAndComposePersistenceAlignment:
    def test_dockerfiles_precreate_sqlite_dir_for_uid_1000(self):
        for name in ("Dockerfile", "Dockerfile.prod"):
            txt = (ROOT_DIR / name).read_text(encoding="utf-8")
            assert "/app/data/sqlite" in txt, f"{name} must pre-create /app/data/sqlite"
            assert "useradd -m -u 1000 appuser" in txt
            assert "chown -R appuser:appuser /app" in txt
            assert txt.index("/app/data/sqlite") < txt.index("chown -R appuser:appuser /app")

    def test_compose_files_mount_dedicated_sqlite_subvolume_without_shadowing_app_data(self):
        cases = (
            ("docker-compose.prod.yml", "sqlite_prod_data"),
            ("docker-compose.staging.yml", "sqlite_staging_data"),
        )
        for filename, expected_vol in cases:
            data = yaml.safe_load((ROOT_DIR / filename).read_text(encoding="utf-8"))
            backend = data["services"]["citylinc-backend"]
            volumes = backend.get("volumes") or []
            assert f"{expected_vol}:/app/data/sqlite" in volumes
            assert all(not str(v).endswith(":/app/data") for v in volumes), (
                f"{filename} must never mount a volume directly over /app/data"
            )
            assert expected_vol in (data.get("volumes") or {})
            env_list = backend.get("environment") or []
            assert any(
                "CALL_RECORDS_DB_PATH=" in str(item) and "/app/data/sqlite/call_records.db" in str(item)
                for item in env_list
            )

    def test_env_examples_document_persistent_sqlite_path(self):
        for filename in (".env.production.example", ".env.staging.example"):
            txt = (ROOT_DIR / filename).read_text(encoding="utf-8")
            assert "CALL_RECORDS_DB_PATH=/app/data/sqlite/call_records.db" in txt
