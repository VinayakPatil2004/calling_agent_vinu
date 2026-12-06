"""
Conversation Manager for CityLinc AI Voice Agent.
Handles multilingual session state, message history, language switching, barge-in / interruption,
backed by UnifiedSession and pluggable SessionStore with TTL and LRU protection.
"""
import time
import uuid
import logging
import threading
from collections import OrderedDict
from typing import Any, Callable, Dict, Optional, Tuple

from backend.app.services.session_store import (
    SessionConflictError,
    UnifiedSession,
    SessionStoreInterface,
    session_store,
)

logger = logging.getLogger("citylinc.orchestrator")

# ConversationSession alias to UnifiedSession for 100% backward compatibility
ConversationSession = UnifiedSession


class ConversationManager:
    """Manages active conversation sessions across the application with bounded local cache."""

    def __init__(
        self,
        store: Optional[SessionStoreInterface] = None,
        max_local_cache_size: int = 1000,
    ):
        self.store = store or session_store
        self.sessions: OrderedDict[str, ConversationSession] = OrderedDict()
        self.max_local_cache_size = max(1, int(max_local_cache_size))
        self._lock = threading.RLock()

    def _cache_local(self, session: ConversationSession) -> None:
        """Caches the latest persisted session in a bounded LRU dictionary (local RAM only)."""
        with self._lock:
            sid = session.session_id
            if sid in self.sessions:
                self.sessions.move_to_end(sid)
            else:
                while len(self.sessions) >= self.max_local_cache_size:
                    self.sessions.popitem(last=False)
            self.sessions[sid] = session

    def get_or_create_session(
        self,
        session_id: Optional[str] = None,
        language: str = "mr-IN",
        client_ip: Optional[str] = None,
        caller_phone: Optional[str] = None,
    ) -> ConversationSession:
        """Retrieves an existing session from authoritative storage or atomically creates one."""
        sid = session_id or str(uuid.uuid4())
        session = self.store.get(sid)
        if session is not None:
            self._cache_local(session)
            return session

        for attempt in range(2):
            candidate = ConversationSession(
                session_id=sid,
                default_language=language,
                client_ip=client_ip,
                caller_phone=caller_phone,
            )
            try:
                self.store.save_cas(
                    candidate,
                    expected_version=0,
                    expected_generation=candidate.generation_id,
                )
                self._cache_local(candidate)
                logger.info(f"Created new session: {sid} [Default Language: {language}]")
                return candidate
            except SessionConflictError:
                session = self.store.get(sid)
                if session is not None:
                    self._cache_local(session)
                    return session
                if attempt == 1:
                    raise
        raise SessionConflictError(f"Failed to create or retrieve session '{sid}'.")

    def get_session(self, session_id: str) -> Optional[ConversationSession]:
        """Retrieves an existing session authoritatively from persistent storage, else None."""
        session = self.store.get(session_id)
        if session is None:
            with self._lock:
                self.sessions.pop(session_id, None)
            return None
        self._cache_local(session)
        return session

    def save_session(self, session: ConversationSession) -> None:
        """Persists session state atomically using expected CAS version and generation."""
        expected_ver = int(getattr(session, "state_version", 0) or 0)
        expected_gen = str(getattr(session, "generation_id", "") or "")
        session.last_active = time.time()
        self.store.save_cas(
            session,
            expected_version=expected_ver,
            expected_generation=expected_gen,
        )
        self._cache_local(session)

    def mutate_and_save(
        self,
        session: ConversationSession,
        mutator: Callable[[ConversationSession], Any],
        max_retries: int = 4,
    ) -> Tuple[ConversationSession, Any]:
        """
        Reloads authoritative session state, mutates an isolated copy, and commits via
        bounded CAS retry on SessionConflictError. Propagates storage outages immediately.
        """
        max_attempts = max(1, int(max_retries))
        caller_ver = int(getattr(session, "state_version", 0) or 0)
        caller_gen = str(getattr(session, "generation_id", "") or "")
        caller_had_gen = bool(caller_ver > 0 and caller_gen)

        for attempt in range(max_attempts):
            latest = self.store.get(session.session_id)
            if latest is None:
                if caller_had_gen or attempt > 0:
                    raise SessionConflictError(
                        f"Session '{session.session_id}' was deleted concurrently."
                    )
                base = UnifiedSession.from_dict(session.to_dict())
            else:
                if caller_had_gen and str(getattr(latest, "generation_id", "") or "") != caller_gen:
                    raise SessionConflictError(
                        f"Session '{session.session_id}' was recreated with a new generation."
                    )
                base = latest

            exp_ver = int(getattr(base, "state_version", 0) or 0)
            exp_gen = str(getattr(base, "generation_id", "") or "")
            working_copy = UnifiedSession.from_dict(base.to_dict())
            result = mutator(working_copy)
            working_copy.last_active = time.time()

            try:
                self.store.save_cas(
                    working_copy,
                    expected_version=exp_ver,
                    expected_generation=exp_gen,
                )
                self._cache_local(working_copy)
                return working_copy, result
            except SessionConflictError:
                if attempt >= max_attempts - 1:
                    raise

        raise SessionConflictError(f"Session '{session.session_id}' CAS retry budget exhausted.")

    def remove_session(self, session_id: str) -> bool:
        """Clears local cache immediately and deletes the session from persistent storage."""
        with self._lock:
            had_local = session_id in self.sessions
            self.sessions.pop(session_id, None)
        deleted = self.store.delete(session_id)
        if had_local or deleted:
            logger.info(f"Closed session: {session_id}")
        return deleted

    def _evict_local_expired(self, ttl_seconds: float) -> int:
        """Evicts stale entries from process-local RAM cache only without deleting shared storage."""
        with self._lock:
            now = time.time()
            expired = [
                sid for sid, s in list(self.sessions.items())
                if (now - s.last_active) > ttl_seconds
            ]
            for sid in expired:
                self.sessions.pop(sid, None)
            return len(expired)

    def cleanup_expired(self, ttl_seconds: float = 900) -> int:
        """
        Evicts expired process-local cache entries and triggers store-native expiration.
        Never deletes a shared persistent session based on stale worker-local timestamps.
        """
        local_evicted = self._evict_local_expired(ttl_seconds)
        persistent_evicted = self.store.cleanup_expired(ttl_seconds)
        return persistent_evicted if persistent_evicted > 0 else local_evicted


# Global singleton
conversation_manager = ConversationManager()
