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
from pathlib import Path

from backend.app.core.config import settings

logger = logging.getLogger("citylinc.session_store")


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
            if session_id in self._store:
                self._store.move_to_end(session_id)
            else:
                # LRU hard ceiling protection
                while len(self._store) >= self.max_size:
                    evicted_id, _ = self._store.popitem(last=False)
                    logger.info(f"[LRU] Evicted oldest inactive session: {evicted_id} (capacity: {self.max_size})")
            self._store[session_id] = session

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


class SharedSQLiteSessionStore(SessionStoreInterface):
    """
    Multi-worker safe SQLite session store.
    Shares active sessions across multiple Uvicorn worker processes.
    """

    def __init__(self, db_path: Optional[Path] = None):
        from backend.app.database.call_storage import call_storage
        self.db_path = db_path or call_storage.db_path

    def _get_connection(self):
        import sqlite3
        conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def get(self, session_id: str) -> Optional[UnifiedSession]:
        conn = self._get_connection()
        try:
            cur = conn.cursor()
            cur.execute("SELECT session_data FROM active_sessions WHERE session_id=?", (session_id,))
            row = cur.fetchone()
            if not row:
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
            return session
        except Exception as e:
            logger.error(f"[SQLiteSessionStore] Error fetching session {session_id}: {e}")
            return None
        finally:
            conn.close()

    def save(self, session: UnifiedSession) -> None:
        conn = self._get_connection()
        try:
            data_json = json.dumps(session.to_dict())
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
        except Exception as e:
            logger.error(f"[SQLiteSessionStore] Error saving session {session.session_id}: {e}")
        finally:
            conn.close()

    def delete(self, session_id: str) -> bool:
        conn = self._get_connection()
        try:
            with conn:
                cur = conn.cursor()
                cur.execute("DELETE FROM active_sessions WHERE session_id=?", (session_id,))
                return cur.rowcount > 0
        except Exception as e:
            logger.error(f"[SQLiteSessionStore] Error deleting session {session_id}: {e}")
            return False
        finally:
            conn.close()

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
                return deleted
        except Exception as e:
            logger.error(f"[SQLiteSessionStore] Error cleaning expired sessions: {e}")
            return 0
        finally:
            conn.close()

    def count(self) -> int:
        conn = self._get_connection()
        try:
            cur = conn.cursor()
            cur.execute("SELECT COUNT(*) AS total FROM active_sessions")
            row = cur.fetchone()
            return int(row["total"]) if row else 0
        except Exception as e:
            logger.error(f"[SQLiteSessionStore] Error counting sessions: {e}")
            return 0
        finally:
            conn.close()

    def get_all_ids(self) -> List[str]:
        conn = self._get_connection()
        try:
            cur = conn.cursor()
            cur.execute("SELECT session_id FROM active_sessions")
            rows = cur.fetchall()
            return [r["session_id"] for r in rows]
        except Exception as e:
            logger.error(f"[SQLiteSessionStore] Error listing sessions: {e}")
            return []
        finally:
            conn.close()

    def clear(self) -> None:
        conn = self._get_connection()
        try:
            with conn:
                conn.execute("DELETE FROM active_sessions")
        except Exception as e:
            logger.error(f"[SQLiteSessionStore] Error clearing sessions: {e}")
        finally:
            conn.close()


class RedisSessionStore(SessionStoreInterface):
    """
    Multi-worker safe Redis session store.
    Shares UnifiedSession instances across multiple Uvicorn worker processes.
    Hardened with bounded ConnectionPool and health check probing.
    """

    def __init__(self, redis_url: Optional[str] = None, ttl_seconds: Optional[int] = None, max_connections: int = 50):
        self.redis_url = redis_url or settings.REDIS_URL or "redis://127.0.0.1:6379/0"
        self.ttl = int(ttl_seconds or settings.SESSION_TTL_SECONDS)
        self.max_connections = max_connections
        import redis
        self.pool = redis.ConnectionPool.from_url(
            self.redis_url,
            max_connections=self.max_connections,
            socket_timeout=2.0,
            socket_connect_timeout=2.0,
            retry_on_timeout=True,
            health_check_interval=30,
            decode_responses=True
        )
        self.client = redis.Redis(connection_pool=self.pool)
        self.prefix = "citylinc:unified_session:"
        self.is_degraded: bool = False
        self.last_error: Optional[str] = None
        self._local_fallback: Dict[str, UnifiedSession] = {}

    def _redis_key(self, session_id: str) -> str:
        return f"{self.prefix}{session_id}"

    def get(self, session_id: str) -> Optional[UnifiedSession]:
        try:
            raw = self.client.get(self._redis_key(session_id))
            if not raw:
                return self._local_fallback.get(session_id)
            data = json.loads(raw)
            session = UnifiedSession.from_dict(data)
            session.last_active = time.time()
            try:
                self.client.expire(self._redis_key(session_id), self.ttl)
            except Exception:
                pass
            return session
        except Exception as e:
            logger.error(f"[RedisSessionStore] Error fetching session {session_id}: {e}")
            self.is_degraded = True
            self.last_error = str(e)
            return self._local_fallback.get(session_id)

    def save(self, session: UnifiedSession) -> None:
        try:
            data_json = json.dumps(session.to_dict())
            self.client.setex(self._redis_key(session.session_id), self.ttl, data_json)
            self.is_degraded = False
        except Exception as e:
            logger.error(f"[RedisSessionStore] Error saving session {session.session_id}: {e}")
            self.is_degraded = True
            self.last_error = str(e)
            self._local_fallback[session.session_id] = session

    def delete(self, session_id: str) -> bool:
        self._local_fallback.pop(session_id, None)
        try:
            res = self.client.delete(self._redis_key(session_id))
            return bool(res > 0)
        except Exception as e:
            logger.error(f"[RedisSessionStore] Error deleting session {session_id}: {e}")
            return False

    def cleanup_expired(self, ttl_seconds: float) -> int:
        # Primary keys in Redis expire via Redis TTL; sweep any local degraded fallback entries
        if not self._local_fallback:
            return 0
        now = time.time()
        expired_ids = [
            sid for sid, sess in list(self._local_fallback.items())
            if now - getattr(sess, "last_active", now) > ttl_seconds
        ]
        for sid in expired_ids:
            self._local_fallback.pop(sid, None)
        return len(expired_ids)

    def count(self) -> int:
        return len(self.get_all_ids())

    def get_all_ids(self) -> List[str]:
        try:
            keys = []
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
            return keys
        except Exception as e:
            logger.error(f"[RedisSessionStore] Error listing sessions: {e}")
            return []

    def clear(self) -> None:
        try:
            pattern = f"{self.prefix}*"
            cursor = 0
            while True:
                cursor, matched = self.client.scan(cursor=cursor, match=pattern, count=100)
                if matched:
                    self.client.delete(*matched)
                if cursor == 0:
                    break
        except Exception as e:
            logger.error(f"[RedisSessionStore] Error clearing sessions: {e}")


def create_session_store(
    backend: Optional[str] = None,
    max_size: Optional[int] = None,
    db_path: Optional[Path] = None,
    redis_url: Optional[str] = None
) -> SessionStoreInterface:
    """Factory creating the configured session store backend."""
    selected_backend = (backend or settings.SESSION_STORE_BACKEND).lower()
    capacity = max_size or settings.SESSION_LRU_MAX_SIZE
    if selected_backend == "redis" or (backend is None and bool(settings.REDIS_URL)):
        try:
            store = RedisSessionStore(redis_url=redis_url or settings.REDIS_URL)
            store.client.ping()
            logger.info("Initializing RedisSessionStore (Multi-Worker Safe)")
            return store
        except Exception as e:
            logger.warning(f"RedisSessionStore initialization failed: {e}. Falling back to InMemoryTTLSessionStore.")
            return InMemoryTTLSessionStore(max_size=capacity)
    elif selected_backend == "sqlite":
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
