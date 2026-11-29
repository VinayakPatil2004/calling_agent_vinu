"""
Durable Call Storage Engine for CityLinc Voice Agent.
Provides atomic, ACID-compliant transactions with SQLite in WAL mode.
Guarantees race-free daily call counting and idempotent lifecycle auditing.
"""
import os
import json
import sqlite3
import uuid
import logging
from pathlib import Path
from datetime import datetime, timezone, timedelta
from typing import Tuple, Optional, Dict, List, Any

from backend.app.core.config import settings
from backend.app.services.timezone_utils import get_utc_now, get_ist_business_date

logger = logging.getLogger("citylinc.database")


class CallStorageEngine:
    """Manages persistent call records and atomic daily limit counters."""

    def __init__(self, db_path: Optional[Path] = None):
        self.is_custom_test_db = db_path is not None
        self.db_path = db_path or settings.CALL_RECORDS_DB_PATH
        self.database_url = settings.DATABASE_URL
        self._pg_engine = None

        if not self.is_custom_test_db and self.database_url and "postgres" in self.database_url and "[YOUR-PASSWORD]" not in self.database_url:
            try:
                from sqlalchemy import create_engine
                self._pg_engine = create_engine(
                    self.database_url,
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
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=30.0,
            check_same_thread=False
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _ensure_db_initialized(self) -> None:
        """Creates the required tables and indexes if they do not exist."""
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = self._get_connection()
        try:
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

                # 6. Post-Call AI Evaluator Table (Phase 6 Self-Learning Pipeline)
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

                # 7. Semantic Corrections Cache Table (Dynamic Self-Learning Memory)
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
                    hit_count INTEGER DEFAULT 0,
                    created_at TEXT NOT NULL,
                    last_hit_at TEXT
                );
                """)
                conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_corrections_norm 
                ON semantic_corrections_cache (normalized_utterance);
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
        finally:
            conn.close()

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

            # 1. Check idempotency: Has this provider call ID already been marked connected?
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
                    SET status='rejected_limit', termination_reason='daily_limit_exceeded', updated_at=?
                    WHERE provider_call_id=?
                    """, (now_iso, provider_call_id))
                else:
                    cur.execute("""
                    INSERT INTO call_records (
                        record_id, provider_call_id, caller_hash, caller_masked,
                        ist_date, status, termination_reason, idempotency_key, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 'rejected_limit', 'daily_limit_exceeded', ?, ?, ?)
                    """, (
                        str(uuid.uuid4()), provider_call_id, caller_hash, caller_masked,
                        ist_date, f"reject_{provider_call_id}", now_iso, now_iso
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

    def record_call_termination(
        self,
        provider_call_id: str,
        termination_reason: str = "normal_hangup"
    ) -> Tuple[bool, float, str]:
        """
        Records the disconnect of a call.
        Calculates actual duration and ensures idempotency.
        
        Returns:
            (success: bool, actual_duration_seconds: float, status_code: str)
        """
        now_utc = get_utc_now()
        now_iso = now_utc.isoformat()

        conn = self._get_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.cursor()

            cur.execute(
                "SELECT status, connected_at, duration_seconds FROM call_records WHERE provider_call_id=?",
                (provider_call_id,)
            )
            row = cur.fetchone()
            if not row:
                conn.rollback()
                return False, 0.0, "call_not_found"

            # Idempotency check: already terminated?
            if row["status"] in ("completed", "timeout"):
                conn.rollback()
                return True, float(row["duration_seconds"] or 0.0), "already_terminated"

            # Calculate actual duration
            duration = 0.0
            connected_at_str = row["connected_at"]
            if connected_at_str:
                try:
                    conn_dt = datetime.fromisoformat(connected_at_str)
                    if conn_dt.tzinfo is None:
                        conn_dt = conn_dt.replace(tzinfo=timezone.utc)
                    duration = max(0.0, (now_utc - conn_dt).total_seconds())
                except Exception:
                    pass

            final_status = "timeout" if termination_reason == "max_duration_180s" else "completed"

            cur.execute("""
            UPDATE call_records 
            SET status=?, disconnected_at=?, duration_seconds=?, termination_reason=?, updated_at=?
            WHERE provider_call_id=?
            """, (final_status, now_iso, duration, termination_reason, now_iso, provider_call_id))

            conn.commit()
            return True, duration, "terminated"

        except Exception as e:
            conn.rollback()
            logger.error(f"[CallStorage] Failed to record call termination: {e}")
            return False, 0.0, "database_error"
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


# Global singleton instance
call_storage = CallStorageEngine()

