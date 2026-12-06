"""
Session & State Store Engine for CityLinc AI Voice Agent.
Implements:
- UnifiedSession: unified conversation and transit state
- Pluggable SessionStoreInterface
- InMemoryTTLSessionStore: fast thread-safe LRU + TTL store
- SharedSQLiteSessionStore: multi-worker safe SQLite persistence
- SessionJanitor: background asynchronous TTL garbage collection
"""
import time
import json
import uuid
import logging
import asyncio
import threading
from abc import ABC, abstractmethod
from typing import Dict, List, Optional, Any
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from pathlib import Path

from backend.app.core.config import settings

logger = logging.getLogger("citylinc.session_store")

VALID_SESSION_BACKENDS = ("redis", "sqlite", "memory")
VALID_DEPLOYMENT_ENVIRONMENTS = ("development", "staging", "production", "test")


class SessionStoreUnavailableError(RuntimeError):
    """Raised when a persistent session store backend (Redis or SQLite) fails or is unavailable."""


class SessionConflictError(RuntimeError):
    """Raised when an optimistic compare-and-swap (CAS) session write detects concurrent modification."""


class UnifiedSession:
    """
    Unified representation of a user conversation and transit session.
    Unifies ConversationSession and SessionTransitContext attributes.
    """

    def __init__(
        self,
        session_id: str,
        default_language: str = "mr-IN",
        client_ip: Optional[str] = None,
        caller_phone: Optional[str] = None
    ):
        self.session_id: str = session_id
        self.client_ip: Optional[str] = client_ip
        self.caller_phone: Optional[str] = caller_phone
        self.current_language: str = default_language
        self.requested_language: str = "auto"
        self.history: List[Dict[str, str]] = []
        self.current_turn_id: int = 0
        self.is_interrupted: bool = False
        self.consecutive_empty_count: int = 0
        self.created_at: float = time.time()
        self.last_active: float = time.time()

        # Persistence versioning & incarnation identity (Phase 4B CAS)
        self.state_version: int = 0
        self.generation_id: str = uuid.uuid4().hex

        # Transit context fields
        self.origin: Optional[str] = None
        self.destination: Optional[str] = None
        self.selected_route_id: Optional[int] = None
        self.selected_rno: Optional[str] = None
        self.extra_state: Dict[str, Any] = {}

    @property
    def metadata(self) -> Dict[str, Any]:
        """Backward-compatible metadata alias for extra_state."""
        if not hasattr(self, "extra_state") or self.extra_state is None:
            self.extra_state = {}
        return self.extra_state

    @metadata.setter
    def metadata(self, val: Dict[str, Any]) -> None:
        self.extra_state = val if val is not None else {}

    def add_user_message(self, text: str, language: Optional[str] = None) -> int:
        """Adds user message, updates language, and increments turn."""
        self.current_turn_id += 1
        self.is_interrupted = False
        self.last_active = time.time()

        if language and language in settings.SUPPORTED_LANGUAGES:
            self.current_language = language

        self.history.append({
            "role": "user",
            "content": text.strip()
        })

        if len(self.history) > 20:
            self.history = self.history[-20:]

        return self.current_turn_id

    def add_assistant_message(self, text: str, turn_id: int) -> bool:
        """Appends assistant message if turn was not interrupted."""
        if self.is_interrupted or turn_id != self.current_turn_id:
            logger.info(f"Skipping assistant message due to interruption (turn {turn_id} vs current {self.current_turn_id})")
            return False

        self.history.append({
            "role": "assistant",
            "content": text.strip()
        })
        self.last_active = time.time()
        return True

    def interrupt(self, turn_id: Optional[int] = None) -> int:
        """Triggers barge-in: flags interruption and updates turn counter."""
        if turn_id is not None and turn_id < self.current_turn_id and self.is_interrupted:
            logger.info(f"Session {self.session_id} already interrupted for turn {turn_id}")
            return self.current_turn_id

        self.is_interrupted = True
        self.current_turn_id += 1
        self.last_active = time.time()
        logger.info(f"Session {self.session_id} interrupted! Advanced to turn {self.current_turn_id}")
        return self.current_turn_id

    def reset(self) -> None:
        """Resets history and turn counters."""
        self.history.clear()
        self.current_turn_id = 0
        self.is_interrupted = False
        self.consecutive_empty_count = 0
        self.last_active = time.time()

    def to_dict(self) -> Dict[str, Any]:
        """Serializes session to dictionary for JSON persistence."""
        return {
            "session_id": self.session_id,
            "client_ip": self.client_ip,
            "caller_phone": self.caller_phone,
            "current_language": self.current_language,
            "requested_language": getattr(self, "requested_language", "auto"),
            "history": self.history,
            "current_turn_id": self.current_turn_id,
            "is_interrupted": self.is_interrupted,
            "consecutive_empty_count": self.consecutive_empty_count,
            "created_at": self.created_at,
            "last_active": self.last_active,
            "origin": self.origin,
            "destination": self.destination,
            "selected_route_id": self.selected_route_id,
            "selected_rno": self.selected_rno,
            "state_version": int(getattr(self, "state_version", 0) or 0),
            "generation_id": str(getattr(self, "generation_id", "") or ""),
            "extra_state": self.extra_state,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "UnifiedSession":
        """Deserializes dictionary back into UnifiedSession."""
        session = cls(
            session_id=data["session_id"],
            default_language=data.get("current_language", "mr-IN"),
            client_ip=data.get("client_ip"),
            caller_phone=data.get("caller_phone")
        )
        session.history = data.get("history", [])
        session.requested_language = data.get("requested_language", "auto")
        session.current_turn_id = data.get("current_turn_id", 0)
        session.is_interrupted = data.get("is_interrupted", False)
        session.consecutive_empty_count = data.get("consecutive_empty_count", 0)
        session.created_at = data.get("created_at", time.time())
        session.last_active = data.get("last_active", time.time())
        session.origin = data.get("origin")
        session.destination = data.get("destination")
        session.selected_route_id = data.get("selected_route_id")
        session.selected_rno = data.get("selected_rno")
        try:
            session.state_version = int(data.get("state_version", 0) or 0)
        except (TypeError, ValueError):
            session.state_version = 0
        raw_generation = data.get("generation_id")
        session.generation_id = str(raw_generation) if raw_generation is not None else ""
        session.extra_state = data.get("extra_state", {})
        return session


class SessionStoreInterface(ABC):
    """Abstract interface for session storage backends."""

    @abstractmethod
    def get(self, session_id: str) -> Optional[UnifiedSession]:
        """Retrieves session by ID or None if not found."""
        pass

    @abstractmethod
    def save(self, session: UnifiedSession) -> None:
        """Saves or updates a session."""
        pass

    @abstractmethod
    def save_cas(
        self,
        session: UnifiedSession,
        expected_version: int,
        expected_generation: Optional[str] = None,
    ) -> int:
        """
        Atomically saves session only when stored version and generation match expectations.
        Returns the committed state_version.
        Raises SessionConflictError on mismatch/race or SessionStoreUnavailableError on storage error.
        """
        pass

    @abstractmethod
    def delete(self, session_id: str) -> bool:
        """Deletes a session. Returns True if found and deleted."""
        pass

    @abstractmethod
    def cleanup_expired(self, ttl_seconds: float) -> int:
        """Evicts sessions inactive longer than ttl_seconds. Returns eviction count."""
        pass

    @abstractmethod
    def count(self) -> int:
        """Returns total active sessions."""
        pass

    @abstractmethod
    def get_all_ids(self) -> List[str]:
        """Returns list of active session IDs."""
        pass

    @abstractmethod
    def clear(self) -> None:
        """Clears all sessions."""
        pass

    def health_check(self, timeout_seconds: float = 2.0) -> Dict[str, Any]:
        """Returns structured store health telemetry without raising."""
        return {
            "status": "unhealthy" if getattr(self, "is_degraded", False) else "healthy",
            "backend": "custom",
            "is_degraded": bool(getattr(self, "is_degraded", False)),
            "last_error": None,
        }


class InMemoryTTLSessionStore(SessionStoreInterface):
    """
    Fast thread-safe in-memory session store with LRU eviction and TTL support.
    """

    def __init__(self, max_size: int = 10000):
        self.max_size = max_size
        self._store: OrderedDict[str, UnifiedSession] = OrderedDict()
        self._lock = threading.RLock()

    def get(self, session_id: str) -> Optional[UnifiedSession]:
        with self._lock:
            session = self._store.get(session_id)
            if session:
                session.last_active = time.time()
                self._store.move_to_end(session_id)
            return session

    def save(self, session: UnifiedSession) -> None:
        with self._lock:
            session_id = session.session_id
            if not getattr(session, "generation_id", ""):
                session.generation_id = uuid.uuid4().hex
            session.state_version = int(getattr(session, "state_version", 0) or 0) + 1
            if session_id in self._store:
                self._store.move_to_end(session_id)
            else:
                # LRU hard ceiling protection
                while len(self._store) >= self.max_size:
                    evicted_id, _ = self._store.popitem(last=False)
                    logger.info(f"[LRU] Evicted oldest inactive session: {evicted_id} (capacity: {self.max_size})")
            self._store[session_id] = session

    def save_cas(
        self,
        session: UnifiedSession,
        expected_version: int,
        expected_generation: Optional[str] = None,
    ) -> int:
        exp_ver = int(expected_version)
        exp_gen = str(expected_generation if expected_generation is not None else getattr(session, "generation_id", "") or "")
        with self._lock:
            session_id = session.session_id
            existing = self._store.get(session_id)
            if existing is None:
                if not (exp_ver == 0 and exp_gen != ""):
                    raise SessionConflictError(f"Session '{session_id}' is missing or was deleted.")
            else:
                curr_ver = int(getattr(existing, "state_version", 0) or 0)
                curr_gen = str(getattr(existing, "generation_id", "") or "")
                if exp_ver == 0 and exp_gen != "":
                    raise SessionConflictError(f"Session '{session_id}' already exists.")
                if curr_ver != exp_ver or curr_gen != exp_gen:
                    raise SessionConflictError(
                        f"Session '{session_id}' CAS conflict (expected v={exp_ver}, gen={exp_gen}; "
                        f"actual v={curr_ver}, gen={curr_gen})."
                    )

            committed_ver = exp_ver + 1
            committed_gen = exp_gen if exp_gen else uuid.uuid4().hex
            payload = session.to_dict()
            payload["state_version"] = committed_ver
            payload["generation_id"] = committed_gen
            stored_copy = UnifiedSession.from_dict(json.loads(json.dumps(payload)))

            if session_id in self._store:
                self._store.move_to_end(session_id)
            else:
                while len(self._store) >= self.max_size:
                    evicted_id, _ = self._store.popitem(last=False)
                    logger.info(f"[LRU] Evicted oldest inactive session: {evicted_id} (capacity: {self.max_size})")
            self._store[session_id] = stored_copy
            session.state_version = committed_ver
            session.generation_id = committed_gen
            return committed_ver

    def delete(self, session_id: str) -> bool:
        with self._lock:
            if session_id in self._store:
                del self._store[session_id]
                return True
            return False

    def cleanup_expired(self, ttl_seconds: float) -> int:
        with self._lock:
            now = time.time()
            expired_ids = [
                sid for sid, s in self._store.items()
                if (now - s.last_active) > ttl_seconds
            ]
            for sid in expired_ids:
                del self._store[sid]
            if expired_ids:
                logger.info(f"[TTL] Evicted {len(expired_ids)} expired sessions (TTL: {ttl_seconds}s)")
            return len(expired_ids)

    def count(self) -> int:
        with self._lock:
            return len(self._store)

    def get_all_ids(self) -> List[str]:
        with self._lock:
            return list(self._store.keys())

    def clear(self) -> None:
        with self._lock:
            self._store.clear()

    def health_check(self, timeout_seconds: float = 2.0) -> Dict[str, Any]:
        """Returns structured in-memory session store health telemetry."""
        with self._lock:
            active_count = len(self._store)
        return {
            "status": "healthy",
            "backend": "memory",
            "is_degraded": False,
            "last_error": None,
            "active_sessions": active_count,
            "max_size": self.max_size,
        }


class SharedSQLiteSessionStore(SessionStoreInterface):
    """
    Multi-worker safe SQLite session store.
    Shares active sessions across multiple Uvicorn worker processes.
    """

    def __init__(self, db_path: Optional[Path] = None):
        self._explicit_db_path: Optional[Path] = Path(db_path) if db_path is not None else None
        self.is_degraded: bool = False
        self.last_error: Optional[str] = None

    @property
    def db_path(self) -> Path:
        if self._explicit_db_path is not None:
            return self._explicit_db_path
        from backend.app.database.call_storage import call_storage

        if (
            Path(call_storage.db_path) == getattr(call_storage, "_init_settings_db_path", Path(call_storage.db_path))
            and Path(settings.CALL_RECORDS_DB_PATH) != Path(call_storage.db_path)
        ):
            return Path(settings.CALL_RECORDS_DB_PATH)
        return Path(call_storage.db_path)

    @db_path.setter
    def db_path(self, value: Optional[Path]) -> None:
        self._explicit_db_path = Path(value) if value is not None else None

    def _mark_healthy(self) -> None:
        self.is_degraded = False
        self.last_error = None

    def _fail_operation(self, op: str, exc: Exception) -> None:
        self.is_degraded = True
        self.last_error = f"{op}: {exc}"
        logger.error(f"[SQLiteSessionStore] {op} failed: {exc}")
        raise SessionStoreUnavailableError(f"SQLite session store {op} failed: {exc}") from exc

    def _get_connection(self):
        import sqlite3
        last_exc = None
        for attempt in range(8):
            conn = None
            try:
                conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA busy_timeout=30000;")
                mode_row = conn.execute("PRAGMA journal_mode;").fetchone()
                if not mode_row or str(mode_row[0]).lower() != "wal":
                    conn.execute("PRAGMA journal_mode=WAL;")
                conn.execute("PRAGMA synchronous=NORMAL;")
                return conn
            except sqlite3.OperationalError as exc:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                msg = str(exc).lower()
                if ("locked" in msg or "busy" in msg) and attempt < 7:
                    last_exc = exc
                    time.sleep(0.05 * (attempt + 1))
                    continue
                self._fail_operation("connect", exc)
            except Exception as exc:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                self._fail_operation("connect", exc)
        self._fail_operation("connect", last_exc or RuntimeError("SQLite busy"))

    def get(self, session_id: str) -> Optional[UnifiedSession]:
        conn = self._get_connection()
        try:
            cur = conn.cursor()
            cur.execute("SELECT session_data FROM active_sessions WHERE session_id=?", (session_id,))
            row = cur.fetchone()
            if not row:
                self._mark_healthy()
                return None
            data = json.loads(row["session_data"])
            session = UnifiedSession.from_dict(data)
            # Update last_active timestamp
            now = time.time()
            session.last_active = now
            with conn:
                conn.execute(
                    "UPDATE active_sessions SET last_active=? WHERE session_id=?",
                    (now, session_id)
                )
            self._mark_healthy()
            return session
        except SessionStoreUnavailableError:
            raise
        except Exception as e:
            self._fail_operation(f"get({session_id})", e)
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def save(self, session: UnifiedSession) -> None:
        conn = self._get_connection()
        try:
            committed_ver = int(getattr(session, "state_version", 0) or 0) + 1
            committed_gen = str(getattr(session, "generation_id", "") or "") or uuid.uuid4().hex
            payload = session.to_dict()
            payload["state_version"] = committed_ver
            payload["generation_id"] = committed_gen
            data_json = json.dumps(payload)
            with conn:
                conn.execute("""
                INSERT INTO active_sessions (
                    session_id, caller_phone, client_ip, language, session_data, last_active, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    caller_phone = excluded.caller_phone,
                    client_ip = excluded.client_ip,
                    language = excluded.language,
                    session_data = excluded.session_data,
                    last_active = excluded.last_active
                """, (
                    session.session_id,
                    session.caller_phone,
                    session.client_ip,
                    session.current_language,
                    data_json,
                    session.last_active,
                    session.created_at
                ))
            session.state_version = committed_ver
            session.generation_id = committed_gen
            self._mark_healthy()
        except SessionStoreUnavailableError:
            raise
        except Exception as e:
            self._fail_operation(f"save({session.session_id})", e)
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def save_cas(
        self,
        session: UnifiedSession,
        expected_version: int,
        expected_generation: Optional[str] = None,
    ) -> int:
        exp_ver = int(expected_version)
        exp_gen = str(expected_generation if expected_generation is not None else getattr(session, "generation_id", "") or "")
        committed_ver = exp_ver + 1
        committed_gen = exp_gen if exp_gen else uuid.uuid4().hex

        payload = session.to_dict()
        payload["state_version"] = committed_ver
        payload["generation_id"] = committed_gen
        data_json = json.dumps(payload)

        conn = self._get_connection()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            cur = conn.cursor()
            cur.execute("SELECT session_data FROM active_sessions WHERE session_id=?", (session.session_id,))
            row = cur.fetchone()

            if row is None:
                if not (exp_ver == 0 and exp_gen != ""):
                    conn.rollback()
                    self._mark_healthy()
                    raise SessionConflictError(f"Session '{session.session_id}' is missing or was deleted.")
                conn.execute(
                    """
                    INSERT INTO active_sessions (
                        session_id, caller_phone, client_ip, language, session_data, last_active, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        session.session_id,
                        session.caller_phone,
                        session.client_ip,
                        session.current_language,
                        data_json,
                        session.last_active,
                        session.created_at,
                    ),
                )
            else:
                try:
                    existing_data = json.loads(row["session_data"])
                except Exception:
                    conn.rollback()
                    self._mark_healthy()
                    raise SessionConflictError(f"Session '{session.session_id}' has corrupt persisted payload.")

                curr_ver = int(existing_data.get("state_version", 0) or 0)
                curr_gen = str(existing_data.get("generation_id") or "")
                if exp_ver == 0 and exp_gen != "":
                    conn.rollback()
                    self._mark_healthy()
                    raise SessionConflictError(f"Session '{session.session_id}' already exists.")
                if curr_ver != exp_ver or curr_gen != exp_gen:
                    conn.rollback()
                    self._mark_healthy()
                    raise SessionConflictError(
                        f"Session '{session.session_id}' CAS conflict (expected v={exp_ver}, gen={exp_gen}; "
                        f"actual v={curr_ver}, gen={curr_gen})."
                    )
                conn.execute(
                    """
                    UPDATE active_sessions
                    SET caller_phone = ?,
                        client_ip = ?,
                        language = ?,
                        session_data = ?,
                        last_active = ?
                    WHERE session_id = ?
                    """,
                    (
                        session.caller_phone,
                        session.client_ip,
                        session.current_language,
                        data_json,
                        session.last_active,
                        session.session_id,
                    ),
                )

            conn.commit()
            session.state_version = committed_ver
            session.generation_id = committed_gen
            self._mark_healthy()
            return committed_ver
        except (SessionConflictError, SessionStoreUnavailableError):
            raise
        except Exception as e:
            try:
                conn.rollback()
            except Exception:
                pass
            self._fail_operation(f"save_cas({session.session_id})", e)
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def delete(self, session_id: str) -> bool:
        conn = self._get_connection()
        try:
            with conn:
                cur = conn.cursor()
                cur.execute("DELETE FROM active_sessions WHERE session_id=?", (session_id,))
                deleted = cur.rowcount > 0
            self._mark_healthy()
            return deleted
        except SessionStoreUnavailableError:
            raise
        except Exception as e:
            self._fail_operation(f"delete({session_id})", e)
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def cleanup_expired(self, ttl_seconds: float) -> int:
        cutoff = time.time() - ttl_seconds
        conn = self._get_connection()
        try:
            with conn:
                cur = conn.cursor()
                cur.execute("DELETE FROM active_sessions WHERE last_active < ?", (cutoff,))
                deleted = cur.rowcount
                if deleted:
                    logger.info(f"[SQLiteSessionStore] Purged {deleted} expired sessions (TTL: {ttl_seconds}s)")
            self._mark_healthy()
            return deleted
        except SessionStoreUnavailableError:
            raise
        except Exception as e:
            self._fail_operation("cleanup_expired", e)
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def count(self) -> int:
        conn = self._get_connection()
        try:
            cur = conn.cursor()
            cur.execute("SELECT COUNT(*) AS total FROM active_sessions")
            row = cur.fetchone()
            total = int(row["total"]) if row else 0
            self._mark_healthy()
            return total
        except SessionStoreUnavailableError:
            raise
        except Exception as e:
            self._fail_operation("count", e)
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def get_all_ids(self) -> List[str]:
        conn = self._get_connection()
        try:
            cur = conn.cursor()
            cur.execute("SELECT session_id FROM active_sessions")
            rows = cur.fetchall()
            ids = [r["session_id"] for r in rows]
            self._mark_healthy()
            return ids
        except SessionStoreUnavailableError:
            raise
        except Exception as e:
            self._fail_operation("get_all_ids", e)
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def clear(self) -> None:
        conn = self._get_connection()
        try:
            with conn:
                conn.execute("DELETE FROM active_sessions")
            self._mark_healthy()
        except SessionStoreUnavailableError:
            raise
        except Exception as e:
            self._fail_operation("clear", e)
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def health_check(self, timeout_seconds: float = 2.0) -> Dict[str, Any]:
        """Probes SQLite connectivity without raising or exposing raw exception strings."""
        started = time.monotonic()
        conn = None
        try:
            conn = self._get_connection()
            conn.execute("SELECT 1;")
            elapsed_ms = round((time.monotonic() - started) * 1000.0, 2)
            self._mark_healthy()
            return {
                "status": "healthy",
                "backend": "sqlite",
                "is_degraded": False,
                "last_error": None,
                "latency_ms": elapsed_ms,
            }
        except Exception as exc:
            elapsed_ms = round((time.monotonic() - started) * 1000.0, 2)
            self.is_degraded = True
            self.last_error = f"health_check: {exc}"
            return {
                "status": "unhealthy",
                "backend": "sqlite",
                "is_degraded": True,
                "last_error": "SQLite session store health check failed",
                "latency_ms": elapsed_ms,
            }
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass


class RedisSessionStore(SessionStoreInterface):
    """
    Multi-worker safe Redis session store.
    Shares UnifiedSession instances across multiple Uvicorn worker processes.
    Hardened with bounded ConnectionPool, fail-closed error semantics, and health probing.
    """

    def __init__(
        self,
        redis_url: Optional[str] = None,
        ttl_seconds: Optional[int] = None,
        max_connections: int = 50,
    ):
        resolved_url = (redis_url if redis_url is not None else settings.REDIS_URL).strip()
        if not resolved_url:
            raise SessionStoreUnavailableError("RedisSessionStore requires a non-empty redis_url.")
        if int(max_connections) <= 0:
            raise ValueError("max_connections must be a positive integer.")

        self.redis_url = resolved_url
        self.ttl = int(ttl_seconds or settings.SESSION_TTL_SECONDS)
        self.max_connections = int(max_connections)
        self.prefix = "citylinc:unified_session:"
        self.is_degraded: bool = False
        self.last_error: Optional[str] = None
        self.last_healthy_at: Optional[float] = None

        try:
            import redis
            self.pool = redis.ConnectionPool.from_url(
                self.redis_url,
                max_connections=self.max_connections,
                socket_timeout=2.0,
                socket_connect_timeout=2.0,
                retry_on_timeout=True,
                health_check_interval=30,
                decode_responses=True,
            )
            self.client = redis.Redis(connection_pool=self.pool)
        except Exception as exc:
            self.is_degraded = True
            self.last_error = f"init: {exc}"
            raise SessionStoreUnavailableError(f"RedisSessionStore initialization failed: {exc}") from exc

    def _redis_key(self, session_id: str) -> str:
        return f"{self.prefix}{session_id}"

    def _mark_healthy(self) -> None:
        self.is_degraded = False
        self.last_error = None
        self.last_healthy_at = time.time()

    def _fail_operation(self, op: str, exc: Exception) -> None:
        self.is_degraded = True
        self.last_error = f"{op}: {exc}"
        logger.error(f"[RedisSessionStore] {op} failed: {exc}")
        raise SessionStoreUnavailableError(f"Redis session store {op} failed: {exc}") from exc

    def health_check(self, timeout_seconds: float = 2.0) -> Dict[str, Any]:
        """Performs an explicit, thread-bounded Redis connectivity probe without raising."""
        started = time.monotonic()
        bounded_timeout = max(0.1, float(timeout_seconds))
        executor = ThreadPoolExecutor(max_workers=1)
        try:
            future = executor.submit(self.client.ping)
            pong = bool(future.result(timeout=bounded_timeout))
            elapsed_ms = round((time.monotonic() - started) * 1000.0, 2)
            if not pong:
                self.is_degraded = True
                self.last_error = "health_check: Redis ping returned False"
                return {
                    "status": "unhealthy",
                    "backend": "redis",
                    "is_degraded": True,
                    "last_error": self.last_error,
                    "last_healthy_at": self.last_healthy_at,
                    "latency_ms": elapsed_ms,
                    "max_connections": self.max_connections,
                }
            self._mark_healthy()
            return {
                "status": "healthy",
                "backend": "redis",
                "is_degraded": False,
                "last_error": None,
                "last_healthy_at": self.last_healthy_at,
                "latency_ms": elapsed_ms,
                "max_connections": self.max_connections,
            }
        except FuturesTimeoutError:
            elapsed_ms = round((time.monotonic() - started) * 1000.0, 2)
            self.is_degraded = True
            self.last_error = f"health_check: Redis ping exceeded {bounded_timeout}s timeout"
            return {
                "status": "unhealthy",
                "backend": "redis",
                "is_degraded": True,
                "last_error": self.last_error,
                "last_healthy_at": self.last_healthy_at,
                "latency_ms": elapsed_ms,
                "max_connections": self.max_connections,
            }
        except Exception as exc:
            elapsed_ms = round((time.monotonic() - started) * 1000.0, 2)
            self.is_degraded = True
            self.last_error = f"health_check: {exc}"
            return {
                "status": "unhealthy",
                "backend": "redis",
                "is_degraded": True,
                "last_error": self.last_error,
                "last_healthy_at": self.last_healthy_at,
                "latency_ms": elapsed_ms,
                "max_connections": self.max_connections,
            }
        finally:
            executor.shutdown(wait=False, cancel_futures=True)

    def get(self, session_id: str) -> Optional[UnifiedSession]:
        key = self._redis_key(session_id)
        try:
            raw = self.client.get(key)
        except Exception as exc:
            self._fail_operation(f"get({session_id})", exc)

        if raw is None:
            self._mark_healthy()
            return None

        try:
            data = json.loads(raw)
            session = UnifiedSession.from_dict(data)
            session.last_active = time.time()
        except Exception as exc:
            self._fail_operation(f"deserialize({session_id})", exc)

        try:
            self.client.expire(key, self.ttl)
        except Exception as exc:
            self._fail_operation(f"expire({session_id})", exc)

        self._mark_healthy()
        return session

    _LUA_SAVE_CAS = """
local key = KEYS[1]
local ttl = tonumber(ARGV[1])
local expected_ver = tonumber(ARGV[2])
local expected_gen = ARGV[3]
local payload = ARGV[4]

local current_raw = redis.call('GET', key)
if not current_raw then
    if expected_ver == 0 and expected_gen ~= '' then
        redis.call('SETEX', key, ttl, payload)
        return 'OK'
    end
    return 'CONFLICT_MISSING'
end

local ok, current_data = pcall(cjson.decode, current_raw)
if not ok or type(current_data) ~= 'table' then
    return 'CONFLICT_CORRUPT'
end

local curr_ver = tonumber(current_data['state_version']) or 0
local curr_gen = current_data['generation_id']
if curr_gen == nil or curr_gen == false then
    curr_gen = ''
else
    curr_gen = tostring(curr_gen)
end

if expected_ver == 0 and expected_gen ~= '' then
    return 'CONFLICT_EXISTS'
end

if curr_ver ~= expected_ver or curr_gen ~= expected_gen then
    return 'CONFLICT_STALE'
end

redis.call('SETEX', key, ttl, payload)
return 'OK'
"""

    def save(self, session: UnifiedSession) -> None:
        try:
            committed_ver = int(getattr(session, "state_version", 0) or 0) + 1
            committed_gen = str(getattr(session, "generation_id", "") or "") or uuid.uuid4().hex
            payload = session.to_dict()
            payload["state_version"] = committed_ver
            payload["generation_id"] = committed_gen
            data_json = json.dumps(payload)
            self.client.setex(self._redis_key(session.session_id), self.ttl, data_json)
            session.state_version = committed_ver
            session.generation_id = committed_gen
            self._mark_healthy()
        except Exception as exc:
            self._fail_operation(f"save({session.session_id})", exc)

    def save_cas(
        self,
        session: UnifiedSession,
        expected_version: int,
        expected_generation: Optional[str] = None,
    ) -> int:
        exp_ver = int(expected_version)
        exp_gen = str(expected_generation if expected_generation is not None else getattr(session, "generation_id", "") or "")
        committed_ver = exp_ver + 1
        committed_gen = exp_gen if exp_gen else uuid.uuid4().hex

        payload = session.to_dict()
        payload["state_version"] = committed_ver
        payload["generation_id"] = committed_gen
        data_json = json.dumps(payload)
        key = self._redis_key(session.session_id)

        try:
            status_res = self.client.eval(
                self._LUA_SAVE_CAS,
                1,
                key,
                str(self.ttl),
                str(exp_ver),
                exp_gen,
                data_json,
            )
            if isinstance(status_res, bytes):
                status_res = status_res.decode("utf-8")
        except Exception as exc:
            self._fail_operation(f"save_cas({session.session_id})", exc)

        if status_res == "OK":
            session.state_version = committed_ver
            session.generation_id = committed_gen
            self._mark_healthy()
            return committed_ver

        self._mark_healthy()
        raise SessionConflictError(
            f"Session '{session.session_id}' CAS conflict ({status_res}; "
            f"expected v={exp_ver}, gen={exp_gen})."
        )

    def delete(self, session_id: str) -> bool:
        try:
            res = self.client.delete(self._redis_key(session_id))
            self._mark_healthy()
            return bool(res > 0)
        except Exception as exc:
            self._fail_operation(f"delete({session_id})", exc)

    def cleanup_expired(self, ttl_seconds: float) -> int:
        # Redis natively evicts keys when TTL expires; nothing worker-local to sweep.
        return 0

    def count(self) -> int:
        return len(self.get_all_ids())

    def get_all_ids(self) -> List[str]:
        try:
            keys: List[str] = []
            cursor = 0
            pattern = f"{self.prefix}*"
            while True:
                cursor, matched = self.client.scan(cursor=cursor, match=pattern, count=100)
                for k in matched:
                    if isinstance(k, bytes):
                        k = k.decode("utf-8")
                    keys.append(k[len(self.prefix):])
                if cursor == 0:
                    break
            self._mark_healthy()
            return keys
        except Exception as exc:
            self._fail_operation("scan", exc)

    def clear(self) -> None:
        try:
            cursor = 0
            pattern = f"{self.prefix}*"
            while True:
                cursor, matched = self.client.scan(cursor=cursor, match=pattern, count=100)
                if matched:
                    self.client.delete(*matched)
                if cursor == 0:
                    break
            self._mark_healthy()
        except Exception as exc:
            self._fail_operation("clear", exc)


def create_session_store(
    backend: Optional[str] = None,
    max_size: Optional[int] = None,
    db_path: Optional[Path] = None,
    redis_url: Optional[str] = None,
    environment: Optional[str] = None,
) -> SessionStoreInterface:
    """Factory creating the validated session store backend (fail-closed in production/staging)."""
    env_norm = (environment if environment is not None else settings.ENVIRONMENT).strip().lower()
    if env_norm not in VALID_DEPLOYMENT_ENVIRONMENTS:
        raise ValueError(
            f"Unrecognized environment '{env_norm}'. "
            f"Expected one of: {', '.join(VALID_DEPLOYMENT_ENVIRONMENTS)}."
        )

    raw_backend = backend if backend is not None else settings.SESSION_STORE_BACKEND
    selected_backend = (raw_backend or "").strip().lower()

    if selected_backend not in VALID_SESSION_BACKENDS:
        raise ValueError(
            f"Invalid session store backend '{selected_backend}'. "
            f"Expected one of: {', '.join(VALID_SESSION_BACKENDS)}."
        )

    is_restricted_env = env_norm in ("production", "staging")
    effective_redis_url = (redis_url if redis_url is not None else settings.REDIS_URL).strip()

    if is_restricted_env:
        if selected_backend != "redis":
            raise ValueError(
                f"{env_norm.title()} environment requires SESSION_STORE_BACKEND='redis' "
                f"(got '{selected_backend}')."
            )
        if not effective_redis_url:
            raise ValueError(
                f"{env_norm.title()} environment requires a non-empty REDIS_URL for RedisSessionStore."
            )

    capacity = max_size or settings.SESSION_LRU_MAX_SIZE
    if selected_backend == "redis":
        if not effective_redis_url:
            raise ValueError("SESSION_STORE_BACKEND='redis' requires a non-empty REDIS_URL.")
        store = RedisSessionStore(redis_url=effective_redis_url)
        try:
            pong = bool(store.client.ping())
        except Exception as exc:
            store.is_degraded = True
            store.last_error = f"ping: {exc}"
            raise SessionStoreUnavailableError(
                f"RedisSessionStore startup ping failed: {exc}"
            ) from exc
        if not pong:
            store.is_degraded = True
            store.last_error = "ping: returned False"
            raise SessionStoreUnavailableError("RedisSessionStore startup ping returned False.")
        store._mark_healthy()
        logger.info("Initializing RedisSessionStore (Multi-Worker Safe)")
        return store

    if selected_backend == "sqlite":
        logger.info("Initializing SharedSQLiteSessionStore (Multi-Worker Safe)")
        return SharedSQLiteSessionStore(db_path=db_path)

    logger.info(f"Initializing InMemoryTTLSessionStore (LRU Capacity: {capacity})")
    return InMemoryTTLSessionStore(max_size=capacity)


class SessionJanitor:
    """
    Background asynchronous task that periodically sweeps and purges expired sessions.
    """

    def __init__(
        self,
        store: Optional[SessionStoreInterface] = None,
        sweep_interval_seconds: float = 60.0,
        ttl_seconds: Optional[float] = None
    ):
        self.store = store or session_store
        self.sweep_interval = sweep_interval_seconds
        self.ttl_seconds = ttl_seconds or settings.SESSION_TTL_SECONDS
        self._task: Optional[asyncio.Task] = None
        self._running = False

    def run_once(self) -> int:
        """Synchronously executes a single sweep across session store and engines."""
        evicted = self.store.cleanup_expired(self.ttl_seconds)
        try:
            from backend.app.orchestrator.conversation_manager import conversation_manager
            evicted += conversation_manager.cleanup_expired(self.ttl_seconds)
        except Exception:
            pass
        try:
            from backend.app.services.conversation_context import context_engine
            evicted += context_engine.cleanup_expired(self.ttl_seconds)
        except Exception:
            pass
        return evicted

    async def _sweep_loop(self):
        while self._running:
            try:
                await asyncio.sleep(self.sweep_interval)
                self.run_once()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"[Janitor] Error during sweep: {e}")

    def start(self):
        """Starts the background janitor task once per process in the running asyncio loop."""
        if self._running and self._task and not self._task.done():
            return
        try:
            loop = asyncio.get_running_loop()
            self._running = True
            self._task = loop.create_task(self._sweep_loop())
            logger.info(f"[Janitor] Background session janitor started (Sweep interval: {self.sweep_interval}s, TTL: {self.ttl_seconds}s)")
        except RuntimeError:
            self._running = False
            self._task = None
            logger.debug("[Janitor] No running event loop to start background janitor.")

    def stop(self):
        """Stops the janitor task synchronously."""
        self._running = False
        task = self._task
        self._task = None
        if task and not task.done():
            task.cancel()
            logger.info("[Janitor] Background session janitor stopped.")

    async def stop_async(self):
        """Stops and awaits cancellation of the janitor task cleanly."""
        self._running = False
        task = self._task
        self._task = None
        if task and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            logger.info("[Janitor] Background session janitor stopped and drained.")


# Default global instances
session_store = create_session_store()
session_janitor = SessionJanitor(store=session_store)
