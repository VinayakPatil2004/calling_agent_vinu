"""
Conversation Manager for CityLinc AI Voice Agent.
Handles multilingual session state, message history, language switching, barge-in / interruption,
backed by UnifiedSession and pluggable SessionStore with TTL and LRU protection.
"""
import time
import uuid
import logging
from typing import Dict, List, Optional, Any

from backend.app.core.config import settings
from backend.app.services.session_store import (
    UnifiedSession,
    SessionStoreInterface,
    session_store
)

logger = logging.getLogger("citylinc.orchestrator")

# ConversationSession alias to UnifiedSession for 100% backward compatibility
ConversationSession = UnifiedSession


class ConversationManager:
    """Manages active conversation sessions across the application with TTL & LRU."""

    def __init__(self, store: Optional[SessionStoreInterface] = None):
        self.store = store or session_store
        self.sessions: Dict[str, ConversationSession] = {}

    def get_or_create_session(
        self,
        session_id: Optional[str] = None,
        language: str = "mr-IN",
        client_ip: Optional[str] = None,
        caller_phone: Optional[str] = None
    ) -> ConversationSession:
        """Retrieves an existing session or creates a new one."""
        sid = session_id or str(uuid.uuid4())
        session = self.store.get(sid)
        if session is None:
            session = ConversationSession(
                session_id=sid,
                default_language=language,
                client_ip=client_ip,
                caller_phone=caller_phone
            )
            self.store.save(session)
            self.sessions[sid] = session
            logger.info(f"Created new session: {sid} [Default Language: {language}]")
        else:
            self.sessions[sid] = session
        return session

    def get_session(self, session_id: str) -> Optional[ConversationSession]:
        """Retrieves an existing session if present, else None."""
        return self.store.get(session_id)

    def remove_session(self, session_id: str) -> None:
        """Cleans up a session when WebSocket closes."""
        self.store.delete(session_id)
        if session_id in self.sessions:
            del self.sessions[session_id]
            logger.info(f"Closed session: {session_id}")

    def cleanup_expired(self, ttl_seconds: float = 900) -> int:
        """Removes sessions inactive longer than ttl_seconds."""
        now = time.time()
        expired = [sid for sid, s in list(self.sessions.items()) if (now - s.last_active) > ttl_seconds]
        for sid in expired:
            self.remove_session(sid)
        return len(expired)


# Global singleton
conversation_manager = ConversationManager()
