"""
Call Sessions and Lifecycle PostgreSQL Repository for CityLinc Calling Agent.
Provides async repository operations for:
- Call session registration and state transitions
- Atomic daily call limits (max 3 connected calls / IST day)
- Browser vs. Telephony channel quota isolation
- Conversational turns, events, intent logs, and system error audit trails
"""
import logging
from typing import List, Optional, Dict, Any, Tuple
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.database.call_storage_postgres import (
    PostgresCallStorageEngine,
    postgres_call_storage,
)

logger = logging.getLogger("citylinc.repository.call")


class PostgresCallRepository:
    """High-level repository for managing call records, rate limits, and audit logs."""

    def __init__(self, engine: Optional[PostgresCallStorageEngine] = None):
        self.engine = engine or postgres_call_storage

    async def record_incoming_attempt(
        self,
        session_id: str,
        ist_date: str,
        channel: str = "telephony",
        provider_call_id: Optional[str] = None,
        caller_hash: Optional[str] = None,
        caller_masked: Optional[str] = None,
        db_session: Optional[AsyncSession] = None,
    ) -> bool:
        """Idempotently logs an inbound attempt prior to connection without incrementing quota."""
        return await self.engine.record_incoming_attempt(
            session_id=session_id,
            ist_date=ist_date,
            channel=channel,
            provider_call_id=provider_call_id,
            caller_hash=caller_hash,
            caller_masked=caller_masked,
            db_session=db_session,
        )

    async def register_connected_call(
        self,
        session_id: str,
        ist_date: str,
        caller_hash: Optional[str] = None,
        caller_masked: Optional[str] = None,
        channel: str = "telephony",
        provider_call_id: Optional[str] = None,
        max_limit: int = 3,
        duration_limit_sec: int = 180,
        db_session: Optional[AsyncSession] = None,
    ) -> Tuple[bool, int, str]:
        """
        Atomically checks daily limits and registers a connected call.
        Enforces:
        - Strict max 3 connected calls per caller per IST day for telephony.
        - Isolation for browser sessions: duration timer active, zero daily call quota consumed.
        """
        return await self.engine.atomic_check_and_register_connected(
            session_id=session_id,
            ist_date=ist_date,
            caller_hash=caller_hash,
            caller_masked=caller_masked,
            channel=channel,
            provider_call_id=provider_call_id,
            max_limit=max_limit,
            duration_limit_sec=duration_limit_sec,
            db_session=db_session,
        )

    async def record_call_termination(
        self,
        session_id: str,
        provider_call_id: Optional[str] = None,
        termination_reason: str = "normal_hangup",
        db_session: Optional[AsyncSession] = None,
    ) -> Tuple[bool, float, str]:
        """Records call disconnect, duration, and termination reason."""
        return await self.engine.record_call_termination(
            session_id=session_id,
            provider_call_id=provider_call_id,
            termination_reason=termination_reason,
            db_session=db_session,
        )

    async def get_daily_connected_count(
        self,
        caller_hash: str,
        ist_date: str,
        db_session: Optional[AsyncSession] = None,
    ) -> int:
        """Returns current connected call count for a caller on an IST date."""
        return await self.engine.get_daily_connected_count(
            caller_hash=caller_hash,
            ist_date=ist_date,
            db_session=db_session,
        )

    async def get_active_connected_calls(
        self,
        db_session: Optional[AsyncSession] = None,
    ) -> List[Dict[str, Any]]:
        """Returns currently active connected calls for timeout recovery."""
        return await self.engine.get_active_connected_calls(db_session=db_session)

    async def get_call_session(
        self,
        identifier: str,
        db_session: Optional[AsyncSession] = None,
    ) -> Optional[Dict[str, Any]]:
        """Retrieves a call session by session_id or provider_call_id."""
        return await self.engine.get_call_session(identifier=identifier, db_session=db_session)

    async def log_turn(
        self,
        session_id: str,
        turn_number: int,
        user_text: Optional[str] = None,
        assistant_text: Optional[str] = None,
        intent: Optional[str] = None,
        language: str = "mr-IN",
        latency_ms: Optional[int] = None,
        is_interrupted: bool = False,
        user_audio_duration_ms: Optional[int] = None,
        db_session: Optional[AsyncSession] = None,
    ) -> bool:
        """Logs a conversational turn."""
        return await self.engine.log_turn(
            session_id=session_id,
            turn_number=turn_number,
            user_text=user_text,
            assistant_text=assistant_text,
            intent=intent,
            language=language,
            latency_ms=latency_ms,
            is_interrupted=is_interrupted,
            user_audio_duration_ms=user_audio_duration_ms,
            db_session=db_session,
        )

    async def log_event(
        self,
        session_id: str,
        event_type: str,
        payload: Optional[Dict[str, Any]] = None,
        db_session: Optional[AsyncSession] = None,
    ) -> bool:
        """Logs a lifecycle event."""
        return await self.engine.log_event(
            session_id=session_id,
            event_type=event_type,
            payload=payload,
            db_session=db_session,
        )

    async def log_intent(
        self,
        session_id: str,
        turn_number: int,
        raw_utterance: str,
        detected_intent: str,
        confidence: Optional[float] = None,
        extracted_entities: Optional[Dict[str, Any]] = None,
        language: str = "mr-IN",
        db_session: Optional[AsyncSession] = None,
    ) -> bool:
        """Logs NLU intent classification."""
        return await self.engine.log_intent(
            session_id=session_id,
            turn_number=turn_number,
            raw_utterance=raw_utterance,
            detected_intent=detected_intent,
            confidence=confidence,
            extracted_entities=extracted_entities,
            language=language,
            db_session=db_session,
        )

    async def log_system_error(
        self,
        component: str,
        error_type: str,
        error_message: str,
        stack_trace: Optional[str] = None,
        session_id: Optional[str] = None,
        db_session: Optional[AsyncSession] = None,
    ) -> bool:
        """Logs an operational system error."""
        return await self.engine.log_system_error(
            component=component,
            error_type=error_type,
            error_message=error_message,
            stack_trace=stack_trace,
            session_id=session_id,
            db_session=db_session,
        )


# Global singleton repository instance
call_repository = PostgresCallRepository()

