"""
Daily Call Limit and Duration Restriction Service for CityLinc Voice Agent.
Enforces business rules:
- Max 3 connected calls per user per day (Asia/Kolkata calendar day, resets at 12:00 AM IST).
- Max 180 seconds duration per connected call.
- Fourth call rejected with Marathi limit message.
- Fail-closed concurrency safety.
"""
import asyncio
import hashlib
import logging
import threading
from dataclasses import dataclass
from typing import Optional, Dict, Any, Callable, Awaitable
from datetime import datetime, timezone, timedelta

from backend.app.core.config import settings
from backend.app.services.phone_normalizer import (
    normalize_mobile_number,
    mask_phone_number,
    hash_phone_number
)
from backend.app.services.timezone_utils import (
    get_ist_business_date,
    get_utc_now,
    IST
)
from backend.app.database.call_storage import call_storage, CallStorageEngine

logger = logging.getLogger("citylinc.call_restriction")

# Approved Marathi business message for users who reached the 3-call daily limit
DAILY_LIMIT_EXCEEDED_MESSAGE_MR = (
    "आजची तुमची कॉल मर्यादा पूर्ण झाली आहे. तुम्ही आज तीन कॉल केले आहेत. कृपया उद्या पुन्हा संपर्क साधा."
)

# Approved Marathi business message for web users reaching 5 daily sessions
WEB_DAILY_LIMIT_EXCEEDED_MESSAGE_MR = (
    "आजची तुमची दैनिक वेब सत्र मर्यादा पूर्ण झाली आहे. तुम्ही आज ५ सत्रे वापरली आहेत. कृपया उद्या पुन्हा संपर्क साधा."
)


@dataclass
class CallCheckResult:
    allowed: bool
    status: str  # 'allowed', 'rejected_daily_limit', 'invalid_caller', 'service_unavailable'
    connected_count: int
    remaining_calls: int
    normalized_phone: Optional[str] = None
    masked_phone: Optional[str] = None
    message: Optional[str] = None


@dataclass
class CallConnectResult:
    allowed: bool
    status: str  # 'connected', 'already_registered', 'rejected_daily_limit', 'service_unavailable'
    connected_count: int
    remaining_calls: int
    max_duration_seconds: int = 180
    message: Optional[str] = None


@dataclass
class CallDisconnectResult:
    success: bool
    status: str  # 'terminated', 'already_terminated', 'call_not_found', 'error'
    duration_seconds: float
    termination_reason: str


class CallRestrictionService:
    """Orchestrates daily rate limiting and server-side duration timers."""

    def __init__(self, storage: Optional[CallStorageEngine] = None):
        self.storage = storage or call_storage
        self.max_daily_calls = settings.MAX_CONNECTED_CALLS_PER_DAY
        self.max_duration_sec = settings.MAX_CALL_DURATION_SECONDS
        self._active_timeouts: Dict[str, asyncio.Task] = {}
        self._timeout_callbacks: Dict[str, Callable[[str], Awaitable[None]]] = {}
        self._watchdog_task: Optional[asyncio.Task] = None
        self._watchdog_running: bool = False
        self._recovery_lock = threading.Lock()

    def normalize_mobile(self, raw_phone: str):
        """Validates and normalizes phone number to E.164."""
        return normalize_mobile_number(raw_phone)

    def is_pilot_authorized(self, phone: Optional[str] = None) -> tuple[bool, str]:
        """
        Validates caller eligibility against the pilot whitelist.
        Fails closed: if pilot mode is disabled, returns False with reason.
        If whitelist is configured, only whitelisted phone numbers are allowed.
        """
        if not settings.PILOT_MODE_ENABLED:
            return False, "Pilot mode is currently disabled by administrator."
        
        if not phone:
            return False, "Missing caller phone number."

        is_valid, canonical, _ = self.normalize_mobile(phone)
        if not is_valid or not canonical:
            return False, "Invalid caller phone number."

        whitelist = [x.strip() for x in settings.PILOT_WHITELIST.split(",") if x.strip()]
        if whitelist and canonical not in whitelist:
            return False, "Caller phone number is not on the authorized pilot whitelist."

        return True, "Caller is authorized for pilot."


    def get_ist_date(self, dt: Optional[datetime] = None) -> str:
        """Returns canonical IST date string (YYYY-MM-DD)."""
        return get_ist_business_date(dt)

    def check_daily_call_limit(
        self,
        raw_phone: Optional[str] = None,
        ist_date: Optional[str] = None,
        caller_phone: Optional[str] = None
    ) -> CallCheckResult:
        """
        Pre-connection check: determines if another call is permitted for today.
        Does NOT increment the counter (increments occur ONLY on actual connection).
        
        Returns:
            CallCheckResult with allowed=True if connected_count < 3, else allowed=False.
        """
        effective_phone = raw_phone or caller_phone
        # 1. Validate caller identity
        is_valid, canonical_phone, _ = normalize_mobile_number(effective_phone)
        if not is_valid or not canonical_phone:
            # Normalizer diagnostics may contain a prefix of unsupported numbers.
            # Keep this generic so no caller digits reach logs.
            logger.warning("[RateLimit] Inbound call rejected: invalid caller identity.")
            return CallCheckResult(
                allowed=False,
                status="invalid_caller",
                connected_count=0,
                remaining_calls=0,
                message="Invalid or missing caller phone number."
            )

        masked = mask_phone_number(canonical_phone)
        caller_h = hash_phone_number(canonical_phone)
        effective_date = ist_date or get_ist_business_date()

        try:
            current_count = self.storage.get_connected_count(caller_h, effective_date)
            remaining = max(0, self.max_daily_calls - current_count)

            logger.info(
                f"[RateLimit] Pre-check for {masked} on IST {effective_date}: "
                f"Connected today = {current_count}/{self.max_daily_calls} | Remaining = {remaining}"
            )

            if current_count < self.max_daily_calls:
                return CallCheckResult(
                    allowed=True,
                    status="allowed",
                    connected_count=current_count,
                    remaining_calls=remaining,
                    normalized_phone=canonical_phone,
                    masked_phone=masked
                )
            else:
                logger.warning(
                    f"[RateLimit] Inbound call REJECTED for {masked}: "
                    f"Daily limit reached ({current_count}/{self.max_daily_calls}) on IST {effective_date}."
                )
                return CallCheckResult(
                    allowed=False,
                    status="rejected_daily_limit",
                    connected_count=current_count,
                    remaining_calls=0,
                    normalized_phone=canonical_phone,
                    masked_phone=masked,
                    message=DAILY_LIMIT_EXCEEDED_MESSAGE_MR
                )

        except Exception as e:
            logger.error(f"[RateLimit] Database error during pre-check for {masked}: {e}", exc_info=True)
            # Fail closed: reject on system error rather than allowing unlimited calls
            return CallCheckResult(
                allowed=False,
                status="service_unavailable",
                connected_count=self.max_daily_calls,
                remaining_calls=0,
                normalized_phone=canonical_phone,
                masked_phone=masked,
                message="Service temporarily unavailable."
            )

    def get_remaining_daily_calls(
        self,
        raw_phone: Optional[str] = None,
        ist_date: Optional[str] = None,
        caller_phone: Optional[str] = None
    ) -> int:
        """Returns the number of remaining connected calls allowed for this user today."""
        res = self.check_daily_call_limit(raw_phone=raw_phone, ist_date=ist_date, caller_phone=caller_phone)
        return res.remaining_calls

    async def register_connected_call(
        self,
        provider_call_id: str,
        raw_phone: Optional[str] = None,
        ist_date: Optional[str] = None,
        on_timeout_callback: Optional[Callable[[str], Awaitable[None]]] = None,
        caller_phone: Optional[str] = None
    ) -> CallConnectResult:
        """
        Atomically registers an answered/connected call.
        Increments the daily counter if under the limit of 3.
        Schedules the 180-second duration timeout.
        
        Guarantees:
        - Atomic execution in SQLite WAL mode.
        - Idempotent: duplicate webhook deliveries for the same provider_call_id do not double-increment.
        - Concurrent fourth calls are rejected atomically.
        """
        if not provider_call_id:
            logger.error("[RateLimit] Cannot connect call: missing provider_call_id")
            return CallConnectResult(
                allowed=False,
                status="invalid_caller",
                connected_count=self.max_daily_calls,
                remaining_calls=0,
                message="Missing provider call identifier."
            )

        effective_phone = raw_phone or caller_phone
        is_valid, canonical_phone, _ = normalize_mobile_number(effective_phone)
        if not is_valid or not canonical_phone:
            # Do not log normalizer diagnostics: malformed-number errors may contain digits.
            logger.warning(
                "[RateLimit] Connect failed for %s: invalid caller identity.",
                provider_call_id,
            )
            return CallConnectResult(
                allowed=False,
                status="invalid_caller",
                connected_count=0,
                remaining_calls=0,
                message="Invalid or missing caller phone number."
            )

        masked = mask_phone_number(canonical_phone)
        caller_h = hash_phone_number(canonical_phone)
        effective_date = ist_date or get_ist_business_date()

        # Atomically check and register connection in database
        try:
            allowed, count, status_code = self.storage.atomic_check_and_register_connected(
                provider_call_id=provider_call_id,
                caller_hash=caller_h,
                caller_masked=masked,
                ist_date=effective_date,
                max_limit=self.max_daily_calls,
                duration_limit_sec=self.max_duration_sec
            )
        except Exception as e:
            logger.error(f"[RateLimit] Database error during atomic connect for {masked}: {e}", exc_info=True)
            return CallConnectResult(
                allowed=False,
                status="service_unavailable",
                connected_count=self.max_daily_calls,
                remaining_calls=0,
                max_duration_seconds=self.max_duration_sec,
                message="Service temporarily unavailable."
            )

        remaining = max(0, self.max_daily_calls - count)

        if allowed:
            logger.info(
                f"[RateLimit] Call CONNECTED: id={provider_call_id} | caller={masked} | "
                f"Today: {count}/{self.max_daily_calls} | Remaining: {remaining} | Status: {status_code}"
            )
            # Schedule 180-second server-side duration enforcement (avoid duplicating live timers on duplicate webhooks)
            if on_timeout_callback:
                self._timeout_callbacks[provider_call_id] = on_timeout_callback
            existing_task = self._active_timeouts.get(provider_call_id)
            if status_code == "connected" or not existing_task or existing_task.done():
                self.schedule_call_timeout(provider_call_id, self.max_duration_sec)

            return CallConnectResult(
                allowed=True,
                status=status_code,
                connected_count=count,
                remaining_calls=remaining,
                max_duration_seconds=self.max_duration_sec
            )
        else:
            logger.warning(
                f"[RateLimit] Call REJECTED at connection: id={provider_call_id} | caller={masked} | "
                f"Count={count} | Status={status_code}"
            )
            return CallConnectResult(
                allowed=False,
                status=status_code,
                connected_count=count,
                remaining_calls=0,
                message=DAILY_LIMIT_EXCEEDED_MESSAGE_MR if status_code == "daily_limit_exceeded" else "Service unavailable."
            )

    def schedule_call_timeout(self, provider_call_id: str, timeout_seconds: float = 180.0) -> None:
        """
        Schedules a background asynchronous timer to automatically terminate the call at timeout_seconds.
        """
        self.cancel_call_timeout(provider_call_id)
        bounded_seconds = max(0.0, float(timeout_seconds))
        try:
            loop = asyncio.get_running_loop()
            task = loop.create_task(self._call_timeout_runner(provider_call_id, bounded_seconds))
            self._active_timeouts[provider_call_id] = task
            logger.info(f"[CallDuration] Scheduled {bounded_seconds:.2f}s timeout for call {provider_call_id}")
        except RuntimeError:
            logger.debug(f"[CallDuration] No active event loop to schedule timeout for {provider_call_id}")

    def cancel_call_timeout(self, provider_call_id: str) -> bool:
        """Cancels a scheduled timeout task when the call disconnects normally."""
        task = self._active_timeouts.pop(provider_call_id, None)
        if task and not task.done():
            task.cancel()
            logger.debug(f"[CallDuration] Cancelled pending timeout for call {provider_call_id}")
            return True
        return False

    def cancel_all_timeouts(self) -> int:
        """Cancels all active per-call timeout tasks cleanly during process shutdown."""
        cancelled = 0
        for call_id in list(self._active_timeouts.keys()):
            if self.cancel_call_timeout(call_id):
                cancelled += 1
        self._timeout_callbacks.clear()
        return cancelled

    async def _call_timeout_runner(self, provider_call_id: str, timeout_seconds: float) -> None:
        """Background coroutine that sleeps for timeout duration and enforces termination."""
        try:
            await asyncio.sleep(timeout_seconds)
            logger.warning(
                f"[CallDuration] Call {provider_call_id} reached maximum allowed duration of {timeout_seconds}s! "
                f"Enforcing automatic termination."
            )
            await self.terminate_call_at_limit(provider_call_id)
        except asyncio.CancelledError:
            # Normal hangup cancelled the timer
            pass
        except Exception as e:
            logger.error(f"[CallDuration] Exception in timeout runner for {provider_call_id}: {e}", exc_info=True)
        finally:
            self._active_timeouts.pop(provider_call_id, None)

    async def terminate_call_at_limit(self, provider_call_id: str) -> None:
        """
        Enforces call termination when duration limit is reached.
        Marks call record idempotently, issues carrier hangup if newly terminated,
        and executes local stream termination callback.
        """
        success, duration, status = self.storage.record_call_termination(
            provider_call_id,
            termination_reason="max_duration_180s",
            max_bounded_duration=float(max(self.max_duration_sec, settings.MAX_WEB_DURATION_SECONDS)),
        )
        if not success or status in ("already_terminated", "call_not_found"):
            self._timeout_callbacks.pop(provider_call_id, None)
            logger.debug(
                f"[CallDuration] Skipping limit enforcement for {provider_call_id}: "
                f"status={status}, success={success}"
            )
            return

        logger.info(
            f"[CallDuration] Call {provider_call_id} terminated at limit. "
            f"Duration: {duration:.1f}s | Status: {status}"
        )

        # 1. Attempt carrier-level REST hangup (if configured or mock enabled)
        try:
            from backend.app.integrations.telephony.exotel_client import exotel_client
            await exotel_client.hangup_call(provider_call_id)
        except Exception as e:
            logger.debug(f"[CallDuration] Carrier REST hangup call attempt: {e}")

        # 2. Execute local termination callback (WebSocket close / stream tear down)
        callback = self._timeout_callbacks.pop(provider_call_id, None)
        if callback:
            try:
                await callback(provider_call_id)
            except Exception as e:
                logger.error(f"[CallDuration] Error executing termination callback for {provider_call_id}: {e}")

    def register_call_disconnect(
        self,
        provider_call_id: str,
        termination_reason: str = "normal_hangup"
    ) -> CallDisconnectResult:
        """
        Handles normal call disconnect event from telephony provider or client.
        Cancels pending timeout and records actual duration.
        """
        self.cancel_call_timeout(provider_call_id)
        self._timeout_callbacks.pop(provider_call_id, None)

        success, duration, status = self.storage.record_call_termination(
            provider_call_id,
            termination_reason=termination_reason
        )
        logger.info(
            f"[CallDuration] Disconnect registered for {provider_call_id}: "
            f"Duration: {duration:.1f}s | Reason: {termination_reason} | Status: {status}"
        )
        return CallDisconnectResult(
            success=success,
            status=status,
            duration_seconds=duration,
            termination_reason=termination_reason
        )

    def _hash_client_ip(self, client_ip: str) -> str:
        """Generates consistent anonymous hash for client IP."""
        clean_ip = (client_ip or "127.0.0.1").strip()
        digest = hashlib.sha256(f"web_ip:{clean_ip}".encode()).hexdigest()[:24]
        return f"ip_{digest}"

    def check_web_daily_limit(
        self,
        client_ip: str,
        ist_date: Optional[str] = None
    ) -> CallCheckResult:
        """
        Pre-connection check for anonymous web users (5 sessions/day/IP).
        Does NOT increment counter (increments occur ONLY on actual connection).
        """
        clean_ip = (client_ip or "127.0.0.1").strip()
        # Whitelist localhost / local loopback in development to prevent developer lockout
        if clean_ip in ("127.0.0.1", "localhost", "::1", "testclient"):
            return CallCheckResult(
                allowed=True,
                status="allowed",
                connected_count=0,
                remaining_calls=999,
                normalized_phone=f"ip:{clean_ip}",
                masked_phone=f"IP:{clean_ip}"
            )

        ip_hash = self._hash_client_ip(clean_ip)
        effective_date = ist_date or get_ist_business_date()
        max_web_sessions = settings.MAX_WEB_SESSIONS_PER_IP_PER_DAY

        try:
            current_count = self.storage.get_connected_count(ip_hash, effective_date)
            remaining = max(0, max_web_sessions - current_count)

            logger.info(
                f"[RateLimit] Web pre-check for IP {clean_ip} on IST {effective_date}: "
                f"Connected today = {current_count}/{max_web_sessions} | Remaining = {remaining}"
            )

            if current_count < max_web_sessions:
                return CallCheckResult(
                    allowed=True,
                    status="allowed",
                    connected_count=current_count,
                    remaining_calls=remaining,
                    normalized_phone=f"ip:{clean_ip}",
                    masked_phone=f"IP:{clean_ip}"
                )
            else:
                logger.warning(
                    f"[RateLimit] Web connection REJECTED for IP {clean_ip}: "
                    f"Daily limit reached ({current_count}/{max_web_sessions}) on IST {effective_date}."
                )
                return CallCheckResult(
                    allowed=False,
                    status="rejected_daily_limit",
                    connected_count=current_count,
                    remaining_calls=0,
                    normalized_phone=f"ip:{clean_ip}",
                    masked_phone=f"IP:{clean_ip}",
                    message=WEB_DAILY_LIMIT_EXCEEDED_MESSAGE_MR
                )
        except Exception as e:
            logger.error(f"[RateLimit] Database error during web pre-check for IP {clean_ip}: {e}", exc_info=True)
            return CallCheckResult(
                allowed=False,
                status="service_unavailable",
                connected_count=max_web_sessions,
                remaining_calls=0,
                normalized_phone=f"ip:{clean_ip}",
                masked_phone=f"IP:{clean_ip}",
                message="Service temporarily unavailable."
            )

    async def register_connected_web_session(
        self,
        session_id: str,
        client_ip: str,
        ist_date: Optional[str] = None,
        on_timeout_callback: Optional[Callable[[str], Awaitable[None]]] = None
    ) -> CallConnectResult:
        """
        Atomically registers a connected anonymous web session.
        Enforces daily limit of 5 sessions per IP and 300-second duration timeout.
        """
        clean_ip = (client_ip or "127.0.0.1").strip()
        web_duration_sec = settings.MAX_WEB_DURATION_SECONDS
        # Whitelist localhost / local loopback in development to prevent developer lockout
        if clean_ip in ("127.0.0.1", "localhost", "::1", "testclient"):
            if on_timeout_callback:
                self._timeout_callbacks[session_id] = on_timeout_callback
            self.schedule_call_timeout(session_id, web_duration_sec)
            return CallConnectResult(
                allowed=True,
                status="allowed",
                connected_count=0,
                remaining_calls=999,
                max_duration_seconds=web_duration_sec
            )

        ip_hash = self._hash_client_ip(clean_ip)
        effective_date = ist_date or get_ist_business_date()
        max_web_sessions = settings.MAX_WEB_SESSIONS_PER_IP_PER_DAY
        web_duration_sec = settings.MAX_WEB_DURATION_SECONDS

        try:
            allowed, count, status_code = self.storage.atomic_check_and_register_connected(
                provider_call_id=session_id,
                caller_hash=ip_hash,
                caller_masked=f"IP:{clean_ip}",
                ist_date=effective_date,
                max_limit=max_web_sessions,
                duration_limit_sec=web_duration_sec
            )
        except Exception as e:
            logger.error(f"[RateLimit] Database error during atomic web connect for {clean_ip}: {e}", exc_info=True)
            return CallConnectResult(
                allowed=False,
                status="service_unavailable",
                connected_count=max_web_sessions,
                remaining_calls=0,
                max_duration_seconds=web_duration_sec,
                message="Service temporarily unavailable."
            )

        remaining = max(0, max_web_sessions - count)

        if allowed:
            logger.info(
                f"[RateLimit] Web session CONNECTED: id={session_id} | IP={clean_ip} | "
                f"Today: {count}/{max_web_sessions} | Remaining: {remaining} | Status: {status_code}"
            )
            if on_timeout_callback:
                self._timeout_callbacks[session_id] = on_timeout_callback
            self.schedule_call_timeout(session_id, web_duration_sec)

            return CallConnectResult(
                allowed=True,
                status=status_code,
                connected_count=count,
                remaining_calls=remaining,
                max_duration_seconds=web_duration_sec
            )
        else:
            logger.warning(
                f"[RateLimit] Web session REJECTED at connection: id={session_id} | IP={clean_ip} | "
                f"Count={count} | Status={status_code}"
            )
            return CallConnectResult(
                allowed=False,
                status=status_code,
                connected_count=count,
                remaining_calls=0,
                message=WEB_DAILY_LIMIT_EXCEEDED_MESSAGE_MR if status_code == "daily_limit_exceeded" else "Service unavailable."
            )

    async def check_and_enforce_watchdog_deadlines(self) -> int:
        """
        Inspects the database for active calls exceeding their deadline_at.
        Terminates them across workers even if the local asyncio task is missing.
        Returns count of terminated calls.
        """
        expired_calls = self.storage.get_expired_connected_calls()
        terminated_count = 0
        for call in expired_calls:
            call_id = call["provider_call_id"]
            logger.warning(
                f"[Watchdog] Call {call_id} passed database deadline ({call.get('deadline_at')}). "
                f"Terminating via database watchdog."
            )
            await self.terminate_call_at_limit(call_id)
            terminated_count += 1
        return terminated_count

    async def _watchdog_loop(self, poll_interval_seconds: float):
        while self._watchdog_running:
            try:
                await asyncio.sleep(poll_interval_seconds)
                await self.check_and_enforce_watchdog_deadlines()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"[Watchdog] Error during watchdog iteration: {e}")

    def start_watchdog_loop(self, poll_interval_seconds: float = 5.0):
        """Starts the multi-worker database watchdog once per process in the active asyncio loop."""
        if self._watchdog_running and self._watchdog_task and not self._watchdog_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
            self._watchdog_running = True
            self._watchdog_task = loop.create_task(self._watchdog_loop(poll_interval_seconds))
            logger.info(f"[Watchdog] Database watchdog started (Interval: {poll_interval_seconds}s)")
        except RuntimeError:
            self._watchdog_running = False
            self._watchdog_task = None
            logger.debug("[Watchdog] No running event loop to start watchdog.")

    def stop_watchdog_loop(self):
        """Stops the background database watchdog synchronously."""
        self._watchdog_running = False
        task = self._watchdog_task
        self._watchdog_task = None
        if task and not task.done():
            task.cancel()
            logger.info("[Watchdog] Database watchdog stopped.")

    async def stop_watchdog_loop_async(self):
        """Stops and awaits cancellation of the background database watchdog."""
        self._watchdog_running = False
        task = self._watchdog_task
        self._watchdog_task = None
        if task and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            logger.info("[Watchdog] Database watchdog stopped and drained.")

    def recover_active_call_timeouts(self) -> int:
        """
        Crash-recovery routine invoked on server startup.
        Inspects active connected calls in database using authoritative connected_at/deadline_at
        timestamps. Overdue calls are terminated idempotently with bounded duration; still-active
        calls resume remaining timeout cleanly without duplicate timers.
        """
        with self._recovery_lock:
            now_utc = get_utc_now()
            active_calls = self.storage.get_active_connected_calls()
            recovered_count = 0
            max_ceiling_sec = float(max(self.max_duration_sec, settings.MAX_WEB_DURATION_SECONDS))

            for call in active_calls:
                call_id = call["provider_call_id"]
                conn_str = call.get("connected_at")
                deadline_str = call.get("deadline_at")

                conn_dt: Optional[datetime] = None
                if conn_str:
                    try:
                        conn_dt = datetime.fromisoformat(str(conn_str))
                        if conn_dt.tzinfo is None:
                            conn_dt = conn_dt.replace(tzinfo=timezone.utc)
                        else:
                            conn_dt = conn_dt.astimezone(timezone.utc)
                    except Exception:
                        conn_dt = None

                deadline_dt: Optional[datetime] = None
                if deadline_str:
                    try:
                        deadline_dt = datetime.fromisoformat(str(deadline_str))
                        if deadline_dt.tzinfo is None:
                            deadline_dt = deadline_dt.replace(tzinfo=timezone.utc)
                        else:
                            deadline_dt = deadline_dt.astimezone(timezone.utc)
                    except Exception:
                        deadline_dt = None

                # Synthesize bounded deadline from connected_at if deadline_at is missing/corrupted
                if deadline_dt is None and conn_dt is not None:
                    deadline_dt = conn_dt + timedelta(seconds=self.max_duration_sec)

                # If both timestamps are missing or corrupted, terminate safely with 0.0s duration
                if deadline_dt is None:
                    self.cancel_call_timeout(call_id)
                    ok, _, term_status = self.storage.record_call_termination(
                        call_id,
                        termination_reason="max_duration_180s",
                        max_bounded_duration=max_ceiling_sec,
                    )
                    if ok and term_status == "terminated":
                        recovered_count += 1
                    continue

                remaining_sec = (deadline_dt - now_utc).total_seconds()
                if remaining_sec <= 0:
                    logger.warning(f"[CrashRecovery] Call {call_id} expired during server downtime. Marking terminated.")
                    self.cancel_call_timeout(call_id)
                    ok, _, term_status = self.storage.record_call_termination(
                        call_id,
                        termination_reason="max_duration_180s",
                        terminated_at=deadline_dt,
                        max_bounded_duration=max_ceiling_sec,
                    )
                    if ok and term_status == "terminated":
                        recovered_count += 1
                else:
                    bounded_remaining = min(max(0.05, remaining_sec), max_ceiling_sec)
                    existing_task = self._active_timeouts.get(call_id)
                    if existing_task and not existing_task.done():
                        logger.debug(f"[CrashRecovery] Active timer already scheduled for {call_id}; skipping duplicate.")
                    else:
                        logger.info(
                            f"[CrashRecovery] Rescheduling timeout for {call_id} with remaining {bounded_remaining:.2f}s"
                        )
                        self.schedule_call_timeout(call_id, bounded_remaining)
                        recovered_count += 1

            return recovered_count


# Global singleton instance
call_restriction_service = CallRestrictionService()
