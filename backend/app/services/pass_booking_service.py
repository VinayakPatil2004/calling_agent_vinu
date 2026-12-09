"""
Centralized CityLinc Bus Pass Appointment Booking Service (Phase 1).

Single shared domain & transactional persistence layer used by the Admin App now
and designed for reuse by the Voice Calling Agent in Phase 2.
Enforces slot capacity invariants via SQLite BEGIN IMMEDIATE transactions,
idempotency keys, hold expiration, and immutable lifecycle history.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import date, datetime, time as dt_time, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from backend.app.core.admin_auth import mask_caller_identifier, mask_pii_text
from backend.app.database.call_storage import CallStorageEngine, call_storage
from backend.app.services.phone_normalizer import (
    hash_phone_number,
    mask_phone_number,
    normalize_mobile_number,
)
from backend.app.services.timezone_utils import IST, get_ist_business_date, get_ist_now, get_utc_now

logger = logging.getLogger("citylinc.pass_booking")

PASS_CATEGORIES: Tuple[str, ...] = (
    "student_pass",
    "open_ended_pass",
    "fixed_route_pass",
    "senior_pass",
    "divyang_pass",
)

SOURCE_CHANNELS: Tuple[str, ...] = (
    "admin_manual",
    "telephony_exotel",
    "web_voice",
    "web_chat",
    "webrtc_voice",
)

SUPPORTED_LANGUAGES: Tuple[str, ...] = ("mr-IN", "hi-IN", "en-IN")

BOOKING_STATUSES: Tuple[str, ...] = (
    "HOLD",
    "CONFIRMED",
    "CHECKED_IN",
    "COMPLETED",
    "CANCELLED",
    "NO_SHOW",
    "EXPIRED",
)

ACTIVE_OCCUPYING_STATUSES: Tuple[str, ...] = ("CONFIRMED", "CHECKED_IN", "COMPLETED")

BOOKING_TRANSITIONS: Dict[str, Tuple[str, ...]] = {
    "HOLD": ("CONFIRMED", "CANCELLED", "EXPIRED"),
    "CONFIRMED": ("CHECKED_IN", "CANCELLED", "NO_SHOW"),
    "CHECKED_IN": ("COMPLETED", "CANCELLED", "NO_SHOW"),
    "COMPLETED": (),
    "CANCELLED": (),
    "NO_SHOW": (),
    "EXPIRED": (),
}

DEFAULT_HOLD_MINUTES = 10
MAX_SLOT_GENERATION_DAYS = 60

_CENTER_CODE_RE = re.compile(r"^[A-Z0-9][A-Z0-9_\-]{1,31}$")
_HHMM_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")


# =============================================================================
# Domain Errors (HTTP-mappable, non-leaking)
# =============================================================================

class BookingDomainError(Exception):
    """Base domain exception carrying machine-readable error code and HTTP status."""

    def __init__(self, message: str, *, code: str = "BOOKING_ERROR", status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.code = code
        self.status_code = status_code


class CenterNotFoundError(BookingDomainError):
    def __init__(self, message: str = "Pass center not found."):
        super().__init__(message, code="CENTER_NOT_FOUND", status_code=404)


class DuplicateCenterCodeError(BookingDomainError):
    def __init__(self, message: str = "A pass center with this code already exists."):
        super().__init__(message, code="DUPLICATE_CENTER_CODE", status_code=409)


class CenterInactiveError(BookingDomainError):
    def __init__(self, message: str = "Selected pass center is inactive."):
        super().__init__(message, code="CENTER_INACTIVE", status_code=409)


class InvalidCenterConfigError(BookingDomainError):
    def __init__(self, message: str = "Invalid pass center configuration."):
        super().__init__(message, code="INVALID_CENTER_CONFIG", status_code=400)


class SlotNotFoundError(BookingDomainError):
    def __init__(self, message: str = "Pass appointment slot not found."):
        super().__init__(message, code="SLOT_NOT_FOUND", status_code=404)


class DuplicateSlotError(BookingDomainError):
    def __init__(self, message: str = "An appointment slot already exists for this center, date, and start time."):
        super().__init__(message, code="DUPLICATE_SLOT", status_code=409)


class OverlappingSlotError(BookingDomainError):
    def __init__(self, message: str = "Slot time range overlaps an existing slot at this center."):
        super().__init__(message, code="OVERLAPPING_SLOT", status_code=409)


class SlotBlockedError(BookingDomainError):
    def __init__(self, message: str = "Selected appointment slot is blocked."):
        super().__init__(message, code="SLOT_BLOCKED", status_code=409)


class SlotExpiredError(BookingDomainError):
    def __init__(self, message: str = "Selected appointment slot has already passed."):
        super().__init__(message, code="SLOT_EXPIRED", status_code=409)


class SlotFullError(BookingDomainError):
    def __init__(self, message: str = "Selected appointment slot is full."):
        super().__init__(message, code="SLOT_FULL", status_code=409)


class InvalidSlotConfigError(BookingDomainError):
    def __init__(self, message: str = "Invalid slot configuration."):
        super().__init__(message, code="INVALID_SLOT_CONFIG", status_code=400)


class BookingNotFoundError(BookingDomainError):
    def __init__(self, message: str = "Pass booking not found."):
        super().__init__(message, code="BOOKING_NOT_FOUND", status_code=404)


class InvalidBookingTransitionError(BookingDomainError):
    def __init__(self, message: str = "Requested booking status transition is not allowed."):
        super().__init__(message, code="INVALID_STATUS_TRANSITION", status_code=409)


class HoldExpiredError(BookingDomainError):
    def __init__(self, message: str = "Booking hold has expired and released capacity."):
        super().__init__(message, code="HOLD_EXPIRED", status_code=409)


class DuplicateBookingError(BookingDomainError):
    def __init__(self, message: str = "This mobile number already has an active appointment in the selected slot."):
        super().__init__(message, code="DUPLICATE_BOOKING", status_code=409)


class IdempotencyConflictError(BookingDomainError):
    def __init__(self, message: str = "Idempotency key was already used with different booking parameters."):
        super().__init__(message, code="IDEMPOTENCY_CONFLICT", status_code=409)


class InvalidBookingInputError(BookingDomainError):
    def __init__(self, message: str = "Invalid booking request input."):
        super().__init__(message, code="INVALID_BOOKING_INPUT", status_code=400)


class PassBookingDisabledError(BookingDomainError):
    def __init__(
        self,
        message: str = "New bus pass appointment bookings are currently disabled by administration.",
    ):
        super().__init__(message, code="PASS_BOOKING_DISABLED", status_code=503)


def is_pass_booking_enabled() -> bool:
    """
    Authoritative server-side check for PASS_BOOKING_ENABLED.
    Defaults strictly to False (including when unset in environment).
    """
    from backend.app.core.config import settings

    if "PASS_BOOKING_ENABLED" in settings.__dict__:
        return bool(settings.__dict__["PASS_BOOKING_ENABLED"])
    raw_env = os.getenv("PASS_BOOKING_ENABLED")
    if raw_env is not None:
        return raw_env.strip().lower() in ("true", "1", "yes")
    return bool(getattr(settings, "PASS_BOOKING_ENABLED", False))


# =============================================================================
# Validation & Formatting Helpers
# =============================================================================

def _parse_hhmm(value: str, field_name: str = "time") -> dt_time:
    raw = str(value or "").strip()
    if not _HHMM_RE.match(raw):
        raise InvalidCenterConfigError(f"Invalid {field_name} '{value}'. Expected 24h HH:MM format.")
    hh, mm = raw.split(":")
    return dt_time(hour=int(hh), minute=int(mm))


def _parse_iso_date(value: str, field_name: str = "date") -> date:
    raw = str(value or "").strip()
    try:
        return date.fromisoformat(raw)
    except Exception as exc:
        raise InvalidSlotConfigError(f"Invalid {field_name} '{value}'. Expected YYYY-MM-DD format.") from exc


def _validate_working_days(days: Iterable[int]) -> List[int]:
    try:
        vals = sorted({int(d) for d in days})
    except Exception as exc:
        raise InvalidCenterConfigError("working_days must be a list of integers from 0 (Mon) to 6 (Sun).") from exc
    if not vals or any(d < 0 or d > 6 for d in vals):
        raise InvalidCenterConfigError("working_days must contain 1-7 integers in range 0..6.")
    return vals


def _sanitize_center_contact(contact_number: Optional[str]) -> Optional[str]:
    if contact_number is None:
        return None
    clean = str(contact_number).strip()
    if not clean:
        return None
    is_valid, norm, _ = normalize_mobile_number(clean)
    if is_valid and norm:
        return mask_phone_number(norm)
    return mask_caller_identifier(clean)


def _format_center_row(row: sqlite3.Row) -> Dict[str, Any]:
    try:
        working_days = json.loads(row["working_days_json"] or "[0,1,2,3,4,5]")
    except Exception:
        working_days = [0, 1, 2, 3, 4, 5]
    return {
        "center_id": row["center_id"],
        "code": row["code"],
        "name": row["name"],
        "address": row["address"],
        "contact_masked": row["contact_masked"],
        "is_active": bool(row["is_active"]),
        "open_time": row["open_time"],
        "close_time": row["close_time"],
        "working_days": working_days,
        "slot_duration_minutes": int(row["slot_duration_minutes"]),
        "default_slot_capacity": int(row["default_slot_capacity"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _is_slot_start_future_ist(
    slot_date_str: str,
    start_time_str: str,
    *,
    now_ist: Optional[datetime] = None,
) -> bool:
    """
    Returns True iff the slot start timestamp in Asia/Kolkata is strictly in the future.
    Past calendar dates and today's slots whose start_time <= current IST time return False.
    """
    eff_now = now_ist if now_ist is not None else get_ist_now()
    d = date.fromisoformat(slot_date_str)
    t_start = _parse_hhmm(start_time_str, "start_time")
    slot_start_ist = datetime.combine(d, t_start, tzinfo=IST)
    return slot_start_ist > eff_now


def _format_slot_row(
    row: sqlite3.Row,
    *,
    confirmed_count: int = 0,
    held_count: int = 0,
    now_ist: Optional[datetime] = None,
) -> Dict[str, Any]:
    cap = int(row["capacity"])
    occupied = confirmed_count + held_count
    is_expired = not _is_slot_start_future_ist(
        row["slot_date"],
        row["start_time"],
        now_ist=now_ist,
    )
    return {
        "slot_id": row["slot_id"],
        "center_id": row["center_id"],
        "center_code": row["center_code"] if "center_code" in row.keys() else None,
        "center_name": row["center_name"] if "center_name" in row.keys() else None,
        "center_active": bool(row["center_active"]) if "center_active" in row.keys() else True,
        "slot_date": row["slot_date"],
        "start_time": row["start_time"],
        "end_time": row["end_time"],
        "capacity": cap,
        "booked_count": confirmed_count,
        "held_count": held_count,
        "occupied_count": occupied,
        "available_count": max(0, cap - occupied),
        "is_blocked": bool(row["is_blocked"]),
        "is_expired": is_expired,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _format_booking_row(row: sqlite3.Row) -> Dict[str, Any]:
    keys = set(row.keys())
    return {
        "booking_id": row["booking_id"],
        "booking_ref": row["booking_ref"],
        "idempotency_key": row["idempotency_key"],
        "center_id": row["center_id"],
        "center_code": row["center_code"] if "center_code" in keys else None,
        "center_name": row["center_name"] if "center_name" in keys else None,
        "slot_id": row["slot_id"],
        "slot_date": row["slot_date"] if "slot_date" in keys else None,
        "start_time": row["start_time"] if "start_time" in keys else None,
        "end_time": row["end_time"] if "end_time" in keys else None,
        "call_id": row["call_id"],
        "source_channel": row["source_channel"],
        "pass_category": row["pass_category"],
        "applicant_name": row["applicant_name"],
        "phone_hash": row["phone_hash"],
        "phone_masked": row["phone_masked"],
        "phone_verified": bool(row["phone_verified"]),
        "language": row["language"],
        "status": row["status"],
        "hold_expires_at": row["hold_expires_at"],
        "created_by_user_id": row["created_by_user_id"],
        "notes": row["notes"],
        "cancellation_reason": row["cancellation_reason"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "confirmed_at": row["confirmed_at"],
        "completed_at": row["completed_at"],
        "cancelled_at": row["cancelled_at"],
    }


def _format_history_row(row: sqlite3.Row) -> Dict[str, Any]:
    try:
        meta = json.loads(row["metadata_json"] or "{}")
    except Exception:
        meta = {}
    return {
        "history_id": row["history_id"],
        "booking_id": row["booking_id"],
        "from_status": row["from_status"],
        "to_status": row["to_status"],
        "action": row["action"],
        "actor_type": row["actor_type"],
        "actor_user_id": row["actor_user_id"],
        "actor_username": row["actor_username"],
        "notes": row["notes"],
        "metadata": meta,
        "created_at": row["created_at"],
    }


# =============================================================================
# In-Process Real-Time Event Broadcaster (Single-Worker SSE Fanout)
# =============================================================================

class BookingEventBroker:
    """
    Lightweight thread-safe pub/sub broker for single-worker Admin SSE updates.
    Note: Multi-worker deployments should bridge events through Redis Pub/Sub.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscribers: Set[Tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = set()

    def subscribe(self, loop: asyncio.AbstractEventLoop) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=100)
        with self._lock:
            self._subscribers.add((loop, q))
        return q

    def unsubscribe(self, loop: asyncio.AbstractEventLoop, q: asyncio.Queue) -> None:
        with self._lock:
            self._subscribers.discard((loop, q))

    def publish(self, event_type: str, payload: Dict[str, Any]) -> None:
        message = {
            "event": event_type,
            "data": payload,
            "published_at": get_utc_now().isoformat(),
        }
        with self._lock:
            subs = list(self._subscribers)
        for loop, q in subs:
            if loop.is_closed():
                self.unsubscribe(loop, q)
                continue
            try:
                loop.call_soon_threadsafe(self._safe_put, q, message)
            except Exception:
                pass

    @staticmethod
    def _safe_put(q: asyncio.Queue, message: Dict[str, Any]) -> None:
        if q.full():
            try:
                q.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            q.put_nowait(message)
        except asyncio.QueueFull:
            pass


# =============================================================================
# Shared Bus Pass Booking Service
# =============================================================================

class BusPassBookingService:
    """
    Centralized transactional service for Pass Centers, Slots, and Appointments.
    Safe for concurrent access across API threads via SQLite BEGIN IMMEDIATE.
    """

    def __init__(
        self,
        storage: Optional[CallStorageEngine] = None,
        event_broker: Optional[BookingEventBroker] = None,
    ) -> None:
        self.storage = storage or call_storage
        self.event_broker = event_broker or BookingEventBroker()

    def is_booking_enabled(self) -> bool:
        return is_pass_booking_enabled()

    def ensure_booking_enabled(self) -> None:
        if not self.is_booking_enabled():
            raise PassBookingDisabledError()

    @contextmanager
    def _immediate_tx(self):
        """Acquires a serialized SQLite write transaction immediately inside WAL mode."""
        conn = self.storage._get_connection()
        try:
            conn.isolation_level = None
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.commit()
            except Exception:
                try:
                    conn.rollback()
                except Exception:
                    pass
                raise
        finally:
            conn.close()

    def _emit_event(self, event_type: str, payload: Dict[str, Any]) -> None:
        try:
            self.event_broker.publish(event_type, payload)
        except Exception as err:
            logger.debug("[BookingEvents] Event broadcast skipped: %s", err)

    # -------------------------------------------------------------------------
    # Pass Center Operations
    # -------------------------------------------------------------------------

    def list_centers(self, is_active: Optional[bool] = None) -> List[Dict[str, Any]]:
        conn = self.storage._get_connection()
        try:
            sql = "SELECT * FROM pass_centers"
            params: List[Any] = []
            if is_active is not None:
                sql += " WHERE is_active = ?"
                params.append(1 if is_active else 0)
            sql += " ORDER BY is_active DESC, code ASC"
            rows = conn.execute(sql, params).fetchall()
            return [_format_center_row(r) for r in rows]
        finally:
            conn.close()

    def get_center(self, center_id: str) -> Dict[str, Any]:
        conn = self.storage._get_connection()
        try:
            row = conn.execute(
                "SELECT * FROM pass_centers WHERE center_id = ?",
                (str(center_id or "").strip(),),
            ).fetchone()
            if row is None:
                raise CenterNotFoundError()
            return _format_center_row(row)
        finally:
            conn.close()

    def create_center(
        self,
        *,
        code: str,
        name: str,
        address: str,
        open_time: str = "09:00",
        close_time: str = "17:00",
        working_days: Iterable[int] = (0, 1, 2, 3, 4, 5),
        slot_duration_minutes: int = 30,
        default_slot_capacity: int = 10,
        contact_number: Optional[str] = None,
        is_active: bool = True,
    ) -> Dict[str, Any]:
        clean_code = str(code or "").strip().upper()
        if not _CENTER_CODE_RE.match(clean_code):
            raise InvalidCenterConfigError(
                "Center code must be 2-32 uppercase alphanumeric/dash/underscore characters."
            )
        clean_name = str(name or "").strip()
        clean_addr = mask_pii_text(str(address or "").strip())
        if not clean_name or not clean_addr:
            raise InvalidCenterConfigError("Center name and address are required.")

        t_open = _parse_hhmm(open_time, "open_time")
        t_close = _parse_hhmm(close_time, "close_time")
        if t_close <= t_open:
            raise InvalidCenterConfigError("close_time must be strictly after open_time.")

        dur = int(slot_duration_minutes)
        cap = int(default_slot_capacity)
        if dur <= 0 or dur > 480:
            raise InvalidCenterConfigError("slot_duration_minutes must be between 1 and 480.")
        if cap <= 0 or cap > 1000:
            raise InvalidCenterConfigError("default_slot_capacity must be between 1 and 1000.")

        days = _validate_working_days(working_days)
        contact_masked = _sanitize_center_contact(contact_number)

        now_iso = get_utc_now().isoformat()
        center_id = str(uuid.uuid4())

        with self._immediate_tx() as conn:
            dup = conn.execute(
                "SELECT center_id FROM pass_centers WHERE UPPER(code) = ?",
                (clean_code,),
            ).fetchone()
            if dup is not None:
                raise DuplicateCenterCodeError(f"Center code '{clean_code}' already exists.")
            try:
                conn.execute(
                    """
                    INSERT INTO pass_centers (
                        center_id, code, name, address, contact_masked, is_active,
                        open_time, close_time, working_days_json,
                        slot_duration_minutes, default_slot_capacity,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        center_id,
                        clean_code,
                        clean_name,
                        clean_addr,
                        contact_masked,
                        1 if is_active else 0,
                        t_open.strftime("%H:%M"),
                        t_close.strftime("%H:%M"),
                        json.dumps(days),
                        dur,
                        cap,
                        now_iso,
                        now_iso,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise DuplicateCenterCodeError(f"Center code '{clean_code}' already exists.") from exc
            row = conn.execute("SELECT * FROM pass_centers WHERE center_id = ?", (center_id,)).fetchone()

        result = _format_center_row(row)
        self._emit_event("center.updated", {"center_id": center_id})
        return result

    def update_center(
        self,
        center_id: str,
        *,
        name: Optional[str] = None,
        address: Optional[str] = None,
        contact_number: Optional[str] = None,
        is_active: Optional[bool] = None,
        open_time: Optional[str] = None,
        close_time: Optional[str] = None,
        working_days: Optional[Iterable[int]] = None,
        slot_duration_minutes: Optional[int] = None,
        default_slot_capacity: Optional[int] = None,
    ) -> Dict[str, Any]:
        clean_id = str(center_id or "").strip()
        with self._immediate_tx() as conn:
            row = conn.execute("SELECT * FROM pass_centers WHERE center_id = ?", (clean_id,)).fetchone()
            if row is None:
                raise CenterNotFoundError()
            curr = _format_center_row(row)

            eff_name = str(name).strip() if name is not None else curr["name"]
            eff_addr = mask_pii_text(str(address).strip()) if address is not None else curr["address"]
            if not eff_name or not eff_addr:
                raise InvalidCenterConfigError("Center name and address must not be blank.")

            eff_open = _parse_hhmm(open_time if open_time is not None else curr["open_time"], "open_time")
            eff_close = _parse_hhmm(close_time if close_time is not None else curr["close_time"], "close_time")
            if eff_close <= eff_open:
                raise InvalidCenterConfigError("close_time must be strictly after open_time.")

            eff_dur = int(slot_duration_minutes if slot_duration_minutes is not None else curr["slot_duration_minutes"])
            eff_cap = int(default_slot_capacity if default_slot_capacity is not None else curr["default_slot_capacity"])
            if eff_dur <= 0 or eff_dur > 480:
                raise InvalidCenterConfigError("slot_duration_minutes must be between 1 and 480.")
            if eff_cap <= 0 or eff_cap > 1000:
                raise InvalidCenterConfigError("default_slot_capacity must be between 1 and 1000.")

            eff_days = _validate_working_days(working_days) if working_days is not None else curr["working_days"]
            eff_contact = (
                _sanitize_center_contact(contact_number)
                if contact_number is not None
                else curr["contact_masked"]
            )
            eff_active = bool(is_active) if is_active is not None else curr["is_active"]
            now_iso = get_utc_now().isoformat()

            conn.execute(
                """
                UPDATE pass_centers
                SET name=?, address=?, contact_masked=?, is_active=?,
                    open_time=?, close_time=?, working_days_json=?,
                    slot_duration_minutes=?, default_slot_capacity=?, updated_at=?
                WHERE center_id=?
                """,
                (
                    eff_name,
                    eff_addr,
                    eff_contact,
                    1 if eff_active else 0,
                    eff_open.strftime("%H:%M"),
                    eff_close.strftime("%H:%M"),
                    json.dumps(eff_days),
                    eff_dur,
                    eff_cap,
                    now_iso,
                    clean_id,
                ),
            )
            updated = conn.execute("SELECT * FROM pass_centers WHERE center_id = ?", (clean_id,)).fetchone()

        result = _format_center_row(updated)
        self._emit_event("center.updated", {"center_id": clean_id})
        return result

    def deactivate_center(self, center_id: str) -> Dict[str, Any]:
        return self.update_center(center_id, is_active=False)

    # -------------------------------------------------------------------------
    # Availability & Slot Operations
    # -------------------------------------------------------------------------

    @staticmethod
    def _expire_stale_holds_in_tx(
        conn: sqlite3.Connection,
        *,
        now_iso: str,
        slot_id: Optional[str] = None,
    ) -> int:
        sql = "SELECT booking_id, slot_id FROM pass_bookings WHERE status = 'HOLD' AND hold_expires_at IS NOT NULL AND hold_expires_at <= ?"
        params: List[Any] = [now_iso]
        if slot_id is not None:
            sql += " AND slot_id = ?"
            params.append(slot_id)
        stale_rows = conn.execute(sql, params).fetchall()
        for row in stale_rows:
            conn.execute(
                "UPDATE pass_bookings SET status='EXPIRED', updated_at=? WHERE booking_id=? AND status='HOLD'",
                (now_iso, row["booking_id"]),
            )
            conn.execute(
                """
                INSERT INTO pass_booking_history (
                    history_id, booking_id, from_status, to_status, action,
                    actor_type, actor_user_id, actor_username, notes, metadata_json, created_at
                ) VALUES (?, ?, 'HOLD', 'EXPIRED', 'EXPIRED', 'system_janitor', NULL, 'system_janitor', ?, ?, ?)
                """,
                (
                    str(uuid.uuid4()),
                    row["booking_id"],
                    "Hold expired automatically; slot capacity released.",
                    json.dumps({"slot_id": row["slot_id"]}),
                    now_iso,
                ),
            )
        return len(stale_rows)

    @staticmethod
    def _slot_occupancy_in_tx(
        conn: sqlite3.Connection,
        slot_id: str,
        now_iso: str,
    ) -> Tuple[int, int]:
        row = conn.execute(
            """
            SELECT
                COALESCE(SUM(CASE WHEN status IN ('CONFIRMED', 'CHECKED_IN', 'COMPLETED') THEN 1 ELSE 0 END), 0) AS confirmed_cnt,
                COALESCE(SUM(CASE WHEN status = 'HOLD' AND (hold_expires_at IS NULL OR hold_expires_at > ?) THEN 1 ELSE 0 END), 0) AS held_cnt
            FROM pass_bookings
            WHERE slot_id = ?
            """,
            (now_iso, slot_id),
        ).fetchone()
        return int(row["confirmed_cnt"]), int(row["held_cnt"])

    @staticmethod
    def _ensure_slot_not_expired(slot_date_str: str, end_time_str: str) -> None:
        d = date.fromisoformat(slot_date_str)
        t_end = _parse_hhmm(end_time_str, "end_time")
        slot_end_ist = datetime.combine(d, t_end, tzinfo=IST)
        if slot_end_ist <= get_ist_now():
            raise SlotExpiredError(f"Appointment slot {slot_date_str} ending at {end_time_str} IST has expired.")

    @staticmethod
    def _ensure_slot_bookable_ist(
        slot_date_str: str,
        start_time_str: str,
        end_time_str: str,
        *,
        now_ist: Optional[datetime] = None,
    ) -> None:
        eff_now = now_ist if now_ist is not None else get_ist_now()
        d = date.fromisoformat(slot_date_str)
        t_start = _parse_hhmm(start_time_str, "start_time")
        t_end = _parse_hhmm(end_time_str, "end_time")
        slot_start_ist = datetime.combine(d, t_start, tzinfo=IST)
        slot_end_ist = datetime.combine(d, t_end, tzinfo=IST)
        if slot_end_ist <= eff_now:
            raise SlotExpiredError(f"Appointment slot {slot_date_str} ending at {end_time_str} IST has expired.")
        if slot_start_ist <= eff_now:
            raise SlotExpiredError(
                f"Appointment slot {slot_date_str} starting at {start_time_str} IST has already started or passed."
            )

    def _fetch_slot_with_counts_in_tx(
        self,
        conn: sqlite3.Connection,
        slot_id: str,
        now_iso: str,
    ) -> Dict[str, Any]:
        row = conn.execute(
            """
            SELECT s.*, c.code AS center_code, c.name AS center_name, c.is_active AS center_active
            FROM pass_slots s
            JOIN pass_centers c ON s.center_id = c.center_id
            WHERE s.slot_id = ?
            """,
            (slot_id,),
        ).fetchone()
        if row is None:
            raise SlotNotFoundError()
        confirmed_cnt, held_cnt = self._slot_occupancy_in_tx(conn, slot_id, now_iso)
        return _format_slot_row(row, confirmed_count=confirmed_cnt, held_count=held_cnt)

    def calculate_availability(self, slot_id: str) -> Dict[str, Any]:
        now_iso = get_utc_now().isoformat()
        conn = self.storage._get_connection()
        try:
            return self._fetch_slot_with_counts_in_tx(conn, str(slot_id or "").strip(), now_iso)
        finally:
            conn.close()

    def create_slot(
        self,
        *,
        center_id: str,
        slot_date: str,
        start_time: str,
        end_time: str,
        capacity: Optional[int] = None,
    ) -> Dict[str, Any]:
        d = _parse_iso_date(slot_date, "slot_date")
        if d < date.fromisoformat(get_ist_business_date()):
            raise InvalidSlotConfigError("Cannot create appointment slots in the past.")
        t_start = _parse_hhmm(start_time, "start_time")
        t_end = _parse_hhmm(end_time, "end_time")
        if t_end <= t_start:
            raise InvalidSlotConfigError("end_time must be strictly after start_time.")
        s_str = t_start.strftime("%H:%M")
        e_str = t_end.strftime("%H:%M")
        d_str = d.isoformat()

        now_iso = get_utc_now().isoformat()
        slot_id = str(uuid.uuid4())
        clean_center_id = str(center_id or "").strip()

        with self._immediate_tx() as conn:
            c_row = conn.execute("SELECT * FROM pass_centers WHERE center_id = ?", (clean_center_id,)).fetchone()
            if c_row is None:
                raise CenterNotFoundError()
            if not c_row["is_active"]:
                raise CenterInactiveError("Cannot create slots for an inactive pass center.")

            eff_cap = int(capacity if capacity is not None else c_row["default_slot_capacity"])
            if eff_cap <= 0 or eff_cap > 1000:
                raise InvalidSlotConfigError("Slot capacity must be between 1 and 1000.")

            existing_rows = conn.execute(
                "SELECT slot_id, start_time, end_time FROM pass_slots WHERE center_id = ? AND slot_date = ?",
                (clean_center_id, d_str),
            ).fetchall()
            for ex in existing_rows:
                if ex["start_time"] == s_str:
                    raise DuplicateSlotError(f"Slot starting at {s_str} on {d_str} already exists.")
                if ex["start_time"] < e_str and s_str < ex["end_time"]:
                    raise OverlappingSlotError(
                        f"Slot {s_str}-{e_str} overlaps existing slot {ex['start_time']}-{ex['end_time']} on {d_str}."
                    )

            conn.execute(
                """
                INSERT INTO pass_slots (
                    slot_id, center_id, slot_date, start_time, end_time,
                    capacity, is_blocked, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)
                """,
                (slot_id, clean_center_id, d_str, s_str, e_str, eff_cap, now_iso, now_iso),
            )
            created = self._fetch_slot_with_counts_in_tx(conn, slot_id, now_iso)

        self._emit_event("slot.updated", {"center_id": clean_center_id, "slot_id": slot_id, "slot_date": d_str})
        return created

    def generate_slots(
        self,
        *,
        center_id: str,
        date_from: str,
        date_to: Optional[str] = None,
        capacity: Optional[int] = None,
        skip_existing: bool = True,
        respect_working_days: bool = True,
    ) -> Dict[str, Any]:
        d_from = _parse_iso_date(date_from, "date_from")
        d_to = _parse_iso_date(date_to or date_from, "date_to")
        if d_to < d_from:
            raise InvalidSlotConfigError("date_to must not be earlier than date_from.")
        total_days = (d_to - d_from).days + 1
        if total_days > MAX_SLOT_GENERATION_DAYS:
            raise InvalidSlotConfigError(f"Cannot generate slots for more than {MAX_SLOT_GENERATION_DAYS} days at once.")
        today_ist = date.fromisoformat(get_ist_business_date())
        if d_from < today_ist:
            raise InvalidSlotConfigError("date_from cannot be in the past.")

        clean_center_id = str(center_id or "").strip()
        now_utc = get_utc_now()
        now_ist = get_ist_now(now_utc)
        now_iso = now_utc.isoformat()

        generated: List[Dict[str, Any]] = []
        skipped_existing = 0
        skipped_non_working = 0

        with self._immediate_tx() as conn:
            c_row = conn.execute("SELECT * FROM pass_centers WHERE center_id = ?", (clean_center_id,)).fetchone()
            if c_row is None:
                raise CenterNotFoundError()
            center = _format_center_row(c_row)
            if not center["is_active"]:
                raise CenterInactiveError("Cannot generate slots for an inactive pass center.")

            eff_cap = int(capacity if capacity is not None else center["default_slot_capacity"])
            if eff_cap <= 0 or eff_cap > 1000:
                raise InvalidSlotConfigError("Slot capacity must be between 1 and 1000.")

            t_open = _parse_hhmm(center["open_time"], "open_time")
            t_close = _parse_hhmm(center["close_time"], "close_time")
            dur = center["slot_duration_minutes"]
            working_days = set(center["working_days"])

            for day_offset in range(total_days):
                curr_date = d_from + timedelta(days=day_offset)
                if respect_working_days and curr_date.weekday() not in working_days:
                    skipped_non_working += 1
                    continue

                d_str = curr_date.isoformat()
                existing_rows = conn.execute(
                    "SELECT start_time, end_time FROM pass_slots WHERE center_id = ? AND slot_date = ?",
                    (clean_center_id, d_str),
                ).fetchall()
                existing_by_start = {r["start_time"]: r["end_time"] for r in existing_rows}

                cursor_dt = datetime.combine(curr_date, t_open, tzinfo=IST)
                close_dt = datetime.combine(curr_date, t_close, tzinfo=IST)
                while cursor_dt + timedelta(minutes=dur) <= close_dt:
                    end_dt = cursor_dt + timedelta(minutes=dur)
                    s_str = cursor_dt.strftime("%H:%M")
                    e_str = end_dt.strftime("%H:%M")

                    if s_str in existing_by_start:
                        if skip_existing:
                            skipped_existing += 1
                            cursor_dt = end_dt
                            continue
                        raise DuplicateSlotError(f"Slot {d_str} {s_str} already exists.")

                    for ex_s, ex_e in existing_by_start.items():
                        if ex_s < e_str and s_str < ex_e:
                            raise OverlappingSlotError(
                                f"Generated slot {s_str}-{e_str} overlaps existing slot {ex_s}-{ex_e} on {d_str}."
                            )

                    slot_id = str(uuid.uuid4())
                    conn.execute(
                        """
                        INSERT INTO pass_slots (
                            slot_id, center_id, slot_date, start_time, end_time,
                            capacity, is_blocked, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)
                        """,
                        (slot_id, clean_center_id, d_str, s_str, e_str, eff_cap, now_iso, now_iso),
                    )
                    existing_by_start[s_str] = e_str
                    generated.append(
                        {
                            "slot_id": slot_id,
                            "center_id": clean_center_id,
                            "center_code": center["code"],
                            "center_name": center["name"],
                            "center_active": center["is_active"],
                            "slot_date": d_str,
                            "start_time": s_str,
                            "end_time": e_str,
                            "capacity": eff_cap,
                            "booked_count": 0,
                            "held_count": 0,
                            "occupied_count": 0,
                            "available_count": eff_cap,
                            "is_blocked": False,
                            "is_expired": not _is_slot_start_future_ist(d_str, s_str, now_ist=now_ist),
                            "created_at": now_iso,
                            "updated_at": now_iso,
                        }
                    )
                    cursor_dt = end_dt

        if generated:
            self._emit_event("slot.updated", {"center_id": clean_center_id, "generated_count": len(generated)})

        return {
            "center_id": clean_center_id,
            "date_from": d_from.isoformat(),
            "date_to": d_to.isoformat(),
            "generated_count": len(generated),
            "skipped_existing": skipped_existing,
            "skipped_non_working_days": skipped_non_working,
            "items": generated,
        }

    def list_slots(
        self,
        *,
        center_id: Optional[str] = None,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
        only_available: bool = False,
        include_blocked: bool = True,
        limit: int = 200,
        offset: int = 0,
    ) -> Dict[str, Any]:
        now_ist = get_ist_now()
        now_iso = now_ist.astimezone(timezone.utc).isoformat()
        where: List[str] = []
        params: List[Any] = []

        if center_id:
            where.append("s.center_id = ?")
            params.append(center_id.strip())
        if date_from:
            _parse_iso_date(date_from, "date_from")
            where.append("s.slot_date >= ?")
            params.append(date_from.strip())
        if date_to:
            _parse_iso_date(date_to, "date_to")
            where.append("s.slot_date <= ?")
            params.append(date_to.strip())
        if not include_blocked:
            where.append("s.is_blocked = 0")

        where_sql = f"WHERE {' AND '.join(where)}" if where else ""
        lim = max(1, min(int(limit), 500))
        off = max(0, int(offset))

        conn = self.storage._get_connection()
        try:
            rows = conn.execute(
                f"""
                SELECT
                    s.*,
                    c.code AS center_code,
                    c.name AS center_name,
                    c.is_active AS center_active,
                    COALESCE((
                        SELECT COUNT(*) FROM pass_bookings b
                        WHERE b.slot_id = s.slot_id
                          AND b.status IN ('CONFIRMED', 'CHECKED_IN', 'COMPLETED')
                    ), 0) AS confirmed_cnt,
                    COALESCE((
                        SELECT COUNT(*) FROM pass_bookings b
                        WHERE b.slot_id = s.slot_id
                          AND b.status = 'HOLD'
                          AND (b.hold_expires_at IS NULL OR b.hold_expires_at > ?)
                    ), 0) AS held_cnt
                FROM pass_slots s
                JOIN pass_centers c ON s.center_id = c.center_id
                {where_sql}
                ORDER BY s.slot_date ASC, s.start_time ASC, c.code ASC
                """,
                [now_iso, *params],
            ).fetchall()

            items = [
                _format_slot_row(
                    r,
                    confirmed_count=int(r["confirmed_cnt"]),
                    held_count=int(r["held_cnt"]),
                    now_ist=now_ist,
                )
                for r in rows
            ]
            if only_available:
                items = [
                    it
                    for it in items
                    if (
                        not it["is_blocked"]
                        and it["center_active"]
                        and not it["is_expired"]
                        and it["available_count"] > 0
                    )
                ]
            total = len(items)
            return {"items": items[off : off + lim], "total": total, "limit": lim, "offset": off}
        finally:
            conn.close()

    def update_capacity(self, slot_id: str, capacity: int) -> Dict[str, Any]:
        clean_slot_id = str(slot_id or "").strip()
        eff_cap = int(capacity)
        if eff_cap <= 0 or eff_cap > 1000:
            raise InvalidSlotConfigError("Slot capacity must be between 1 and 1000.")
        now_iso = get_utc_now().isoformat()

        with self._immediate_tx() as conn:
            row = conn.execute("SELECT * FROM pass_slots WHERE slot_id = ?", (clean_slot_id,)).fetchone()
            if row is None:
                raise SlotNotFoundError()
            self._expire_stale_holds_in_tx(conn, now_iso=now_iso, slot_id=clean_slot_id)
            confirmed_cnt, held_cnt = self._slot_occupancy_in_tx(conn, clean_slot_id, now_iso)
            occupied = confirmed_cnt + held_cnt
            if eff_cap < occupied:
                raise InvalidSlotConfigError(
                    f"Cannot reduce slot capacity to {eff_cap}; {occupied} bookings/holds already occupy this slot."
                )
            conn.execute(
                "UPDATE pass_slots SET capacity = ?, updated_at = ? WHERE slot_id = ?",
                (eff_cap, now_iso, clean_slot_id),
            )
            updated = self._fetch_slot_with_counts_in_tx(conn, clean_slot_id, now_iso)

        self._emit_event("slot.updated", {"center_id": updated["center_id"], "slot_id": clean_slot_id})
        return updated

    def block_slot(self, slot_id: str, blocked: bool = True) -> Dict[str, Any]:
        clean_slot_id = str(slot_id or "").strip()
        now_iso = get_utc_now().isoformat()
        with self._immediate_tx() as conn:
            row = conn.execute("SELECT * FROM pass_slots WHERE slot_id = ?", (clean_slot_id,)).fetchone()
            if row is None:
                raise SlotNotFoundError()
            conn.execute(
                "UPDATE pass_slots SET is_blocked = ?, updated_at = ? WHERE slot_id = ?",
                (1 if blocked else 0, now_iso, clean_slot_id),
            )
            updated = self._fetch_slot_with_counts_in_tx(conn, clean_slot_id, now_iso)

        self._emit_event("slot.updated", {"center_id": updated["center_id"], "slot_id": clean_slot_id})
        return updated

    def unblock_slot(self, slot_id: str) -> Dict[str, Any]:
        return self.block_slot(slot_id, blocked=False)

    # -------------------------------------------------------------------------
    # Booking Creation, Hold, Lifecycle & Rescheduling
    # -------------------------------------------------------------------------

    def _validate_booking_inputs(
        self,
        *,
        applicant_name: str,
        applicant_phone: str,
        pass_category: str,
        source_channel: str,
        language: str,
    ) -> Tuple[str, str, str, str, str, str]:
        clean_name = mask_pii_text(str(applicant_name or "").strip())
        if not clean_name or len(clean_name) < 2 or len(clean_name) > 120:
            raise InvalidBookingInputError("applicant_name must be between 2 and 120 characters.")

        is_valid_phone, norm_phone, phone_err = normalize_mobile_number(applicant_phone)
        if not is_valid_phone or not norm_phone:
            raise InvalidBookingInputError(phone_err or "Invalid Indian mobile number.")

        phone_hash = hash_phone_number(norm_phone)
        phone_masked = mask_phone_number(norm_phone)

        clean_cat = str(pass_category or "").strip().lower()
        if clean_cat not in PASS_CATEGORIES:
            raise InvalidBookingInputError(
                f"Invalid pass_category '{pass_category}'. Allowed: {', '.join(PASS_CATEGORIES)}."
            )

        clean_channel = str(source_channel or "admin_manual").strip().lower()
        if clean_channel not in SOURCE_CHANNELS:
            raise InvalidBookingInputError(
                f"Invalid source_channel '{source_channel}'. Allowed: {', '.join(SOURCE_CHANNELS)}."
            )

        clean_lang = str(language or "mr-IN").strip()
        if clean_lang not in SUPPORTED_LANGUAGES:
            clean_lang = "mr-IN"

        return clean_name, phone_hash, phone_masked, clean_cat, clean_channel, clean_lang

    @staticmethod
    def _generate_unique_booking_ref(conn: sqlite3.Connection, ist_date_compact: str) -> str:
        for _ in range(10):
            candidate = f"PAS-{ist_date_compact}-{secrets.token_hex(3).upper()}"
            exists = conn.execute(
                "SELECT 1 FROM pass_bookings WHERE booking_ref = ?",
                (candidate,),
            ).fetchone()
            if exists is None:
                return candidate
        raise BookingDomainError("Unable to allocate unique booking reference.", code="REF_GENERATION_FAILED", status_code=500)

    def _get_booking_detail_in_conn(self, conn: sqlite3.Connection, booking_id: str) -> Dict[str, Any]:
        row = conn.execute(
            """
            SELECT
                b.*,
                c.code AS center_code,
                c.name AS center_name,
                s.slot_date AS slot_date,
                s.start_time AS start_time,
                s.end_time AS end_time
            FROM pass_bookings b
            JOIN pass_centers c ON b.center_id = c.center_id
            JOIN pass_slots s ON b.slot_id = s.slot_id
            WHERE b.booking_id = ?
            """,
            (booking_id,),
        ).fetchone()
        if row is None:
            raise BookingNotFoundError()
        hist_rows = conn.execute(
            "SELECT * FROM pass_booking_history WHERE booking_id = ? ORDER BY created_at ASC",
            (booking_id,),
        ).fetchall()
        out = _format_booking_row(row)
        out["history"] = [_format_history_row(h) for h in hist_rows]
        return out

    def _reserve_booking(
        self,
        *,
        center_id: str,
        slot_id: str,
        applicant_name: str,
        applicant_phone: str,
        pass_category: str,
        initial_status: str,
        idempotency_key: Optional[str] = None,
        call_id: Optional[str] = None,
        source_channel: str = "admin_manual",
        phone_verified: bool = False,
        language: str = "mr-IN",
        notes: Optional[str] = None,
        hold_minutes: int = DEFAULT_HOLD_MINUTES,
        actor_type: str = "admin_user",
        actor_user_id: Optional[str] = None,
        actor_username: Optional[str] = None,
    ) -> Dict[str, Any]:
        self.ensure_booking_enabled()
        clean_center_id = str(center_id or "").strip()
        clean_slot_id = str(slot_id or "").strip()
        if not clean_center_id or not clean_slot_id:
            raise InvalidBookingInputError("center_id and slot_id are required.")

        clean_name, phone_hash, phone_masked, clean_cat, clean_channel, clean_lang = self._validate_booking_inputs(
            applicant_name=applicant_name,
            applicant_phone=applicant_phone,
            pass_category=pass_category,
            source_channel=source_channel,
            language=language,
        )
        clean_notes = mask_pii_text(str(notes).strip())[:1000] if notes and str(notes).strip() else None
        eff_idem_key = str(idempotency_key).strip() if idempotency_key and str(idempotency_key).strip() else f"auto_{uuid.uuid4()}"
        if len(eff_idem_key) > 128:
            raise InvalidBookingInputError("idempotency_key must not exceed 128 characters.")

        now_utc = get_utc_now()
        now_iso = now_utc.isoformat()
        ist_compact = get_ist_now(now_utc).strftime("%Y%m%d")
        hold_expires_at: Optional[str] = None
        confirmed_at: Optional[str] = None
        action = "CREATED"
        if initial_status == "HOLD":
            eff_hold_mins = max(1, min(int(hold_minutes), 120))
            hold_expires_at = (now_utc + timedelta(minutes=eff_hold_mins)).isoformat()
            action = "HOLD_CREATED"
        else:
            confirmed_at = now_iso

        booking_id = str(uuid.uuid4())
        replayed = False

        with self._immediate_tx() as conn:
            # 1. Idempotency verification inside locked TX
            existing_idem = conn.execute(
                "SELECT * FROM pass_bookings WHERE idempotency_key = ?",
                (eff_idem_key,),
            ).fetchone()
            if existing_idem is not None:
                same_payload = (
                    existing_idem["center_id"] == clean_center_id
                    and existing_idem["slot_id"] == clean_slot_id
                    and existing_idem["phone_hash"] == phone_hash
                    and existing_idem["pass_category"] == clean_cat
                    and existing_idem["applicant_name"] == clean_name
                )
                if not same_payload:
                    raise IdempotencyConflictError()
                result = self._get_booking_detail_in_conn(conn, existing_idem["booking_id"])
                result["idempotent_replay"] = True
                return result

            # 2. Validate slot + center relationship, active state, blocked state, and expiration
            slot_row = conn.execute(
                """
                SELECT s.*, c.is_active AS center_active
                FROM pass_slots s
                JOIN pass_centers c ON s.center_id = c.center_id
                WHERE s.slot_id = ?
                """,
                (clean_slot_id,),
            ).fetchone()
            if slot_row is None:
                raise SlotNotFoundError()
            if slot_row["center_id"] != clean_center_id:
                raise InvalidBookingInputError("Selected slot does not belong to the specified pass center.")
            if not slot_row["center_active"]:
                raise CenterInactiveError()
            if slot_row["is_blocked"]:
                raise SlotBlockedError()
            self._ensure_slot_bookable_ist(slot_row["slot_date"], slot_row["start_time"], slot_row["end_time"])

            # 3. Expire stale holds before checking duplicate & occupancy
            self._expire_stale_holds_in_tx(conn, now_iso=now_iso, slot_id=clean_slot_id)

            # 4. Prevent duplicate active booking for the same phone in the same slot
            dup_booking = conn.execute(
                """
                SELECT booking_id FROM pass_bookings
                WHERE slot_id = ? AND phone_hash = ?
                  AND status IN ('HOLD', 'CONFIRMED', 'CHECKED_IN')
                LIMIT 1
                """,
                (clean_slot_id, phone_hash),
            ).fetchone()
            if dup_booking is not None:
                raise DuplicateBookingError()

            # 5. Enforce strict capacity invariant inside serialized BEGIN IMMEDIATE TX
            confirmed_cnt, held_cnt = self._slot_occupancy_in_tx(conn, clean_slot_id, now_iso)
            if (confirmed_cnt + held_cnt) >= int(slot_row["capacity"]):
                raise SlotFullError()

            booking_ref = self._generate_unique_booking_ref(conn, ist_compact)

            conn.execute(
                """
                INSERT INTO pass_bookings (
                    booking_id, booking_ref, idempotency_key, center_id, slot_id,
                    call_id, source_channel, pass_category, applicant_name,
                    phone_hash, phone_masked, phone_verified, language, status,
                    hold_expires_at, created_by_user_id, notes, cancellation_reason,
                    created_at, updated_at, confirmed_at, completed_at, cancelled_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, NULL, NULL)
                """,
                (
                    booking_id,
                    booking_ref,
                    eff_idem_key,
                    clean_center_id,
                    clean_slot_id,
                    call_id.strip() if call_id and str(call_id).strip() else None,
                    clean_channel,
                    clean_cat,
                    clean_name,
                    phone_hash,
                    phone_masked,
                    1 if phone_verified else 0,
                    clean_lang,
                    initial_status,
                    hold_expires_at,
                    actor_user_id,
                    clean_notes,
                    now_iso,
                    now_iso,
                    confirmed_at,
                ),
            )
            conn.execute(
                """
                INSERT INTO pass_booking_history (
                    history_id, booking_id, from_status, to_status, action,
                    actor_type, actor_user_id, actor_username, notes, metadata_json, created_at
                ) VALUES (?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(uuid.uuid4()),
                    booking_id,
                    initial_status,
                    action,
                    actor_type,
                    actor_user_id,
                    actor_username,
                    clean_notes or f"Booking {booking_ref} created ({initial_status}).",
                    json.dumps(
                        {
                            "center_id": clean_center_id,
                            "slot_id": clean_slot_id,
                            "source_channel": clean_channel,
                            "pass_category": clean_cat,
                        }
                    ),
                    now_iso,
                ),
            )
            result = self._get_booking_detail_in_conn(conn, booking_id)
            result["idempotent_replay"] = replayed

        self._emit_event(
            "booking.created",
            {
                "booking_id": result["booking_id"],
                "booking_ref": result["booking_ref"],
                "center_id": result["center_id"],
                "slot_id": result["slot_id"],
                "status": result["status"],
            },
        )
        return result

    def create_booking(
        self,
        *,
        center_id: str,
        slot_id: str,
        applicant_name: str,
        applicant_phone: str,
        pass_category: str,
        idempotency_key: Optional[str] = None,
        call_id: Optional[str] = None,
        source_channel: str = "admin_manual",
        phone_verified: bool = False,
        language: str = "mr-IN",
        notes: Optional[str] = None,
        actor_type: str = "admin_user",
        actor_user_id: Optional[str] = None,
        actor_username: Optional[str] = None,
    ) -> Dict[str, Any]:
        self.ensure_booking_enabled()
        return self._reserve_booking(
            center_id=center_id,
            slot_id=slot_id,
            applicant_name=applicant_name,
            applicant_phone=applicant_phone,
            pass_category=pass_category,
            initial_status="CONFIRMED",
            idempotency_key=idempotency_key,
            call_id=call_id,
            source_channel=source_channel,
            phone_verified=phone_verified,
            language=language,
            notes=notes,
            actor_type=actor_type,
            actor_user_id=actor_user_id,
            actor_username=actor_username,
        )

    def create_hold(
        self,
        *,
        center_id: str,
        slot_id: str,
        applicant_name: str,
        applicant_phone: str,
        pass_category: str,
        hold_minutes: int = DEFAULT_HOLD_MINUTES,
        idempotency_key: Optional[str] = None,
        call_id: Optional[str] = None,
        source_channel: str = "telephony_exotel",
        phone_verified: bool = True,
        language: str = "mr-IN",
        notes: Optional[str] = None,
        actor_type: str = "voice_agent",
        actor_user_id: Optional[str] = None,
        actor_username: Optional[str] = "voice_agent",
    ) -> Dict[str, Any]:
        self.ensure_booking_enabled()
        return self._reserve_booking(
            center_id=center_id,
            slot_id=slot_id,
            applicant_name=applicant_name,
            applicant_phone=applicant_phone,
            pass_category=pass_category,
            initial_status="HOLD",
            hold_minutes=hold_minutes,
            idempotency_key=idempotency_key,
            call_id=call_id,
            source_channel=source_channel,
            phone_verified=phone_verified,
            language=language,
            notes=notes,
            actor_type=actor_type,
            actor_user_id=actor_user_id,
            actor_username=actor_username,
        )

    def confirm_booking(
        self,
        booking_id: str,
        *,
        notes: Optional[str] = None,
        actor_type: str = "admin_user",
        actor_user_id: Optional[str] = None,
        actor_username: Optional[str] = None,
    ) -> Dict[str, Any]:
        self.ensure_booking_enabled()
        clean_id = str(booking_id or "").strip()
        clean_notes = mask_pii_text(str(notes).strip())[:1000] if notes and str(notes).strip() else None
        now_iso = get_utc_now().isoformat()
        expired_error = False

        with self._immediate_tx() as conn:
            row = conn.execute(
                """
                SELECT b.*, s.is_blocked AS slot_blocked, s.slot_date, s.end_time, c.is_active AS center_active
                FROM pass_bookings b
                JOIN pass_slots s ON b.slot_id = s.slot_id
                JOIN pass_centers c ON b.center_id = c.center_id
                WHERE b.booking_id = ?
                """,
                (clean_id,),
            ).fetchone()
            if row is None:
                raise BookingNotFoundError()

            curr_status = row["status"]
            if curr_status == "EXPIRED":
                raise HoldExpiredError()
            if curr_status != "HOLD":
                raise InvalidBookingTransitionError(f"Cannot confirm booking in '{curr_status}' state.")

            # If hold expired, commit EXPIRED state transition + release capacity cleanly before raising
            if row["hold_expires_at"] and row["hold_expires_at"] <= now_iso:
                conn.execute(
                    "UPDATE pass_bookings SET status='EXPIRED', updated_at=? WHERE booking_id=?",
                    (now_iso, clean_id),
                )
                conn.execute(
                    """
                    INSERT INTO pass_booking_history (
                        history_id, booking_id, from_status, to_status, action,
                        actor_type, actor_user_id, actor_username, notes, metadata_json, created_at
                    ) VALUES (?, ?, 'HOLD', 'EXPIRED', 'EXPIRED', 'system_janitor', ?, ?, ?, ?, ?)
                    """,
                    (
                        str(uuid.uuid4()),
                        clean_id,
                        actor_user_id,
                        actor_username,
                        "Confirmation rejected because hold window expired.",
                        json.dumps({"hold_expires_at": row["hold_expires_at"]}),
                        now_iso,
                    ),
                )
                expired_error = True
            else:
                if not row["center_active"]:
                    raise CenterInactiveError()
                if row["slot_blocked"]:
                    raise SlotBlockedError()
                self._ensure_slot_not_expired(row["slot_date"], row["end_time"])

                conn.execute(
                    """
                    UPDATE pass_bookings
                    SET status='CONFIRMED', hold_expires_at=NULL, confirmed_at=?, updated_at=?
                    WHERE booking_id=?
                    """,
                    (now_iso, now_iso, clean_id),
                )
                conn.execute(
                    """
                    INSERT INTO pass_booking_history (
                        history_id, booking_id, from_status, to_status, action,
                        actor_type, actor_user_id, actor_username, notes, metadata_json, created_at
                    ) VALUES (?, ?, 'HOLD', 'CONFIRMED', 'CONFIRMED', ?, ?, ?, ?, '{}', ?)
                    """,
                    (
                        str(uuid.uuid4()),
                        clean_id,
                        actor_type,
                        actor_user_id,
                        actor_username,
                        clean_notes or "Booking hold confirmed.",
                        now_iso,
                    ),
                )
                result = self._get_booking_detail_in_conn(conn, clean_id)

        if expired_error:
            self._emit_event("booking.updated", {"booking_id": clean_id, "status": "EXPIRED"})
            raise HoldExpiredError()

        self._emit_event("booking.updated", {"booking_id": clean_id, "status": "CONFIRMED", "slot_id": result["slot_id"]})
        return result

    def _transition_status(
        self,
        booking_id: str,
        *,
        to_status: str,
        action: str,
        notes: Optional[str] = None,
        reason: Optional[str] = None,
        actor_type: str = "admin_user",
        actor_user_id: Optional[str] = None,
        actor_username: Optional[str] = None,
    ) -> Dict[str, Any]:
        clean_id = str(booking_id or "").strip()
        target_status = str(to_status or "").strip().upper()
        if target_status not in BOOKING_STATUSES:
            raise InvalidBookingTransitionError(f"Unsupported booking status '{to_status}'.")
        clean_notes = mask_pii_text(str(notes).strip())[:1000] if notes and str(notes).strip() else None
        clean_reason = mask_pii_text(str(reason).strip())[:500] if reason and str(reason).strip() else None
        now_iso = get_utc_now().isoformat()

        with self._immediate_tx() as conn:
            row = conn.execute("SELECT * FROM pass_bookings WHERE booking_id = ?", (clean_id,)).fetchone()
            if row is None:
                raise BookingNotFoundError()
            from_status = row["status"]
            allowed_targets = BOOKING_TRANSITIONS.get(from_status, ())
            if target_status not in allowed_targets:
                raise InvalidBookingTransitionError(
                    f"Cannot transition booking from '{from_status}' to '{target_status}'."
                )

            extra_sets = ""
            extra_params: List[Any] = []
            if target_status == "CONFIRMED":
                extra_sets = ", confirmed_at = COALESCE(confirmed_at, ?), hold_expires_at = NULL"
                extra_params.append(now_iso)
            elif target_status == "COMPLETED":
                extra_sets = ", completed_at = ?"
                extra_params.append(now_iso)
            elif target_status == "CANCELLED":
                extra_sets = ", cancelled_at = ?, cancellation_reason = ?"
                extra_params.extend([now_iso, clean_reason or clean_notes])

            conn.execute(
                f"UPDATE pass_bookings SET status = ?, updated_at = ? {extra_sets} WHERE booking_id = ?",
                [target_status, now_iso, *extra_params, clean_id],
            )
            conn.execute(
                """
                INSERT INTO pass_booking_history (
                    history_id, booking_id, from_status, to_status, action,
                    actor_type, actor_user_id, actor_username, notes, metadata_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(uuid.uuid4()),
                    clean_id,
                    from_status,
                    target_status,
                    action,
                    actor_type,
                    actor_user_id,
                    actor_username,
                    clean_reason or clean_notes or f"Booking transitioned from {from_status} to {target_status}.",
                    json.dumps({"slot_id": row["slot_id"]}),
                    now_iso,
                ),
            )
            result = self._get_booking_detail_in_conn(conn, clean_id)

        self._emit_event(
            "booking.updated",
            {
                "booking_id": result["booking_id"],
                "status": result["status"],
                "center_id": result["center_id"],
                "slot_id": result["slot_id"],
            },
        )
        return result

    def cancel_booking(
        self,
        booking_id: str,
        *,
        reason: Optional[str] = None,
        actor_type: str = "admin_user",
        actor_user_id: Optional[str] = None,
        actor_username: Optional[str] = None,
    ) -> Dict[str, Any]:
        return self._transition_status(
            booking_id,
            to_status="CANCELLED",
            action="CANCELLED",
            reason=reason,
            actor_type=actor_type,
            actor_user_id=actor_user_id,
            actor_username=actor_username,
        )

    def check_in_booking(
        self,
        booking_id: str,
        *,
        notes: Optional[str] = None,
        actor_type: str = "admin_user",
        actor_user_id: Optional[str] = None,
        actor_username: Optional[str] = None,
    ) -> Dict[str, Any]:
        return self._transition_status(
            booking_id,
            to_status="CHECKED_IN",
            action="CHECKED_IN",
            notes=notes,
            actor_type=actor_type,
            actor_user_id=actor_user_id,
            actor_username=actor_username,
        )

    def complete_booking(
        self,
        booking_id: str,
        *,
        notes: Optional[str] = None,
        actor_type: str = "admin_user",
        actor_user_id: Optional[str] = None,
        actor_username: Optional[str] = None,
    ) -> Dict[str, Any]:
        return self._transition_status(
            booking_id,
            to_status="COMPLETED",
            action="COMPLETED",
            notes=notes,
            actor_type=actor_type,
            actor_user_id=actor_user_id,
            actor_username=actor_username,
        )

    def mark_no_show(
        self,
        booking_id: str,
        *,
        notes: Optional[str] = None,
        actor_type: str = "admin_user",
        actor_user_id: Optional[str] = None,
        actor_username: Optional[str] = None,
    ) -> Dict[str, Any]:
        return self._transition_status(
            booking_id,
            to_status="NO_SHOW",
            action="NO_SHOW",
            notes=notes,
            actor_type=actor_type,
            actor_user_id=actor_user_id,
            actor_username=actor_username,
        )

    def transition_booking_status(
        self,
        booking_id: str,
        *,
        to_status: str,
        notes: Optional[str] = None,
        reason: Optional[str] = None,
        actor_type: str = "admin_user",
        actor_user_id: Optional[str] = None,
        actor_username: Optional[str] = None,
    ) -> Dict[str, Any]:
        target = str(to_status or "").strip().upper()
        if target == "CONFIRMED":
            return self.confirm_booking(
                booking_id,
                notes=notes,
                actor_type=actor_type,
                actor_user_id=actor_user_id,
                actor_username=actor_username,
            )
        return self._transition_status(
            booking_id,
            to_status=target,
            action=target,
            notes=notes,
            reason=reason,
            actor_type=actor_type,
            actor_user_id=actor_user_id,
            actor_username=actor_username,
        )

    def reschedule_booking(
        self,
        booking_id: str,
        *,
        new_slot_id: str,
        new_center_id: Optional[str] = None,
        notes: Optional[str] = None,
        actor_type: str = "admin_user",
        actor_user_id: Optional[str] = None,
        actor_username: Optional[str] = None,
    ) -> Dict[str, Any]:
        self.ensure_booking_enabled()
        clean_id = str(booking_id or "").strip()
        target_slot_id = str(new_slot_id or "").strip()
        if not target_slot_id:
            raise InvalidBookingInputError("new_slot_id is required.")
        clean_notes = mask_pii_text(str(notes).strip())[:1000] if notes and str(notes).strip() else None
        now_iso = get_utc_now().isoformat()

        with self._immediate_tx() as conn:
            curr = conn.execute("SELECT * FROM pass_bookings WHERE booking_id = ?", (clean_id,)).fetchone()
            if curr is None:
                raise BookingNotFoundError()

            old_status = curr["status"]
            if old_status not in ("CONFIRMED", "HOLD"):
                raise InvalidBookingTransitionError(
                    f"Only HOLD or CONFIRMED bookings can be rescheduled (current status: {old_status})."
                )
            if old_status == "HOLD" and curr["hold_expires_at"] and curr["hold_expires_at"] <= now_iso:
                raise HoldExpiredError("Cannot reschedule an expired booking hold.")

            old_slot_id = curr["slot_id"]
            old_center_id = curr["center_id"]
            if target_slot_id == old_slot_id:
                raise InvalidBookingInputError("New slot must be different from the current slot.")

            target_slot = conn.execute(
                """
                SELECT s.*, c.is_active AS center_active
                FROM pass_slots s
                JOIN pass_centers c ON s.center_id = c.center_id
                WHERE s.slot_id = ?
                """,
                (target_slot_id,),
            ).fetchone()
            if target_slot is None:
                raise SlotNotFoundError("Target slot not found.")
            if new_center_id and target_slot["center_id"] != str(new_center_id).strip():
                raise InvalidBookingInputError("Target slot does not belong to specified center.")
            if not target_slot["center_active"]:
                raise CenterInactiveError("Target pass center is inactive.")
            if target_slot["is_blocked"]:
                raise SlotBlockedError("Target appointment slot is blocked.")
            self._ensure_slot_bookable_ist(target_slot["slot_date"], target_slot["start_time"], target_slot["end_time"])

            self._expire_stale_holds_in_tx(conn, now_iso=now_iso, slot_id=target_slot_id)

            dup = conn.execute(
                """
                SELECT booking_id FROM pass_bookings
                WHERE slot_id = ? AND phone_hash = ? AND booking_id != ?
                  AND status IN ('HOLD', 'CONFIRMED', 'CHECKED_IN')
                LIMIT 1
                """,
                (target_slot_id, curr["phone_hash"], clean_id),
            ).fetchone()
            if dup is not None:
                raise DuplicateBookingError()

            confirmed_cnt, held_cnt = self._slot_occupancy_in_tx(conn, target_slot_id, now_iso)
            if (confirmed_cnt + held_cnt) >= int(target_slot["capacity"]):
                raise SlotFullError("Target appointment slot is full.")

            target_center_id = target_slot["center_id"]
            conn.execute(
                """
                UPDATE pass_bookings
                SET center_id = ?, slot_id = ?, updated_at = ?
                WHERE booking_id = ?
                """,
                (target_center_id, target_slot_id, now_iso, clean_id),
            )
            conn.execute(
                """
                INSERT INTO pass_booking_history (
                    history_id, booking_id, from_status, to_status, action,
                    actor_type, actor_user_id, actor_username, notes, metadata_json, created_at
                ) VALUES (?, ?, ?, ?, 'RESCHEDULED', ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(uuid.uuid4()),
                    clean_id,
                    old_status,
                    old_status,
                    actor_type,
                    actor_user_id,
                    actor_username,
                    clean_notes or f"Rescheduled to {target_slot['slot_date']} {target_slot['start_time']}.",
                    json.dumps(
                        {
                            "from_center_id": old_center_id,
                            "from_slot_id": old_slot_id,
                            "to_center_id": target_center_id,
                            "to_slot_id": target_slot_id,
                            "slot_date": target_slot["slot_date"],
                            "start_time": target_slot["start_time"],
                        }
                    ),
                    now_iso,
                ),
            )
            result = self._get_booking_detail_in_conn(conn, clean_id)

        self._emit_event(
            "booking.updated",
            {
                "booking_id": result["booking_id"],
                "status": result["status"],
                "from_slot_id": old_slot_id,
                "slot_id": result["slot_id"],
                "center_id": result["center_id"],
            },
        )
        return result

    def expire_holds(self) -> int:
        now_iso = get_utc_now().isoformat()
        with self._immediate_tx() as conn:
            expired_count = self._expire_stale_holds_in_tx(conn, now_iso=now_iso)
        if expired_count > 0:
            self._emit_event("slot.updated", {"expired_holds": expired_count})
        return expired_count

    # -------------------------------------------------------------------------
    # Query & Dashboard KPI Read Operations
    # -------------------------------------------------------------------------

    def get_booking(self, booking_id: str) -> Dict[str, Any]:
        conn = self.storage._get_connection()
        try:
            return self._get_booking_detail_in_conn(conn, str(booking_id or "").strip())
        finally:
            conn.close()

    def get_booking_history(self, booking_id: str) -> List[Dict[str, Any]]:
        conn = self.storage._get_connection()
        try:
            exists = conn.execute(
                "SELECT 1 FROM pass_bookings WHERE booking_id = ?",
                (str(booking_id or "").strip(),),
            ).fetchone()
            if exists is None:
                raise BookingNotFoundError()
            rows = conn.execute(
                "SELECT * FROM pass_booking_history WHERE booking_id = ? ORDER BY created_at ASC",
                (str(booking_id).strip(),),
            ).fetchall()
            return [_format_history_row(r) for r in rows]
        finally:
            conn.close()

    def _build_booking_filter_clause(
        self,
        *,
        status: Optional[str] = None,
        center_id: Optional[str] = None,
        pass_category: Optional[str] = None,
        source_channel: Optional[str] = None,
        slot_date: Optional[str] = None,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
        q: Optional[str] = None,
    ) -> Tuple[str, List[Any]]:
        where: List[str] = []
        params: List[Any] = []

        if status:
            st = status.strip().upper()
            where.append("b.status = ?")
            params.append(st)
        if center_id:
            where.append("b.center_id = ?")
            params.append(center_id.strip())
        if pass_category:
            where.append("b.pass_category = ?")
            params.append(pass_category.strip().lower())
        if source_channel:
            where.append("b.source_channel = ?")
            params.append(source_channel.strip().lower())
        if slot_date:
            _parse_iso_date(slot_date, "slot_date")
            where.append("s.slot_date = ?")
            params.append(slot_date.strip())
        if date_from:
            _parse_iso_date(date_from, "date_from")
            where.append("s.slot_date >= ?")
            params.append(date_from.strip())
        if date_to:
            _parse_iso_date(date_to, "date_to")
            where.append("s.slot_date <= ?")
            params.append(date_to.strip())
        if q and q.strip():
            needle = q.strip()
            like = f"%{needle}%"
            is_valid_mob, norm_mob, _ = normalize_mobile_number(needle)
            if is_valid_mob and norm_mob:
                p_hash = hash_phone_number(norm_mob)
                where.append(
                    "(b.booking_ref LIKE ? OR b.applicant_name LIKE ? OR b.phone_masked LIKE ? OR b.phone_hash = ?)"
                )
                params.extend([like, like, like, p_hash])
            else:
                where.append("(b.booking_ref LIKE ? OR b.applicant_name LIKE ? OR b.phone_masked LIKE ?)")
                params.extend([like, like, like])

        where_sql = f"WHERE {' AND '.join(where)}" if where else ""
        return where_sql, params

    def list_bookings(
        self,
        *,
        status: Optional[str] = None,
        center_id: Optional[str] = None,
        pass_category: Optional[str] = None,
        source_channel: Optional[str] = None,
        slot_date: Optional[str] = None,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
        q: Optional[str] = None,
        limit: int = 20,
        offset: int = 0,
    ) -> Dict[str, Any]:
        where_sql, params = self._build_booking_filter_clause(
            status=status,
            center_id=center_id,
            pass_category=pass_category,
            source_channel=source_channel,
            slot_date=slot_date,
            date_from=date_from,
            date_to=date_to,
            q=q,
        )
        lim = max(1, min(int(limit), 200))
        off = max(0, int(offset))

        conn = self.storage._get_connection()
        try:
            total = int(
                conn.execute(
                    f"""
                    SELECT COUNT(*) AS cnt
                    FROM pass_bookings b
                    JOIN pass_slots s ON b.slot_id = s.slot_id
                    {where_sql}
                    """,
                    params,
                ).fetchone()["cnt"]
            )
            rows = conn.execute(
                f"""
                SELECT
                    b.*,
                    c.code AS center_code,
                    c.name AS center_name,
                    s.slot_date AS slot_date,
                    s.start_time AS start_time,
                    s.end_time AS end_time
                FROM pass_bookings b
                JOIN pass_centers c ON b.center_id = c.center_id
                JOIN pass_slots s ON b.slot_id = s.slot_id
                {where_sql}
                ORDER BY s.slot_date DESC, s.start_time DESC, b.created_at DESC
                LIMIT ? OFFSET ?
                """,
                [*params, lim, off],
            ).fetchall()

            kpis = self._compute_kpis_in_conn(conn)
            return {
                "items": [_format_booking_row(r) for r in rows],
                "total": total,
                "limit": lim,
                "offset": off,
                "kpis": kpis,
                "booking_enabled": self.is_booking_enabled(),
            }
        finally:
            conn.close()

    def export_bookings(
        self,
        *,
        status: Optional[str] = None,
        center_id: Optional[str] = None,
        pass_category: Optional[str] = None,
        source_channel: Optional[str] = None,
        slot_date: Optional[str] = None,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
        q: Optional[str] = None,
        limit: int = 5000,
    ) -> Tuple[List[Dict[str, Any]], int]:
        where_sql, params = self._build_booking_filter_clause(
            status=status,
            center_id=center_id,
            pass_category=pass_category,
            source_channel=source_channel,
            slot_date=slot_date,
            date_from=date_from,
            date_to=date_to,
            q=q,
        )
        lim = max(1, min(int(limit), 5000))
        conn = self.storage._get_connection()
        try:
            total = int(
                conn.execute(
                    f"""
                    SELECT COUNT(*) AS cnt
                    FROM pass_bookings b
                    JOIN pass_slots s ON b.slot_id = s.slot_id
                    {where_sql}
                    """,
                    params,
                ).fetchone()["cnt"]
            )
            rows = conn.execute(
                f"""
                SELECT
                    b.*,
                    c.code AS center_code,
                    c.name AS center_name,
                    s.slot_date AS slot_date,
                    s.start_time AS start_time,
                    s.end_time AS end_time
                FROM pass_bookings b
                JOIN pass_centers c ON b.center_id = c.center_id
                JOIN pass_slots s ON b.slot_id = s.slot_id
                {where_sql}
                ORDER BY s.slot_date DESC, s.start_time DESC, b.created_at DESC
                LIMIT ?
                """,
                [*params, lim],
            ).fetchall()
            return [_format_booking_row(r) for r in rows], total
        finally:
            conn.close()

    @staticmethod
    def _compute_kpis_in_conn(conn: sqlite3.Connection) -> Dict[str, int]:
        now_ist = get_ist_now()
        today_ist = now_ist.date().isoformat()
        now_iso = now_ist.astimezone(timezone.utc).isoformat()

        b_row = conn.execute(
            """
            SELECT
                COALESCE(SUM(CASE WHEN s.slot_date = ? AND b.status IN ('HOLD', 'CONFIRMED', 'CHECKED_IN', 'COMPLETED') THEN 1 ELSE 0 END), 0) AS todays_bookings,
                COALESCE(SUM(CASE WHEN b.status = 'CONFIRMED' THEN 1 ELSE 0 END), 0) AS pending_checkins,
                COALESCE(SUM(CASE WHEN b.status = 'COMPLETED' THEN 1 ELSE 0 END), 0) AS completed_appointments
            FROM pass_bookings b
            JOIN pass_slots s ON b.slot_id = s.slot_id
            """,
            (today_ist,),
        ).fetchone()

        s_rows = conn.execute(
            """
            SELECT
                s.slot_date,
                s.start_time,
                s.capacity,
                COALESCE((
                    SELECT COUNT(*) FROM pass_bookings b
                    WHERE b.slot_id = s.slot_id
                      AND b.status IN ('CONFIRMED', 'CHECKED_IN', 'COMPLETED')
                ), 0) AS confirmed_cnt,
                COALESCE((
                    SELECT COUNT(*) FROM pass_bookings b
                    WHERE b.slot_id = s.slot_id
                      AND b.status = 'HOLD'
                      AND (b.hold_expires_at IS NULL OR b.hold_expires_at > ?)
                ), 0) AS held_cnt
            FROM pass_slots s
            JOIN pass_centers c ON s.center_id = c.center_id
            WHERE s.slot_date >= ? AND s.is_blocked = 0 AND c.is_active = 1
            """,
            (now_iso, today_ist),
        ).fetchall()

        available_slots = sum(
            max(0, int(r["capacity"]) - (int(r["confirmed_cnt"]) + int(r["held_cnt"])))
            for r in s_rows
            if _is_slot_start_future_ist(r["slot_date"], r["start_time"], now_ist=now_ist)
        )
        return {
            "todays_bookings": int(b_row["todays_bookings"]),
            "pending_checkins": int(b_row["pending_checkins"]),
            "completed_appointments": int(b_row["completed_appointments"]),
            "available_slots": int(available_slots),
        }

    def get_dashboard_kpis(self) -> Dict[str, int]:
        conn = self.storage._get_connection()
        try:
            return self._compute_kpis_in_conn(conn)
        finally:
            conn.close()


# Global singleton service
pass_booking_service = BusPassBookingService()
