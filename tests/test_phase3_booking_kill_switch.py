"""
Phase 3 Automated Tests — Global Bus Pass Booking Kill Switch (`PASS_BOOKING_ENABLED`).

Verifies:
- Missing PASS_BOOKING_ENABLED defaults strictly to False.
- Explicit false disables new bookings, holds, confirm, reschedule, voice booking, & alt-slot acceptance.
- Explicit true enables booking creation when validations pass.
- Admin read/history/centers/slots and operational transitions (cancel, check-in, complete, no-show) remain allowed.
"""
from __future__ import annotations

import os
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from backend.app.core.config import ROOT_DIR, settings
from backend.app.database.call_storage import CallStorageEngine
from backend.app.main import app
from backend.app.services.conversation_context import BookingDraftState, ContextEngine, SessionTransitContext
from backend.app.services.pass_booking_service import (
    BusPassBookingService,
    PassBookingDisabledError,
    is_pass_booking_enabled,
)
from backend.app.services.timezone_utils import IST, get_utc_now
from backend.app.services.voice_bookings import maybe_commit_voice_booking, process_booking_turn


def _future_ist_date(days_ahead: int = 2) -> str:
    return (datetime.now(IST).date() + timedelta(days=days_ahead)).isoformat()


def _seed_center_and_two_slots(svc: BusPassBookingService):
    d_str = _future_ist_date(2)
    center = svc.create_center(
        code="KSW_CBS",
        name="Kill Switch Test Center",
        address="CBS Road",
        open_time="09:00",
        close_time="11:00",
        working_days=[0, 1, 2, 3, 4, 5, 6],
        slot_duration_minutes=60,
        default_slot_capacity=5,
    )
    gen = svc.generate_slots(
        center_id=center["center_id"],
        date_from=d_str,
        date_to=d_str,
        respect_working_days=False,
    )
    return center, gen["items"], d_str


def test_missing_env_defaults_to_disabled_and_explicit_toggles(monkeypatch):
    # Clean subprocess with PASS_BOOKING_ENABLED unset must evaluate to False
    env = os.environ.copy()
    env["CITYLINC_SKIP_DOTENV"] = "true"
    env.pop("PASS_BOOKING_ENABLED", None)
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "from backend.app.core.config import settings; "
            "from backend.app.services.pass_booking_service import is_pass_booking_enabled; "
            "print(settings.PASS_BOOKING_ENABLED, is_pass_booking_enabled())",
        ],
        cwd=str(ROOT_DIR),
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip().endswith("False False")

    # Explicit env toggles without settings override
    monkeypatch.delitem(settings.__dict__, "PASS_BOOKING_ENABLED", raising=False)
    monkeypatch.setenv("PASS_BOOKING_ENABLED", "false")
    assert is_pass_booking_enabled() is False

    monkeypatch.setenv("PASS_BOOKING_ENABLED", "true")
    assert is_pass_booking_enabled() is True


def test_service_blocks_new_bookings_holds_confirms_reschedules_when_disabled_and_allows_ops(
    tmp_path: Path, monkeypatch
):
    storage = CallStorageEngine(db_path=tmp_path / "kill_switch.db")
    svc = BusPassBookingService(storage=storage)
    center, slots, _ = _seed_center_and_two_slots(svc)
    slot1, slot2 = slots[0], slots[1]

    # Seed pre-existing bookings while explicitly enabled
    monkeypatch.setattr(settings, "PASS_BOOKING_ENABLED", True)
    confirmed_b1 = svc.create_booking(
        center_id=center["center_id"],
        slot_id=slot1["slot_id"],
        applicant_name="Asha Patil",
        applicant_phone="9822011111",
        pass_category="student_pass",
    )
    confirmed_b2 = svc.create_booking(
        center_id=center["center_id"],
        slot_id=slot1["slot_id"],
        applicant_name="Ravi Jadhav",
        applicant_phone="9822022222",
        pass_category="open_ended_pass",
    )
    held_b3 = svc.create_hold(
        center_id=center["center_id"],
        slot_id=slot1["slot_id"],
        applicant_name="Meera Deshmukh",
        applicant_phone="9822033333",
        pass_category="fixed_route_pass",
    )

    # Flip kill switch OFF
    monkeypatch.setattr(settings, "PASS_BOOKING_ENABLED", False)
    assert svc.is_booking_enabled() is False

    with pytest.raises(PassBookingDisabledError):
        svc.create_booking(
            center_id=center["center_id"],
            slot_id=slot1["slot_id"],
            applicant_name="Blocked Citizen",
            applicant_phone="9822044444",
            pass_category="student_pass",
        )
    with pytest.raises(PassBookingDisabledError):
        svc.create_hold(
            center_id=center["center_id"],
            slot_id=slot1["slot_id"],
            applicant_name="Blocked Hold",
            applicant_phone="9822044444",
            pass_category="student_pass",
        )
    with pytest.raises(PassBookingDisabledError):
        svc.confirm_booking(held_b3["booking_id"])
    with pytest.raises(PassBookingDisabledError):
        svc.reschedule_booking(confirmed_b1["booking_id"], new_slot_id=slot2["slot_id"])

    # Existing reads, history, centers, slots, cancel, check-in, complete remain allowed
    listed = svc.list_bookings()
    assert listed["booking_enabled"] is False
    assert listed["total"] == 3
    assert svc.get_booking(confirmed_b1["booking_id"])["booking_ref"] == confirmed_b1["booking_ref"]
    assert len(svc.get_booking_history(confirmed_b1["booking_id"])) >= 1
    assert len(svc.list_centers()) == 1
    assert len(svc.list_slots(center_id=center["center_id"])["items"]) == 2

    checked_in = svc.check_in_booking(confirmed_b1["booking_id"])
    assert checked_in["status"] == "CHECKED_IN"
    completed = svc.complete_booking(confirmed_b1["booking_id"])
    assert completed["status"] == "COMPLETED"
    cancelled = svc.cancel_booking(confirmed_b2["booking_id"], reason="Citizen requested cancel")
    assert cancelled["status"] == "CANCELLED"


def test_admin_api_enforces_kill_switch_on_create_and_reschedule_while_preserving_reads_and_cancel(
    isolated_test_db, monkeypatch
):
    client = TestClient(app)
    login = client.post(
        "/api/admin/auth/login",
        json={
            "username": settings.ADMIN_BOOTSTRAP_USERNAME,
            "password": settings.get_effective_bootstrap_password(),
        },
    )
    assert login.status_code == 200
    headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    d_str = _future_ist_date(2)
    c_resp = client.post(
        "/api/admin/pass-centers",
        headers=headers,
        json={
            "code": "API_KSW",
            "name": "API Kill Switch Center",
            "address": "CBS",
            "open_time": "09:00",
            "close_time": "11:00",
            "working_days": [0, 1, 2, 3, 4, 5, 6],
            "slot_duration_minutes": 60,
            "default_slot_capacity": 4,
        },
    )
    assert c_resp.status_code == 201
    center_id = c_resp.json()["center"]["center_id"]
    slots = client.post(
        "/api/admin/pass-slots/generate",
        headers=headers,
        json={"center_id": center_id, "date_from": d_str, "date_to": d_str, "respect_working_days": False},
    ).json()["items"]

    # Create 1 booking while enabled, then disable
    monkeypatch.setattr(settings, "PASS_BOOKING_ENABLED", True)
    b_ok = client.post(
        "/api/admin/bookings",
        headers=headers,
        json={
            "center_id": center_id,
            "slot_id": slots[0]["slot_id"],
            "applicant_name": "Kiran More",
            "applicant_phone": "9822055555",
            "pass_category": "student_pass",
        },
    )
    assert b_ok.status_code == 201
    booking_id = b_ok.json()["booking"]["booking_id"]

    monkeypatch.setattr(settings, "PASS_BOOKING_ENABLED", False)

    # Direct POST /bookings blocked with 503 PASS_BOOKING_DISABLED
    r_create = client.post(
        "/api/admin/bookings",
        headers=headers,
        json={
            "center_id": center_id,
            "slot_id": slots[0]["slot_id"],
            "applicant_name": "Blocked User",
            "applicant_phone": "9822066666",
            "pass_category": "student_pass",
        },
    )
    assert r_create.status_code == 503
    assert r_create.json()["code"] == "PASS_BOOKING_DISABLED"

    # Direct POST /reschedule blocked with 503 PASS_BOOKING_DISABLED
    r_resched = client.post(
        f"/api/admin/bookings/{booking_id}/reschedule",
        headers=headers,
        json={"new_slot_id": slots[1]["slot_id"]},
    )
    assert r_resched.status_code == 503
    assert r_resched.json()["code"] == "PASS_BOOKING_DISABLED"

    # Reads and cancel remain operational
    r_list = client.get("/api/admin/bookings", headers=headers)
    assert r_list.status_code == 200
    assert r_list.json()["booking_enabled"] is False
    assert r_list.json()["total"] == 1

    assert client.get(f"/api/admin/bookings/{booking_id}/history", headers=headers).status_code == 200
    r_cancel = client.post(f"/api/admin/bookings/{booking_id}/cancel", headers=headers, json={"reason": "Test cancel"})
    assert r_cancel.status_code == 200
    assert r_cancel.json()["booking"]["status"] == "CANCELLED"


def test_voice_booking_and_alternative_slot_cannot_bypass_kill_switch(tmp_path: Path, monkeypatch):
    storage = CallStorageEngine(db_path=tmp_path / "voice_ksw.db")
    svc = BusPassBookingService(storage=storage)
    ce = ContextEngine()
    ce.booking_service = svc

    fixed_ist = datetime(2026, 12, 8, 10, 0, 0, tzinfo=IST)
    fixed_utc = fixed_ist.astimezone(get_utc_now().tzinfo)

    with (
        patch("backend.app.services.pass_booking_service.get_ist_now", return_value=fixed_ist),
        patch("backend.app.services.pass_booking_service.get_utc_now", return_value=fixed_utc),
        patch("backend.app.services.pass_booking_service.get_ist_business_date", return_value="2026-12-08"),
    ):
        center = svc.create_center(
            code="VOICE_CBS",
            name="Voice Center",
            address="CBS",
            open_time="11:00",
            close_time="13:00",
            working_days=[0, 1, 2, 3, 4, 5, 6],
            slot_duration_minutes=60,
            default_slot_capacity=5,
        )
        slots = svc.generate_slots(
            center_id=center["center_id"],
            date_from="2026-12-09",
            date_to="2026-12-09",
            respect_working_days=False,
        )["items"]

        monkeypatch.setattr(settings, "PASS_BOOKING_ENABLED", False)

        # 1. Initiating booking by voice is blocked cleanly
        ctx = SessionTransitContext(session_id="ksw_voice_1", language="en-IN")
        res_start = process_booking_turn(ctx=ctx, user_text="I want to book a bus pass appointment", lang="en-IN", booking_service=svc, now_ist=fixed_ist)
        assert res_start["intent"] == "pass_booking_disabled"
        assert ctx.booking_draft is None

        # 2. Alternative-slot acceptance mid-draft is blocked
        ctx_alt = SessionTransitContext(
            session_id="ksw_voice_2",
            language="en-IN",
            booking_draft=BookingDraftState(
                state="CONFIRM_ALTERNATIVE",
                center_id=center["center_id"],
                slot_date="2026-12-09",
                alternative_offer={
                    "center_id": center["center_id"],
                    "center_code": center["code"],
                    "center_name": center["name"],
                    "slot_date": "2026-12-09",
                    "slot": slots[0],
                    "offered_slots": slots,
                },
            ),
        )
        res_alt = process_booking_turn(ctx=ctx_alt, user_text="Yes", lang="en-IN", booking_service=svc, now_ist=fixed_ist)
        assert res_alt["intent"] == "pass_booking_disabled"
        assert ctx_alt.booking_draft is None

        # 3. Direct post-turn commit hook with forged COMMIT_BOOKING draft is blocked
        ctx_commit = SessionTransitContext(
            session_id="ksw_voice_3",
            language="en-IN",
            booking_draft=BookingDraftState(
                state="COMMIT_BOOKING",
                pass_category="student_pass",
                center_id=center["center_id"],
                slot_id=slots[0]["slot_id"],
                applicant_name="Forged Draft",
                attempt_id="att_forged_1",
            ),
            metadata={"pending_booking_commit": True},
        )
        commit_res = maybe_commit_voice_booking(
            call_id="call_forged",
            ctx_session=ctx_commit,
            caller_phone="+919822077777",
            language="en-IN",
            channel="telephony_exotel",
            booking_service=svc,
        )
        assert commit_res is not None
        assert commit_res["committed"] is False
        assert commit_res["reason"] == "PASS_BOOKING_DISABLED"
        assert svc.list_bookings()["total"] == 0
