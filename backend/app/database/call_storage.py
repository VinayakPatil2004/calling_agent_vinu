"""
Durable Call Storage Engine for CityLinc Voice Agent.
Provides atomic, ACID-compliant transactions with SQLite in WAL mode.
Guarantees race-free daily call counting and idempotent lifecycle auditing.
"""
import os
import json
import time
import random
import sqlite3
import uuid
import logging
import importlib.util
from pathlib import Path
from datetime import datetime, timezone, timedelta
from typing import Tuple, Optional, Dict, List, Any

try:
    import fcntl
except ImportError:
    fcntl = None

from backend.app.core.config import (
    settings,
    validate_sqlite_parent_dir,
    validate_sqlite_storage_path,
)
from backend.app.services.timezone_utils import get_utc_now, get_ist_business_date

logger = logging.getLogger("citylinc.database")


def _resolve_sqlalchemy_postgres_url(database_url: str) -> str:
    """
    Normalizes PostgreSQL SQLAlchemy URLs across SQLAlchemy 2.0 (psycopg2 default)
    and SQLAlchemy 2.1+ (psycopg v3 default) when psycopg2-binary is installed.
    """
    url = (database_url or "").strip()
    if not url:
        return url
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    if url.startswith("postgresql://"):
        has_psycopg3 = importlib.util.find_spec("psycopg") is not None
        has_psycopg2 = importlib.util.find_spec("psycopg2") is not None
        if not has_psycopg3 and has_psycopg2:
            url = "postgresql+psycopg2://" + url[len("postgresql://"):]
    return url


def _parse_utc_iso(ts_str: Optional[str]) -> Optional[datetime]:
    """Safely parses an ISO-8601 timestamp string into a UTC-aware datetime."""
    if not ts_str or not isinstance(ts_str, str):
        return None
    try:
        dt = datetime.fromisoformat(ts_str.strip())
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


class CallStorageEngine:
    """Manages persistent call records and atomic daily limit counters."""

    TERMINAL_CALL_STATUSES = (
        "completed",
        "timeout",
        "rejected_limit",
        "failed",
        "abandoned",
        "error",
    )
    _FAILED_REASONS = (
        "unconnected_failed",
        "provider_failure",
        "failed",
        "invalid_caller",
        "service_unavailable",
    )
    _ABANDONED_REASONS = (
        "unconnected_busy",
        "unconnected_no-answer",
        "canceled",
        "cancelled",
        "user_busy",
        "no-answer",
        "busy",
        "pre_start_disconnect",
        "abandoned",
        "stale_initiated_timeout",
    )
    _TIMEOUT_REASONS = (
        "max_duration_180s",
        "max_duration_300s",
        "max_duration_exceeded",
        "timeout",
    )

    @classmethod
    def _resolve_terminal_status(cls, current_status: str, termination_reason: str) -> str:
        """Maps current lifecycle state and termination reason to a valid terminal status."""
        reason = (termination_reason or "").strip().lower()
        if reason in ("daily_limit_exceeded", "rejected_limit", "rejected_ws_limit"):
            return "rejected_limit"
        if reason in cls._TIMEOUT_REASONS:
            return "timeout"
        if current_status == "initiated":
            if reason in cls._FAILED_REASONS or reason.startswith("unconnected_failed"):
                return "failed"
            if reason in cls._ABANDONED_REASONS or reason.startswith("unconnected_"):
                return "abandoned"
            return "abandoned"
        return "completed"

    def __init__(self, db_path: Optional[Path] = None, require_existing: Optional[bool] = None):
        self.is_custom_test_db = db_path is not None
        self._init_settings_db_path = Path(settings.CALL_RECORDS_DB_PATH)
        self.db_path = Path(db_path) if db_path is not None else self._init_settings_db_path
        self._require_existing_db = (
            bool(settings.SQLITE_REQUIRE_EXISTING_DB)
            if require_existing is None
            else bool(require_existing)
        )
        self.database_url = settings.DATABASE_URL
        self._pg_engine = None

        if not self.is_custom_test_db and self.database_url and "postgres" in self.database_url and "[YOUR-PASSWORD]" not in self.database_url:
            try:
                from sqlalchemy import create_engine
                resolved_pg_url = _resolve_sqlalchemy_postgres_url(self.database_url)
                self._pg_engine = create_engine(
                    resolved_pg_url,
                    pool_size=5,
                    max_overflow=10,
                    pool_pre_ping=True,
                    pool_recycle=300
                )
                logger.info("[CallStorage] Live connection pool established to Supabase PostgreSQL.")
            except Exception as e:
                logger.warning(f"[CallStorage] PostgreSQL connection pool init failed: {e}. Running on SQLite.")
                self._pg_engine = None

        self._ensure_db_initialized()

    def _sync_to_postgres(self, sql_query: str, params: Dict[str, Any]) -> None:
        """Best-effort transactional replication to Supabase PostgreSQL."""
        if not self._pg_engine:
            return
        try:
            from sqlalchemy import text
            with self._pg_engine.begin() as pg_conn:
                pg_conn.execute(text(sql_query), params)
        except Exception as e:
            logger.debug(f"[CallStorage] PostgreSQL sync notice: {e}")

    def _get_connection(self) -> sqlite3.Connection:
        """Returns a configured SQLite connection with WAL mode and 30s busy timeout."""
        db_path_obj = Path(self.db_path)
        if getattr(self, "_require_existing_db", False) and not db_path_obj.exists():
            raise FileNotFoundError(
                f"[Storage] Expected existing SQLite database at '{db_path_obj}' is unavailable; "
                "refusing to silently create an empty replacement database."
            )
        last_exc: Optional[Exception] = None
        for attempt in range(12):
            conn: Optional[sqlite3.Connection] = None
            try:
                conn = sqlite3.connect(
                    str(self.db_path),
                    timeout=30.0,
                    check_same_thread=False
                )
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA busy_timeout=30000;")
                mode_row = conn.execute("PRAGMA journal_mode;").fetchone()
                curr_mode = str(mode_row[0]).lower() if mode_row else ""
                if curr_mode != "wal":
                    conn.execute("PRAGMA journal_mode=WAL;")
                conn.execute("PRAGMA synchronous=NORMAL;")
                conn.execute("PRAGMA foreign_keys=ON;")
                return conn
            except sqlite3.OperationalError as exc:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                msg = str(exc).lower()
                if ("locked" in msg or "busy" in msg) and attempt < 11:
                    from backend.app.core.metrics import runtime_metrics
                    runtime_metrics.inc_sqlite_busy_retry()
                    last_exc = exc
                    time.sleep(0.05 + random.uniform(0.01, 0.08) * (attempt + 1))
                    continue
                raise
        raise last_exc  # pragma: no cover

    def _ensure_db_initialized(self, require_existing: Optional[bool] = None) -> None:
        """Creates required tables/indexes once safely across concurrent worker startups."""
        self.db_path = Path(self.db_path)
        validate_sqlite_parent_dir(self.db_path)
        effective_require_existing = (
            getattr(self, "_require_existing_db", False)
            if require_existing is None
            else bool(require_existing)
        )
        lock_file = None
        if fcntl is not None:
            lock_path = self.db_path.with_name(f"{self.db_path.name}.init.lock")
            lock_file = open(lock_path, "a+", encoding="utf-8")
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            validate_sqlite_storage_path(
                self.db_path,
                require_existing=effective_require_existing,
            )
            last_exc: Optional[Exception] = None
            for attempt in range(12):
                conn = None
                try:
                    conn = self._get_connection()
                    self._create_schema_and_migrations(conn)
                    return
                except sqlite3.OperationalError as exc:
                    msg = str(exc).lower()
                    if ("locked" in msg or "busy" in msg) and attempt < 11:
                        from backend.app.core.metrics import runtime_metrics
                        runtime_metrics.inc_sqlite_busy_retry()
                        last_exc = exc
                        time.sleep(0.05 + random.uniform(0.01, 0.08) * (attempt + 1))
                        continue
                    raise
                finally:
                    if conn is not None:
                        try:
                            conn.close()
                        except Exception:
                            pass
            if last_exc is not None:
                raise last_exc
        finally:
            if lock_file is not None:
                try:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
                finally:
                    lock_file.close()

    def _create_schema_and_migrations(self, conn: sqlite3.Connection) -> None:
        """Creates the required tables and indexes inside an active transaction."""
        with conn:
                # 1. Daily call counters table
                conn.execute("""
                CREATE TABLE IF NOT EXISTS daily_call_counters (
                    caller_hash TEXT NOT NULL,
                    ist_date TEXT NOT NULL,
                    connected_count INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (caller_hash, ist_date)
                );
                """)

                # 2. Complete call records & audit history table
                conn.execute("""
                CREATE TABLE IF NOT EXISTS call_records (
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
                CREATE INDEX IF NOT EXISTS idx_call_records_lookup 
                ON call_records (caller_hash, ist_date, status);
                """)
                conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_call_records_active 
                ON call_records (status);
                """)

                # 3. Active sessions table for multi-worker shared session store
                conn.execute("""
                CREATE TABLE IF NOT EXISTS active_sessions (
                    session_id TEXT PRIMARY KEY,
                    caller_phone TEXT,
                    client_ip TEXT,
                    language TEXT NOT NULL DEFAULT 'mr-IN',
                    session_data TEXT NOT NULL,
                    last_active REAL NOT NULL,
                    created_at REAL NOT NULL
                );
                """)
                conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_active_sessions_last_active 
                ON active_sessions (last_active);
                """)

                # 4. Turn-by-turn conversational transcripts table
                conn.execute("""
                CREATE TABLE IF NOT EXISTS call_transcripts (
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
                );
                """)
                conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_call_transcripts_call 
                ON call_transcripts (call_id, turn_index);
                """)

                # 5. Daily Aggregated Analytics Table
                conn.execute("""
                CREATE TABLE IF NOT EXISTS call_analytics (
                    metric_date TEXT PRIMARY KEY,
                    total_calls INTEGER DEFAULT 0,
                    connected_calls INTEGER DEFAULT 0,
                    rejected_calls INTEGER DEFAULT 0,
                    total_duration_seconds REAL DEFAULT 0.0,
                    avg_duration_seconds REAL DEFAULT 0.0,
                    languages_json TEXT DEFAULT '{}',
                    intents_json TEXT DEFAULT '{}',
                    updated_at TEXT NOT NULL
                );
                """)

                # 6. Post-Call AI Evaluator Table (LLM-as-a-Judge)
                conn.execute("""
                CREATE TABLE IF NOT EXISTS call_evaluations (
                    evaluation_id TEXT PRIMARY KEY,
                    call_id TEXT NOT NULL,
                    overall_rating TEXT NOT NULL,
                    satisfaction_score INTEGER NOT NULL,
                    summary TEXT,
                    breakdowns_count INTEGER DEFAULT 0,
                    eval_details_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """)
                conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_call_evaluations_call 
                ON call_evaluations (call_id);
                """)

                # 7. Semantic Corrections Cache (Dynamic Self-Learning Memory Store)
                conn.execute("""
                CREATE TABLE IF NOT EXISTS semantic_corrections_cache (
                    correction_id TEXT PRIMARY KEY,
                    user_utterance TEXT NOT NULL,
                    normalized_utterance TEXT NOT NULL UNIQUE,
                    detected_intent TEXT,
                    corrected_intent TEXT NOT NULL,
                    corrected_slots_json TEXT DEFAULT '{}',
                    source_call_id TEXT,
                    confidence REAL DEFAULT 1.0,
                    status TEXT DEFAULT 'pending_approval',
                    hit_count INTEGER DEFAULT 0,
                    created_at TEXT NOT NULL,
                    last_hit_at TEXT
                );
                """)
                conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_corrections_norm 
                ON semantic_corrections_cache (normalized_utterance);
                """)

                # Safe non-destructive column migrations on call_records
                cur = conn.cursor()
                cur.execute("PRAGMA table_info(call_records);")
                existing_cols = {row["name"] for row in cur.fetchall()}
                if "stream_sid" not in existing_cols:
                    conn.execute("ALTER TABLE call_records ADD COLUMN stream_sid TEXT;")
                if "detected_language" not in existing_cols:
                    conn.execute("ALTER TABLE call_records ADD COLUMN detected_language TEXT DEFAULT 'mr-IN';")
                if "recording_url" not in existing_cols:
                    conn.execute("ALTER TABLE call_records ADD COLUMN recording_url TEXT;")
                if "summary" not in existing_cols:
                    conn.execute("ALTER TABLE call_records ADD COLUMN summary TEXT;")

                # Safe non-destructive column migrations on semantic_corrections_cache
                cur.execute("PRAGMA table_info(semantic_corrections_cache);")
                existing_corr_cols = {row["name"] for row in cur.fetchall()}
                if "status" not in existing_corr_cols:
                    conn.execute("ALTER TABLE semantic_corrections_cache ADD COLUMN status TEXT DEFAULT 'pending_approval';")

                # =============================================================
                # Admin Operations Console Extensions (8 additive WAL tables)
                # =============================================================

                # 8. Admin Users (Module 9)
                conn.execute("""
                CREATE TABLE IF NOT EXISTS admin_users (
                    user_id TEXT PRIMARY KEY,
                    username TEXT UNIQUE NOT NULL,
                    email TEXT UNIQUE,
                    full_name TEXT NOT NULL,
                    password_hash TEXT NOT NULL,
                    role TEXT NOT NULL,
                    is_active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    last_login_at TEXT
                );
                """)
                conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_admin_users_role
                ON admin_users (role, is_active);
                """)

                # 9. Admin Sessions (Module 9)
                conn.execute("""
                CREATE TABLE IF NOT EXISTS admin_sessions (
                    session_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL REFERENCES admin_users(user_id) ON DELETE CASCADE,
                    token_jti TEXT UNIQUE NOT NULL,
                    revoked INTEGER NOT NULL DEFAULT 0,
                    expires_at TEXT NOT NULL,
                    ip_address TEXT,
                    user_agent TEXT,
                    created_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL
                );
                """)
                conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_admin_sessions_user
                ON admin_sessions (user_id, revoked);
                """)
                conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_admin_sessions_expires
                ON admin_sessions (expires_at);
                """)

                # 10. Complaints (Module 3)
                conn.execute("""
                CREATE TABLE IF NOT EXISTS complaints (
                    complaint_id TEXT PRIMARY KEY,
                    ticket_number TEXT UNIQUE NOT NULL,
                    call_id TEXT,
                    caller_masked TEXT,
                    category TEXT NOT NULL,
                    priority TEXT NOT NULL DEFAULT 'MEDIUM',
                    status TEXT NOT NULL DEFAULT 'NEW',
                    title TEXT NOT NULL,
                    description TEXT NOT NULL,
                    route_number TEXT,
                    stop_name TEXT,
                    assigned_to_user_id TEXT,
                    sla_due_at TEXT NOT NULL,
                    sla_breached INTEGER NOT NULL DEFAULT 0,
                    resolution_notes TEXT,
                    created_by_user_id TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    resolved_at TEXT,
                    closed_at TEXT
                );
                """)
                conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_complaints_status
                ON complaints (status, priority, created_at);
                """)
                conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_complaints_assigned
                ON complaints (assigned_to_user_id, status);
                """)
                conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_complaints_call
                ON complaints (call_id);
                """)
                conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_complaints_sla
                ON complaints (sla_due_at, sla_breached);
                """)

                # 11. Complaint History (Module 3, immutable timeline)
                conn.execute("""
                CREATE TABLE IF NOT EXISTS complaint_history (
                    history_id TEXT PRIMARY KEY,
                    complaint_id TEXT NOT NULL REFERENCES complaints(complaint_id) ON DELETE CASCADE,
                    from_status TEXT,
                    to_status TEXT NOT NULL,
                    action TEXT NOT NULL,
                    actor_user_id TEXT,
                    actor_username TEXT,
                    assigned_to_user_id TEXT,
                    notes TEXT,
                    created_at TEXT NOT NULL
                );
                """)
                conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_complaint_history_complaint
                ON complaint_history (complaint_id, created_at);
                """)

                # 12. Query Intelligence Items (Module 4)
                conn.execute("""
                CREATE TABLE IF NOT EXISTS query_intelligence_items (
                    item_id TEXT PRIMARY KEY,
                    source_type TEXT NOT NULL,
                    source_ref_id TEXT,
                    call_id TEXT,
                    utterance TEXT NOT NULL,
                    detected_intent TEXT,
                    suggested_intent TEXT,
                    language TEXT,
                    confidence REAL,
                    category TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'PENDING',
                    reviewer_user_id TEXT,
                    review_notes TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    reviewed_at TEXT
                );
                """)
                conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_qi_status
                ON query_intelligence_items (status, category, created_at);
                """)
                conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_qi_call
                ON query_intelligence_items (call_id);
                """)
                conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_qi_source
                ON query_intelligence_items (source_type, source_ref_id);
                """)

                # 13. Incidents (Module 7)
                conn.execute("""
                CREATE TABLE IF NOT EXISTS incidents (
                    incident_id TEXT PRIMARY KEY,
                    incident_number TEXT UNIQUE NOT NULL,
                    title TEXT NOT NULL,
                    description TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'OPEN',
                    subsystem TEXT NOT NULL,
                    assigned_to_user_id TEXT,
                    started_at TEXT NOT NULL,
                    mitigated_at TEXT,
                    resolved_at TEXT,
                    closed_at TEXT,
                    resolution_summary TEXT,
                    created_by_user_id TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """)
                conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_incidents_status
                ON incidents (status, severity, started_at);
                """)
                conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_incidents_subsystem
                ON incidents (subsystem, status);
                """)

                # 14. Incident Updates (Module 7, immutable timeline)
                conn.execute("""
                CREATE TABLE IF NOT EXISTS incident_updates (
                    update_id TEXT PRIMARY KEY,
                    incident_id TEXT NOT NULL REFERENCES incidents(incident_id) ON DELETE CASCADE,
                    from_status TEXT,
                    to_status TEXT NOT NULL,
                    severity TEXT,
                    actor_user_id TEXT,
                    actor_username TEXT,
                    note TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """)
                conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_incident_updates_incident
                ON incident_updates (incident_id, created_at);
                """)

                # 15. Admin Audit Logs (Module 10, strictly append-only)
                conn.execute("""
                CREATE TABLE IF NOT EXISTS admin_audit_logs (
                    audit_id TEXT PRIMARY KEY,
                    actor_user_id TEXT,
                    actor_username TEXT,
                    actor_role TEXT,
                    action TEXT NOT NULL,
                    resource_type TEXT NOT NULL,
                    resource_id TEXT,
                    method TEXT NOT NULL,
                    path TEXT NOT NULL,
                    status_code INTEGER NOT NULL,
                    ip_address TEXT,
                    correlation_id TEXT,
                    details_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL
                );
                """)
                conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_audit_logs_created
                ON admin_audit_logs (created_at DESC);
                """)
                conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_audit_logs_actor
                ON admin_audit_logs (actor_username, created_at DESC);
                """)
                conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_audit_logs_resource
                ON admin_audit_logs (resource_type, resource_id, created_at DESC);
                """)
                conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_audit_logs_action
                ON admin_audit_logs (action, created_at DESC);
                """)

                # 16. Admin Login Rate Limits (Phase R2.4 multi-worker atomic fallback)
                conn.execute("""
                CREATE TABLE IF NOT EXISTS admin_login_rate_limits (
                    bucket_key TEXT PRIMARY KEY,
                    fail_count INTEGER NOT NULL DEFAULT 0,
                    window_started_at REAL NOT NULL,
                    locked_until REAL NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL
                );
                """)
                conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_admin_login_rl_locked
                ON admin_login_rate_limits (locked_until);
                """)

                # 17. Pass Centers (Bus Pass Appointment Centers - Phase 1)
                conn.execute("""
                CREATE TABLE IF NOT EXISTS pass_centers (
                    center_id TEXT PRIMARY KEY,
                    code TEXT UNIQUE NOT NULL,
                    name TEXT NOT NULL,
                    address TEXT NOT NULL,
                    contact_masked TEXT,
                    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
                    open_time TEXT NOT NULL,
                    close_time TEXT NOT NULL,
                    working_days_json TEXT NOT NULL DEFAULT '[0,1,2,3,4,5]',
                    slot_duration_minutes INTEGER NOT NULL CHECK (slot_duration_minutes > 0),
                    default_slot_capacity INTEGER NOT NULL CHECK (default_slot_capacity > 0),
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """)
                conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_pass_centers_active
                ON pass_centers (is_active, code);
                """)

                # 18. Pass Slots (Slot Inventory & Capacity Rules - Phase 1)
                conn.execute("""
                CREATE TABLE IF NOT EXISTS pass_slots (
                    slot_id TEXT PRIMARY KEY,
                    center_id TEXT NOT NULL REFERENCES pass_centers(center_id) ON DELETE RESTRICT,
                    slot_date TEXT NOT NULL,
                    start_time TEXT NOT NULL,
                    end_time TEXT NOT NULL,
                    capacity INTEGER NOT NULL CHECK (capacity > 0),
                    is_blocked INTEGER NOT NULL DEFAULT 0 CHECK (is_blocked IN (0, 1)),
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE (center_id, slot_date, start_time)
                );
                """)
                conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_pass_slots_center_date
                ON pass_slots (center_id, slot_date, start_time);
                """)
                conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_pass_slots_availability
                ON pass_slots (slot_date, is_blocked, center_id);
                """)

                # 19. Pass Bookings (Centralized Appointment Records - Phase 1)
                conn.execute("""
                CREATE TABLE IF NOT EXISTS pass_bookings (
                    booking_id TEXT PRIMARY KEY,
                    booking_ref TEXT UNIQUE NOT NULL,
                    idempotency_key TEXT UNIQUE NOT NULL,
                    center_id TEXT NOT NULL REFERENCES pass_centers(center_id) ON DELETE RESTRICT,
                    slot_id TEXT NOT NULL REFERENCES pass_slots(slot_id) ON DELETE RESTRICT,
                    call_id TEXT,
                    source_channel TEXT NOT NULL,
                    pass_category TEXT NOT NULL,
                    applicant_name TEXT NOT NULL,
                    phone_hash TEXT NOT NULL,
                    phone_masked TEXT NOT NULL,
                    phone_verified INTEGER NOT NULL DEFAULT 0 CHECK (phone_verified IN (0, 1)),
                    language TEXT NOT NULL DEFAULT 'mr-IN',
                    status TEXT NOT NULL CHECK (
                        status IN ('HOLD', 'CONFIRMED', 'CHECKED_IN', 'COMPLETED', 'CANCELLED', 'NO_SHOW', 'EXPIRED')
                    ),
                    hold_expires_at TEXT,
                    created_by_user_id TEXT,
                    notes TEXT,
                    cancellation_reason TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    confirmed_at TEXT,
                    completed_at TEXT,
                    cancelled_at TEXT
                );
                """)
                conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_pass_bookings_slot_status
                ON pass_bookings (slot_id, status, hold_expires_at);
                """)
                conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_pass_bookings_center_status
                ON pass_bookings (center_id, status, created_at DESC);
                """)
                conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_pass_bookings_phone_status
                ON pass_bookings (phone_hash, status);
                """)
                conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_pass_bookings_created_at
                ON pass_bookings (created_at DESC);
                """)
                conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_pass_bookings_hold_expiry
                ON pass_bookings (status, hold_expires_at);
                """)
                conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_pass_bookings_call_id
                ON pass_bookings (call_id);
                """)

                # 20. Pass Booking History (Immutable Lifecycle Audit Trail - Phase 1)
                conn.execute("""
                CREATE TABLE IF NOT EXISTS pass_booking_history (
                    history_id TEXT PRIMARY KEY,
                    booking_id TEXT NOT NULL REFERENCES pass_bookings(booking_id) ON DELETE CASCADE,
                    from_status TEXT,
                    to_status TEXT NOT NULL,
                    action TEXT NOT NULL,
                    actor_type TEXT NOT NULL,
                    actor_user_id TEXT,
                    actor_username TEXT,
                    notes TEXT,
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL
                );
                """)
                conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_pass_booking_history_booking
                ON pass_booking_history (booking_id, created_at ASC);
                """)

                # Safe non-destructive additive migrations for all admin & booking tables
                admin_table_migrations = {
                    "admin_users": [
                        ("email", "TEXT"),
                        ("is_active", "INTEGER NOT NULL DEFAULT 1"),
                        ("last_login_at", "TEXT"),
                    ],
                    "admin_sessions": [
                        ("revoked", "INTEGER NOT NULL DEFAULT 0"),
                        ("ip_address", "TEXT"),
                        ("user_agent", "TEXT"),
                        ("last_seen_at", "TEXT"),
                    ],
                    "complaints": [
                        ("call_id", "TEXT"),
                        ("caller_masked", "TEXT"),
                        ("route_number", "TEXT"),
                        ("stop_name", "TEXT"),
                        ("assigned_to_user_id", "TEXT"),
                        ("sla_breached", "INTEGER NOT NULL DEFAULT 0"),
                        ("resolution_notes", "TEXT"),
                        ("created_by_user_id", "TEXT"),
                        ("resolved_at", "TEXT"),
                        ("closed_at", "TEXT"),
                    ],
                    "complaint_history": [
                        ("from_status", "TEXT"),
                        ("actor_user_id", "TEXT"),
                        ("actor_username", "TEXT"),
                        ("assigned_to_user_id", "TEXT"),
                        ("notes", "TEXT"),
                    ],
                    "query_intelligence_items": [
                        ("source_ref_id", "TEXT"),
                        ("call_id", "TEXT"),
                        ("detected_intent", "TEXT"),
                        ("suggested_intent", "TEXT"),
                        ("language", "TEXT"),
                        ("confidence", "REAL"),
                        ("reviewer_user_id", "TEXT"),
                        ("review_notes", "TEXT"),
                        ("reviewed_at", "TEXT"),
                    ],
                    "incidents": [
                        ("assigned_to_user_id", "TEXT"),
                        ("mitigated_at", "TEXT"),
                        ("resolved_at", "TEXT"),
                        ("closed_at", "TEXT"),
                        ("resolution_summary", "TEXT"),
                        ("created_by_user_id", "TEXT"),
                    ],
                    "incident_updates": [
                        ("from_status", "TEXT"),
                        ("severity", "TEXT"),
                        ("actor_user_id", "TEXT"),
                        ("actor_username", "TEXT"),
                    ],
                    "admin_audit_logs": [
                        ("actor_user_id", "TEXT"),
                        ("actor_username", "TEXT"),
                        ("actor_role", "TEXT"),
                        ("resource_id", "TEXT"),
                        ("ip_address", "TEXT"),
                        ("correlation_id", "TEXT"),
                        ("details_json", "TEXT NOT NULL DEFAULT '{}'"),
                    ],
                    "pass_centers": [
                        ("contact_masked", "TEXT"),
                        ("is_active", "INTEGER NOT NULL DEFAULT 1"),
                        ("working_days_json", "TEXT NOT NULL DEFAULT '[0,1,2,3,4,5]'"),
                    ],
                    "pass_slots": [
                        ("is_blocked", "INTEGER NOT NULL DEFAULT 0"),
                    ],
                    "pass_bookings": [
                        ("call_id", "TEXT"),
                        ("phone_verified", "INTEGER NOT NULL DEFAULT 0"),
                        ("language", "TEXT NOT NULL DEFAULT 'mr-IN'"),
                        ("hold_expires_at", "TEXT"),
                        ("created_by_user_id", "TEXT"),
                        ("notes", "TEXT"),
                        ("cancellation_reason", "TEXT"),
                        ("confirmed_at", "TEXT"),
                        ("completed_at", "TEXT"),
                        ("cancelled_at", "TEXT"),
                    ],
                    "pass_booking_history": [
                        ("from_status", "TEXT"),
                        ("actor_user_id", "TEXT"),
                        ("actor_username", "TEXT"),
                        ("notes", "TEXT"),
                        ("metadata_json", "TEXT NOT NULL DEFAULT '{}'"),
                    ],
                }
                for tbl_name, col_defs in admin_table_migrations.items():
                    cur.execute(f"PRAGMA table_info({tbl_name});")
                    present_cols = {row["name"] for row in cur.fetchall()}
                    for col_name, col_type in col_defs:
                        if col_name not in present_cols:
                            conn.execute(f"ALTER TABLE {tbl_name} ADD COLUMN {col_name} {col_type};")

    def get_connected_count(self, caller_hash: str, ist_date: str) -> int:
        """Returns the current connected call count for a caller on a given IST date."""
        conn = self._get_connection()
        try:
            cur = conn.cursor()
            cur.execute(
                "SELECT connected_count FROM daily_call_counters WHERE caller_hash=? AND ist_date=?",
                (caller_hash, ist_date)
            )
            row = cur.fetchone()
            return int(row["connected_count"]) if row else 0
        finally:
            conn.close()

    def record_call(
        self,
        call_id: str,
        provider: str = "webrtc",
        from_number: str = "web_caller",
        to_number: str = "citylinc",
        status: str = "completed",
        duration_seconds: float = 0.0,
        transcription: str = ""
    ) -> bool:
        """Records completed call metrics for reporting and audit."""
        now_iso = get_utc_now().isoformat()
        conn = self._get_connection()
        try:
            with conn:
                conn.execute("""
                INSERT OR REPLACE INTO call_records (
                    record_id, provider_call_id, caller_hash, caller_masked,
                    ist_date, status, duration_seconds, termination_reason,
                    idempotency_key, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    str(uuid.uuid4()), call_id, from_number, from_number,
                    now_iso[:10], status, float(duration_seconds), transcription,
                    f"rec_{call_id}_{now_iso}", now_iso, now_iso
                ))
            
            # Sync to PostgreSQL Supabase
            rec_uuid = str(uuid.uuid4())
            self._sync_to_postgres("""
                INSERT INTO call_records (
                    record_id, provider_call_id, caller_hash, caller_masked,
                    ist_date, status, duration_seconds, termination_reason,
                    idempotency_key, created_at, updated_at
                ) VALUES (
                    :record_id, :provider_call_id, :caller_hash, :caller_masked,
                    :ist_date, :status, :duration_seconds, :termination_reason,
                    :idempotency_key, :created_at, :updated_at
                ) ON CONFLICT (provider_call_id) DO UPDATE SET
                    status = EXCLUDED.status,
                    duration_seconds = EXCLUDED.duration_seconds,
                    termination_reason = EXCLUDED.termination_reason,
                    updated_at = EXCLUDED.updated_at
            """, {
                "record_id": rec_uuid,
                "provider_call_id": call_id,
                "caller_hash": from_number,
                "caller_masked": from_number,
                "ist_date": now_iso[:10],
                "status": status,
                "duration_seconds": float(duration_seconds),
                "termination_reason": transcription,
                "idempotency_key": f"rec_{call_id}_{now_iso}",
                "created_at": now_iso,
                "updated_at": now_iso
            })
            return True
        except Exception as e:
            logger.debug(f"[CallStorage] Failed to record call: {e}")
            return False
        finally:
            conn.close()

    def record_incoming_attempt(
        self,
        provider_call_id: str,
        caller_hash: str,
        caller_masked: str,
        ist_date: str
    ) -> bool:
        """
        Idempotently logs an incoming call attempt before connection.
        Does NOT increment the connected call counter.
        """
        now_iso = get_utc_now().isoformat()
        conn = self._get_connection()
        try:
            with conn:
                conn.execute("""
                INSERT OR IGNORE INTO call_records (
                    record_id, provider_call_id, caller_hash, caller_masked,
                    ist_date, status, idempotency_key, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'initiated', ?, ?, ?)
                """, (
                    str(uuid.uuid4()), provider_call_id, caller_hash, caller_masked,
                    ist_date, f"init_{provider_call_id}", now_iso, now_iso
                ))
            return True
        except Exception as e:
            logger.error(f"[CallStorage] Failed to log incoming attempt: {e}")
            return False
        finally:
            conn.close()

    def atomic_check_and_register_connected(
        self,
        provider_call_id: str,
        caller_hash: str,
        caller_masked: str,
        ist_date: str,
        max_limit: int = 3,
        duration_limit_sec: int = 180
    ) -> Tuple[bool, int, str]:
        """
        Atomically enforces the daily limit and registers a successfully connected call.
        
        Guarantees:
        - Atomic check and increment via BEGIN IMMEDIATE.
        - Strict limit of max_limit (3). Concurrent 4th calls will fail atomically.
        - Idempotency: duplicate webhooks for the same provider_call_id do not increment again.
        
        Returns:
            (allowed: bool, current_count: int, status_code: str)
            status_code in ('connected', 'already_registered', 'daily_limit_exceeded', 'database_error')
        """
        now_utc = get_utc_now()
        now_iso = now_utc.isoformat()
        deadline_iso = (now_utc + timedelta(seconds=duration_limit_sec)).isoformat()

        conn = self._get_connection()
        try:
            # BEGIN IMMEDIATE locks the database for writing immediately, preventing concurrent races
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.cursor()

            # Check empty/terminal idempotency before limit evaluation
            cur.execute(
                "SELECT status, connected_at FROM call_records WHERE provider_call_id=?",
                (provider_call_id,)
            )
            existing_call = cur.fetchone()
            if existing_call and existing_call["status"] in ("connected", "completed", "timeout"):
                # Already counted in this call's lifetime!
                cur.execute(
                    "SELECT connected_count FROM daily_call_counters WHERE caller_hash=? AND ist_date=?",
                    (caller_hash, ist_date)
                )
                cnt_row = cur.fetchone()
                existing_cnt = cnt_row["connected_count"] if cnt_row else 1
                conn.rollback()
                return True, existing_cnt, "already_registered"

            if existing_call and existing_call["status"] == "rejected_limit":
                cur.execute(
                    "SELECT connected_count FROM daily_call_counters WHERE caller_hash=? AND ist_date=?",
                    (caller_hash, ist_date)
                )
                cnt_row = cur.fetchone()
                existing_cnt = int(cnt_row["connected_count"]) if cnt_row else max_limit
                conn.rollback()
                return False, existing_cnt, "daily_limit_exceeded"

            if existing_call and existing_call["status"] in self.TERMINAL_CALL_STATUSES:
                cur.execute(
                    "SELECT connected_count FROM daily_call_counters WHERE caller_hash=? AND ist_date=?",
                    (caller_hash, ist_date)
                )
                cnt_row = cur.fetchone()
                existing_cnt = int(cnt_row["connected_count"]) if cnt_row else 0
                conn.rollback()
                return False, existing_cnt, "already_terminated"

            # 2. Check current connected count for today in IST
            cur.execute(
                "SELECT connected_count FROM daily_call_counters WHERE caller_hash=? AND ist_date=?",
                (caller_hash, ist_date)
            )
            count_row = cur.fetchone()
            current_count = int(count_row["connected_count"]) if count_row else 0

            # 3. Enforce maximum limit (3)
            if current_count >= max_limit:
                # Limit reached! Record rejection in audit log
                if existing_call:
                    cur.execute("""
                    UPDATE call_records 
                    SET status='rejected_limit',
                        termination_reason='daily_limit_exceeded',
                        disconnected_at=COALESCE(disconnected_at, ?),
                        duration_seconds=0.0,
                        updated_at=?
                    WHERE provider_call_id=?
                    """, (now_iso, now_iso, provider_call_id))
                else:
                    cur.execute("""
                    INSERT INTO call_records (
                        record_id, provider_call_id, caller_hash, caller_masked,
                        ist_date, status, disconnected_at, duration_seconds,
                        termination_reason, idempotency_key, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 'rejected_limit', ?, 0.0, 'daily_limit_exceeded', ?, ?, ?)
                    """, (
                        str(uuid.uuid4()), provider_call_id, caller_hash, caller_masked,
                        ist_date, now_iso, f"reject_{provider_call_id}", now_iso, now_iso
                    ))
                conn.commit()
                return False, current_count, "daily_limit_exceeded"

            # 4. Under limit: Increment count atomically
            new_count = current_count + 1
            cur.execute("""
            INSERT INTO daily_call_counters (caller_hash, ist_date, connected_count, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(caller_hash, ist_date) DO UPDATE SET
                connected_count = ?,
                updated_at = ?
            """, (caller_hash, ist_date, new_count, now_iso, new_count, now_iso))

            # 5. Record connected call with 180s deadline
            if existing_call:
                cur.execute("""
                UPDATE call_records 
                SET status='connected', connected_at=?, deadline_at=?, updated_at=?
                WHERE provider_call_id=?
                """, (now_iso, deadline_iso, now_iso, provider_call_id))
            else:
                cur.execute("""
                INSERT INTO call_records (
                    record_id, provider_call_id, caller_hash, caller_masked,
                    ist_date, status, connected_at, deadline_at, idempotency_key, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'connected', ?, ?, ?, ?, ?)
                """, (
                    str(uuid.uuid4()), provider_call_id, caller_hash, caller_masked,
                    ist_date, now_iso, deadline_iso, f"conn_{provider_call_id}", now_iso, now_iso
                ))

            conn.commit()
            return True, new_count, "connected"

        except Exception as e:
            conn.rollback()
            logger.error(f"[CallStorage] Atomic check/increment failure: {e}", exc_info=True)
            # Fail closed: reject on database failure to prevent unauthorized bypass
            return False, max_limit, "database_error"
        finally:
            conn.close()

    def record_precheck_rejection(
        self,
        provider_call_id: str,
        caller_hash: str,
        caller_masked: str,
        ist_date: str,
        termination_reason: str = "daily_limit_exceeded",
        status: str = "rejected_limit",
    ) -> bool:
        """
        Records a pre-connection rejection (e.g. daily limit or invalid caller) as a terminal state
        so rejected attempts never remain falsely marked as active 'initiated' calls.
        Preserves any existing connected or terminal record idempotently.
        """
        if not provider_call_id:
            return False
        now_iso = get_utc_now().isoformat()
        target_status = status if status in ("rejected_limit", "failed", "abandoned") else "rejected_limit"
        conn = self._get_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.cursor()
            cur.execute(
                "SELECT status FROM call_records WHERE provider_call_id=?",
                (provider_call_id,),
            )
            existing = cur.fetchone()
            if existing:
                if existing["status"] == "connected" or existing["status"] in self.TERMINAL_CALL_STATUSES:
                    conn.rollback()
                    return True
                cur.execute(
                    """
                    UPDATE call_records
                    SET status=?,
                        termination_reason=?,
                        disconnected_at=COALESCE(disconnected_at, ?),
                        duration_seconds=0.0,
                        updated_at=?
                    WHERE provider_call_id=?
                    """,
                    (target_status, termination_reason, now_iso, now_iso, provider_call_id),
                )
            else:
                cur.execute(
                    """
                    INSERT INTO call_records (
                        record_id, provider_call_id, caller_hash, caller_masked,
                        ist_date, status, disconnected_at, duration_seconds,
                        termination_reason, idempotency_key, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 0.0, ?, ?, ?, ?)
                    """,
                    (
                        str(uuid.uuid4()),
                        provider_call_id,
                        caller_hash,
                        caller_masked,
                        ist_date,
                        target_status,
                        now_iso,
                        termination_reason,
                        f"reject_{provider_call_id}",
                        now_iso,
                        now_iso,
                    ),
                )
            conn.commit()
            return True
        except Exception as e:
            conn.rollback()
            logger.error(f"[CallStorage] Failed to record pre-check rejection for {provider_call_id}: {e}")
            return False
        finally:
            conn.close()

    def record_call_termination(
        self,
        provider_call_id: str,
        termination_reason: str = "normal_hangup",
        terminated_at: Optional[datetime] = None,
        max_bounded_duration: Optional[float] = None,
    ) -> Tuple[bool, float, str]:
        """
        Records the disconnect or terminal transition of a call.
        Calculates bounded, non-negative duration using authoritative connected_at/deadline_at
        timestamps and preserves valid terminal states idempotently.

        Returns:
            (success: bool, actual_duration_seconds: float, status_code: str)
        """
        now_utc = get_utc_now()
        now_iso = now_utc.isoformat()
        effective_end = terminated_at or now_utc
        if effective_end.tzinfo is None:
            effective_end = effective_end.replace(tzinfo=timezone.utc)
        else:
            effective_end = effective_end.astimezone(timezone.utc)

        conn = self._get_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.cursor()

            cur.execute(
                "SELECT status, connected_at, deadline_at, duration_seconds FROM call_records WHERE provider_call_id=?",
                (provider_call_id,)
            )
            row = cur.fetchone()
            if not row:
                conn.rollback()
                return False, 0.0, "call_not_found"

            # Idempotency check: preserve any existing valid terminal state
            if row["status"] in self.TERMINAL_CALL_STATUSES:
                conn.rollback()
                return True, float(row["duration_seconds"] or 0.0), "already_terminated"

            final_status = self._resolve_terminal_status(row["status"], termination_reason)
            conn_dt = _parse_utc_iso(row["connected_at"])
            deadline_dt = _parse_utc_iso(row["deadline_at"])

            # Calculate authoritative bounded duration without negative or unbounded drift
            duration = 0.0
            if conn_dt is not None:
                if effective_end < conn_dt:
                    effective_end = conn_dt
                raw_elapsed = max(0.0, (effective_end - conn_dt).total_seconds())
                duration = raw_elapsed

                if final_status == "timeout":
                    if deadline_dt is not None and deadline_dt >= conn_dt:
                        deadline_window = max(0.0, (deadline_dt - conn_dt).total_seconds())
                        if raw_elapsed > deadline_window:
                            duration = deadline_window
                            effective_end = deadline_dt
                    elif max_bounded_duration is not None:
                        cap = max(0.0, float(max_bounded_duration))
                        if raw_elapsed > cap:
                            duration = cap
                            effective_end = conn_dt + timedelta(seconds=cap)
            elif row["status"] == "initiated":
                duration = 0.0

            cur.execute("""
            UPDATE call_records 
            SET status=?, disconnected_at=?, duration_seconds=?, termination_reason=?, updated_at=?
            WHERE provider_call_id=?
            """, (final_status, effective_end.isoformat(), duration, termination_reason, now_iso, provider_call_id))

            conn.commit()
            return True, duration, "terminated"

        except Exception as e:
            conn.rollback()
            logger.error(f"[CallStorage] Failed to record call termination: {e}")
            return False, 0.0, "database_error"
        finally:
            conn.close()

    def expire_stale_initiated_calls(self, max_age_seconds: int = 900) -> int:
        """
        Transitions stale unconnected 'initiated' attempts older than max_age_seconds to 'abandoned'
        with 0.0s duration. Only affects rows whose created_at precedes the cutoff.
        """
        now_utc = get_utc_now()
        cutoff_iso = (now_utc - timedelta(seconds=max(1, int(max_age_seconds)))).isoformat()
        now_iso = now_utc.isoformat()
        conn = self._get_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.cursor()
            cur.execute(
                """
                UPDATE call_records
                SET status='abandoned',
                    disconnected_at=COALESCE(disconnected_at, ?),
                    duration_seconds=0.0,
                    termination_reason='stale_initiated_timeout',
                    updated_at=?
                WHERE status='initiated' AND created_at <= ?
                """,
                (now_iso, now_iso, cutoff_iso),
            )
            updated = int(cur.rowcount or 0)
            conn.commit()
            return updated
        except Exception as e:
            conn.rollback()
            logger.error(f"[CallStorage] Failed expiring stale initiated calls: {e}")
            return 0
        finally:
            conn.close()

    def get_active_connected_calls(self) -> List[Dict[str, Any]]:
        """
        Retrieves all currently active connected calls.
        Used on server startup to resume or expire duration timers.
        """
        conn = self._get_connection()
        try:
            cur = conn.cursor()
            cur.execute(
                "SELECT provider_call_id, connected_at, deadline_at FROM call_records WHERE status='connected'"
            )
            rows = cur.fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def get_expired_connected_calls(self) -> List[Dict[str, Any]]:
        """
        Retrieves all currently connected calls whose deadline_at has passed.
        Used by the database watchdog for multi-worker safe call termination.
        """
        now_iso = get_utc_now().isoformat()
        conn = self._get_connection()
        try:
            cur = conn.cursor()
            cur.execute(
                "SELECT provider_call_id, caller_hash, caller_masked, connected_at, deadline_at "
                "FROM call_records WHERE status='connected' AND deadline_at IS NOT NULL AND deadline_at <= ?",
                (now_iso,)
            )
            rows = cur.fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def prune_old_records(self, days: int = 60) -> int:
        """
        Prunes call records and daily counters older than the specified retention period.
        Performs incremental vacuum to reclaim database pages.
        Returns the count of purged call records.
        """
        cutoff_dt = get_utc_now() - timedelta(days=days)
        cutoff_iso = cutoff_dt.isoformat()
        cutoff_ist_date = cutoff_dt.strftime("%Y-%m-%d")

        conn = self._get_connection()
        try:
            with conn:
                cur = conn.cursor()
                cur.execute("DELETE FROM call_records WHERE created_at < ?", (cutoff_iso,))
                deleted_count = cur.rowcount
                cur.execute("DELETE FROM daily_call_counters WHERE ist_date < ?", (cutoff_ist_date,))
            try:
                conn.execute("PRAGMA incremental_vacuum;")
            except Exception:
                pass
            logger.info(f"[CallStorage] Pruned {deleted_count} call records older than {days} days.")
            return deleted_count
        finally:
            conn.close()

    def get_call_record(self, provider_call_id: str) -> Optional[Dict[str, Any]]:
        """Retrieves a single call record by provider call ID for audit inspection."""
        conn = self._get_connection()
        try:
            cur = conn.cursor()
            cur.execute("SELECT * FROM call_records WHERE provider_call_id=?", (provider_call_id,))
            row = cur.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def save_turn(
        self,
        call_id: str,
        turn_index: int,
        role: str,
        user_text: str = "",
        bot_response: str = "",
        speech_text: str = "",
        language: str = "mr-IN",
        intent: Optional[str] = None,
        latency_ms: float = 0.0
    ) -> bool:
        """
        Durably stores a conversational turn for audit, QA, and supervisor dashboard.
        """
        now_iso = get_utc_now().isoformat()
        t_id = str(uuid.uuid4())
        conn = self._get_connection()
        try:
            with conn:
                conn.execute("""
                INSERT INTO call_transcripts (
                    id, call_id, turn_index, role, user_text, bot_response,
                    speech_text, language, intent, latency_ms, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    t_id, call_id, turn_index, role, user_text, bot_response,
                    speech_text, language, intent, float(latency_ms), now_iso
                ))
            
            # Replicate to Supabase PostgreSQL
            self._sync_to_postgres("""
                INSERT INTO call_transcripts (
                    id, call_id, turn_index, role, user_text, bot_response,
                    speech_text, language, intent, latency_ms, created_at
                ) VALUES (
                    :id, :call_id, :turn_index, :role, :user_text, :bot_response,
                    :speech_text, :language, :intent, :latency_ms, :created_at
                )
            """, {
                "id": t_id, "call_id": call_id, "turn_index": turn_index, "role": role,
                "user_text": user_text, "bot_response": bot_response, "speech_text": speech_text,
                "language": language, "intent": intent, "latency_ms": float(latency_ms),
                "created_at": now_iso
            })
            return True
        except Exception as e:
            logger.error(f"[CallStorage] Failed to save turn {turn_index} for call {call_id}: {e}")
            return False
        finally:
            conn.close()

    def update_recording_url(self, provider_call_id: str, recording_url: str) -> bool:
        """
        Updates the Exotel audio recording URL for a completed call.
        """
        now_iso = get_utc_now().isoformat()
        conn = self._get_connection()
        try:
            with conn:
                conn.execute("""
                UPDATE call_records
                SET recording_url=?, updated_at=?
                WHERE provider_call_id=?
                """, (recording_url, now_iso, provider_call_id))
            logger.info(f"[CallStorage] Updated recording URL for {provider_call_id}: {recording_url}")
            
            # Replicate to Supabase PostgreSQL
            self._sync_to_postgres("""
                UPDATE call_records
                SET recording_url = :recording_url, updated_at = :updated_at
                WHERE provider_call_id = :provider_call_id
            """, {
                "recording_url": recording_url,
                "updated_at": now_iso,
                "provider_call_id": provider_call_id
            })
            return True
        except Exception as e:
            logger.error(f"[CallStorage] Failed to update recording URL for {provider_call_id}: {e}")
            return False
        finally:
            conn.close()

    def update_call_metadata(
        self,
        provider_call_id: str,
        stream_sid: Optional[str] = None,
        detected_language: Optional[str] = None
    ) -> bool:
        """Updates runtime carrier metadata (stream_sid, detected_language)."""
        now_iso = get_utc_now().isoformat()
        conn = self._get_connection()
        try:
            with conn:
                if stream_sid and detected_language:
                    conn.execute("""
                    UPDATE call_records
                    SET stream_sid=?, detected_language=?, updated_at=?
                    WHERE provider_call_id=?
                    """, (stream_sid, detected_language, now_iso, provider_call_id))
                elif stream_sid:
                    conn.execute("""
                    UPDATE call_records
                    SET stream_sid=?, updated_at=?
                    WHERE provider_call_id=?
                    """, (stream_sid, now_iso, provider_call_id))
                elif detected_language:
                    conn.execute("""
                    UPDATE call_records
                    SET detected_language=?, updated_at=?
                    WHERE provider_call_id=?
                    """, (detected_language, now_iso, provider_call_id))
            
            # Replicate metadata to Supabase PostgreSQL
            if stream_sid and detected_language:
                self._sync_to_postgres("""
                    UPDATE call_records
                    SET stream_sid = :stream_sid, detected_language = :detected_language, updated_at = :updated_at
                    WHERE provider_call_id = :provider_call_id
                """, {"stream_sid": stream_sid, "detected_language": detected_language, "updated_at": now_iso, "provider_call_id": provider_call_id})
            elif stream_sid:
                self._sync_to_postgres("""
                    UPDATE call_records
                    SET stream_sid = :stream_sid, updated_at = :updated_at
                    WHERE provider_call_id = :provider_call_id
                """, {"stream_sid": stream_sid, "updated_at": now_iso, "provider_call_id": provider_call_id})
            elif detected_language:
                self._sync_to_postgres("""
                    UPDATE call_records
                    SET detected_language = :detected_language, updated_at = :updated_at
                    WHERE provider_call_id = :provider_call_id
                """, {"detected_language": detected_language, "updated_at": now_iso, "provider_call_id": provider_call_id})
            return True
        except Exception as e:
            logger.error(f"[CallStorage] Failed to update call metadata for {provider_call_id}: {e}")
            return False
        finally:
            conn.close()

    def get_call_transcripts(self, provider_call_id: str) -> List[Dict[str, Any]]:
        """Retrieves all turns for a call ordered chronologically."""
        conn = self._get_connection()
        try:
            cur = conn.cursor()
            cur.execute("""
            SELECT id, call_id, turn_index, role, user_text, bot_response,
                   speech_text, language, intent, latency_ms, created_at
            FROM call_transcripts
            WHERE call_id=?
            ORDER BY turn_index ASC
            """, (provider_call_id,))
            rows = cur.fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def get_recent_calls(self, limit: int = 50) -> List[Dict[str, Any]]:
        """
        Retrieves the most recent calls with their metadata, transcript snippet,
        and recording URL for the live supervisor dashboard.
        """
        conn = self._get_connection()
        try:
            cur = conn.cursor()
            cur.execute("""
            SELECT c.record_id, c.provider_call_id, c.caller_masked, c.ist_date,
                   c.status, c.connected_at, c.disconnected_at, c.duration_seconds,
                   c.termination_reason, c.stream_sid, c.detected_language, c.recording_url,
                   c.created_at,
                   COUNT(t.id) as turn_count
            FROM call_records c
            LEFT JOIN call_transcripts t ON c.provider_call_id = t.call_id
            GROUP BY c.provider_call_id
            ORDER BY c.created_at DESC
            LIMIT ?
            """, (limit,))
            rows = cur.fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def get_call_details(self, provider_call_id: str) -> Optional[Dict[str, Any]]:
        """Returns full call record along with its complete transcript history."""
        rec = self.get_call_record(provider_call_id)
        if not rec:
            return None
        transcripts = self.get_call_transcripts(provider_call_id)
        rec["transcripts"] = transcripts
        return rec

    def get_dashboard_metrics(self) -> Dict[str, Any]:
        """Calculates live KPI metrics for telephony operations."""
        today_ist = get_ist_business_date()
        conn = self._get_connection()
        try:
            cur = conn.cursor()
            cur.execute("""
            SELECT 
                COUNT(*) as total_calls,
                SUM(CASE WHEN status IN ('connected', 'completed', 'timeout') THEN 1 ELSE 0 END) as connected_calls,
                SUM(CASE WHEN status = 'rejected_limit' THEN 1 ELSE 0 END) as limit_rejections,
                AVG(CASE WHEN duration_seconds > 0 THEN duration_seconds ELSE NULL END) as avg_duration,
                SUM(duration_seconds) as total_duration
            FROM call_records
            WHERE ist_date=?
            """, (today_ist,))
            row = cur.fetchone()

            cur.execute("""
            SELECT detected_language, COUNT(*) as cnt
            FROM call_records
            WHERE ist_date=? AND status IN ('connected', 'completed', 'timeout')
            GROUP BY detected_language
            """, (today_ist,))
            lang_rows = cur.fetchall()
            lang_dist = {r["detected_language"] or "mr-IN": r["cnt"] for r in lang_rows}

            return {
                "ist_date": today_ist,
                "total_calls_today": row["total_calls"] or 0 if row else 0,
                "connected_calls_today": row["connected_calls"] or 0 if row else 0,
                "limit_rejections_today": row["limit_rejections"] or 0 if row else 0,
                "avg_duration_seconds": round(row["avg_duration"] or 0.0, 1) if row and row["avg_duration"] else 0.0,
                "total_duration_seconds": round(row["total_duration"] or 0.0, 1) if row and row["total_duration"] else 0.0,
                "languages": lang_dist
            }
        finally:
            conn.close()

    # =========================================================================
    # Phase 6: Post-Call Evaluator & Semantic Corrections Cache Methods
    # =========================================================================

    def save_call_evaluation(
        self,
        call_id: str,
        overall_rating: str,
        satisfaction_score: int,
        summary: str,
        breakdowns_count: int,
        eval_details: Any = None,
        eval_details_json: Any = None
    ) -> str:
        """Stores LLM-as-a-judge evaluation results for a completed call."""
        eval_id = str(uuid.uuid4())
        now_iso = get_utc_now().isoformat()
        target_details = eval_details if eval_details is not None else eval_details_json
        if isinstance(target_details, str):
            details_str = target_details
        else:
            details_str = json.dumps(target_details or {}, ensure_ascii=False)
        conn = self._get_connection()
        try:
            with conn:
                conn.execute("""
                INSERT OR REPLACE INTO call_evaluations (
                    evaluation_id, call_id, overall_rating, satisfaction_score,
                    summary, breakdowns_count, eval_details_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    eval_id, call_id, overall_rating, int(satisfaction_score),
                    summary, int(breakdowns_count), details_str, now_iso
                ))
            return eval_id
        finally:
            conn.close()

    def get_call_evaluation(self, call_id: str) -> Optional[Dict[str, Any]]:
        """Retrieves evaluation report for a specific call."""
        conn = self._get_connection()
        try:
            cur = conn.cursor()
            cur.execute("SELECT * FROM call_evaluations WHERE call_id=? ORDER BY created_at DESC LIMIT 1", (call_id,))
            row = cur.fetchone()
            if not row:
                return None
            res = dict(row)
            try:
                res["eval_details"] = json.loads(res["eval_details_json"])
            except Exception:
                res["eval_details"] = {}
            return res
        finally:
            conn.close()

    def get_recent_evaluations(self, limit: int = 50) -> List[Dict[str, Any]]:
        """Retrieves recent evaluation reports."""
        conn = self._get_connection()
        try:
            cur = conn.cursor()
            cur.execute("""
            SELECT e.*, c.duration_seconds, c.caller_masked
            FROM call_evaluations e
            LEFT JOIN call_records c ON e.call_id = c.provider_call_id
            ORDER BY e.created_at DESC
            LIMIT ?
            """, (limit,))
            rows = cur.fetchall()
            results = []
            for r in rows:
                item = dict(r)
                try:
                    item["eval_details"] = json.loads(item.get("eval_details_json") or "{}")
                except Exception:
                    item["eval_details"] = {}
                results.append(item)
            return results
        finally:
            conn.close()

    def save_semantic_correction(
        self,
        user_utterance: str,
        normalized_utterance: str,
        detected_intent: Optional[str],
        corrected_intent: str,
        corrected_slots: Optional[Dict[str, Any]] = None,
        source_call_id: Optional[str] = None,
        confidence: float = 1.0,
        status: str = "pending_approval"
    ) -> str:
        """
        Saves or updates a candidate semantic intent correction in the dynamic corrections cache.
        Defaults to 'pending_approval' to ensure Human-in-the-Loop supervision.
        """
        correction_id = str(uuid.uuid4())
        now_iso = get_utc_now().isoformat()
        slots_str = json.dumps(corrected_slots or {}, ensure_ascii=False)
        conn = self._get_connection()
        try:
            with conn:
                conn.execute("""
                INSERT INTO semantic_corrections_cache (
                    correction_id, user_utterance, normalized_utterance,
                    detected_intent, corrected_intent, corrected_slots_json,
                    source_call_id, confidence, status, hit_count, created_at, last_hit_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, NULL)
                ON CONFLICT(normalized_utterance) DO UPDATE SET
                    corrected_intent=excluded.corrected_intent,
                    corrected_slots_json=excluded.corrected_slots_json,
                    confidence=excluded.confidence,
                    status=excluded.status,
                    source_call_id=excluded.source_call_id
                """, (
                    correction_id, user_utterance.strip(), normalized_utterance.strip(),
                    detected_intent, corrected_intent, slots_str,
                    source_call_id, float(confidence), status, now_iso
                ))
            return correction_id
        finally:
            conn.close()

    def approve_semantic_correction(self, identifier: str) -> bool:
        """
        Human-in-the-Loop Gate:
        Supervisor approves a mined correction, moving it to 'approved' for live production use.
        """
        conn = self._get_connection()
        try:
            with conn:
                cur = conn.execute("""
                UPDATE semantic_corrections_cache
                SET status = 'approved'
                WHERE correction_id = ? OR normalized_utterance = ?
                """, (identifier, identifier))
                return cur.rowcount > 0
        finally:
            conn.close()

    def reject_semantic_correction(self, identifier: str) -> bool:
        """
        Human-in-the-Loop Gate:
        Supervisor rejects a candidate correction, preventing it from ever being loaded.
        """
        conn = self._get_connection()
        try:
            with conn:
                cur = conn.execute("""
                UPDATE semantic_corrections_cache
                SET status = 'rejected'
                WHERE correction_id = ? OR normalized_utterance = ?
                """, (identifier, identifier))
                return cur.rowcount > 0
        finally:
            conn.close()

    def get_semantic_correction(self, normalized_utterance: str) -> Optional[Dict[str, Any]]:
        """Looks up a dynamic correction for an utterance."""
        conn = self._get_connection()
        try:
            cur = conn.cursor()
            cur.execute(
                "SELECT * FROM semantic_corrections_cache WHERE normalized_utterance=?",
                (normalized_utterance.strip(),)
            )
            row = cur.fetchone()
            if not row:
                return None
            res = dict(row)
            try:
                res["corrected_slots"] = json.loads(res.get("corrected_slots_json") or "{}")
            except Exception:
                res["corrected_slots"] = {}
            return res
        finally:
            conn.close()

    def get_all_semantic_corrections(self, status: Optional[str] = None) -> List[Dict[str, Any]]:
        """Returns semantic corrections, optionally filtered by status ('approved', 'pending_approval', 'rejected')."""
        conn = self._get_connection()
        try:
            cur = conn.cursor()
            if status:
                cur.execute(
                    "SELECT * FROM semantic_corrections_cache WHERE status=? ORDER BY hit_count DESC, created_at DESC",
                    (status,)
                )
            else:
                cur.execute("SELECT * FROM semantic_corrections_cache ORDER BY hit_count DESC, created_at DESC")
            rows = cur.fetchall()
            results = []
            for r in rows:
                item = dict(r)
                try:
                    item["corrected_slots"] = json.loads(item.get("corrected_slots_json") or "{}")
                except Exception:
                    item["corrected_slots"] = {}
                results.append(item)
            return results
        finally:
            conn.close()

    def increment_correction_hit(self, identifier: str):
        """Increments hit counter when a learned correction successfully guides an interaction."""
        now_iso = get_utc_now().isoformat()
        conn = self._get_connection()
        try:
            with conn:
                conn.execute("""
                UPDATE semantic_corrections_cache
                SET hit_count = hit_count + 1, last_hit_at = ?
                WHERE correction_id = ? OR normalized_utterance = ?
                """, (now_iso, identifier, identifier))
        finally:
            conn.close()

    # Convenient method aliases for developer API consistency
    save_correction = save_semantic_correction
    get_all_corrections = get_all_semantic_corrections
    get_correction_for_utterance = get_semantic_correction

    # =========================================================================
    # Admin Console Operations: Users, Sessions & Append-Only Audit Logs (M1)
    # =========================================================================

    _ADMIN_USER_PUBLIC_COLS = (
        "user_id, username, email, full_name, role, is_active, "
        "created_at, updated_at, last_login_at"
    )
    _ADMIN_USER_ALL_COLS = (
        "user_id, username, email, full_name, password_hash, role, is_active, "
        "created_at, updated_at, last_login_at"
    )

    @staticmethod
    def _format_admin_user(
        row: Optional[sqlite3.Row],
        include_password_hash: bool = False,
    ) -> Optional[Dict[str, Any]]:
        if not row:
            return None
        item = dict(row)
        item["is_active"] = bool(item.get("is_active", 0))
        if not include_password_hash:
            item.pop("password_hash", None)
        return item

    def create_admin_user(
        self,
        username: str,
        full_name: str,
        password_hash: str,
        role: str,
        email: Optional[str] = None,
        is_active: bool = True,
        user_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Creates a new admin user. Raises ValueError on duplicate username/email."""
        uid = user_id or str(uuid.uuid4())
        now_iso = get_utc_now().isoformat()
        username_clean = username.strip()
        full_name_clean = full_name.strip()
        email_clean = email.strip() if email and email.strip() else None
        active_int = 1 if is_active else 0

        conn = self._get_connection()
        try:
            with conn:
                conn.execute(
                    """
                    INSERT INTO admin_users (
                        user_id, username, email, full_name, password_hash,
                        role, is_active, created_at, updated_at, last_login_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                    """,
                    (
                        uid,
                        username_clean,
                        email_clean,
                        full_name_clean,
                        password_hash,
                        role,
                        active_int,
                        now_iso,
                        now_iso,
                    ),
                )
        except sqlite3.IntegrityError as exc:
            raise ValueError(f"Admin user conflict: {exc}") from exc
        finally:
            conn.close()

        created = self.get_admin_user_by_id(uid, include_password_hash=False)
        assert created is not None
        return created

    def get_admin_user_by_id(
        self,
        user_id: str,
        include_password_hash: bool = False,
    ) -> Optional[Dict[str, Any]]:
        cols = self._ADMIN_USER_ALL_COLS if include_password_hash else self._ADMIN_USER_PUBLIC_COLS
        conn = self._get_connection()
        try:
            cur = conn.cursor()
            cur.execute(f"SELECT {cols} FROM admin_users WHERE user_id = ?", (user_id,))
            return self._format_admin_user(cur.fetchone(), include_password_hash=include_password_hash)
        finally:
            conn.close()

    def get_admin_user_by_username(
        self,
        username: str,
        include_password_hash: bool = False,
    ) -> Optional[Dict[str, Any]]:
        cols = self._ADMIN_USER_ALL_COLS if include_password_hash else self._ADMIN_USER_PUBLIC_COLS
        conn = self._get_connection()
        try:
            cur = conn.cursor()
            cur.execute(f"SELECT {cols} FROM admin_users WHERE username = ?", (username.strip(),))
            return self._format_admin_user(cur.fetchone(), include_password_hash=include_password_hash)
        finally:
            conn.close()

    def get_admin_user_by_email(
        self,
        email: str,
        include_password_hash: bool = False,
    ) -> Optional[Dict[str, Any]]:
        if not email or not email.strip():
            return None
        cols = self._ADMIN_USER_ALL_COLS if include_password_hash else self._ADMIN_USER_PUBLIC_COLS
        conn = self._get_connection()
        try:
            cur = conn.cursor()
            cur.execute(f"SELECT {cols} FROM admin_users WHERE LOWER(email) = LOWER(?)", (email.strip(),))
            return self._format_admin_user(cur.fetchone(), include_password_hash=include_password_hash)
        finally:
            conn.close()

    def list_admin_users(
        self,
        role: Optional[str] = None,
        is_active: Optional[bool] = None,
        search: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
    ) -> Dict[str, Any]:
        clauses: List[str] = []
        params: List[Any] = []

        if role:
            clauses.append("role = ?")
            params.append(role)
        if is_active is not None:
            clauses.append("is_active = ?")
            params.append(1 if is_active else 0)
        if search and search.strip():
            like_q = f"%{search.strip().lower()}%"
            clauses.append("(LOWER(username) LIKE ? OR LOWER(full_name) LIKE ? OR LOWER(COALESCE(email, '')) LIKE ?)")
            params.extend([like_q, like_q, like_q])

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        conn = self._get_connection()
        try:
            cur = conn.cursor()
            cur.execute(f"SELECT COUNT(*) AS cnt FROM admin_users {where_sql}", params)
            total = int(cur.fetchone()["cnt"])
            cur.execute(
                f"""
                SELECT {self._ADMIN_USER_PUBLIC_COLS}
                FROM admin_users
                {where_sql}
                ORDER BY created_at DESC, username ASC
                LIMIT ? OFFSET ?
                """,
                [*params, int(limit), int(offset)],
            )
            items = [
                self._format_admin_user(r, include_password_hash=False)
                for r in cur.fetchall()
            ]
            return {
                "items": items,
                "total": total,
                "limit": int(limit),
                "offset": int(offset),
            }
        finally:
            conn.close()

    def count_admin_users(
        self,
        role: Optional[str] = None,
        is_active: Optional[bool] = None,
    ) -> int:
        clauses: List[str] = []
        params: List[Any] = []
        if role:
            clauses.append("role = ?")
            params.append(role)
        if is_active is not None:
            clauses.append("is_active = ?")
            params.append(1 if is_active else 0)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        conn = self._get_connection()
        try:
            cur = conn.cursor()
            cur.execute(f"SELECT COUNT(*) AS cnt FROM admin_users {where_sql}", params)
            return int(cur.fetchone()["cnt"])
        finally:
            conn.close()

    def update_admin_user(
        self,
        user_id: str,
        full_name: Optional[str] = None,
        email: Optional[str] = None,
        role: Optional[str] = None,
        is_active: Optional[bool] = None,
        password_hash: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        updates: List[str] = []
        params: List[Any] = []

        if full_name is not None:
            updates.append("full_name = ?")
            params.append(full_name.strip())
        if email is not None:
            updates.append("email = ?")
            params.append(email.strip() if email.strip() else None)
        if role is not None:
            updates.append("role = ?")
            params.append(role)
        if is_active is not None:
            updates.append("is_active = ?")
            params.append(1 if is_active else 0)
        if password_hash is not None:
            updates.append("password_hash = ?")
            params.append(password_hash)

        if not updates:
            return self.get_admin_user_by_id(user_id, include_password_hash=False)

        now_iso = get_utc_now().isoformat()
        updates.append("updated_at = ?")
        params.append(now_iso)
        params.append(user_id)

        conn = self._get_connection()
        in_tx = False
        try:
            conn.execute("BEGIN IMMEDIATE;")
            in_tx = True
            cur = conn.cursor()
            cur.execute("SELECT role, is_active FROM admin_users WHERE user_id = ?", (user_id,))
            existing_row = cur.fetchone()
            if not existing_row:
                conn.execute("ROLLBACK;")
                in_tx = False
                return None

            is_demoting_or_deactivating_super_admin = (
                existing_row["role"] == "SUPER_ADMIN"
                and int(existing_row["is_active"] or 0) == 1
                and (is_active is False or (role is not None and role != "SUPER_ADMIN"))
            )
            if is_demoting_or_deactivating_super_admin:
                cur.execute(
                    "SELECT COUNT(*) AS cnt FROM admin_users WHERE role = 'SUPER_ADMIN' AND is_active = 1 AND user_id != ?",
                    (user_id,),
                )
                other_active = int((cur.fetchone() or {"cnt": 0})["cnt"] or 0)
                if other_active <= 0:
                    raise ValueError("Cannot deactivate or demote the last active SUPER_ADMIN")

            cur.execute(
                f"UPDATE admin_users SET {', '.join(updates)} WHERE user_id = ?",
                params,
            )
            conn.execute("COMMIT;")
            in_tx = False
        except sqlite3.IntegrityError as exc:
            if in_tx:
                conn.execute("ROLLBACK;")
            raise ValueError(f"Admin user conflict: {exc}") from exc
        except Exception:
            if in_tx:
                conn.execute("ROLLBACK;")
            raise
        finally:
            conn.close()

        return self.get_admin_user_by_id(user_id, include_password_hash=False)

    def touch_admin_user_login(self, user_id: str) -> None:
        now_iso = get_utc_now().isoformat()
        conn = self._get_connection()
        try:
            with conn:
                conn.execute(
                    "UPDATE admin_users SET last_login_at = ?, updated_at = ? WHERE user_id = ?",
                    (now_iso, now_iso, user_id),
                )
        finally:
            conn.close()

    def bootstrap_admin_user_if_absent(
        self,
        username: str,
        password_hash: str,
        email: Optional[str] = None,
        full_name: str = "System Super Administrator",
        role: str = "SUPER_ADMIN",
    ) -> Optional[Dict[str, Any]]:
        """
        Atomically seeds the initial SUPER_ADMIN only when admin_users is empty.
        Never overwrites or modifies existing admin users.
        """
        now_iso = get_utc_now().isoformat()
        uid = str(uuid.uuid4())
        email_clean = email.strip() if email and email.strip() else None
        conn = self._get_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.cursor()
            cur.execute("SELECT COUNT(*) AS cnt FROM admin_users")
            if int(cur.fetchone()["cnt"]) > 0:
                conn.rollback()
                return None

            cur.execute(
                """
                INSERT INTO admin_users (
                    user_id, username, email, full_name, password_hash,
                    role, is_active, created_at, updated_at, last_login_at
                ) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, NULL)
                """,
                (
                    uid,
                    username.strip(),
                    email_clean,
                    full_name.strip(),
                    password_hash,
                    role,
                    now_iso,
                    now_iso,
                ),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

        return self.get_admin_user_by_id(uid, include_password_hash=False)

    def create_admin_session(
        self,
        user_id: str,
        token_jti: str,
        expires_at: str,
        ip_address: Optional[str] = None,
        user_agent: Optional[str] = None,
        session_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        sid = session_id or str(uuid.uuid4())
        now_iso = get_utc_now().isoformat()
        conn = self._get_connection()
        try:
            with conn:
                conn.execute(
                    """
                    INSERT INTO admin_sessions (
                        session_id, user_id, token_jti, revoked, expires_at,
                        ip_address, user_agent, created_at, last_seen_at
                    ) VALUES (?, ?, ?, 0, ?, ?, ?, ?, ?)
                    """,
                    (sid, user_id, token_jti, expires_at, ip_address, user_agent, now_iso, now_iso),
                )
        finally:
            conn.close()

        created = self.get_admin_session(sid, token_jti=token_jti)
        assert created is not None
        return created

    def get_admin_session(
        self,
        session_id: str,
        token_jti: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        conn = self._get_connection()
        try:
            cur = conn.cursor()
            if token_jti is not None:
                cur.execute(
                    "SELECT * FROM admin_sessions WHERE session_id = ? AND token_jti = ?",
                    (session_id, token_jti),
                )
            else:
                cur.execute("SELECT * FROM admin_sessions WHERE session_id = ?", (session_id,))
            row = cur.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def get_admin_session_by_id(self, session_id: str) -> Optional[Dict[str, Any]]:
        return self.get_admin_session(session_id=session_id)

    def get_admin_session_by_jti(self, token_jti: str) -> Optional[Dict[str, Any]]:
        conn = self._get_connection()
        try:
            cur = conn.cursor()
            cur.execute("SELECT * FROM admin_sessions WHERE token_jti = ?", (token_jti,))
            row = cur.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def touch_admin_session(self, session_id: str) -> bool:
        now_iso = get_utc_now().isoformat()
        conn = self._get_connection()
        try:
            with conn:
                cur = conn.execute(
                    "UPDATE admin_sessions SET last_seen_at = ? WHERE session_id = ? AND revoked = 0",
                    (now_iso, session_id),
                )
                return cur.rowcount > 0
        finally:
            conn.close()

    def revoke_admin_session(
        self,
        session_id: Optional[str] = None,
        token_jti: Optional[str] = None,
    ) -> bool:
        if not session_id and not token_jti:
            return False
        conn = self._get_connection()
        try:
            with conn:
                if session_id and token_jti:
                    cur = conn.execute(
                        "UPDATE admin_sessions SET revoked = 1 WHERE session_id = ? AND token_jti = ?",
                        (session_id, token_jti),
                    )
                elif session_id:
                    cur = conn.execute(
                        "UPDATE admin_sessions SET revoked = 1 WHERE session_id = ?",
                        (session_id,),
                    )
                else:
                    cur = conn.execute(
                        "UPDATE admin_sessions SET revoked = 1 WHERE token_jti = ?",
                        (token_jti,),
                    )
                return cur.rowcount > 0
        finally:
            conn.close()

    def revoke_user_admin_sessions(self, user_id: str) -> int:
        conn = self._get_connection()
        try:
            with conn:
                cur = conn.execute(
                    "UPDATE admin_sessions SET revoked = 1 WHERE user_id = ? AND revoked = 0",
                    (user_id,),
                )
                return int(cur.rowcount)
        finally:
            conn.close()

    def append_audit_log(
        self,
        action: str,
        resource_type: str,
        method: str,
        path: str,
        status_code: int,
        actor_user_id: Optional[str] = None,
        actor_username: Optional[str] = None,
        actor_role: Optional[str] = None,
        resource_id: Optional[str] = None,
        ip_address: Optional[str] = None,
        correlation_id: Optional[str] = None,
        details: Optional[Dict[str, Any]] = None,
    ) -> str:
        """Strictly append-only write to admin_audit_logs."""
        audit_id = str(uuid.uuid4())
        now_iso = get_utc_now().isoformat()
        details_str = json.dumps(details or {}, ensure_ascii=False)
        conn = self._get_connection()
        try:
            with conn:
                conn.execute(
                    """
                    INSERT INTO admin_audit_logs (
                        audit_id, actor_user_id, actor_username, actor_role,
                        action, resource_type, resource_id, method, path,
                        status_code, ip_address, correlation_id, details_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        audit_id,
                        actor_user_id,
                        actor_username,
                        actor_role,
                        action,
                        resource_type,
                        resource_id,
                        method.upper(),
                        path,
                        int(status_code),
                        ip_address,
                        correlation_id,
                        details_str,
                        now_iso,
                    ),
                )
            return audit_id
        finally:
            conn.close()

    @staticmethod
    def _build_audit_filter_clause(
        actor: Optional[str] = None,
        action: Optional[str] = None,
        resource_type: Optional[str] = None,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
    ) -> Tuple[str, List[Any]]:
        clauses: List[str] = []
        params: List[Any] = []

        if actor and actor.strip():
            actor_clean = actor.strip()
            clauses.append("(LOWER(COALESCE(actor_username, '')) LIKE ? OR actor_user_id = ?)")
            params.extend([f"%{actor_clean.lower()}%", actor_clean])
        if action and action.strip():
            clauses.append("UPPER(action) = UPPER(?)")
            params.append(action.strip())
        if resource_type and resource_type.strip():
            clauses.append("LOWER(resource_type) = LOWER(?)")
            params.append(resource_type.strip())
        if date_from and date_from.strip():
            df = date_from.strip()
            if len(df) == 10:
                clauses.append("substr(created_at, 1, 10) >= ?")
            else:
                clauses.append("created_at >= ?")
            params.append(df)
        if date_to and date_to.strip():
            dt = date_to.strip()
            if len(dt) == 10:
                clauses.append("substr(created_at, 1, 10) <= ?")
            else:
                clauses.append("created_at <= ?")
            params.append(dt)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        return where_sql, params

    @staticmethod
    def _format_audit_row(row: sqlite3.Row) -> Dict[str, Any]:
        item = dict(row)
        try:
            item["details"] = json.loads(item.get("details_json") or "{}")
        except Exception:
            item["details"] = {}
        return item

    def query_audit_logs(
        self,
        actor: Optional[str] = None,
        action: Optional[str] = None,
        resource_type: Optional[str] = None,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> Dict[str, Any]:
        where_sql, params = self._build_audit_filter_clause(
            actor=actor,
            action=action,
            resource_type=resource_type,
            date_from=date_from,
            date_to=date_to,
        )
        conn = self._get_connection()
        try:
            cur = conn.cursor()
            cur.execute(f"SELECT COUNT(*) AS cnt FROM admin_audit_logs {where_sql}", params)
            total = int(cur.fetchone()["cnt"])
            cur.execute(
                f"""
                SELECT audit_id, actor_user_id, actor_username, actor_role,
                       action, resource_type, resource_id, method, path,
                       status_code, ip_address, correlation_id, details_json, created_at
                FROM admin_audit_logs
                {where_sql}
                ORDER BY created_at DESC, rowid DESC
                LIMIT ? OFFSET ?
                """,
                [*params, int(limit), int(offset)],
            )
            items = [self._format_audit_row(r) for r in cur.fetchall()]
            return {
                "items": items,
                "total": total,
                "limit": int(limit),
                "offset": int(offset),
            }
        finally:
            conn.close()

    def export_audit_logs(
        self,
        actor: Optional[str] = None,
        action: Optional[str] = None,
        resource_type: Optional[str] = None,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
        limit: int = 5000,
    ) -> List[Dict[str, Any]]:
        res = self.query_audit_logs(
            actor=actor,
            action=action,
            resource_type=resource_type,
            date_from=date_from,
            date_to=date_to,
            limit=limit,
            offset=0,
        )
        return res["items"]

    # =========================================================================
    # Admin Console Operations: Calls, Overview, Analytics & Query Intel (M2)
    # =========================================================================

    @staticmethod
    def _validate_iso_date_str(date_str: str, param_name: str) -> str:
        val = (date_str or "").strip()
        try:
            datetime.strptime(val[:10], "%Y-%m-%d")
        except Exception as exc:
            raise ValueError(f"Invalid {param_name} date format '{date_str}'. Expected YYYY-MM-DD.") from exc
        if len(val) < 10 or not val[:4].isdigit():
            raise ValueError(f"Invalid {param_name} date format '{date_str}'. Expected YYYY-MM-DD.")
        return val[:10]

    def get_admin_overview(self, days: int = 7) -> Dict[str, Any]:
        """Aggregates real SQLite KPIs, charts, recent entities, and SLA counts for Module 1."""
        today_ist = get_ist_business_date()
        now_iso = get_utc_now().isoformat()
        conn = self._get_connection()
        try:
            cur = conn.cursor()

            # Sync SLA breach markers idempotently on open overdue complaints
            cur.execute(
                """
                UPDATE complaints
                SET sla_breached = 1
                WHERE sla_breached = 0
                  AND status NOT IN ('RESOLVED', 'CLOSED')
                  AND sla_due_at < ?
                """,
                (now_iso,),
            )
            conn.commit()

            cur.execute(
                """
                SELECT
                    COUNT(*) AS total_calls,
                    SUM(CASE WHEN ist_date = ? THEN 1 ELSE 0 END) AS calls_today,
                    SUM(CASE WHEN status = 'connected' THEN 1 ELSE 0 END) AS active_calls,
                    SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) AS completed_calls,
                    SUM(CASE WHEN status IN ('failed', 'rejected_limit', 'error', 'abandoned', 'timeout') THEN 1 ELSE 0 END) AS failed_calls,
                    SUM(CASE WHEN status IN ('rejected_limit', 'abandoned') THEN 1 ELSE 0 END) AS rejected_calls,
                    AVG(CASE WHEN duration_seconds > 0 THEN duration_seconds ELSE NULL END) AS avg_duration
                FROM call_records
                """,
                (today_ist,),
            )
            c_row = cur.fetchone()
            total_calls = int(c_row["total_calls"] or 0) if c_row else 0
            calls_today = int(c_row["calls_today"] or 0) if c_row else 0
            active_calls = int(c_row["active_calls"] or 0) if c_row else 0
            completed_calls = int(c_row["completed_calls"] or 0) if c_row else 0
            failed_calls = int(c_row["failed_calls"] or 0) if c_row else 0
            rejected_calls = int(c_row["rejected_calls"] or 0) if c_row else 0
            avg_duration = round(float(c_row["avg_duration"] or 0.0), 1) if c_row and c_row["avg_duration"] else 0.0

            cur.execute("SELECT status, COUNT(*) AS cnt FROM call_records GROUP BY status")
            status_breakdown = {str(r["status"] or "unknown"): int(r["cnt"]) for r in cur.fetchall()}

            cur.execute(
                """
                SELECT
                    COUNT(*) AS total_complaints,
                    SUM(CASE WHEN status NOT IN ('RESOLVED', 'CLOSED') THEN 1 ELSE 0 END) AS open_complaints,
                    SUM(CASE WHEN status IN ('NEW', 'UNDER_REVIEW', 'ASSIGNED', 'IN_PROGRESS') THEN 1 ELSE 0 END) AS pending_complaints,
                    SUM(CASE WHEN status IN ('RESOLVED', 'CLOSED') THEN 1 ELSE 0 END) AS resolved_complaints,
                    SUM(CASE WHEN sla_breached = 1 OR (status NOT IN ('RESOLVED', 'CLOSED') AND sla_due_at < ?) THEN 1 ELSE 0 END) AS sla_breached_complaints
                FROM complaints
                """,
                (now_iso,),
            )
            cmp_row = cur.fetchone()
            total_complaints = int(cmp_row["total_complaints"] or 0) if cmp_row else 0
            open_complaints = int(cmp_row["open_complaints"] or 0) if cmp_row else 0
            pending_complaints = int(cmp_row["pending_complaints"] or 0) if cmp_row else 0
            resolved_complaints = int(cmp_row["resolved_complaints"] or 0) if cmp_row else 0
            sla_breached_complaints = int(cmp_row["sla_breached_complaints"] or 0) if cmp_row else 0

            cur.execute(
                """
                SELECT
                    COUNT(*) AS total_incidents,
                    SUM(CASE WHEN status NOT IN ('RESOLVED', 'CLOSED') THEN 1 ELSE 0 END) AS open_incidents
                FROM incidents
                """
            )
            inc_row = cur.fetchone()
            total_incidents = int(inc_row["total_incidents"] or 0) if inc_row else 0
            open_incidents = int(inc_row["open_incidents"] or 0) if inc_row else 0

            cur.execute(
                "SELECT COUNT(*) AS cnt FROM query_intelligence_items WHERE UPPER(status) = 'PENDING'"
            )
            qi_direct = int(cur.fetchone()["cnt"] or 0)
            cur.execute(
                "SELECT COUNT(*) AS cnt FROM semantic_corrections_cache WHERE LOWER(status) = 'pending_approval'"
            )
            qi_corr = int(cur.fetchone()["cnt"] or 0)
            pending_qi = qi_direct + qi_corr

            cur.execute("SELECT COUNT(*) AS cnt FROM active_sessions")
            db_active_sessions = int(cur.fetchone()["cnt"] or 0)

            cur.execute(
                """
                SELECT
                    ist_date AS date,
                    COUNT(*) AS total,
                    SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) AS completed,
                    SUM(CASE WHEN status != 'completed' THEN 1 ELSE 0 END) AS other
                FROM call_records
                GROUP BY ist_date
                ORDER BY ist_date DESC
                LIMIT ?
                """,
                (max(1, min(int(days), 90)),),
            )
            volume_chart = [dict(r) for r in reversed(cur.fetchall())]

            cur.execute(
                """
                SELECT COALESCE(detected_language, 'mr-IN') AS language, COUNT(*) AS count
                FROM call_records
                GROUP BY COALESCE(detected_language, 'mr-IN')
                ORDER BY count DESC
                """
            )
            language_distribution = {str(r["language"]): int(r["count"]) for r in cur.fetchall()}

            cur.execute(
                """
                SELECT COALESCE(intent, 'unknown') AS intent, COUNT(*) AS count
                FROM call_transcripts
                GROUP BY COALESCE(intent, 'unknown')
                ORDER BY count DESC
                LIMIT 12
                """
            )
            intent_distribution = {str(r["intent"]): int(r["count"]) for r in cur.fetchall()}

            cur.execute("SELECT status, COUNT(*) AS count FROM complaints GROUP BY status")
            complaint_status_dist = {str(r["status"]): int(r["count"]) for r in cur.fetchall()}

            cur.execute(
                """
                SELECT record_id, provider_call_id, caller_masked, ist_date, status,
                       duration_seconds, detected_language, created_at
                FROM call_records
                ORDER BY created_at DESC
                LIMIT 8
                """
            )
            recent_calls = [dict(r) for r in cur.fetchall()]

            cur.execute(
                """
                SELECT complaint_id, ticket_number, category, priority, status, title,
                       route_number, stop_name, sla_due_at, sla_breached, created_at
                FROM complaints
                WHERE status NOT IN ('RESOLVED', 'CLOSED')
                ORDER BY CASE priority WHEN 'CRITICAL' THEN 1 WHEN 'HIGH' THEN 2 WHEN 'MEDIUM' THEN 3 ELSE 4 END,
                         created_at DESC
                LIMIT 8
                """
            )
            priority_complaints = [dict(r) for r in cur.fetchall()]

            return {
                "ist_date": today_ist,
                "total_calls": total_calls,
                "total_calls_today": calls_today,
                "active_calls": active_calls,
                "completed_calls": completed_calls,
                "failed_calls": failed_calls,
                "rejected_calls": rejected_calls,
                "avg_duration_seconds": avg_duration,
                "total_complaints": total_complaints,
                "open_complaints": open_complaints,
                "pending_complaints": pending_complaints,
                "resolved_complaints": resolved_complaints,
                "sla_breached_complaints": sla_breached_complaints,
                "total_incidents": total_incidents,
                "open_incidents": open_incidents,
                "pending_query_intelligence": pending_qi,
                "db_active_sessions": db_active_sessions,
                "status_breakdown": status_breakdown,
                "complaint_status_distribution": complaint_status_dist,
                "language_distribution": language_distribution,
                "intent_distribution": intent_distribution,
                "volume_chart": volume_chart,
                "recent_calls": recent_calls,
                "priority_complaints": priority_complaints,
            }
        finally:
            conn.close()

    def get_admin_analytics(
        self,
        days: int = 30,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Computes real SQLite aggregations for calls, intents, languages, durations & SLA."""
        if date_from is not None:
            date_from = self._validate_iso_date_str(date_from, "date_from")
        if date_to is not None:
            date_to = self._validate_iso_date_str(date_to, "date_to")
        if date_from and date_to and date_from > date_to:
            raise ValueError(f"date_from ({date_from}) must not be after date_to ({date_to}).")

        if not date_from and not date_to:
            if days < 1:
                raise ValueError("days must be >= 1")
            days_clamped = min(int(days), 365)
            cutoff = (get_utc_now() - timedelta(days=days_clamped - 1)).strftime("%Y-%m-%d")
        else:
            cutoff = date_from

        clauses: List[str] = []
        params: List[Any] = []
        if cutoff:
            clauses.append("COALESCE(ist_date, substr(created_at, 1, 10)) >= ?")
            params.append(cutoff)
        if date_to:
            clauses.append("COALESCE(ist_date, substr(created_at, 1, 10)) <= ?")
            params.append(date_to)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""

        cmp_clauses: List[str] = []
        cmp_params: List[Any] = []
        if cutoff:
            cmp_clauses.append("substr(created_at, 1, 10) >= ?")
            cmp_params.append(cutoff)
        if date_to:
            cmp_clauses.append("substr(created_at, 1, 10) <= ?")
            cmp_params.append(date_to)
        cmp_where = f"WHERE {' AND '.join(cmp_clauses)}" if cmp_clauses else ""

        now_iso = get_utc_now().isoformat()
        conn = self._get_connection()
        try:
            cur = conn.cursor()

            cur.execute(
                f"""
                SELECT
                    COUNT(*) AS total_calls,
                    SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) AS completed_calls,
                    SUM(CASE WHEN status IN ('failed', 'rejected_limit', 'error', 'abandoned', 'timeout') THEN 1 ELSE 0 END) AS failed_calls,
                    SUM(CASE WHEN status = 'abandoned' THEN 1 ELSE 0 END) AS abandoned_calls,
                    AVG(CASE WHEN duration_seconds > 0 THEN duration_seconds ELSE NULL END) AS avg_duration,
                    MIN(CASE WHEN duration_seconds > 0 THEN duration_seconds ELSE NULL END) AS min_duration,
                    MAX(CASE WHEN duration_seconds > 0 THEN duration_seconds ELSE NULL END) AS max_duration
                FROM call_records
                {where_sql}
                """,
                params,
            )
            agg = cur.fetchone()
            total_calls = int(agg["total_calls"] or 0) if agg else 0
            completed_calls = int(agg["completed_calls"] or 0) if agg else 0
            failed_calls = int(agg["failed_calls"] or 0) if agg else 0
            abandoned_calls = int(agg["abandoned_calls"] or 0) if agg else 0
            avg_duration = round(float(agg["avg_duration"] or 0.0), 2) if agg and agg["avg_duration"] is not None else 0.0
            min_duration = round(float(agg["min_duration"] or 0.0), 2) if agg and agg["min_duration"] is not None else None
            max_duration = round(float(agg["max_duration"] or 0.0), 2) if agg and agg["max_duration"] is not None else None

            completion_rate = round((completed_calls / total_calls) * 100.0, 2) if total_calls > 0 else 0.0

            cur.execute(
                f"""
                SELECT
                    COALESCE(ist_date, substr(created_at, 1, 10)) AS date,
                    COUNT(*) AS total_calls,
                    SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) AS completed_calls,
                    SUM(CASE WHEN status != 'completed' THEN 1 ELSE 0 END) AS failed_or_rejected_calls,
                    AVG(CASE WHEN duration_seconds > 0 THEN duration_seconds ELSE NULL END) AS avg_duration_seconds
                FROM call_records
                {where_sql}
                GROUP BY COALESCE(ist_date, substr(created_at, 1, 10))
                ORDER BY date ASC
                """,
                params,
            )
            daily_trends = [
                {
                    "date": r["date"],
                    "total_calls": int(r["total_calls"] or 0),
                    "completed_calls": int(r["completed_calls"] or 0),
                    "failed_or_rejected_calls": int(r["failed_or_rejected_calls"] or 0),
                    "avg_duration_seconds": round(float(r["avg_duration_seconds"] or 0.0), 1) if r["avg_duration_seconds"] is not None else 0.0,
                }
                for r in cur.fetchall()
            ]

            cur.execute(
                f"""
                SELECT COALESCE(detected_language, 'unknown') AS language, COUNT(*) AS count
                FROM call_records
                {where_sql}
                GROUP BY COALESCE(detected_language, 'unknown')
                ORDER BY count DESC
                """,
                params,
            )
            language_distribution = [
                {"language": str(r["language"]), "count": int(r["count"])}
                for r in cur.fetchall()
            ]

            turn_where = ""
            if clauses:
                turn_where = f"WHERE t.call_id IN (SELECT provider_call_id FROM call_records {where_sql})"

            cur.execute(
                f"""
                SELECT
                    COALESCE(t.intent, 'unknown') AS intent,
                    COUNT(*) AS count,
                    AVG(t.latency_ms) AS avg_latency_ms
                FROM call_transcripts t
                {turn_where}
                GROUP BY COALESCE(t.intent, 'unknown')
                ORDER BY count DESC
                """,
                params,
            )
            intent_rows = cur.fetchall()
            intent_distribution = [
                {
                    "intent": str(r["intent"]),
                    "count": int(r["count"]),
                    "avg_latency_ms": round(float(r["avg_latency_ms"] or 0.0), 1) if r["avg_latency_ms"] is not None else None,
                }
                for r in intent_rows
            ]
            total_turns = sum(r["count"] for r in intent_distribution)
            fallback_turns = sum(
                r["count"] for r in intent_distribution
                if r["intent"] in ("out_of_domain", "unknown", "ambiguous", "general", "fallback", "unrecognized")
            )
            fallback_rate = round((fallback_turns / total_turns) * 100.0, 2) if total_turns > 0 else 0.0

            cur.execute(
                f"""
                SELECT AVG(t.latency_ms) AS avg_lat, MAX(t.latency_ms) AS max_lat
                FROM call_transcripts t
                {turn_where}
                """,
                params,
            )
            lat_row = cur.fetchone()
            avg_turn_latency = round(float(lat_row["avg_lat"]), 2) if lat_row and lat_row["avg_lat"] is not None else None

            cur.execute(
                f"""
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN status IN ('RESOLVED', 'CLOSED') THEN 1 ELSE 0 END) AS resolved,
                    SUM(CASE WHEN sla_breached = 1 OR (status NOT IN ('RESOLVED', 'CLOSED') AND sla_due_at < ?) THEN 1 ELSE 0 END) AS breached
                FROM complaints
                {cmp_where}
                """,
                [now_iso, *cmp_params],
            )
            c_agg = cur.fetchone()
            cmp_total = int(c_agg["total"] or 0) if c_agg else 0
            cmp_resolved = int(c_agg["resolved"] or 0) if c_agg else 0
            cmp_breached = int(c_agg["breached"] or 0) if c_agg else 0
            sla_compliance_rate = round(((cmp_total - cmp_breached) / cmp_total) * 100.0, 2) if cmp_total > 0 else 100.0

            cur.execute(
                f"SELECT category, COUNT(*) AS count FROM complaints {cmp_where} GROUP BY category ORDER BY count DESC",
                cmp_params,
            )
            complaint_categories = [{"category": str(r["category"]), "count": int(r["count"])} for r in cur.fetchall()]

            cur.execute(
                f"""
                SELECT COUNT(*) AS pending_qi
                FROM query_intelligence_items
                WHERE UPPER(status) = 'PENDING'
                """
            )
            qi_pending = int(cur.fetchone()["pending_qi"] or 0)

            cur.execute(
                f"""
                SELECT
                    COUNT(*) AS eval_count,
                    AVG(satisfaction_score) AS avg_satisfaction,
                    SUM(breakdowns_count) AS total_breakdowns
                FROM call_evaluations
                """
            )
            ev_row = cur.fetchone()
            eval_count = int(ev_row["eval_count"] or 0) if ev_row else 0
            avg_sat = round(float(ev_row["avg_satisfaction"]), 2) if ev_row and ev_row["avg_satisfaction"] is not None else None
            total_breakdowns = int(ev_row["total_breakdowns"] or 0) if ev_row else 0

            return {
                "filters": {"days": days, "date_from": cutoff, "date_to": date_to},
                "total_calls": total_calls,
                "completed_calls": completed_calls,
                "failed_calls": failed_calls,
                "abandoned_calls": abandoned_calls,
                "completion_rate": completion_rate,
                "fallback_rate": fallback_rate,
                "avg_duration_seconds": avg_duration,
                "min_duration_seconds": min_duration,
                "max_duration_seconds": max_duration,
                "avg_turn_latency_ms": avg_turn_latency,
                "daily_trends": daily_trends,
                "trends": daily_trends,
                "language_distribution": language_distribution,
                "intent_distribution": intent_distribution,
                "complaint_metrics": {
                    "total": cmp_total,
                    "resolved": cmp_resolved,
                    "breached": cmp_breached,
                    "sla_compliance_rate": sla_compliance_rate,
                    "categories": complaint_categories,
                },
                "sla_compliance_rate": sla_compliance_rate,
                "quality_metrics": {
                    "evaluated_calls": eval_count,
                    "avg_satisfaction_score": avg_sat,
                    "total_breakdowns": total_breakdowns,
                    "pending_qi_reviews": qi_pending,
                },
            }
        finally:
            conn.close()

    def list_admin_calls(
        self,
        status: Optional[str] = None,
        language: Optional[str] = None,
        intent: Optional[str] = None,
        outcome: Optional[str] = None,
        ist_date: Optional[str] = None,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
        q: Optional[str] = None,
        sort_by: str = "created_at",
        sort_order: str = "desc",
        limit: int = 50,
        offset: int = 0,
    ) -> Dict[str, Any]:
        """Lists calls with filters, search across transcripts/metadata, and pagination."""
        clauses: List[str] = []
        params: List[Any] = []

        if status and status.strip():
            clauses.append("c.status = ?")
            params.append(status.strip())
        if language and language.strip():
            clauses.append("c.detected_language = ?")
            params.append(language.strip())
        if outcome and outcome.strip():
            clauses.append("(c.termination_reason = ? OR c.status = ?)")
            params.extend([outcome.strip(), outcome.strip()])
        if ist_date and ist_date.strip():
            clauses.append("c.ist_date = ?")
            params.append(ist_date.strip()[:10])
        if date_from and date_from.strip():
            df = self._validate_iso_date_str(date_from, "date_from")
            clauses.append("COALESCE(c.ist_date, substr(c.created_at, 1, 10)) >= ?")
            params.append(df)
        if date_to and date_to.strip():
            dt = self._validate_iso_date_str(date_to, "date_to")
            clauses.append("COALESCE(c.ist_date, substr(c.created_at, 1, 10)) <= ?")
            params.append(dt)
        if intent and intent.strip():
            clauses.append(
                "EXISTS (SELECT 1 FROM call_transcripts ti WHERE ti.call_id = c.provider_call_id AND LOWER(COALESCE(ti.intent, '')) = LOWER(?))"
            )
            params.append(intent.strip())
        if q and q.strip():
            like_q = f"%{q.strip().lower()}%"
            clauses.append(
                "("
                "LOWER(c.provider_call_id) LIKE ? OR "
                "LOWER(COALESCE(c.termination_reason, '')) LIKE ? OR "
                "LOWER(COALESCE(c.summary, '')) LIKE ? OR "
                "EXISTS (SELECT 1 FROM call_transcripts tq WHERE tq.call_id = c.provider_call_id "
                "AND (LOWER(COALESCE(tq.user_text, '')) LIKE ? OR LOWER(COALESCE(tq.bot_response, '')) LIKE ?))"
                ")"
            )
            params.extend([like_q, like_q, like_q, like_q, like_q])

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""

        allowed_sorts = {
            "created_at": "c.created_at",
            "duration_seconds": "c.duration_seconds",
            "status": "c.status",
            "ist_date": "c.ist_date",
        }
        sort_col = allowed_sorts.get(sort_by, "c.created_at")
        sort_dir = "ASC" if str(sort_order).lower() == "asc" else "DESC"

        conn = self._get_connection()
        try:
            cur = conn.cursor()
            cur.execute(f"SELECT COUNT(*) AS cnt FROM call_records c {where_sql}", params)
            total = int(cur.fetchone()["cnt"] or 0)

            cur.execute(
                f"""
                SELECT
                    c.record_id, c.provider_call_id, c.caller_masked, c.ist_date,
                    c.status, c.connected_at, c.disconnected_at, c.duration_seconds,
                    c.termination_reason, c.stream_sid, c.detected_language,
                    c.recording_url, c.summary, c.created_at, c.updated_at,
                    (SELECT COUNT(*) FROM call_transcripts ct WHERE ct.call_id = c.provider_call_id) AS turn_count,
                    (SELECT ct2.intent FROM call_transcripts ct2 WHERE ct2.call_id = c.provider_call_id AND ct2.intent IS NOT NULL ORDER BY ct2.turn_index DESC LIMIT 1) AS primary_intent,
                    (SELECT COUNT(*) FROM complaints cmp WHERE cmp.call_id = c.provider_call_id) AS complaint_count,
                    (SELECT ev.overall_rating FROM call_evaluations ev WHERE ev.call_id = c.provider_call_id ORDER BY ev.created_at DESC LIMIT 1) AS evaluation_rating
                FROM call_records c
                {where_sql}
                ORDER BY {sort_col} {sort_dir}, c.rowid DESC
                LIMIT ? OFFSET ?
                """,
                [*params, int(limit), int(offset)],
            )
            items = [dict(r) for r in cur.fetchall()]
            return {
                "items": items,
                "total": total,
                "limit": int(limit),
                "offset": int(offset),
            }
        finally:
            conn.close()

    def get_admin_call_detail(self, provider_call_id: str) -> Optional[Dict[str, Any]]:
        """Fetches call record, chronological turns, evaluation report, and linked complaints."""
        rec = self.get_call_record(provider_call_id)
        if not rec:
            return None
        transcripts = self.get_call_transcripts(provider_call_id)
        evaluation = self.get_call_evaluation(provider_call_id)

        conn = self._get_connection()
        try:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT complaint_id, ticket_number, call_id, caller_masked, category, priority,
                       status, title, route_number, stop_name, assigned_to_user_id,
                       sla_due_at, sla_breached, created_at, updated_at
                FROM complaints
                WHERE call_id = ?
                ORDER BY created_at DESC
                """,
                (provider_call_id,),
            )
            linked_complaints = [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()

        rec["transcripts"] = transcripts
        rec["evaluation"] = evaluation
        rec["complaints"] = linked_complaints
        return rec

    def sync_query_intelligence_items(self) -> Dict[str, Any]:
        """Idempotently scans OOD/ambiguous transcripts & low-score evaluations into query_intelligence_items."""
        now_iso = get_utc_now().isoformat()
        added = 0
        scanned = 0
        conn = self._get_connection()
        try:
            cur = conn.cursor()

            # 1. Scan unresolved / out_of_domain / ambiguous / general turns
            cur.execute(
                """
                SELECT id, call_id, user_text, bot_response, language, intent, created_at
                FROM call_transcripts
                WHERE user_text IS NOT NULL AND TRIM(user_text) != ''
                  AND (intent IS NULL OR LOWER(intent) IN ('out_of_domain', 'unknown', 'general', 'ambiguous', 'unrecognized', 'fallback'))
                ORDER BY created_at DESC
                LIMIT 500
                """
            )
            turn_rows = cur.fetchall()
            for row in turn_rows:
                scanned += 1
                ref_id = str(row["id"])
                cur.execute(
                    "SELECT 1 FROM query_intelligence_items WHERE source_type='transcript' AND source_ref_id=?",
                    (ref_id,),
                )
                if cur.fetchone():
                    continue
                intent_val = (row["intent"] or "unknown").lower()
                category = "out_of_domain" if intent_val == "out_of_domain" else ("ambiguous" if intent_val in ("general", "ambiguous") else "unknown_intent")
                item_id = f"qi-tr-{uuid.uuid4().hex[:12]}"
                cur.execute(
                    """
                    INSERT INTO query_intelligence_items (
                        item_id, source_type, source_ref_id, call_id, utterance,
                        detected_intent, suggested_intent, language, confidence,
                        category, status, created_at, updated_at
                    ) VALUES (?, 'transcript', ?, ?, ?, ?, NULL, ?, 0.45, ?, 'PENDING', ?, ?)
                    """,
                    (
                        item_id,
                        ref_id,
                        row["call_id"],
                        str(row["user_text"]).strip(),
                        row["intent"],
                        row["language"] or "mr-IN",
                        category,
                        now_iso,
                        now_iso,
                    ),
                )
                added += 1

            # 2. Scan evaluation breakdowns (breakdowns_count > 0 or satisfaction_score <= 2)
            cur.execute(
                """
                SELECT e.evaluation_id, e.call_id, e.summary, e.breakdowns_count, e.satisfaction_score,
                       c.detected_language
                FROM call_evaluations e
                LEFT JOIN call_records c ON e.call_id = c.provider_call_id
                WHERE e.breakdowns_count > 0 OR e.satisfaction_score <= 2
                ORDER BY e.created_at DESC
                LIMIT 250
                """
            )
            eval_rows = cur.fetchall()
            for erow in eval_rows:
                scanned += 1
                ref_id = str(erow["evaluation_id"])
                cur.execute(
                    "SELECT 1 FROM query_intelligence_items WHERE source_type='evaluation' AND source_ref_id=?",
                    (ref_id,),
                )
                if cur.fetchone():
                    continue
                cur.execute(
                    """
                    SELECT user_text, intent, language
                    FROM call_transcripts
                    WHERE call_id = ? AND user_text IS NOT NULL AND TRIM(user_text) != ''
                    ORDER BY turn_index DESC LIMIT 1
                    """,
                    (erow["call_id"],),
                )
                last_turn = cur.fetchone()
                utterance = (
                    str(last_turn["user_text"]).strip()
                    if last_turn and last_turn["user_text"]
                    else f"[Eval Breakdown: {erow['call_id']}] {erow['summary'] or ''}".strip()
                )
                det_intent = last_turn["intent"] if last_turn else "evaluation_breakdown"
                lang = (last_turn["language"] if last_turn else None) or erow["detected_language"] or "mr-IN"
                item_id = f"qi-ev-{uuid.uuid4().hex[:12]}"
                cur.execute(
                    """
                    INSERT INTO query_intelligence_items (
                        item_id, source_type, source_ref_id, call_id, utterance,
                        detected_intent, suggested_intent, language, confidence,
                        category, status, review_notes, created_at, updated_at
                    ) VALUES (?, 'evaluation', ?, ?, ?, ?, NULL, ?, 0.35, 'failed_resolution', 'PENDING', ?, ?, ?)
                    """,
                    (
                        item_id,
                        ref_id,
                        erow["call_id"],
                        utterance,
                        det_intent,
                        lang,
                        erow["summary"],
                        now_iso,
                        now_iso,
                    ),
                )
                added += 1

            conn.commit()
            return {"synced_count": added, "added": added, "scanned": scanned}
        finally:
            conn.close()

    def list_query_intelligence_items(
        self,
        status: Optional[str] = None,
        category: Optional[str] = None,
        language: Optional[str] = None,
        q: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
    ) -> Dict[str, Any]:
        """Unifies query_intelligence_items and semantic_corrections_cache with SQL-level filter & pagination (M-10)."""
        safe_limit = max(1, min(int(limit), 500))
        safe_offset = max(0, int(offset))

        clauses: List[str] = []
        params: List[Any] = []

        status_norm = status.strip().lower() if status and status.strip() else None
        if status_norm:
            if status_norm in ("pending", "pending_approval"):
                clauses.append("LOWER(COALESCE(status, '')) IN ('pending', 'pending_approval')")
            elif status_norm in ("approved", "promoted"):
                clauses.append("LOWER(COALESCE(status, '')) IN ('approved', 'promoted')")
            elif status_norm in ("rejected", "dismissed"):
                clauses.append("LOWER(COALESCE(status, '')) IN ('rejected', 'dismissed')")
            else:
                clauses.append("LOWER(COALESCE(status, '')) = ?")
                params.append(status_norm)

        if category and category.strip():
            clauses.append("LOWER(COALESCE(category, '')) = ?")
            params.append(category.strip().lower())

        if language and language.strip():
            clauses.append("LOWER(COALESCE(language, '')) = ?")
            params.append(language.strip().lower())

        if q and q.strip():
            escaped_q = q.strip().lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            like_q = f"%{escaped_q}%"
            clauses.append(
                "("
                "LOWER(COALESCE(utterance, '')) LIKE ? ESCAPE '\\' OR "
                "LOWER(COALESCE(normalized_utterance, '')) LIKE ? ESCAPE '\\' OR "
                "LOWER(COALESCE(detected_intent, '')) LIKE ? ESCAPE '\\' OR "
                "LOWER(COALESCE(suggested_intent, '')) LIKE ? ESCAPE '\\' OR "
                "LOWER(COALESCE(call_id, '')) LIKE ? ESCAPE '\\' OR "
                "LOWER(COALESCE(category, '')) LIKE ? ESCAPE '\\'"
                ")"
            )
            params.extend([like_q] * 6)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        cte_sql = """
            WITH unified_qi AS (
                SELECT
                    correction_id AS item_id,
                    correction_id AS correction_id,
                    'semantic_correction' AS source_type,
                    correction_id AS source_ref_id,
                    source_call_id AS call_id,
                    COALESCE(user_utterance, '') AS utterance,
                    COALESCE(user_utterance, '') AS user_utterance,
                    COALESCE(normalized_utterance, '') AS normalized_utterance,
                    detected_intent AS detected_intent,
                    corrected_intent AS suggested_intent,
                    NULL AS language,
                    COALESCE(confidence, 1.0) AS confidence,
                    'semantic_correction' AS category,
                    COALESCE(NULLIF(status, ''), 'pending_approval') AS status,
                    COALESCE(hit_count, 0) AS hit_count,
                    NULL AS reviewer_user_id,
                    NULL AS review_notes,
                    created_at AS created_at,
                    COALESCE(last_hit_at, created_at) AS updated_at,
                    NULL AS reviewed_at
                FROM semantic_corrections_cache
                UNION ALL
                SELECT
                    item_id AS item_id,
                    NULL AS correction_id,
                    source_type AS source_type,
                    source_ref_id AS source_ref_id,
                    call_id AS call_id,
                    COALESCE(utterance, '') AS utterance,
                    COALESCE(utterance, '') AS user_utterance,
                    '' AS normalized_utterance,
                    detected_intent AS detected_intent,
                    suggested_intent AS suggested_intent,
                    language AS language,
                    confidence AS confidence,
                    category AS category,
                    status AS status,
                    0 AS hit_count,
                    reviewer_user_id AS reviewer_user_id,
                    review_notes AS review_notes,
                    created_at AS created_at,
                    updated_at AS updated_at,
                    reviewed_at AS reviewed_at
                FROM query_intelligence_items
            )
        """

        conn = self._get_connection()
        try:
            cur = conn.cursor()
            cur.execute(f"{cte_sql} SELECT COUNT(*) AS cnt FROM unified_qi {where_sql}", params)
            total = int((cur.fetchone() or {"cnt": 0})["cnt"] or 0)

            cur.execute(
                f"{cte_sql} SELECT * FROM unified_qi {where_sql} "
                "ORDER BY COALESCE(created_at, '') DESC LIMIT ? OFFSET ?",
                [*params, safe_limit, safe_offset],
            )
            page: List[Dict[str, Any]] = []
            for r in cur.fetchall():
                d = dict(r)
                if d.get("correction_id") is None:
                    d.pop("correction_id", None)
                    d.pop("normalized_utterance", None)
                    d.pop("hit_count", None)
                else:
                    d["confidence"] = float(d.get("confidence") or 1.0)
                    d["hit_count"] = int(d.get("hit_count") or 0)
                page.append(d)

            return {
                "items": page,
                "total": total,
                "limit": safe_limit,
                "offset": safe_offset,
            }
        finally:
            conn.close()

    def review_query_intelligence_item(
        self,
        item_id: str,
        action: str,
        corrected_intent: Optional[str] = None,
        notes: Optional[str] = None,
        reviewer_user_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Applies APPROVE/PROMOTE/REJECT/DISMISS decision on either semantic_corrections_cache or query_intelligence_items."""
        act_upper = (action or "").strip().upper()
        if act_upper not in ("APPROVE", "PROMOTE", "REJECT", "DISMISS"):
            raise ValueError(f"Invalid review action '{action}'. Must be APPROVE, PROMOTE, REJECT, or DISMISS.")

        now_iso = get_utc_now().isoformat()
        conn = self._get_connection()
        try:
            cur = conn.cursor()

            # Check semantic_corrections_cache first
            cur.execute(
                "SELECT * FROM semantic_corrections_cache WHERE correction_id = ?",
                (item_id,),
            )
            corr_row = cur.fetchone()
            if corr_row:
                corr = dict(corr_row)
                final_intent = (corrected_intent or "").strip() or (corr.get("corrected_intent") or "").strip()
                if act_upper in ("APPROVE", "PROMOTE"):
                    if not final_intent:
                        raise ValueError("corrected_intent is required when approving a query intelligence item.")
                    with conn:
                        conn.execute(
                            """
                            UPDATE semantic_corrections_cache
                            SET status = 'approved', corrected_intent = ?
                            WHERE correction_id = ?
                            """,
                            (final_intent, item_id),
                        )
                    new_status = "approved"
                else:
                    with conn:
                        conn.execute(
                            """
                            UPDATE semantic_corrections_cache
                            SET status = 'rejected'
                            WHERE correction_id = ?
                            """,
                            (item_id,),
                        )
                    new_status = "rejected"

                return {
                    "item_id": item_id,
                    "correction_id": item_id,
                    "source_type": "semantic_correction",
                    "utterance": corr.get("user_utterance"),
                    "normalized_utterance": corr.get("normalized_utterance"),
                    "corrected_intent": final_intent,
                    "status": new_status,
                    "review_notes": notes,
                    "reviewed_at": now_iso,
                }

            # Check query_intelligence_items table
            cur.execute(
                "SELECT * FROM query_intelligence_items WHERE item_id = ?",
                (item_id,),
            )
            qi_row = cur.fetchone()
            if not qi_row:
                return None

            qi = dict(qi_row)
            utterance = (qi.get("utterance") or "").strip()
            norm_utterance = utterance.lower()

            if act_upper in ("APPROVE", "PROMOTE"):
                final_intent = (corrected_intent or "").strip() or (qi.get("suggested_intent") or "").strip()
                if not final_intent:
                    raise ValueError("corrected_intent must not be empty when approving a Query Intelligence item.")
                new_status = "APPROVED"
                cache_id = str(uuid.uuid4())
                with conn:
                    conn.execute(
                        """
                        UPDATE query_intelligence_items
                        SET status = ?, suggested_intent = ?, reviewer_user_id = ?,
                            review_notes = ?, reviewed_at = ?, updated_at = ?
                        WHERE item_id = ?
                        """,
                        (new_status, final_intent, reviewer_user_id, notes, now_iso, now_iso, item_id),
                    )
                    conn.execute(
                        """
                        INSERT INTO semantic_corrections_cache (
                            correction_id, user_utterance, normalized_utterance,
                            detected_intent, corrected_intent, corrected_slots_json,
                            source_call_id, confidence, status, hit_count, created_at, last_hit_at
                        ) VALUES (?, ?, ?, ?, ?, '{}', ?, ?, 'approved', 0, ?, NULL)
                        ON CONFLICT(normalized_utterance) DO UPDATE SET
                            corrected_intent = excluded.corrected_intent,
                            status = 'approved',
                            source_call_id = COALESCE(excluded.source_call_id, semantic_corrections_cache.source_call_id)
                        """,
                        (
                            cache_id,
                            utterance,
                            norm_utterance,
                            qi.get("detected_intent"),
                            final_intent,
                            qi.get("call_id"),
                            float(qi.get("confidence") or 1.0),
                            now_iso,
                        ),
                    )
            else:
                new_status = "REJECTED"
                with conn:
                    conn.execute(
                        """
                        UPDATE query_intelligence_items
                        SET status = ?, reviewer_user_id = ?, review_notes = ?,
                            reviewed_at = ?, updated_at = ?
                        WHERE item_id = ?
                        """,
                        (new_status, reviewer_user_id, notes, now_iso, now_iso, item_id),
                    )
                    conn.execute(
                        "UPDATE semantic_corrections_cache SET status = 'rejected' WHERE normalized_utterance = ?",
                        (norm_utterance,),
                    )

            cur.execute("SELECT * FROM query_intelligence_items WHERE item_id = ?", (item_id,))
            updated = dict(cur.fetchone())
            updated["user_utterance"] = updated.get("utterance") or ""
            return updated
        finally:
            conn.close()

    # =========================================================================
    # Admin Console Operations: Complaints & Incidents Lifecycle (M3)
    # =========================================================================

    COMPLAINT_TRANSITIONS: Dict[str, str] = {
        "NEW": "UNDER_REVIEW",
        "UNDER_REVIEW": "ASSIGNED",
        "ASSIGNED": "IN_PROGRESS",
        "IN_PROGRESS": "RESOLVED",
        "RESOLVED": "CLOSED",
    }
    COMPLAINT_PRIORITIES: Tuple[str, ...] = ("LOW", "MEDIUM", "HIGH", "CRITICAL")
    COMPLAINT_SLA_HOURS: Dict[str, int] = {
        "CRITICAL": 4,
        "HIGH": 24,
        "MEDIUM": 48,
        "LOW": 72,
    }

    INCIDENT_TRANSITIONS: Dict[str, str] = {
        "OPEN": "INVESTIGATING",
        "INVESTIGATING": "MITIGATED",
        "MITIGATED": "RESOLVED",
        "RESOLVED": "CLOSED",
    }
    INCIDENT_SEVERITIES: Tuple[str, ...] = ("SEV-1", "SEV-2", "SEV-3", "SEV-4")
    COMPLAINT_ASSIGNABLE_ROLES: Tuple[str, ...] = ("SUPER_ADMIN", "OPERATIONS_MANAGER", "COMPLAINT_OFFICER")
    INCIDENT_ASSIGNABLE_ROLES: Tuple[str, ...] = ("SUPER_ADMIN", "OPERATIONS_MANAGER", "SYSTEM_OPERATOR")

    def _validate_assignee_user(
        self,
        assigned_to_user_id: str,
        allowed_roles: Tuple[str, ...],
    ) -> Dict[str, Any]:
        """Validates assignee existence, active state, and eligible role with a uniform error (M-09)."""
        clean_uid = str(assigned_to_user_id or "").strip()
        target_user = self.get_admin_user_by_id(clean_uid) if clean_uid else None
        if (
            not target_user
            or not target_user.get("is_active")
            or target_user.get("role") not in allowed_roles
        ):
            raise ValueError("Invalid or ineligible assignee.")
        return target_user

    def create_complaint(
        self,
        *,
        category: str,
        priority: str,
        title: str,
        description: str,
        call_id: Optional[str] = None,
        caller_masked: Optional[str] = None,
        route_number: Optional[str] = None,
        stop_name: Optional[str] = None,
        assigned_to_user_id: Optional[str] = None,
        created_by_user_id: Optional[str] = None,
        created_by_username: Optional[str] = None,
    ) -> Dict[str, Any]:
        prio = (priority or "MEDIUM").strip().upper()
        if prio not in self.COMPLAINT_PRIORITIES:
            raise ValueError(f"Invalid complaint priority '{priority}'. Allowed: {', '.join(self.COMPLAINT_PRIORITIES)}")
        if not title or not title.strip() or not description or not description.strip():
            raise ValueError("Complaint title and description must not be blank.")

        if assigned_to_user_id:
            self._validate_assignee_user(assigned_to_user_id, self.COMPLAINT_ASSIGNABLE_ROLES)

        now_dt = get_utc_now()
        now_iso = now_dt.isoformat()
        sla_hours = self.COMPLAINT_SLA_HOURS.get(prio, 48)
        sla_due_at = (now_dt + timedelta(hours=sla_hours)).isoformat()

        cmp_id = str(uuid.uuid4())
        ticket_number = f"CMP-{now_dt.strftime('%Y%m%d')}-{uuid.uuid4().hex[:6].upper()}"
        history_id = str(uuid.uuid4())

        conn = self._get_connection()
        try:
            with conn:
                conn.execute(
                    """
                    INSERT INTO complaints (
                        complaint_id, ticket_number, call_id, caller_masked, category,
                        priority, status, title, description, route_number, stop_name,
                        assigned_to_user_id, sla_due_at, sla_breached, resolution_notes,
                        created_by_user_id, created_at, updated_at, resolved_at, closed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'NEW', ?, ?, ?, ?, ?, ?, 0, NULL, ?, ?, ?, NULL, NULL)
                    """,
                    (
                        cmp_id,
                        ticket_number,
                        call_id,
                        caller_masked,
                        category.strip(),
                        prio,
                        title.strip(),
                        description.strip(),
                        route_number.strip() if route_number else None,
                        stop_name.strip() if stop_name else None,
                        assigned_to_user_id,
                        sla_due_at,
                        created_by_user_id,
                        now_iso,
                        now_iso,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO complaint_history (
                        history_id, complaint_id, from_status, to_status, action,
                        actor_user_id, actor_username, assigned_to_user_id, notes, created_at
                    ) VALUES (?, ?, NULL, 'NEW', 'CREATED', ?, ?, ?, ?, ?)
                    """,
                    (
                        history_id,
                        cmp_id,
                        created_by_user_id,
                        created_by_username,
                        assigned_to_user_id,
                        f"Complaint {ticket_number} created with SLA due {sla_due_at}",
                        now_iso,
                    ),
                )
        finally:
            conn.close()

        created = self.get_complaint_detail(cmp_id)
        assert created is not None
        return created

    def list_complaints(
        self,
        status: Optional[str] = None,
        category: Optional[str] = None,
        priority: Optional[str] = None,
        assigned_to_user_id: Optional[str] = None,
        sla_breached: Optional[bool] = None,
        q: Optional[str] = None,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> Dict[str, Any]:
        now_iso = get_utc_now().isoformat()
        conn = self._get_connection()
        try:
            cur = conn.cursor()
            with conn:
                conn.execute(
                    """
                    UPDATE complaints
                    SET sla_breached = 1
                    WHERE sla_breached = 0
                      AND status NOT IN ('RESOLVED', 'CLOSED')
                      AND sla_due_at < ?
                    """,
                    (now_iso,),
                )

            clauses: List[str] = []
            params: List[Any] = []
            if status and status.strip():
                clauses.append("c.status = ?")
                params.append(status.strip().upper())
            if category and category.strip():
                clauses.append("LOWER(c.category) = LOWER(?)")
                params.append(category.strip())
            if priority and priority.strip():
                clauses.append("UPPER(c.priority) = UPPER(?)")
                params.append(priority.strip())
            if assigned_to_user_id and assigned_to_user_id.strip():
                clauses.append("c.assigned_to_user_id = ?")
                params.append(assigned_to_user_id.strip())
            if sla_breached is True:
                clauses.append("(c.sla_breached = 1 OR (c.status NOT IN ('RESOLVED', 'CLOSED') AND c.sla_due_at < ?))")
                params.append(now_iso)
            elif sla_breached is False:
                clauses.append("(c.sla_breached = 0 AND (c.status IN ('RESOLVED', 'CLOSED') OR c.sla_due_at >= ?))")
                params.append(now_iso)
            if date_from and date_from.strip():
                df = self._validate_iso_date_str(date_from, "date_from")
                clauses.append("substr(c.created_at, 1, 10) >= ?")
                params.append(df)
            if date_to and date_to.strip():
                dt = self._validate_iso_date_str(date_to, "date_to")
                clauses.append("substr(c.created_at, 1, 10) <= ?")
                params.append(dt)
            if q and q.strip():
                like_q = f"%{q.strip().lower()}%"
                clauses.append(
                    "(LOWER(c.ticket_number) LIKE ? OR LOWER(c.title) LIKE ? OR LOWER(c.description) LIKE ? "
                    "OR LOWER(COALESCE(c.route_number, '')) LIKE ? OR LOWER(COALESCE(c.stop_name, '')) LIKE ?)"
                )
                params.extend([like_q, like_q, like_q, like_q, like_q])

            where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            cur.execute(f"SELECT COUNT(*) AS cnt FROM complaints c {where_sql}", params)
            total = int(cur.fetchone()["cnt"] or 0)

            cur.execute(
                f"""
                SELECT c.*, u.username AS assigned_to_username, u.full_name AS assigned_to_name
                FROM complaints c
                LEFT JOIN admin_users u ON c.assigned_to_user_id = u.user_id
                {where_sql}
                ORDER BY c.created_at DESC, c.rowid DESC
                LIMIT ? OFFSET ?
                """,
                [*params, int(limit), int(offset)],
            )
            items = []
            for r in cur.fetchall():
                d = dict(r)
                d["sla_breached"] = bool(d.get("sla_breached", 0))
                items.append(d)
            return {"items": items, "total": total, "limit": int(limit), "offset": int(offset)}
        finally:
            conn.close()

    def get_latest_complaint_by_call_id(self, call_id: str) -> Optional[Dict[str, Any]]:
        if not call_id or not str(call_id).strip():
            return None
        conn = self._get_connection()
        try:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT complaint_id, ticket_number, category, priority, status, title, created_at
                FROM complaints
                WHERE call_id = ?
                ORDER BY created_at DESC, rowid DESC
                LIMIT 1
                """,
                (str(call_id).strip(),),
            )
            row = cur.fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    def get_complaint_detail(self, complaint_id: str) -> Optional[Dict[str, Any]]:
        now_iso = get_utc_now().isoformat()
        conn = self._get_connection()
        try:
            cur = conn.cursor()
            with conn:
                conn.execute(
                    """
                    UPDATE complaints
                    SET sla_breached = 1
                    WHERE complaint_id = ?
                      AND sla_breached = 0
                      AND status NOT IN ('RESOLVED', 'CLOSED')
                      AND sla_due_at < ?
                    """,
                    (complaint_id, now_iso),
                )
            cur.execute(
                """
                SELECT c.*, u.username AS assigned_to_username, u.full_name AS assigned_to_name
                FROM complaints c
                LEFT JOIN admin_users u ON c.assigned_to_user_id = u.user_id
                WHERE c.complaint_id = ?
                """,
                (complaint_id,),
            )
            row = cur.fetchone()
            if not row:
                return None
            cmp_obj = dict(row)
            cmp_obj["sla_breached"] = bool(cmp_obj.get("sla_breached", 0))

            cur.execute(
                """
                SELECT * FROM complaint_history
                WHERE complaint_id = ?
                ORDER BY created_at ASC, rowid ASC
                """,
                (complaint_id,),
            )
            cmp_obj["history"] = [dict(h) for h in cur.fetchall()]
            return cmp_obj
        finally:
            conn.close()

    def transition_complaint(
        self,
        complaint_id: str,
        to_status: str,
        *,
        actor_user_id: Optional[str] = None,
        actor_username: Optional[str] = None,
        notes: Optional[str] = None,
        resolution_notes: Optional[str] = None,
        assigned_to_user_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        target = (to_status or "").strip().upper()
        existing = self.get_complaint_detail(complaint_id)
        if not existing:
            return None

        current_status = existing["status"]
        allowed_next = self.COMPLAINT_TRANSITIONS.get(current_status)
        if not allowed_next or target != allowed_next:
            raise ValueError(
                f"Invalid complaint status transition '{current_status}' -> '{target}'. "
                f"Allowed next state: {allowed_next or 'NONE (terminal CLOSED)'}."
            )

        if assigned_to_user_id:
            self._validate_assignee_user(assigned_to_user_id, self.COMPLAINT_ASSIGNABLE_ROLES)

        now_iso = get_utc_now().isoformat()
        updates = ["status = ?", "updated_at = ?"]
        params: List[Any] = [target, now_iso]

        if target == "RESOLVED":
            updates.append("resolved_at = ?")
            params.append(now_iso)
        if target == "CLOSED":
            updates.append("closed_at = ?")
            params.append(now_iso)
            if not existing.get("resolved_at"):
                updates.append("resolved_at = ?")
                params.append(now_iso)
        if resolution_notes is not None:
            updates.append("resolution_notes = ?")
            params.append(resolution_notes.strip())
        if assigned_to_user_id is not None:
            updates.append("assigned_to_user_id = ?")
            params.append(assigned_to_user_id)

        params.append(complaint_id)
        hist_id = str(uuid.uuid4())
        conn = self._get_connection()
        try:
            with conn:
                conn.execute(
                    f"UPDATE complaints SET {', '.join(updates)} WHERE complaint_id = ?",
                    params,
                )
                conn.execute(
                    """
                    INSERT INTO complaint_history (
                        history_id, complaint_id, from_status, to_status, action,
                        actor_user_id, actor_username, assigned_to_user_id, notes, created_at
                    ) VALUES (?, ?, ?, ?, 'STATUS_TRANSITION', ?, ?, ?, ?, ?)
                    """,
                    (
                        hist_id,
                        complaint_id,
                        current_status,
                        target,
                        actor_user_id,
                        actor_username,
                        assigned_to_user_id or existing.get("assigned_to_user_id"),
                        (notes or resolution_notes or f"Transitioned from {current_status} to {target}").strip(),
                        now_iso,
                    ),
                )
        finally:
            conn.close()

        return self.get_complaint_detail(complaint_id)

    def assign_complaint(
        self,
        complaint_id: str,
        assigned_to_user_id: str,
        *,
        actor_user_id: Optional[str] = None,
        actor_username: Optional[str] = None,
        notes: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        existing = self.get_complaint_detail(complaint_id)
        if not existing:
            return None
        if existing["status"] == "CLOSED":
            raise ValueError("Cannot reassign a CLOSED complaint.")
        target_user = self._validate_assignee_user(assigned_to_user_id, self.COMPLAINT_ASSIGNABLE_ROLES)

        now_iso = get_utc_now().isoformat()
        hist_id = str(uuid.uuid4())
        conn = self._get_connection()
        try:
            with conn:
                conn.execute(
                    "UPDATE complaints SET assigned_to_user_id = ?, updated_at = ? WHERE complaint_id = ?",
                    (assigned_to_user_id, now_iso, complaint_id),
                )
                conn.execute(
                    """
                    INSERT INTO complaint_history (
                        history_id, complaint_id, from_status, to_status, action,
                        actor_user_id, actor_username, assigned_to_user_id, notes, created_at
                    ) VALUES (?, ?, ?, ?, 'ASSIGNED_OFFICER', ?, ?, ?, ?, ?)
                    """,
                    (
                        hist_id,
                        complaint_id,
                        existing["status"],
                        existing["status"],
                        actor_user_id,
                        actor_username,
                        assigned_to_user_id,
                        (notes or f"Assigned to {target_user['username']}").strip(),
                        now_iso,
                    ),
                )
        finally:
            conn.close()

        return self.get_complaint_detail(complaint_id)

    def add_complaint_comment(
        self,
        complaint_id: str,
        notes: str,
        *,
        actor_user_id: Optional[str] = None,
        actor_username: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        if not notes or not notes.strip():
            raise ValueError("Comment notes must not be empty.")
        existing = self.get_complaint_detail(complaint_id)
        if not existing:
            return None

        now_iso = get_utc_now().isoformat()
        hist_id = str(uuid.uuid4())
        conn = self._get_connection()
        try:
            with conn:
                conn.execute(
                    "UPDATE complaints SET updated_at = ? WHERE complaint_id = ?",
                    (now_iso, complaint_id),
                )
                conn.execute(
                    """
                    INSERT INTO complaint_history (
                        history_id, complaint_id, from_status, to_status, action,
                        actor_user_id, actor_username, assigned_to_user_id, notes, created_at
                    ) VALUES (?, ?, ?, ?, 'COMMENT', ?, ?, ?, ?, ?)
                    """,
                    (
                        hist_id,
                        complaint_id,
                        existing["status"],
                        existing["status"],
                        actor_user_id,
                        actor_username,
                        existing.get("assigned_to_user_id"),
                        notes.strip(),
                        now_iso,
                    ),
                )
        finally:
            conn.close()

        return self.get_complaint_detail(complaint_id)

    def update_complaint_route_number(
        self,
        complaint_id: str,
        route_number: str,
        *,
        note: Optional[str] = None,
        actor_user_id: Optional[str] = None,
        actor_username: Optional[str] = "voice_agent",
    ) -> Optional[Dict[str, Any]]:
        """Updates route_number on an existing complaint and appends an audit history entry."""
        clean_rno = (route_number or "").strip()
        if not clean_rno:
            return None
        existing = self.get_complaint_detail(complaint_id)
        if not existing:
            return None

        now_iso = get_utc_now().isoformat()
        hist_id = str(uuid.uuid4())
        entry_note = (note or f"Caller updated bus number to {clean_rno}.").strip()
        conn = self._get_connection()
        try:
            with conn:
                conn.execute(
                    "UPDATE complaints SET route_number = ?, updated_at = ? WHERE complaint_id = ?",
                    (clean_rno, now_iso, complaint_id),
                )
                conn.execute(
                    """
                    INSERT INTO complaint_history (
                        history_id, complaint_id, from_status, to_status, action,
                        actor_user_id, actor_username, assigned_to_user_id, notes, created_at
                    ) VALUES (?, ?, ?, ?, 'COMMENT', ?, ?, ?, ?, ?)
                    """,
                    (
                        hist_id,
                        complaint_id,
                        existing["status"],
                        existing["status"],
                        actor_user_id,
                        actor_username,
                        existing.get("assigned_to_user_id"),
                        entry_note,
                        now_iso,
                    ),
                )
        finally:
            conn.close()

        return self.get_complaint_detail(complaint_id)

    def create_incident(
        self,
        *,
        title: str,
        description: str,
        severity: str,
        subsystem: str,
        assigned_to_user_id: Optional[str] = None,
        created_by_user_id: Optional[str] = None,
        created_by_username: Optional[str] = None,
    ) -> Dict[str, Any]:
        sev = (severity or "").strip().upper()
        if sev not in self.INCIDENT_SEVERITIES:
            raise ValueError(f"Invalid incident severity '{severity}'. Allowed: {', '.join(self.INCIDENT_SEVERITIES)}")
        if not title or not title.strip() or not description or not description.strip():
            raise ValueError("Incident title and description must not be blank.")
        if assigned_to_user_id:
            self._validate_assignee_user(assigned_to_user_id, self.INCIDENT_ASSIGNABLE_ROLES)

        now_dt = get_utc_now()
        now_iso = now_dt.isoformat()
        inc_id = str(uuid.uuid4())
        inc_num = f"INC-{now_dt.strftime('%Y%m%d')}-{uuid.uuid4().hex[:6].upper()}"
        upd_id = str(uuid.uuid4())

        conn = self._get_connection()
        try:
            with conn:
                conn.execute(
                    """
                    INSERT INTO incidents (
                        incident_id, incident_number, title, description, severity,
                        status, subsystem, assigned_to_user_id, started_at,
                        mitigated_at, resolved_at, closed_at, resolution_summary,
                        created_by_user_id, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 'OPEN', ?, ?, ?, NULL, NULL, NULL, NULL, ?, ?, ?)
                    """,
                    (
                        inc_id,
                        inc_num,
                        title.strip(),
                        description.strip(),
                        sev,
                        subsystem.strip().lower(),
                        assigned_to_user_id,
                        now_iso,
                        created_by_user_id,
                        now_iso,
                        now_iso,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO incident_updates (
                        update_id, incident_id, from_status, to_status, severity,
                        actor_user_id, actor_username, note, created_at
                    ) VALUES (?, ?, NULL, 'OPEN', ?, ?, ?, ?, ?)
                    """,
                    (
                        upd_id,
                        inc_id,
                        sev,
                        created_by_user_id,
                        created_by_username,
                        f"Incident {inc_num} opened ({sev}, subsystem={subsystem.strip().lower()})",
                        now_iso,
                    ),
                )
        finally:
            conn.close()

        created = self.get_incident_detail(inc_id)
        assert created is not None
        return created

    def list_incidents(
        self,
        status: Optional[str] = None,
        severity: Optional[str] = None,
        subsystem: Optional[str] = None,
        q: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> Dict[str, Any]:
        clauses: List[str] = []
        params: List[Any] = []
        if status and status.strip():
            clauses.append("UPPER(i.status) = UPPER(?)")
            params.append(status.strip())
        if severity and severity.strip():
            clauses.append("UPPER(i.severity) = UPPER(?)")
            params.append(severity.strip())
        if subsystem and subsystem.strip():
            clauses.append("LOWER(i.subsystem) = LOWER(?)")
            params.append(subsystem.strip())
        if q and q.strip():
            like_q = f"%{q.strip().lower()}%"
            clauses.append(
                "(LOWER(i.incident_number) LIKE ? OR LOWER(i.title) LIKE ? OR LOWER(i.description) LIKE ? OR LOWER(i.subsystem) LIKE ?)"
            )
            params.extend([like_q, like_q, like_q, like_q])

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        conn = self._get_connection()
        try:
            cur = conn.cursor()
            cur.execute(f"SELECT COUNT(*) AS cnt FROM incidents i {where_sql}", params)
            total = int(cur.fetchone()["cnt"] or 0)
            cur.execute(
                f"""
                SELECT i.*, u.username AS assigned_to_username, u.full_name AS assigned_to_name
                FROM incidents i
                LEFT JOIN admin_users u ON i.assigned_to_user_id = u.user_id
                {where_sql}
                ORDER BY i.started_at DESC, i.rowid DESC
                LIMIT ? OFFSET ?
                """,
                [*params, int(limit), int(offset)],
            )
            items = [dict(r) for r in cur.fetchall()]
            return {"items": items, "total": total, "limit": int(limit), "offset": int(offset)}
        finally:
            conn.close()

    def get_incident_detail(self, incident_id: str) -> Optional[Dict[str, Any]]:
        conn = self._get_connection()
        try:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT i.*, u.username AS assigned_to_username, u.full_name AS assigned_to_name
                FROM incidents i
                LEFT JOIN admin_users u ON i.assigned_to_user_id = u.user_id
                WHERE i.incident_id = ?
                """,
                (incident_id,),
            )
            row = cur.fetchone()
            if not row:
                return None
            inc = dict(row)
            cur.execute(
                """
                SELECT * FROM incident_updates
                WHERE incident_id = ?
                ORDER BY created_at ASC, rowid ASC
                """,
                (incident_id,),
            )
            inc["updates"] = [dict(u) for u in cur.fetchall()]
            return inc
        finally:
            conn.close()

    def update_incident(
        self,
        incident_id: str,
        *,
        status: Optional[str] = None,
        severity: Optional[str] = None,
        assigned_to_user_id: Optional[str] = None,
        resolution_summary: Optional[str] = None,
        note: Optional[str] = None,
        actor_user_id: Optional[str] = None,
        actor_username: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        existing = self.get_incident_detail(incident_id)
        if not existing:
            return None

        current_status = existing["status"]
        next_status = current_status
        if status is not None and status.strip():
            target = status.strip().upper()
            if target != current_status:
                allowed = self.INCIDENT_TRANSITIONS.get(current_status)
                if not allowed or target != allowed:
                    raise ValueError(
                        f"Invalid incident status transition '{current_status}' -> '{target}'. "
                        f"Allowed next stage: {allowed or 'NONE (terminal CLOSED)'}."
                    )
                next_status = target

        next_sev = existing["severity"]
        if severity is not None and severity.strip():
            sev_up = severity.strip().upper()
            if sev_up not in self.INCIDENT_SEVERITIES:
                raise ValueError(f"Invalid incident severity '{severity}'.")
            next_sev = sev_up

        clean_assignee: Optional[str] = existing.get("assigned_to_user_id")
        assignee_changed = False
        assignee_label: Optional[str] = None
        if assigned_to_user_id is not None:
            stripped_assignee = assigned_to_user_id.strip()
            clean_assignee = stripped_assignee or None
            assignee_changed = clean_assignee != existing.get("assigned_to_user_id")
            if clean_assignee is not None:
                assignee_user = self._validate_assignee_user(clean_assignee, self.INCIDENT_ASSIGNABLE_ROLES)
                assignee_label = assignee_user.get("username") or clean_assignee
            else:
                assignee_label = "unassigned"

        now_iso = get_utc_now().isoformat()
        updates = ["updated_at = ?", "severity = ?", "status = ?"]
        params: List[Any] = [now_iso, next_sev, next_status]

        if next_status == "MITIGATED" and not existing.get("mitigated_at"):
            updates.append("mitigated_at = ?")
            params.append(now_iso)
        if next_status == "RESOLVED":
            if not existing.get("mitigated_at"):
                updates.append("mitigated_at = ?")
                params.append(now_iso)
            updates.append("resolved_at = ?")
            params.append(now_iso)
        if next_status == "CLOSED":
            if not existing.get("mitigated_at"):
                updates.append("mitigated_at = ?")
                params.append(now_iso)
            if not existing.get("resolved_at"):
                updates.append("resolved_at = ?")
                params.append(now_iso)
            updates.append("closed_at = ?")
            params.append(now_iso)
        if assigned_to_user_id is not None:
            updates.append("assigned_to_user_id = ?")
            params.append(clean_assignee)
        if resolution_summary is not None:
            updates.append("resolution_summary = ?")
            params.append(resolution_summary.strip())

        params.append(incident_id)
        upd_id = str(uuid.uuid4())
        change_parts: List[str] = [f"status={next_status}"]
        if next_sev != existing["severity"]:
            change_parts.append(f"severity={existing['severity']}->{next_sev}")
        else:
            change_parts.append(f"severity={next_sev}")
        if assignee_changed:
            change_parts.append(f"assignee={assignee_label}")
        timeline_note = (note or resolution_summary or f"Updated incident ({', '.join(change_parts)})").strip()

        conn = self._get_connection()
        try:
            with conn:
                conn.execute(
                    f"UPDATE incidents SET {', '.join(updates)} WHERE incident_id = ?",
                    params,
                )
                conn.execute(
                    """
                    INSERT INTO incident_updates (
                        update_id, incident_id, from_status, to_status, severity,
                        actor_user_id, actor_username, note, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        upd_id,
                        incident_id,
                        current_status,
                        next_status,
                        next_sev,
                        actor_user_id,
                        actor_username,
                        timeline_note,
                        now_iso,
                    ),
                )
        finally:
            conn.close()

        return self.get_incident_detail(incident_id)

    def add_incident_update(
        self,
        incident_id: str,
        note: str,
        *,
        actor_user_id: Optional[str] = None,
        actor_username: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        if not note or not note.strip():
            raise ValueError("Incident update note must not be blank.")
        existing = self.get_incident_detail(incident_id)
        if not existing:
            return None

        now_iso = get_utc_now().isoformat()
        upd_id = str(uuid.uuid4())
        conn = self._get_connection()
        try:
            with conn:
                conn.execute("UPDATE incidents SET updated_at = ? WHERE incident_id = ?", (now_iso, incident_id))
                conn.execute(
                    """
                    INSERT INTO incident_updates (
                        update_id, incident_id, from_status, to_status, severity,
                        actor_user_id, actor_username, note, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        upd_id,
                        incident_id,
                        existing["status"],
                        existing["status"],
                        existing["severity"],
                        actor_user_id,
                        actor_username,
                        note.strip(),
                        now_iso,
                    ),
                )
        finally:
            conn.close()

        return self.get_incident_detail(incident_id)

    # -------------------------------------------------------------------------
    # Phase R2.4: Multi-Worker Atomic Login Rate Limiting Fallback (SQLite WAL)
    # -------------------------------------------------------------------------

    def check_login_rate_limit(
        self,
        bucket_keys: List[str],
        now_ts: float,
    ) -> Optional[Tuple[str, int]]:
        """
        Checks whether any login rate-limit bucket is actively locked out.
        Returns (bucket_key, retry_after_seconds) if locked, else None.
        """
        if not bucket_keys:
            return None
        placeholders = ",".join("?" for _ in bucket_keys)
        conn = self._get_connection()
        try:
            cur = conn.execute(
                f"""
                SELECT bucket_key, locked_until
                FROM admin_login_rate_limits
                WHERE bucket_key IN ({placeholders}) AND locked_until > ?
                ORDER BY locked_until DESC
                LIMIT 1
                """,
                [*bucket_keys, float(now_ts)],
            )
            row = cur.fetchone()
            if not row:
                return None
            retry_after = max(1, int(float(row["locked_until"]) - float(now_ts) + 0.999))
            return str(row["bucket_key"]), retry_after
        finally:
            conn.close()

    def record_login_failure_atomic(
        self,
        bucket_policies: List[Tuple[str, str, int, int, int]],
        now_ts: float,
    ) -> Tuple[int, Optional[Tuple[str, int]]]:
        """
        Atomically increments failure counts across all rate-limit buckets inside an
        explicit BEGIN IMMEDIATE WAL transaction (safe across threads & Uvicorn workers).

        Each entry in bucket_policies is:
            (scope_name, bucket_key, window_seconds, max_attempts, lockout_seconds)

        Returns (pair_fail_count, triggered_lockout_tuple_or_none) where the first element
        tracks fail_count of the primary pair scope ('acct_ip') or max fail_count observed.
        """
        conn = self._get_connection()
        conn.isolation_level = None
        pair_fail_count = 0
        triggered: Optional[Tuple[str, int]] = None
        in_tx = False
        try:
            conn.execute("BEGIN IMMEDIATE;")
            in_tx = True

            # opportunistic cleanup of stale unlocked rows (> 24h old)
            conn.execute(
                "DELETE FROM admin_login_rate_limits WHERE locked_until <= ? AND updated_at < ?",
                (float(now_ts), float(now_ts) - 86400.0),
            )

            for scope, bkey, window_sec, max_attempts, lockout_sec in bucket_policies:
                row = conn.execute(
                    """
                    SELECT fail_count, window_started_at, locked_until
                    FROM admin_login_rate_limits
                    WHERE bucket_key = ?
                    """,
                    (bkey,),
                ).fetchone()

                if row is None:
                    fail_count = 1
                    window_start = float(now_ts)
                    locked_until = 0.0
                else:
                    prev_locked_until = float(row["locked_until"] or 0.0)
                    prev_window_start = float(row["window_started_at"] or 0.0)
                    prev_count = int(row["fail_count"] or 0)

                    # Reset window after cooldown/window expiration cleanly
                    if prev_locked_until > float(now_ts):
                        fail_count = prev_count + 1
                        window_start = prev_window_start
                        locked_until = prev_locked_until
                    elif (float(now_ts) - prev_window_start) >= float(window_sec) or prev_locked_until > 0.0:
                        # Previous lockout expired or sliding fixed window elapsed -> fresh window
                        fail_count = 1
                        window_start = float(now_ts)
                        locked_until = 0.0
                    else:
                        fail_count = prev_count + 1
                        window_start = prev_window_start
                        locked_until = 0.0

                if fail_count >= max_attempts:
                    new_lock_until = float(now_ts) + float(lockout_sec)
                    if new_lock_until > locked_until:
                        locked_until = new_lock_until
                    retry_after = max(1, int(locked_until - float(now_ts) + 0.999))
                    if triggered is None or retry_after > triggered[1]:
                        triggered = (scope, retry_after)

                if scope == "acct_ip":
                    pair_fail_count = fail_count
                elif pair_fail_count == 0:
                    pair_fail_count = max(pair_fail_count, fail_count)

                conn.execute(
                    """
                    INSERT INTO admin_login_rate_limits (
                        bucket_key, fail_count, window_started_at, locked_until, updated_at
                    ) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(bucket_key) DO UPDATE SET
                        fail_count = excluded.fail_count,
                        window_started_at = excluded.window_started_at,
                        locked_until = excluded.locked_until,
                        updated_at = excluded.updated_at
                    """,
                    (bkey, fail_count, window_start, locked_until, float(now_ts)),
                )

            conn.execute("COMMIT;")
            in_tx = False
            return pair_fail_count, triggered
        except Exception:
            if in_tx:
                try:
                    conn.execute("ROLLBACK;")
                except Exception:
                    pass
            raise
        finally:
            conn.close()

    def reset_login_rate_limits(self, bucket_keys: List[str]) -> None:
        """Clears rate-limit counters for verified successful login buckets atomically."""
        if not bucket_keys:
            return
        placeholders = ",".join("?" for _ in bucket_keys)
        conn = self._get_connection()
        conn.isolation_level = None
        in_tx = False
        try:
            conn.execute("BEGIN IMMEDIATE;")
            in_tx = True
            conn.execute(
                f"DELETE FROM admin_login_rate_limits WHERE bucket_key IN ({placeholders})",
                bucket_keys,
            )
            conn.execute("COMMIT;")
            in_tx = False
        except Exception:
            if in_tx:
                try:
                    conn.execute("ROLLBACK;")
                except Exception:
                    pass
            raise
        finally:
            conn.close()


# Global singleton instance
call_storage = CallStorageEngine()

