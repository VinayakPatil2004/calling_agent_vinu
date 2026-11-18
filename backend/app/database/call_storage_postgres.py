"""
PostgreSQL Async Call Storage Engine for CityLinc Voice Agent.
Implements ACID-compliant, concurrency-safe daily rate-limiting:
- Enforces strict maximum 3 connected calls per caller per IST day.
- Atomic PostgreSQL UPSERT with RETURNING connected_count prevents race conditions.
- Browser sessions do not use synthetic numbers or consume telephony limits.
- Transactional state transition between call_sessions and daily_call_counters.
- Duplicate connection events are strictly idempotent and do not increment twice.
- Failed / unanswered calls do not consume a counter slot.
"""
import logging
from datetime import datetime, timezone, timedelta
from typing import Optional, Tuple, List, Dict, Any

from sqlalchemy import select, text, func, update, or_
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.database.session import get_async_session_factory
from backend.app.models.call import (
    DailyCallCounter,
    CallSession,
    CallTurn,
    CallEvent,
    IntentLog,
    SystemError,
)
from backend.app.services.timezone_utils import get_utc_now

logger = logging.getLogger("citylinc.call_storage_postgres")


class PostgresCallStorageEngine:
    """Async PostgreSQL engine for durable call tracking and concurrency-safe rate-limiting."""

    def __init__(self, session_factory=None):
        self._session_factory = session_factory

    def _get_factory(self):
        if self._session_factory is not None:
            return self._session_factory
        return get_async_session_factory()

    async def record_incoming_attempt(
        self,
        session_id: Optional[str] = None,
        ist_date: Optional[str] = None,
        channel: str = "telephony",
        provider_call_id: Optional[str] = None,
        caller_hash: Optional[str] = None,
        caller_masked: Optional[str] = None,
        db_session: Optional[AsyncSession] = None,
        **kwargs: Any,
    ) -> bool:
        """
        Idempotently logs an incoming call attempt before connection.
        Does NOT increment the connected call counter.
        Failed or unanswered calls remain in 'initiated'/'failed' state and never consume slots.
        """
        eff_session_id = session_id or provider_call_id or kwargs.get("provider_call_id") or "sess_unknown"
        eff_provider_id = provider_call_id or session_id or kwargs.get("provider_call_id")
        eff_ist_date = ist_date or kwargs.get("ist_date") or get_utc_now().strftime("%Y-%m-%d")
        eff_caller_hash = caller_hash or kwargs.get("caller_hash")
        eff_caller_masked = caller_masked or kwargs.get("caller_masked")

        async def _execute(s: AsyncSession) -> bool:
            try:
                # Check if session already exists
                stmt = select(CallSession).where(
                    or_(
                        CallSession.session_id == eff_session_id,
                        CallSession.provider_call_id == eff_provider_id,
                    )
                )
                res = await s.execute(stmt)
                existing = res.scalar_one_or_none()
                if existing:
                    return True

                now_utc = get_utc_now()
                call = CallSession(
                    session_id=eff_session_id,
                    channel=channel,
                    provider_call_id=eff_provider_id,
                    caller_hash=eff_caller_hash,
                    caller_masked=eff_caller_masked,
                    ist_date=eff_ist_date,
                    status="initiated",
                    idempotency_key=f"init_{eff_session_id}",
                    created_at=now_utc,
                    updated_at=now_utc,
                )
                s.add(call)
                await s.commit()
                return True
            except Exception as e:
                await s.rollback()
                logger.error(f"[PostgresCallStorage] Failed to record incoming attempt: {e}")
                return False

        if db_session is not None:
            return await _execute(db_session)
        async with self._get_factory()() as session:
            return await _execute(session)

    async def expire_abandoned_active_calls(self, db_session: Optional[AsyncSession] = None) -> int:
        """Batch expires any active connected calls whose deadline has passed."""
        now_utc = get_utc_now()
        async def _execute(s: AsyncSession) -> int:
            stmt = text("""
                UPDATE call_sessions
                SET status = 'timeout_abandoned',
                    disconnected_at = :now_utc,
                    termination_reason = 'max_duration_180s',
                    duration_seconds = 180.0,
                    updated_at = :now_utc
                WHERE status = 'connected' AND deadline_at IS NOT NULL AND deadline_at <= :now_utc
            """)
            res = await s.execute(stmt, {"now_utc": now_utc})
            await s.commit()
            return res.rowcount
        if db_session is not None:
            return await _execute(db_session)
        async with self._get_factory()() as session:
            return await _execute(session)
    async def atomic_check_and_register_connected(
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
        Atomically enforces the daily limit and registers a successfully connected call.

        Guarantees:
        - Atomic PostgreSQL UPSERT with WHERE clause: ensures concurrent requests never exceed max_limit.
        - Transactionally couples counter reservation with call_sessions state transition to 'connected'.
        - Idempotency: duplicate webhooks/events for the same call do NOT increment again.
        - Browser sessions never touch daily_call_counters or consume telephony quotas.
        - Failed connection attempts do not increment the counter.

        Returns:
            (allowed: bool, current_count: int, status_code: str)
            status_code in ('connected', 'already_connected', 'rejected_daily_limit', 'database_error')
        """
        async def _execute(s: AsyncSession) -> Tuple[bool, int, str]:
            now_utc = get_utc_now()
            deadline_utc = now_utc + timedelta(seconds=duration_limit_sec)

            # -------------------------------------------------------------
            # 1. BROWSER SESSIONS: Isolated from telephony quotas
            # -------------------------------------------------------------
            if channel == "browser":
                try:
                    stmt = select(CallSession).where(CallSession.session_id == session_id)
                    res = await s.execute(stmt)
                    session_rec = res.scalar_one_or_none()

                    if session_rec:
                        if session_rec.status in ("connected", "completed", "timeout"):
                            return True, 0, "already_connected"
                        session_rec.status = "connected"
                        session_rec.connected_at = now_utc
                        session_rec.deadline_at = deadline_utc
                        session_rec.updated_at = now_utc
                    else:
                        session_rec = CallSession(
                            session_id=session_id,
                            channel="browser",
                            provider_call_id=provider_call_id,
                            caller_hash=None,
                            caller_masked=None,
                            ist_date=ist_date,
                            status="connected",
                            connected_at=now_utc,
                            deadline_at=deadline_utc,
                            created_at=now_utc,
                            updated_at=now_utc,
                        )
                        s.add(session_rec)
                    await s.commit()
                    return True, 0, "connected"
                except Exception as e:
                    await s.rollback()
                    logger.error(f"[PostgresCallStorage] Browser connect error: {e}")
                    return False, 0, "database_error"

            # -------------------------------------------------------------
            # 2. TELEPHONY SESSIONS: Must have caller_hash & ist_date
            # -------------------------------------------------------------
            if not caller_hash or not ist_date:
                logger.error("[PostgresCallStorage] Telephony session missing caller_hash or ist_date")
                return False, 0, "invalid_caller"

            try:
                # ---------------------------------------------------------
                # Step A: Idempotency Check on CallSession
                # ---------------------------------------------------------
                conditions = [CallSession.session_id == session_id]
                if provider_call_id:
                    conditions.append(CallSession.provider_call_id == provider_call_id)
                stmt = select(CallSession).where(or_(*conditions))
                res = await s.execute(stmt)
                session_rec = res.scalar_one_or_none()

                if session_rec and session_rec.status in ("connected", "completed", "timeout"):
                    # Already connected or completed; fetch current count without incrementing
                    cnt_stmt = select(DailyCallCounter.connected_count).where(
                        DailyCallCounter.caller_hash == caller_hash,
                        DailyCallCounter.ist_date == ist_date
                    )
                    cnt_res = await s.execute(cnt_stmt)
                    cur_cnt = cnt_res.scalar_one_or_none() or 1
                    return True, cur_cnt, "already_connected"

                # ---------------------------------------------------------
                # Step B: Atomic PostgreSQL UPSERT Reservation
                # ---------------------------------------------------------
                upsert_sql = text("""
                INSERT INTO daily_call_counters (
                    caller_hash,
                    ist_date,
                    connected_count,
                    updated_at
                )
                VALUES (
                    :caller_hash,
                    :ist_date,
                    1,
                    NOW()
                )
                ON CONFLICT (caller_hash, ist_date)
                DO UPDATE SET
                    connected_count = daily_call_counters.connected_count + 1,
                    updated_at = NOW()
                WHERE daily_call_counters.connected_count < :max_limit
                RETURNING connected_count;
                """)

                upsert_res = await s.execute(
                    upsert_sql,
                    {
                        "caller_hash": caller_hash,
                        "ist_date": ist_date,
                        "max_limit": max_limit,
                    }
                )
                returned_row = upsert_res.fetchone()

                if returned_row is None:
                    # Daily limit reached! (Already at max_limit)
                    # Mark session as rejected_limit if record exists
                    if session_rec:
                        session_rec.status = "rejected_limit"
                        session_rec.termination_reason = "daily_limit_exceeded"
                        session_rec.updated_at = now_utc
                    else:
                        rejected_rec = CallSession(
                            session_id=session_id,
                            channel=channel,
                            provider_call_id=provider_call_id,
                            caller_hash=caller_hash,
                            caller_masked=caller_masked,
                            ist_date=ist_date,
                            status="rejected_limit",
                            termination_reason="daily_limit_exceeded",
                            created_at=now_utc,
                            updated_at=now_utc,
                        )
                        s.add(rejected_rec)
                    await s.commit()
                    return False, max_limit, "rejected_daily_limit"

                reserved_count = returned_row[0]

                # ---------------------------------------------------------
                # Step C: Transition CallSession to 'connected' in SAME TX
                # ---------------------------------------------------------
                if session_rec:
                    session_rec.status = "connected"
                    session_rec.connected_at = now_utc
                    session_rec.deadline_at = deadline_utc
                    session_rec.caller_hash = caller_hash
                    session_rec.caller_masked = caller_masked
                    session_rec.ist_date = ist_date
                    session_rec.updated_at = now_utc
                else:
                    session_rec = CallSession(
                        session_id=session_id,
                        channel=channel,
                        provider_call_id=provider_call_id,
                        caller_hash=caller_hash,
                        caller_masked=caller_masked,
                        ist_date=ist_date,
                        status="connected",
                        connected_at=now_utc,
                        deadline_at=deadline_utc,
                        created_at=now_utc,
                        updated_at=now_utc,
                    )
                    s.add(session_rec)

                await s.commit()
                return True, reserved_count, "connected"

            except Exception as e:
                await s.rollback()
                logger.error(f"[PostgresCallStorage] Atomic connect failure: {e}")
                return False, 0, "database_error"

        if db_session is not None:
            return await _execute(db_session)
        async with self._get_factory()() as session:
            return await _execute(session)

    async def expire_abandoned_active_calls(self, db_session: Optional[AsyncSession] = None) -> int:
        """Batch expires any active connected calls whose deadline has passed."""
        now_utc = get_utc_now()
        async def _execute(s: AsyncSession) -> int:
            stmt = text("""
                UPDATE call_sessions
                SET status = 'timeout_abandoned',
                    disconnected_at = :now_utc,
                    termination_reason = 'max_duration_180s',
                    duration_seconds = 180.0,
                    updated_at = :now_utc
                WHERE status = 'connected' AND deadline_at IS NOT NULL AND deadline_at <= :now_utc
            """)
            res = await s.execute(stmt, {"now_utc": now_utc})
            await s.commit()
            return res.rowcount
        if db_session is not None:
            return await _execute(db_session)
        async with self._get_factory()() as session:
            return await _execute(session)
    async def record_call_termination(
        self,
        session_id: str,
        provider_call_id: Optional[str] = None,
        termination_reason: str = "normal_hangup",
        db_session: Optional[AsyncSession] = None,
    ) -> Tuple[bool, float, str]:
        """
        Records the termination of a connected call session.
        Idempotent: terminating an already-completed call returns the recorded duration.
        """
        async def _execute(s: AsyncSession) -> Tuple[bool, float, str]:
            now_utc = get_utc_now()
            try:
                conditions = [CallSession.session_id == session_id]
                if provider_call_id:
                    conditions.append(CallSession.provider_call_id == provider_call_id)
                stmt = select(CallSession).where(or_(*conditions))
                res = await s.execute(stmt)
                session_rec = res.scalar_one_or_none()

                if not session_rec:
                    return False, 0.0, "call_not_found"

                if session_rec.status in ("completed", "timeout"):
                    return True, float(session_rec.duration_seconds or 0.0), "already_terminated"

                # Calculate actual duration
                duration = 0.0
                ref_dt = session_rec.connected_at or session_rec.created_at
                if ref_dt:
                    conn_dt = ref_dt
                    if conn_dt.tzinfo is None:
                        conn_dt = conn_dt.replace(tzinfo=timezone.utc)
                    duration = max(0.0, (now_utc - conn_dt).total_seconds())

                final_status = "timeout" if termination_reason == "max_duration_180s" else "completed"
                session_rec.status = final_status
                session_rec.disconnected_at = now_utc
                session_rec.duration_seconds = duration
                session_rec.termination_reason = termination_reason
                session_rec.updated_at = now_utc

                await s.commit()
                return True, duration, "terminated"
            except Exception as e:
                await s.rollback()
                logger.error(f"[PostgresCallStorage] Termination recording failed: {e}")
                return False, 0.0, "database_error"

        if db_session is not None:
            return await _execute(db_session)
        async with self._get_factory()() as session:
            return await _execute(session)

    async def expire_abandoned_active_calls(self, db_session: Optional[AsyncSession] = None) -> int:
        """Batch expires any active connected calls whose deadline has passed."""
        now_utc = get_utc_now()
        async def _execute(s: AsyncSession) -> int:
            stmt = text("""
                UPDATE call_sessions
                SET status = 'timeout_abandoned',
                    disconnected_at = :now_utc,
                    termination_reason = 'max_duration_180s',
                    duration_seconds = 180.0,
                    updated_at = :now_utc
                WHERE status = 'connected' AND deadline_at IS NOT NULL AND deadline_at <= :now_utc
            """)
            res = await s.execute(stmt, {"now_utc": now_utc})
            await s.commit()
            return res.rowcount
        if db_session is not None:
            return await _execute(db_session)
        async with self._get_factory()() as session:
            return await _execute(session)
    def _get_sync_engine(self):
        if not hasattr(self, "_sync_engine") or self._sync_engine is None:
            from sqlalchemy import create_engine
            from backend.app.core.config import settings
            from backend.app.database.session import clean_postgres_url
            url = clean_postgres_url(settings.DATABASE_URL, async_driver=False)
            self._sync_engine = create_engine(url, pool_pre_ping=True)
        return self._sync_engine

    def get_connected_count_sync(self, caller_hash: str, ist_date: str) -> int:
        """Synchronous query for daily connected count using sync engine."""
        from sqlalchemy import text
        try:
            eng = self._get_sync_engine()
            with eng.connect() as conn:
                res = conn.execute(
                    text("SELECT connected_count FROM daily_call_counters WHERE caller_hash = :ch AND ist_date = :dt"),
                    {"ch": caller_hash, "dt": ist_date}
                )
                val = res.scalar()
                return val if val is not None else 0
        except Exception as e:
            logger.error(f"[PostgresCallStorage] Sync count query failed: {e}")
            return 0

    def get_call_record(self, provider_call_id: str) -> Optional[Dict[str, Any]]:
        """Synchronously retrieves a single call session record by provider call ID for audit inspection."""
        from sqlalchemy import text
        try:
            eng = self._get_sync_engine()
            with eng.connect() as conn:
                res = conn.execute(
                    text("""
                    SELECT session_id, provider_call_id, channel, caller_hash, caller_masked,
                           ist_date, status, connected_at, disconnected_at, deadline_at,
                           duration_seconds, termination_reason
                    FROM call_sessions
                    WHERE provider_call_id = :cid OR session_id = :cid
                    """),
                    {"cid": provider_call_id}
                )
                row = res.mappings().fetchone()
                return dict(row) if row else None
        except Exception as e:
            logger.error(f"[PostgresCallStorage] get_call_record query failed: {e}")
            return None

    async def get_daily_connected_count(
        self,
        caller_hash: str,
        ist_date: str,
        db_session: Optional[AsyncSession] = None,
    ) -> int:
        """Returns the current number of successfully connected calls for a caller on an IST date."""
        async def _execute(s: AsyncSession) -> int:
            stmt = select(DailyCallCounter.connected_count).where(
                DailyCallCounter.caller_hash == caller_hash,
                DailyCallCounter.ist_date == ist_date
            )
            res = await s.execute(stmt)
            val = res.scalar_one_or_none()
            return val if val is not None else 0

        if db_session is not None:
            return await _execute(db_session)
        async with self._get_factory()() as session:
            return await _execute(session)

    async def expire_abandoned_active_calls(self, db_session: Optional[AsyncSession] = None) -> int:
        """Batch expires any active connected calls whose deadline has passed."""
        now_utc = get_utc_now()
        async def _execute(s: AsyncSession) -> int:
            stmt = text("""
                UPDATE call_sessions
                SET status = 'timeout_abandoned',
                    disconnected_at = :now_utc,
                    termination_reason = 'max_duration_180s',
                    duration_seconds = 180.0,
                    updated_at = :now_utc
                WHERE status = 'connected' AND deadline_at IS NOT NULL AND deadline_at <= :now_utc
            """)
            res = await s.execute(stmt, {"now_utc": now_utc})
            await s.commit()
            return res.rowcount
        if db_session is not None:
            return await _execute(db_session)
        async with self._get_factory()() as session:
            return await _execute(session)
    async def get_connected_count(
        self,
        caller_hash: str,
        ist_date: str,
        db_session: Optional[AsyncSession] = None,
    ) -> int:
        """Alias for get_daily_connected_count to support polymorphic call restriction usage."""
        return await self.get_daily_connected_count(caller_hash, ist_date, db_session=db_session)

    async def get_active_connected_calls(
        self,
        db_session: Optional[AsyncSession] = None,
    ) -> List[Dict[str, Any]]:
        """
        Retrieves all currently active connected calls across telephony and browser channels.
        Used on server startup to resume or expire duration timers.
        """
        async def _execute(s: AsyncSession) -> List[Dict[str, Any]]:
            stmt = select(CallSession).where(CallSession.status == "connected")
            res = await s.execute(stmt)
            sessions = res.scalars().all()
            return [
                {
                    "session_id": rec.session_id,
                    "provider_call_id": rec.provider_call_id or rec.session_id,
                    "channel": rec.channel,
                    "connected_at": rec.connected_at.isoformat() if rec.connected_at else None,
                    "deadline_at": rec.deadline_at.isoformat() if rec.deadline_at else None,
                    "caller_hash": rec.caller_hash,
                    "caller_masked": rec.caller_masked,
                }
                for rec in sessions
            ]

        if db_session is not None:
            return await _execute(db_session)
        async with self._get_factory()() as session:
            return await _execute(session)

    async def expire_abandoned_active_calls(self, db_session: Optional[AsyncSession] = None) -> int:
        """Batch expires any active connected calls whose deadline has passed."""
        now_utc = get_utc_now()
        async def _execute(s: AsyncSession) -> int:
            stmt = text("""
                UPDATE call_sessions
                SET status = 'timeout_abandoned',
                    disconnected_at = :now_utc,
                    termination_reason = 'max_duration_180s',
                    duration_seconds = 180.0,
                    updated_at = :now_utc
                WHERE status = 'connected' AND deadline_at IS NOT NULL AND deadline_at <= :now_utc
            """)
            res = await s.execute(stmt, {"now_utc": now_utc})
            await s.commit()
            return res.rowcount
        if db_session is not None:
            return await _execute(db_session)
        async with self._get_factory()() as session:
            return await _execute(session)
    async def expire_abandoned_active_calls(self, db_session: Optional[AsyncSession] = None) -> int:
        """Batch expires any active connected calls whose deadline has passed."""
        now_utc = get_utc_now()
        async def _execute(s: AsyncSession) -> int:
            stmt = text("""
                UPDATE call_sessions
                SET status = 'timeout_abandoned',
                    disconnected_at = :now_utc,
                    termination_reason = 'max_duration_180s',
                    duration_seconds = 180.0,
                    updated_at = :now_utc
                WHERE status = 'connected' AND deadline_at IS NOT NULL AND deadline_at <= :now_utc
            """)
            res = await s.execute(stmt, {"now_utc": now_utc})
            await s.commit()
            return res.rowcount
        if db_session is not None:
            return await _execute(db_session)
        async with self._get_factory()() as session:
            return await _execute(session)

    async def get_call_session(
        self,
        identifier: str,
        db_session: Optional[AsyncSession] = None,
    ) -> Optional[Dict[str, Any]]:
        """Retrieves a call session record by session_id or provider_call_id."""
        async def _execute(s: AsyncSession) -> Optional[Dict[str, Any]]:
            stmt = select(CallSession).where(
                or_(
                    CallSession.session_id == identifier,
                    CallSession.provider_call_id == identifier,
                )
            )
            res = await s.execute(stmt)
            rec = res.scalar_one_or_none()
            if not rec:
                return None
            return {
                "session_id": rec.session_id,
                "provider_call_id": rec.provider_call_id,
                "channel": rec.channel,
                "caller_hash": rec.caller_hash,
                "caller_masked": rec.caller_masked,
                "ist_date": rec.ist_date,
                "status": rec.status,
                "connected_at": rec.connected_at.isoformat() if rec.connected_at else None,
                "disconnected_at": rec.disconnected_at.isoformat() if rec.disconnected_at else None,
                "deadline_at": rec.deadline_at.isoformat() if rec.deadline_at else None,
                "duration_seconds": rec.duration_seconds,
                "termination_reason": rec.termination_reason,
            }

        if db_session is not None:
            return await _execute(db_session)
        async with self._get_factory()() as session:
            return await _execute(session)

    async def expire_abandoned_active_calls(self, db_session: Optional[AsyncSession] = None) -> int:
        """Batch expires any active connected calls whose deadline has passed."""
        now_utc = get_utc_now()
        async def _execute(s: AsyncSession) -> int:
            stmt = text("""
                UPDATE call_sessions
                SET status = 'timeout_abandoned',
                    disconnected_at = :now_utc,
                    termination_reason = 'max_duration_180s',
                    duration_seconds = 180.0,
                    updated_at = :now_utc
                WHERE status = 'connected' AND deadline_at IS NOT NULL AND deadline_at <= :now_utc
            """)
            res = await s.execute(stmt, {"now_utc": now_utc})
            await s.commit()
            return res.rowcount
        if db_session is not None:
            return await _execute(db_session)
        async with self._get_factory()() as session:
            return await _execute(session)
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
        """Logs a conversational turn to call_turns."""
        async def _execute(s: AsyncSession) -> bool:
            try:
                turn = CallTurn(
                    session_id=session_id,
                    turn_number=turn_number,
                    user_text=user_text,
                    user_audio_duration_ms=user_audio_duration_ms,
                    assistant_text=assistant_text,
                    intent=intent,
                    language=language,
                    latency_ms=latency_ms,
                    is_interrupted=is_interrupted,
                )
                s.add(turn)
                await s.commit()
                return True
            except Exception as e:
                await s.rollback()
                logger.error(f"[PostgresCallStorage] log_turn error: {e}")
                return False

        if db_session is not None:
            return await _execute(db_session)
        async with self._get_factory()() as session:
            return await _execute(session)

    async def expire_abandoned_active_calls(self, db_session: Optional[AsyncSession] = None) -> int:
        """Batch expires any active connected calls whose deadline has passed."""
        now_utc = get_utc_now()
        async def _execute(s: AsyncSession) -> int:
            stmt = text("""
                UPDATE call_sessions
                SET status = 'timeout_abandoned',
                    disconnected_at = :now_utc,
                    termination_reason = 'max_duration_180s',
                    duration_seconds = 180.0,
                    updated_at = :now_utc
                WHERE status = 'connected' AND deadline_at IS NOT NULL AND deadline_at <= :now_utc
            """)
            res = await s.execute(stmt, {"now_utc": now_utc})
            await s.commit()
            return res.rowcount
        if db_session is not None:
            return await _execute(db_session)
        async with self._get_factory()() as session:
            return await _execute(session)
    async def log_event(
        self,
        session_id: str,
        event_type: str,
        payload: Optional[Dict[str, Any]] = None,
        db_session: Optional[AsyncSession] = None,
    ) -> bool:
        """Logs a lifecycle event to call_events."""
        async def _execute(s: AsyncSession) -> bool:
            try:
                event = CallEvent(
                    session_id=session_id,
                    event_type=event_type,
                    event_payload=payload,
                )
                s.add(event)
                await s.commit()
                return True
            except Exception as e:
                await s.rollback()
                logger.error(f"[PostgresCallStorage] log_event error: {e}")
                return False

        if db_session is not None:
            return await _execute(db_session)
        async with self._get_factory()() as session:
            return await _execute(session)

    async def expire_abandoned_active_calls(self, db_session: Optional[AsyncSession] = None) -> int:
        """Batch expires any active connected calls whose deadline has passed."""
        now_utc = get_utc_now()
        async def _execute(s: AsyncSession) -> int:
            stmt = text("""
                UPDATE call_sessions
                SET status = 'timeout_abandoned',
                    disconnected_at = :now_utc,
                    termination_reason = 'max_duration_180s',
                    duration_seconds = 180.0,
                    updated_at = :now_utc
                WHERE status = 'connected' AND deadline_at IS NOT NULL AND deadline_at <= :now_utc
            """)
            res = await s.execute(stmt, {"now_utc": now_utc})
            await s.commit()
            return res.rowcount
        if db_session is not None:
            return await _execute(db_session)
        async with self._get_factory()() as session:
            return await _execute(session)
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
        """Logs NLU intent classification to intent_logs."""
        async def _execute(s: AsyncSession) -> bool:
            try:
                ilog = IntentLog(
                    session_id=session_id,
                    turn_number=turn_number,
                    raw_utterance=raw_utterance,
                    detected_intent=detected_intent,
                    confidence=confidence,
                    extracted_entities=extracted_entities,
                    language=language,
                )
                s.add(ilog)
                await s.commit()
                return True
            except Exception as e:
                await s.rollback()
                logger.error(f"[PostgresCallStorage] log_intent error: {e}")
                return False

        if db_session is not None:
            return await _execute(db_session)
        async with self._get_factory()() as session:
            return await _execute(session)

    async def expire_abandoned_active_calls(self, db_session: Optional[AsyncSession] = None) -> int:
        """Batch expires any active connected calls whose deadline has passed."""
        now_utc = get_utc_now()
        async def _execute(s: AsyncSession) -> int:
            stmt = text("""
                UPDATE call_sessions
                SET status = 'timeout_abandoned',
                    disconnected_at = :now_utc,
                    termination_reason = 'max_duration_180s',
                    duration_seconds = 180.0,
                    updated_at = :now_utc
                WHERE status = 'connected' AND deadline_at IS NOT NULL AND deadline_at <= :now_utc
            """)
            res = await s.execute(stmt, {"now_utc": now_utc})
            await s.commit()
            return res.rowcount
        if db_session is not None:
            return await _execute(db_session)
        async with self._get_factory()() as session:
            return await _execute(session)
    async def log_system_error(
        self,
        component: str,
        error_type: str,
        error_message: str,
        stack_trace: Optional[str] = None,
        session_id: Optional[str] = None,
        db_session: Optional[AsyncSession] = None,
    ) -> bool:
        """Logs an operational/system error to system_errors."""
        async def _execute(s: AsyncSession) -> bool:
            try:
                err = SystemError(
                    session_id=session_id,
                    component=component,
                    error_type=error_type,
                    error_message=error_message,
                    stack_trace=stack_trace,
                )
                s.add(err)
                await s.commit()
                return True
            except Exception as e:
                await s.rollback()
                logger.error(f"[PostgresCallStorage] log_system_error failure: {e}")
                return False

        if db_session is not None:
            return await _execute(db_session)
        async with self._get_factory()() as session:
            return await _execute(session)

    async def expire_abandoned_active_calls(self, db_session: Optional[AsyncSession] = None) -> int:
        """Batch expires any active connected calls whose deadline has passed."""
        now_utc = get_utc_now()
        async def _execute(s: AsyncSession) -> int:
            stmt = text("""
                UPDATE call_sessions
                SET status = 'timeout_abandoned',
                    disconnected_at = :now_utc,
                    termination_reason = 'max_duration_180s',
                    duration_seconds = 180.0,
                    updated_at = :now_utc
                WHERE status = 'connected' AND deadline_at IS NOT NULL AND deadline_at <= :now_utc
            """)
            res = await s.execute(stmt, {"now_utc": now_utc})
            await s.commit()
            return res.rowcount
        if db_session is not None:
            return await _execute(db_session)
        async with self._get_factory()() as session:
            return await _execute(session)

    async def check_health(self) -> Tuple[bool, Optional[str]]:
        """Actively checks database connectivity using SELECT 1."""
        from backend.app.database.session import check_database_health
        return await check_database_health()

# Global singleton instance
postgres_call_storage = PostgresCallStorageEngine()
