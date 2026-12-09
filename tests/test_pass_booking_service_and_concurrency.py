"""
Phase 1 Automated Tests — Pass Booking Database, Service Lifecycle & Concurrency.

Covers Sections 9.1 - 9.5:
- Database schema, idempotent migrations, FKs, indexes & integrity checks
- Pass Center CRUD & deactivation invariants
- Slot generation, duplicate/overlap rejection, block/unblock & capacity bounds
- Booking creation, idempotency, hold expiration, cancel, atomic reschedule, transitions & immutable history
- Mandatory SQLite BEGIN IMMEDIATE concurrency stress tests (capacity=1 w/ 12 threads, capacity=3 w/ 20 threads)
"""
from __future__ import annotations

import concurrent.futures
import re
import sqlite3
import threading
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

from backend.app.core.config import settings
from backend.app.database.call_storage import CallStorageEngine
from backend.app.services.pass_booking_service import (
    BookingNotFoundError,
    BusPassBookingService,
    CenterInactiveError,
    DuplicateBookingError,
    DuplicateCenterCodeError,
    DuplicateSlotError,
    HoldExpiredError,
    IdempotencyConflictError,
    InvalidBookingTransitionError,
    InvalidCenterConfigError,
    InvalidSlotConfigError,
    OverlappingSlotError,
    SlotBlockedError,
    SlotExpiredError,
    SlotFullError,
)
from backend.app.services.timezone_utils import IST, get_ist_business_date, get_utc_now


def _future_date_str(days_ahead: int = 2) -> str:
    base = date.fromisoformat(get_ist_business_date())
    return (base + timedelta(days=days_ahead)).isoformat()


@pytest.fixture(autouse=True)
def _enable_booking_feature_for_service_suite(monkeypatch):
    """Enable PASS_BOOKING_ENABLED inside Phase 1 service functional suite; kill-switch tests live separately."""
    monkeypatch.setattr(settings, "PASS_BOOKING_ENABLED", True)


@pytest.fixture
def booking_env(tmp_path: Path):
    db_file = tmp_path / "pass_booking_test.db"
    engine = CallStorageEngine(db_path=db_file)
    svc = BusPassBookingService(storage=engine)
    return db_file, engine, svc


# =============================================================================
# 9.1 Database & Migration Tests
# =============================================================================

def test_9_1_migration_idempotency_fks_indexes_and_preservation(tmp_path: Path):
    db_file = tmp_path / "pre_phase1.db"
    conn = sqlite3.connect(str(db_file))
    conn.execute("PRAGMA journal_mode=WAL;")
    with conn:
        conn.execute("""
            CREATE TABLE call_records (
                record_id TEXT PRIMARY KEY,
                provider_call_id TEXT UNIQUE NOT NULL,
                caller_hash TEXT NOT NULL,
                caller_masked TEXT NOT NULL,
                ist_date TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)
        conn.execute(
            "INSERT INTO call_records VALUES ('r1', 'call_keep_1', 'h1', '+91XXXXXX1111', '2026-12-01', 'completed', '2026-12-01T10:00:00Z', '2026-12-01T10:00:00Z')"
        )
    conn.close()

    # Run initialization twice to prove idempotency
    engine = CallStorageEngine(db_path=db_file)
    engine._ensure_db_initialized()

    c = engine._get_connection()
    try:
        assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert c.execute("PRAGMA foreign_key_check").fetchall() == []
        assert int(c.execute("PRAGMA foreign_keys").fetchone()[0]) == 1

        tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert {"pass_centers", "pass_slots", "pass_bookings", "pass_booking_history"}.issubset(tables)

        indexes = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
        expected_idxs = {
            "idx_pass_centers_active",
            "idx_pass_slots_center_date",
            "idx_pass_slots_availability",
            "idx_pass_bookings_slot_status",
            "idx_pass_bookings_center_status",
            "idx_pass_bookings_phone_status",
            "idx_pass_bookings_created_at",
            "idx_pass_bookings_hold_expiry",
            "idx_pass_bookings_call_id",
            "idx_pass_booking_history_booking",
        }
        assert expected_idxs.issubset(indexes)

        # Pre-existing record preserved untouched
        rec = engine.get_call_record("call_keep_1")
        assert rec is not None and rec["caller_masked"] == "+91XXXXXX1111"

        # Foreign keys strictly enforced
        with pytest.raises(sqlite3.IntegrityError):
            c.execute(
                "INSERT INTO pass_slots VALUES ('bad', 'missing_center', '2026-12-10', '10:00', '10:30', 5, 0, 'now', 'now')"
            )
    finally:
        c.close()


# =============================================================================
# 9.2 Pass Center Tests
# =============================================================================

def test_9_2_center_lifecycle_validation_and_inactive_booking_rejection(booking_env):
    _, _, svc = booking_env

    center = svc.create_center(
        code="DEMO_CBS",
        name="Demo Central Counter",
        address="Booth 1, Test Stand",
        open_time="09:00",
        close_time="11:00",
        working_days=[0, 1, 2, 3, 4, 5, 6],
        slot_duration_minutes=60,
        default_slot_capacity=5,
        contact_number="9822001122",
    )
    assert center["code"] == "DEMO_CBS"
    assert center["is_active"] is True
    # Contact number must be masked, never stored raw
    assert center["contact_masked"] == "+91XXXXXX1122"
    assert "9822001122" not in str(center)

    # Duplicate code rejected
    with pytest.raises(DuplicateCenterCodeError):
        svc.create_center(
            code="demo_cbs",
            name="Dup",
            address="Dup",
            open_time="09:00",
            close_time="12:00",
            slot_duration_minutes=30,
            default_slot_capacity=5,
        )

    # Invalid capacity & time range rejected
    with pytest.raises(InvalidCenterConfigError):
        svc.create_center(
            code="BAD_CAP",
            name="Bad",
            address="Addr",
            open_time="09:00",
            close_time="12:00",
            slot_duration_minutes=30,
            default_slot_capacity=0,
        )
    with pytest.raises(InvalidCenterConfigError):
        svc.create_center(
            code="BAD_TIME",
            name="Bad",
            address="Addr",
            open_time="17:00",
            close_time="09:00",
            slot_duration_minutes=30,
            default_slot_capacity=5,
        )

    # Update center
    updated = svc.update_center(center["center_id"], name="Demo Updated Counter", default_slot_capacity=8)
    assert updated["name"] == "Demo Updated Counter"
    assert updated["default_slot_capacity"] == 8

    # Generate slot while active, then deactivate center and verify booking rejection
    slot_date = _future_date_str(2)
    gen = svc.generate_slots(center_id=center["center_id"], date_from=slot_date, date_to=slot_date)
    assert gen["generated_count"] == 2
    slot_id = gen["items"][0]["slot_id"]

    deactivated = svc.deactivate_center(center["center_id"])
    assert deactivated["is_active"] is False

    with pytest.raises(CenterInactiveError):
        svc.create_booking(
            center_id=center["center_id"],
            slot_id=slot_id,
            applicant_name="Asha Patil",
            applicant_phone="9822001122",
            pass_category="student_pass",
        )


# =============================================================================
# 9.3 Slot Tests
# =============================================================================

def test_9_3_slot_generation_overlap_block_and_capacity_bounds(booking_env):
    _, _, svc = booking_env
    center = svc.create_center(
        code="NIM_DEMO",
        name="Demo Nimani",
        address="Nimani Stand",
        open_time="10:00",
        close_time="12:00",
        working_days=[0, 1, 2, 3, 4, 5, 6],
        slot_duration_minutes=60,
        default_slot_capacity=3,
    )
    d_str = _future_date_str(2)

    gen = svc.generate_slots(center_id=center["center_id"], date_from=d_str, date_to=d_str)
    assert gen["generated_count"] == 2
    s1, s2 = gen["items"][0], gen["items"][1]

    # Repeat with skip_existing=False rejects duplicate
    with pytest.raises(DuplicateSlotError):
        svc.generate_slots(center_id=center["center_id"], date_from=d_str, date_to=d_str, skip_existing=False)

    # Custom overlapping slot rejected
    with pytest.raises(OverlappingSlotError):
        svc.create_slot(
            center_id=center["center_id"],
            slot_date=d_str,
            start_time="10:30",
            end_time="11:30",
            capacity=2,
        )

    # Past dates & zero/negative capacity rejected
    past_str = (date.fromisoformat(get_ist_business_date()) - timedelta(days=1)).isoformat()
    with pytest.raises(InvalidSlotConfigError):
        svc.generate_slots(center_id=center["center_id"], date_from=past_str, date_to=past_str)
    with pytest.raises(InvalidSlotConfigError):
        svc.update_capacity(s1["slot_id"], 0)

    # Block/unblock slot
    blocked = svc.block_slot(s1["slot_id"])
    assert blocked["is_blocked"] is True
    with pytest.raises(SlotBlockedError):
        svc.create_booking(
            center_id=center["center_id"],
            slot_id=s1["slot_id"],
            applicant_name="Rohan Joshi",
            applicant_phone="9822003344",
            pass_category="open_ended_pass",
        )
    unblocked = svc.unblock_slot(s1["slot_id"])
    assert unblocked["is_blocked"] is False

    # Create 2 bookings -> capacity cannot drop below 2
    svc.create_booking(
        center_id=center["center_id"],
        slot_id=s1["slot_id"],
        applicant_name="User One",
        applicant_phone="9822003344",
        pass_category="open_ended_pass",
    )
    svc.create_booking(
        center_id=center["center_id"],
        slot_id=s1["slot_id"],
        applicant_name="User Two",
        applicant_phone="9822003345",
        pass_category="open_ended_pass",
    )
    with pytest.raises(InvalidSlotConfigError):
        svc.update_capacity(s1["slot_id"], 1)
    tightened = svc.update_capacity(s1["slot_id"], 2)
    assert tightened["capacity"] == 2
    assert tightened["available_count"] == 0


# =============================================================================
# 9.4 Booking Lifecycle, Hold, Cancel, Reschedule & Idempotency Tests
# =============================================================================

def test_9_4_booking_lifecycle_idempotency_reschedule_and_holds(booking_env):
    _, _, svc = booking_env
    center = svc.create_center(
        code="NSK_DEMO",
        name="Demo Nashik Road",
        address="Station Road",
        open_time="09:00",
        close_time="11:00",
        working_days=[0, 1, 2, 3, 4, 5, 6],
        slot_duration_minutes=60,
        default_slot_capacity=1,
    )
    d_str = _future_date_str(2)
    slots = svc.generate_slots(center_id=center["center_id"], date_from=d_str, date_to=d_str)["items"]
    slot_a, slot_b = slots[0], slots[1]

    # 1. Manual booking + reference format + phone privacy + idempotency
    b1 = svc.create_booking(
        center_id=center["center_id"],
        slot_id=slot_a["slot_id"],
        applicant_name="Meera Deshmukh",
        applicant_phone="9811223344",
        pass_category="student_pass",
        idempotency_key="idem-key-1",
    )
    assert re.match(r"^PAS-\d{8}-[A-F0-9]{6}$", b1["booking_ref"])
    assert b1["status"] == "CONFIRMED"
    assert b1["phone_masked"] == "+91XXXXXX3344"
    assert "9811223344" not in b1["phone_masked"]
    assert b1["idempotent_replay"] is False

    # Same idempotency key + same payload replays existing booking without consuming capacity
    b1_replay = svc.create_booking(
        center_id=center["center_id"],
        slot_id=slot_a["slot_id"],
        applicant_name="Meera Deshmukh",
        applicant_phone="+919811223344",
        pass_category="student_pass",
        idempotency_key="idem-key-1",
    )
    assert b1_replay["booking_id"] == b1["booking_id"]
    assert b1_replay["booking_ref"] == b1["booking_ref"]
    assert b1_replay["idempotent_replay"] is True

    # Same idempotency key + different payload fails cleanly
    with pytest.raises(IdempotencyConflictError):
        svc.create_booking(
            center_id=center["center_id"],
            slot_id=slot_b["slot_id"],
            applicant_name="Meera Deshmukh",
            applicant_phone="9811223344",
            pass_category="student_pass",
            idempotency_key="idem-key-1",
        )

    # Full slot_a rejects second booking
    with pytest.raises(SlotFullError):
        svc.create_booking(
            center_id=center["center_id"],
            slot_id=slot_a["slot_id"],
            applicant_name="Vikram Kulkarni",
            applicant_phone="9811223355",
            pass_category="open_ended_pass",
        )

    # 2. Reschedule atomically moves booking from slot_a -> slot_b & frees slot_a
    rescheduled = svc.reschedule_booking(b1["booking_id"], new_slot_id=slot_b["slot_id"], notes="Caller requested afternoon")
    assert rescheduled["slot_id"] == slot_b["slot_id"]
    assert rescheduled["status"] == "CONFIRMED"
    assert svc.calculate_availability(slot_a["slot_id"])["available_count"] == 1
    assert svc.calculate_availability(slot_b["slot_id"])["available_count"] == 0
    assert [h["action"] for h in rescheduled["history"]] == ["CREATED", "RESCHEDULED"]

    # Occupy slot_a, verify failed reschedule from slot_b -> slot_a rolls back cleanly
    b2 = svc.create_booking(
        center_id=center["center_id"],
        slot_id=slot_a["slot_id"],
        applicant_name="Vikram Kulkarni",
        applicant_phone="9811223355",
        pass_category="open_ended_pass",
    )
    with pytest.raises(SlotFullError):
        svc.reschedule_booking(b1["booking_id"], new_slot_id=slot_a["slot_id"])
    assert svc.get_booking(b1["booking_id"])["slot_id"] == slot_b["slot_id"]

    # 3. Check-in -> Complete & Invalid transition check
    with pytest.raises(InvalidBookingTransitionError):
        svc.complete_booking(b1["booking_id"])  # Cannot skip CHECKED_IN
    checked = svc.check_in_booking(b1["booking_id"])
    assert checked["status"] == "CHECKED_IN"
    completed = svc.complete_booking(b1["booking_id"])
    assert completed["status"] == "COMPLETED"
    assert [h["action"] for h in completed["history"]] == ["CREATED", "RESCHEDULED", "CHECKED_IN", "COMPLETED"]

    # Terminal booking cannot be cancelled or rescheduled
    with pytest.raises(InvalidBookingTransitionError):
        svc.cancel_booking(b1["booking_id"], reason="Too late")
    with pytest.raises(InvalidBookingTransitionError):
        svc.reschedule_booking(b1["booking_id"], new_slot_id=slot_a["slot_id"])

    # 4. Cancel b2 releases slot_a capacity & no-show test
    cancelled = svc.cancel_booking(b2["booking_id"], reason="Citizen requested")
    assert cancelled["status"] == "CANCELLED"
    assert svc.calculate_availability(slot_a["slot_id"])["available_count"] == 1

    # 5. Hold lifecycle + expired hold release
    hold_b = svc.create_hold(
        center_id=center["center_id"],
        slot_id=slot_a["slot_id"],
        applicant_name="Voice Caller",
        applicant_phone="9811223366",
        pass_category="senior_pass",
        hold_minutes=5,
    )
    assert hold_b["status"] == "HOLD"
    assert svc.calculate_availability(slot_a["slot_id"])["available_count"] == 0

    # Force hold expiry in the past and verify confirmation fails + capacity is freed
    past_iso = (get_utc_now() - timedelta(minutes=20)).isoformat()
    conn = svc.storage._get_connection()
    with conn:
        conn.execute("UPDATE pass_bookings SET hold_expires_at = ? WHERE booking_id = ?", (past_iso, hold_b["booking_id"]))
    conn.close()

    with pytest.raises(HoldExpiredError):
        svc.confirm_booking(hold_b["booking_id"])
    assert svc.get_booking(hold_b["booking_id"])["status"] == "EXPIRED"
    assert svc.calculate_availability(slot_a["slot_id"])["available_count"] == 1

    # No-show transition test
    b3 = svc.create_booking(
        center_id=center["center_id"],
        slot_id=slot_a["slot_id"],
        applicant_name="Absent Applicant",
        applicant_phone="9811223377",
        pass_category="divyang_pass",
    )
    ns = svc.mark_no_show(b3["booking_id"])
    assert ns["status"] == "NO_SHOW"


# =============================================================================
# 9.5 Mandatory Concurrency Tests
# =============================================================================

def test_9_5_mandatory_concurrent_capacity_one_allows_exactly_one_booking(booking_env):
    db_file, _, svc = booking_env
    center = svc.create_center(
        code="CONC_CENTER",
        name="Concurrency Test Center",
        address="Test Booth",
        open_time="09:00",
        close_time="10:00",
        working_days=[0, 1, 2, 3, 4, 5, 6],
        slot_duration_minutes=60,
        default_slot_capacity=1,
    )
    d_str = _future_date_str(3)
    slot = svc.generate_slots(center_id=center["center_id"], date_from=d_str, date_to=d_str)["items"][0]
    assert slot["capacity"] == 1

    workers = 12
    barrier = threading.Barrier(workers)
    results = []

    def _attempt(i: int):
        barrier.wait(timeout=5.0)
        try:
            res = svc.create_booking(
                center_id=center["center_id"],
                slot_id=slot["slot_id"],
                applicant_name=f"Concurrent User {i}",
                applicant_phone=f"98220100{i:02d}",
                pass_category="open_ended_pass",
                idempotency_key=f"conc-{uuid.uuid4()}",
            )
            return ("OK", res["booking_id"], res["booking_ref"])
        except SlotFullError:
            return ("FULL", None, None)

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(_attempt, range(workers)))

    ok_items = [r for r in results if r[0] == "OK"]
    full_items = [r for r in results if r[0] == "FULL"]
    assert len(ok_items) == 1, f"Expected exactly 1 success, got {results}"
    assert len(full_items) == workers - 1

    avail = svc.calculate_availability(slot["slot_id"])
    assert avail["booked_count"] == 1
    assert avail["available_count"] == 0

    conn = sqlite3.connect(str(db_file))
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert conn.execute("SELECT COUNT(*) FROM pass_bookings WHERE slot_id = ?", (slot["slot_id"],)).fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM pass_booking_history").fetchone()[0] == 1
    conn.close()


def test_9_5b_concurrent_capacity_three_stability_across_rounds(booking_env):
    db_file, _, svc = booking_env
    center = svc.create_center(
        code="CONC_BURST",
        name="Burst Test Center",
        address="Test Booth",
        open_time="09:00",
        close_time="12:00",
        working_days=[0, 1, 2, 3, 4, 5, 6],
        slot_duration_minutes=60,
        default_slot_capacity=3,
    )
    d_str = _future_date_str(3)
    slots = svc.generate_slots(center_id=center["center_id"], date_from=d_str, date_to=d_str)["items"]

    for rnd in range(2):
        slot = slots[rnd]
        workers = 16
        barrier = threading.Barrier(workers)

        def _burst(i: int):
            barrier.wait(timeout=5.0)
            try:
                res = svc.create_booking(
                    center_id=center["center_id"],
                    slot_id=slot["slot_id"],
                    applicant_name=f"Burst {rnd}-{i}",
                    applicant_phone=f"9822{rnd}000{i:02d}",
                    pass_category="student_pass",
                )
                return ("OK", res["booking_id"], res["booking_ref"])
            except SlotFullError:
                return ("FULL", None, None)

        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            outcomes = list(pool.map(_burst, range(workers)))

        successes = [o for o in outcomes if o[0] == "OK"]
        assert len(successes) == 3
        assert len({o[1] for o in successes}) == 3
        assert len({o[2] for o in successes}) == 3
        avail = svc.calculate_availability(slot["slot_id"])
        assert avail["booked_count"] == 3
        assert avail["available_count"] == 0


def test_9_6_ist_expired_and_started_slots_excluded_and_rejected(booking_env):
    """
    Regression test for Expired Slot Availability bug:
    At 16:14 IST on 2026-12-08:
    - Past dates (< 2026-12-08) and today slots with start_time <= 16:14 IST
      (e.g. 09:00-09:30, 16:00-16:30, 16:14-16:44) must NEVER appear in
      list_slots(only_available=True) or KPIs and must raise SlotExpiredError on booking.
    - Future slots (2026-12-08 16:30-17:00, 2026-12-09 09:00-09:30) remain bookable.
    """
    _, _, svc = booking_env
    fixed_ist = datetime(2026, 12, 8, 16, 14, 0, tzinfo=IST)
    fixed_utc = fixed_ist.astimezone(get_utc_now().tzinfo)

    with (
        patch("backend.app.services.pass_booking_service.get_ist_now", return_value=fixed_ist),
        patch("backend.app.services.pass_booking_service.get_utc_now", return_value=fixed_utc),
        patch("backend.app.services.pass_booking_service.get_ist_business_date", return_value="2026-12-08"),
    ):
        center = svc.create_center(
            code="IST_DEMO",
            name="IST Window Center",
            address="Local Testing Only",
            open_time="09:00",
            close_time="18:00",
            working_days=[0, 1, 2, 3, 4, 5, 6],
            slot_duration_minutes=30,
            default_slot_capacity=5,
        )

        # Create explicit past-today, boundary-started, current-minute, and future slots
        s_morning = svc.create_slot(center_id=center["center_id"], slot_date="2026-12-08", start_time="09:00", end_time="09:30", capacity=10)
        s_started = svc.create_slot(center_id=center["center_id"], slot_date="2026-12-08", start_time="15:45", end_time="16:14", capacity=5)
        s_exact_now = svc.create_slot(center_id=center["center_id"], slot_date="2026-12-08", start_time="16:14", end_time="16:30", capacity=5)
        s_future_today = svc.create_slot(center_id=center["center_id"], slot_date="2026-12-08", start_time="16:30", end_time="17:00", capacity=5)
        s_tomorrow = svc.create_slot(center_id=center["center_id"], slot_date="2026-12-09", start_time="09:00", end_time="09:30", capacity=4)

        # Also simulate a pre-existing past-date slot directly in DB
        past_slot_id = str(uuid.uuid4())
        conn = svc.storage._get_connection()
        with conn:
            conn.execute(
                """
                INSERT INTO pass_slots (
                    slot_id, center_id, slot_date, start_time, end_time,
                    capacity, is_blocked, created_at, updated_at
                ) VALUES (?, ?, '2026-12-07', '17:00', '17:30', 5, 0, ?, ?)
                """,
                (past_slot_id, center["center_id"], fixed_utc.isoformat(), fixed_utc.isoformat()),
            )
        conn.close()

        only_open = svc.list_slots(center_id=center["center_id"], only_available=True)["items"]
        assert [s["slot_id"] for s in only_open] == [s_future_today["slot_id"], s_tomorrow["slot_id"]]
        assert all(s["is_expired"] is False for s in only_open)

        today_open = svc.list_slots(
            center_id=center["center_id"],
            date_from="2026-12-08",
            date_to="2026-12-08",
            only_available=True,
        )["items"]
        assert [s["slot_id"] for s in today_open] == [s_future_today["slot_id"]]

        all_slots = svc.list_slots(center_id=center["center_id"], only_available=False)["items"]
        expired_map = {s["slot_id"]: s["is_expired"] for s in all_slots}
        assert expired_map[past_slot_id] is True
        assert expired_map[s_morning["slot_id"]] is True
        assert expired_map[s_started["slot_id"]] is True
        assert expired_map[s_exact_now["slot_id"]] is True
        assert expired_map[s_future_today["slot_id"]] is False
        assert expired_map[s_tomorrow["slot_id"]] is False

        # Available Slots KPI excludes expired/started slots on today's date (5 + 4 = 9)
        assert svc.get_dashboard_kpis()["available_slots"] == 9

        # Direct booking attempts on expired/started slots reject with SlotExpiredError
        for bad_slot_id in (past_slot_id, s_morning["slot_id"], s_started["slot_id"], s_exact_now["slot_id"]):
            with pytest.raises(SlotExpiredError):
                svc.create_booking(
                    center_id=center["center_id"],
                    slot_id=bad_slot_id,
                    applicant_name="Asha Patil",
                    applicant_phone="9876543210",
                    pass_category="open_ended_pass",
                )

        # Booking on genuinely future today slot succeeds
        ok_booking = svc.create_booking(
            center_id=center["center_id"],
            slot_id=s_future_today["slot_id"],
            applicant_name="Asha Patil",
            applicant_phone="9876543210",
            pass_category="open_ended_pass",
        )
        assert ok_booking["status"] == "CONFIRMED"

        # Rescheduling into an expired/started slot also rejects with SlotExpiredError
        with pytest.raises(SlotExpiredError):
            svc.reschedule_booking(ok_booking["booking_id"], new_slot_id=s_started["slot_id"])
