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
        """Retrieves an existing session from authoritative storage or creates and persists a new one."""
        sid = session_id or str(uuid.uuid4())
        session = self.store.get(sid)
        if session is None:
            session = ConversationSession(
                session_id=sid,
                default_language=language,
                client_ip=client_ip,
                caller_phone=caller_phone,
            )
            self.store.save(session)
            self._cache_local(session)
            logger.info(f"Created new session: {sid} [Default Language: {language}]")
        else:
            self._cache_local(session)
        return session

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
        """Persists updated session state to authoritative storage before updating local cache."""
        session.last_active = time.time()
        self.store.save(session)
        self._cache_local(session)

    def mutate_and_save(
        self,
        session: ConversationSession,
        mutator: Callable[[ConversationSession], Any],
    ) -> Tuple[ConversationSession, Any]:
        """
        Reloads authoritative session state (when present), applies mutator to a working copy,
        and persists to storage cleanly so failed writes never leave dirty local state.
        """
        latest = self.store.get(session.session_id)
        target = latest if latest is not None else UnifiedSession.from_dict(session.to_dict())
        result = mutator(target)
        self.save_session(target)
        return target, result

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
