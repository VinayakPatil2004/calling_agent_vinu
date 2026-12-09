"""
Phase 2 Automated Test Suite — Voice-Based Bus Pass Appointment Booking Integration.

Deterministic tests (zero live Gemini/Sarvam/Exotel/WhatsApp/SMS network calls;
isolated per-test SQLite DB in tmp_path so Production DB is never touched):
- Multilingual intent detection (Marathi, Hindi, English) vs static pass FAQ safety
- Deterministic booking state machine & Redis/Pydantic JSON serialization
- Live Asia/Kolkata slot availability & Priority 1/2/3 alternative discovery with consent
- Pre-confirmation safety, single-flight idempotency, race recovery, hold expiry
- Full VoiceLink telephony WebSocket call tests (MR/HI/EN), zero raw phone logging,
  disconnect cleanup, non-stale subsequent calls, & Admin Console visibility + SSE event.
"""
from __future__ import annotations

import asyncio
import base64
import concurrent.futures
import json
import logging
import math
import struct
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from backend.app.core.admin_auth import ensure_bootstrap_admin
from backend.app.core.config import settings
from backend.app.database.call_storage import CallStorageEngine
from backend.app.main import app
from backend.app.orchestrator.conversation_manager import conversation_manager
from backend.app.services.call_restriction_service import CallCheckResult, CallConnectResult, call_restriction_service
from backend.app.services.conversation_context import ContextEngine, SessionTransitContext, context_engine
from backend.app.services.number_formatter import format_text_for_speech
from backend.app.services.pass_booking_service import BusPassBookingService, HoldExpiredError, pass_booking_service
from backend.app.services.timezone_utils import IST, get_ist_now, get_utc_now
from backend.app.services.voice_bookings import (
    apply_voice_booking_result,
    discover_slots_and_alternatives,
    is_booking_request,
    maybe_commit_voice_booking,
)


def _make_voice_pcm_chunk(amplitude: int = 5000, n_samples: int = 160) -> str:
    """Builds a base64 20ms 8kHz 16-bit LE PCM 500Hz tone frame exceeding VoiceLink VAD threshold after 8k->16k resampling."""
    samples = [int(amplitude * math.sin(2.0 * math.pi * 500.0 * i / 8000.0)) for i in range(n_samples)]
    pcm = struct.pack(f"<{n_samples}h", *samples)
    return base64.b64encode(pcm).decode("ascii")


def _make_silence_pcm_chunk(n_samples: int = 160) -> str:
    return base64.b64encode(b"\x00\x00" * n_samples).decode("ascii")


def _send_voicelink_utterance(ws, burst_frames: int = 30, silence_frames: int = 24):
    """Streams enough voiced + trailing silence frames to trigger VoiceLink speech detection."""
    voice_b64 = _make_voice_pcm_chunk()
    silence_b64 = _make_silence_pcm_chunk()
    for _ in range(burst_frames):
        ws.send_json({"event": "media", "media": {"payload": voice_b64}})
    for _ in range(silence_frames):
        ws.send_json({"event": "media", "media": {"payload": silence_b64}})


def _await_media_packet(ws) -> None:
    """Blocks deterministically via WebSocketTestSession until outbound turn playback finishes."""
    while True:
        msg = ws.receive_json()
        if msg.get("event") == "mark" and (msg.get("mark") or {}).get("name") == "playback_done":
            return
        if msg.get("event") == "stop":
            return


@pytest.fixture(autouse=True)
def _enable_booking_feature_for_voice_suite(monkeypatch):
    """Enable PASS_BOOKING_ENABLED inside Phase 2 voice functional suite; kill-switch tests live separately."""
    monkeypatch.setattr(settings, "PASS_BOOKING_ENABLED", True)


@pytest.fixture
def isolated_voice_booking_env(tmp_path: Path):
    """Isolated SQLite storage + booking service + ContextEngine (never touches prod or real local DB)."""
    db_file = tmp_path / "phase2_voice_booking.db"
    storage = CallStorageEngine(db_path=db_file)
    svc = BusPassBookingService(storage=storage)
    ce = ContextEngine()
    ce.booking_service = svc

    fixed_ist = datetime(2026, 12, 8, 10, 15, 0, tzinfo=IST)
    fixed_utc = fixed_ist.astimezone(get_utc_now().tzinfo)

    with (
        patch("backend.app.services.pass_booking_service.get_ist_now", return_value=fixed_ist),
        patch("backend.app.services.pass_booking_service.get_utc_now", return_value=fixed_utc),
        patch("backend.app.services.pass_booking_service.get_ist_business_date", return_value="2026-12-08"),
        patch("backend.app.services.voice_bookings.get_ist_now", return_value=fixed_ist),
    ):
        center_nr = svc.create_center(
            code="NASHIK-ROAD",
            name="Nashik Road Center",
            address="Nashik Road Bus Stand",
            open_time="09:00",
            close_time="12:00",
            working_days=[0, 1, 2, 3, 4, 5, 6],
            slot_duration_minutes=30,
            default_slot_capacity=2,
        )
        center_cbs = svc.create_center(
            code="CBS",
            name="CBS Pass Counter",
            address="Central Bus Stand Nashik",
            open_time="09:00",
            close_time="12:00",
            working_days=[0, 1, 2, 3, 4, 5, 6],
            slot_duration_minutes=60,
            default_slot_capacity=2,
        )
        # Morning expired slot on 2026-12-08 + open future slots on 2026-12-08 & 2026-12-09 & 2026-12-11
        svc.generate_slots(center_id=center_nr["center_id"], date_from="2026-12-08", date_to="2026-12-11")
        svc.generate_slots(center_id=center_cbs["center_id"], date_from="2026-12-08", date_to="2026-12-11")
        yield {
            "storage": storage,
            "svc": svc,
            "ce": ce,
            "center_nr": center_nr,
            "center_cbs": center_cbs,
            "fixed_ist": fixed_ist,
            "fixed_utc": fixed_utc,
        }


# =============================================================================
# 1. Intent & FAQ Conflict Prevention Tests
# =============================================================================

def test_intent_detection_multilingual_booking_vs_static_pass_faqs():
    # Marathi booking requests
    assert is_booking_request("मला बस पाससाठी अपॉइंटमेंट बुक करायची आहे.") is True
    assert is_booking_request("उद्याची वेळ मिळेल का?") is True
    assert is_booking_request("सकाळी दहा वाजता स्लॉट आहे का?") is True

    # Hindi booking requests
    assert is_booking_request("मुझे बस पास के लिए अपॉइंटमेंट बुक करनी है।") is True
    assert is_booking_request("कल कौन सा स्लॉट खाली है?") is True

    # English booking requests
    assert is_booking_request("I want to book a bus pass appointment.") is True
    assert is_booking_request("I need a student pass appointment.") is True
    assert is_booking_request("What slots are available tomorrow?") is True

    # Informational FAQs and non-booking queries MUST NOT enter booking flow
    assert is_booking_request("मासिक पासची फी किती?") is False
    assert is_booking_request("1 दिवसाचा पास कुठून काढू?") is False
    assert is_booking_request("विद्यार्थी पाससाठी कोणती कागदपत्रे लागतात?") is False
    assert is_booking_request("मला स्टुडंट पास काढायचा आहे.") is False
    assert is_booking_request("माझा बस पास हरवला आहे") is False
    assert is_booking_request("CBS ते नाशिक रोड पुढची बस केव्हा येईल?") is False

    # End-to-end verification in ContextEngine that pass FAQs remain FAQ replies
    ce = ContextEngine()
    t_faq = ce.process_turn("faq_check_1", "मासिक पासची फी किती?", language="mr-IN")
    assert t_faq["intent"] != "pass_booking"
    assert getattr(ce.get_context("faq_check_1"), "booking_draft", None) is None

    t_stu = ce.process_turn("faq_check_2", "मला स्टुडंट पास काढायचा आहे.", language="mr-IN")
    assert t_stu["intent"] != "pass_booking"
    assert "विद्यार्थी पास" in t_stu["response_text"] or "५०%" in t_stu["response_text"]


# =============================================================================
# 2. State Machine, Language Lock, Session Isolation, & Redis JSON Compatibility
# =============================================================================

def test_booking_state_machine_session_isolation_language_lock_and_serialization(isolated_voice_booking_env):
    env = isolated_voice_booking_env
    ce: ContextEngine = env["ce"]
    svc: BusPassBookingService = env["svc"]

    # Two concurrent sessions stay completely isolated & preserve locked language
    ce.process_turn("sess_mr", "मराठी", language="mr-IN")
    ce.process_turn("sess_hi", "हिंदी", language="hi-IN")

    r_mr1 = ce.process_turn("sess_mr", "मला बस पाससाठी अपॉइंटमेंट बुक करायची आहे.", language="mr-IN")
    assert r_mr1["handled_deterministically"] is True
    assert r_mr1["intent"] == "pass_booking"
    assert ce.get_context("sess_mr").booking_draft.state == "COLLECT_PASS_CATEGORY"

    r_hi1 = ce.process_turn("sess_hi", "मुझे बस पास के लिए अपॉइंटमेंट बुक करनी है।", language="hi-IN")
    assert ce.get_context("sess_hi").booking_draft.state == "COLLECT_PASS_CATEGORY"
    assert ce.get_context("sess_mr").booking_draft.attempt_id != ce.get_context("sess_hi").booking_draft.attempt_id

    # Language switch attempt mid-booking respects existing language lock
    r_switch = ce.process_turn("sess_mr", "Speak in English", language="mr-IN")
    assert r_switch["intent"] == "language_locked_notice"
    assert ce.get_context("sess_mr").language == "mr-IN"
    assert ce.get_context("sess_mr").booking_draft.state == "COLLECT_PASS_CATEGORY"

    # Multi-turn collection in Marathi
    r_mr2 = ce.process_turn("sess_mr", "विद्यार्थी पास", language="mr-IN")
    assert ce.get_context("sess_mr").booking_draft.pass_category == "student_pass"
    assert ce.get_context("sess_mr").booking_draft.state == "COLLECT_PASS_CENTER"
    assert "Nashik Road" in r_mr2["response_text"]

    # Pydantic/Redis JSON round-trip check on active booking draft
    raw_json = ce.get_context("sess_mr").model_dump_json()
    rehydrated = SessionTransitContext.model_validate_json(raw_json)
    assert rehydrated.booking_draft is not None
    assert rehydrated.booking_draft.pass_category == "student_pass"

    # Center -> Date -> Slot -> Name -> Review (ZERO DB bookings until explicit final confirmation)
    r_mr3 = ce.process_turn("sess_mr", "नाशिक रोड", language="mr-IN")
    assert ce.get_context("sess_mr").booking_draft.center_code == "NASHIK-ROAD"
    assert ce.get_context("sess_mr").booking_draft.state == "COLLECT_DATE"

    r_mr4 = ce.process_turn("sess_mr", "11 डिसेंबर", language="mr-IN")
    assert ce.get_context("sess_mr").booking_draft.slot_date == "2026-12-11"
    assert ce.get_context("sess_mr").booking_draft.state == "COLLECT_SLOT_SELECTION"
    assert "09:00" in r_mr4["response_text"]

    r_mr5 = ce.process_turn("sess_mr", "सकाळी 10 वाजता", language="mr-IN")
    assert ce.get_context("sess_mr").booking_draft.start_time == "10:00"
    assert ce.get_context("sess_mr").booking_draft.state == "COLLECT_APPLICANT_NAME"

    r_mr6 = ce.process_turn("sess_mr", "माझं नाव राजेश कुलकर्णी आहे", language="mr-IN")
    assert ce.get_context("sess_mr").booking_draft.applicant_name == "राजेश कुलकर्णी"
    assert ce.get_context("sess_mr").booking_draft.state == "AWAIT_FINAL_CONFIRMATION"
    assert "राजेश कुलकर्णी" in r_mr6["response_text"]

    # Verify zero DB writes occurred prior to explicit consent
    total_before, _ = svc.list_bookings() if isinstance(svc.list_bookings(), tuple) else (svc.list_bookings()["total"], None)
    assert total_before == 0

    # Ambiguous answer must NOT commit booking
    r_ambig = ce.process_turn("sess_mr", "थांबा जरा", language="mr-IN")
    assert ce.get_context("sess_mr").booking_draft.state == "AWAIT_FINAL_CONFIRMATION"
    assert svc.list_bookings()["total"] == 0

    # Explicit rejection clears draft and never writes booking
    r_cancel = ce.process_turn("sess_hi", "रद्द करो", language="hi-IN")
    assert ce.get_context("sess_hi").booking_draft is None
    assert r_cancel["intent"] == "pass_booking_cancelled"

    # Explicit affirmative enters COMMIT_BOOKING with pending_booking_commit flag
    r_confirm = ce.process_turn("sess_mr", "हो, बुक करा", language="mr-IN")
    assert r_confirm["intent"] == "pass_booking_commit"
    assert ce.get_context("sess_mr").booking_draft.state == "COMMIT_BOOKING"
    assert ce.get_context("sess_mr").metadata.get("pending_booking_commit") is True


# =============================================================================
# 3. Availability, Expired/Blocked/Full Filtering, & 3-Priority Alternatives
# =============================================================================

def test_availability_expired_blocked_full_and_priority_alternatives(isolated_voice_booking_env):
    env = isolated_voice_booking_env
    svc: BusPassBookingService = env["svc"]
    ce: ContextEngine = env["ce"]
    center_nr = env["center_nr"]
    center_cbs = env["center_cbs"]
    fixed_ist = env["fixed_ist"]

    # Check 2026-12-08 at 10:15 IST: 09:00, 09:30, 10:00 are expired and NEVER returned
    avail_today = discover_slots_and_alternatives(
        svc,
        center=center_nr,
        requested_date="2026-12-08",
        requested_time=None,
        all_active_centers=[center_nr, center_cbs],
        now_ist=fixed_ist,
    )
    assert avail_today["status"] == "slots_available"
    assert all(s["start_time"] > "10:15" for s in avail_today["slots"])

    # Fill 10:30 & 11:00 & 11:30 on 2026-12-08 at NR to test Priority 1 -> Priority 2 -> Priority 3
    nr_slots_08 = svc.list_slots(center_id=center_nr["center_id"], date_from="2026-12-08", date_to="2026-12-08")["items"]
    slot_1030 = next(s for s in nr_slots_08 if s["start_time"] == "10:30")
    slot_1100 = next(s for s in nr_slots_08 if s["start_time"] == "11:00")
    slot_1130 = next(s for s in nr_slots_08 if s["start_time"] == "11:30")

    # Fill 10:30 to capacity=2; Priority 1 should suggest 11:00 same day
    for p_idx in range(2):
        svc.create_booking(
            center_id=center_nr["center_id"],
            slot_id=slot_1030["slot_id"],
            applicant_name=f"Citizen {p_idx}",
            applicant_phone=f"98220000{p_idx}0",
            pass_category="open_ended_pass",
        )
    p1 = discover_slots_and_alternatives(
        svc,
        center=center_nr,
        requested_date="2026-12-08",
        requested_time="10:30",
        all_active_centers=[center_nr, center_cbs],
        now_ist=fixed_ist,
    )
    assert p1["status"] == "alternative"
    assert p1["offer"]["kind"] == "same_day_other_slot"
    assert p1["offer"]["slot"]["start_time"] == "11:00"

    # Block 11:00 & 11:30 -> entire day full at NR; Priority 2 finds next open date at NR (2026-12-09)
    svc.block_slot(slot_1100["slot_id"])
    svc.block_slot(slot_1130["slot_id"])
    p2 = discover_slots_and_alternatives(
        svc,
        center=center_nr,
        requested_date="2026-12-08",
        requested_time="10:30",
        all_active_centers=[center_nr, center_cbs],
        now_ist=fixed_ist,
    )
    assert p2["status"] == "alternative"
    assert p2["offer"]["kind"] == "same_center_next_date"
    assert p2["offer"]["center_id"] == center_nr["center_id"]
    assert p2["offer"]["slot_date"] == "2026-12-09"

    # Block remaining NR slots across horizon -> Priority 3 finds active CBS center
    for s in svc.list_slots(center_id=center_nr["center_id"], date_from="2026-12-09", date_to="2026-12-11")["items"]:
        svc.block_slot(s["slot_id"])
    p3 = discover_slots_and_alternatives(
        svc,
        center=center_nr,
        requested_date="2026-12-08",
        requested_time=None,
        all_active_centers=[center_nr, center_cbs],
        now_ist=fixed_ist,
    )
    assert p3["status"] == "alternative"
    assert p3["offer"]["kind"] == "other_center_slot"
    assert p3["offer"]["center_id"] == center_cbs["center_id"]

    # Rejecting alternative in conversation MUST NOT force date/center switch
    ce.process_turn("alt_sess", "मला विद्यार्थी पाससाठी नाशिक रोड येथे आज अपॉइंटमेंट बुक करायची आहे", language="mr-IN")
    assert ce.get_context("alt_sess").booking_draft.state == "CONFIRM_ALTERNATIVE"
    assert ce.get_context("alt_sess").booking_draft.center_id == center_nr["center_id"]
    ce.process_turn("alt_sess", "नाही", language="mr-IN")
    assert ce.get_context("alt_sess").booking_draft.slot_date is None
    assert ce.get_context("alt_sess").booking_draft.state == "COLLECT_DATE"

    # Block all CBS slots -> honest unavailability message (never fake waitlist)
    for s in svc.list_slots(center_id=center_cbs["center_id"], date_from="2026-12-08", date_to="2026-12-11")["items"]:
        svc.block_slot(s["slot_id"])
    ce.process_turn("no_avail_sess", "मला विद्यार्थी पाससाठी नाशिक रोड येथे उद्या अपॉइंटमेंट बुक करायची आहे", language="mr-IN")
    last_no_avail = ce.get_context("no_avail_sess").last_response_text
    assert "उपलब्ध" in last_no_avail
    assert "waitlist" not in last_no_avail.lower()
    assert svc.list_bookings()["total"] == 2  # only the 2 initial setup bookings


# =============================================================================
# 4. Booking Commit Safety, Race Recovery, Concurrency, & Anonymous Channel Guard
# =============================================================================

def test_commit_idempotency_concurrent_safety_race_recovery_and_anonymous_block(isolated_voice_booking_env):
    env = isolated_voice_booking_env
    svc: BusPassBookingService = env["svc"]
    ce: ContextEngine = env["ce"]
    center_nr = env["center_nr"]

    # Swap global singleton temporarily so maybe_commit_voice_booking uses isolated ce/svc cleanly
    with patch("backend.app.services.conversation_context.context_engine", ce):
        # A. Anonymous WebSocket/WebRTC session MUST NOT bypass phone identity policy
        ce.process_turn("anon_ws", "I want to book a student pass appointment at Nashik Road on 11 December at 10:00", language="en-IN")
        ce.process_turn("anon_ws", "My name is Amit Kulkarni", language="en-IN")
        ce.process_turn("anon_ws", "Yes, confirm", language="en-IN")
        anon_res = maybe_commit_voice_booking(
            call_id="anon_ws",
            ctx_session=ce.get_context("anon_ws"),
            caller_phone=None,
            language="en-IN",
            channel="web_voice",
            booking_service=svc,
        )
        assert anon_res == {"committed": False, "reason": "phone_identity_required"}
        assert svc.list_bookings()["total"] == 0

        # B. Race recovery: slot fills up between selection and confirmation
        ce.process_turn("race_call", "मराठी", language="mr-IN")
        ce.process_turn("race_call", "मला विद्यार्थी पाससाठी नाशिक रोडला 11 डिसेंबर रोजी 10:00 वाजता अपॉइंटमेंट बुक करायची आहे", language="mr-IN")
        ce.process_turn("race_call", "माझं नाव स्नेहा जोशी आहे", language="mr-IN")
        chosen_slot_id = ce.get_context("race_call").booking_draft.slot_id

        # Another caller fills the chosen slot to capacity=2
        for idx in range(2):
            svc.create_booking(
                center_id=center_nr["center_id"],
                slot_id=chosen_slot_id,
                applicant_name=f"Rival {idx}",
                applicant_phone=f"98111111{idx}1",
                pass_category="student_pass",
            )

        ce.process_turn("race_call", "हो, बुक करा", language="mr-IN")
        race_res = maybe_commit_voice_booking(
            call_id="race_call",
            ctx_session=ce.get_context("race_call"),
            caller_phone="+919876543210",
            language="mr-IN",
            channel="telephony_exotel",
            booking_service=svc,
        )
        assert race_res["committed"] is False
        assert race_res["reason"] == "SLOT_FULL"
        assert ce.get_context("race_call").booking_draft.state == "COLLECT_SLOT_SELECTION"
        assert all(s["slot_id"] != chosen_slot_id for s in ce.get_context("race_call").booking_draft.offered_slots)

        # C. Select updated open slot & test concurrent duplicate post-turn hooks
        ce.process_turn("race_call", "पहिला", language="mr-IN")
        ce.process_turn("race_call", "हो, बुक करा", language="mr-IN")

        ctx_snap = ce.get_context("race_call")
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            outcomes = list(
                pool.map(
                    lambda _: maybe_commit_voice_booking(
                        call_id="race_call",
                        ctx_session=ctx_snap,
                        caller_phone="09876543210",
                        language="mr-IN",
                        channel="telephony_exotel",
                        booking_service=svc,
                    ),
                    range(4),
                )
            )
        committed_outcomes = [o for o in outcomes if o and o.get("committed")]
        assert len(committed_outcomes) == 1, f"outcomes={outcomes!r}, draft={ctx_snap.booking_draft!r}, meta={ctx_snap.metadata!r}"
        booked = committed_outcomes[0]["booking"]
        assert booked["phone_verified"] is False
        assert booked["phone_masked"] == "+91XXXXXX3210"
        assert booked["source_channel"] == "telephony_exotel"
        assert [h["action"] for h in booked["history"]] == ["CREATED"]
        assert ce.get_context("race_call").booking_draft is None

        # D. Expired hold cannot confirm
        open_cbs_slot = svc.list_slots(center_id=env["center_cbs"]["center_id"], date_from="2026-12-11", date_to="2026-12-11")["items"][0]
        hold_b = svc.create_hold(
            center_id=env["center_cbs"]["center_id"],
            slot_id=open_cbs_slot["slot_id"],
            applicant_name="Hold Caller",
            applicant_phone="9899001122",
            pass_category="open_ended_pass",
            hold_minutes=1,
        )
        conn = svc.storage._get_connection()
        with conn:
            conn.execute(
                "UPDATE pass_bookings SET hold_expires_at = ? WHERE booking_id = ?",
                ((env["fixed_utc"] - timedelta(minutes=15)).isoformat(), hold_b["booking_id"]),
            )
        conn.close()
        with pytest.raises(HoldExpiredError):
            svc.confirm_booking(hold_b["booking_id"])


# =============================================================================
# 5. Full VoiceLink Integration (MR / HI / EN), Zero Raw Phone Logs, & Admin API
# =============================================================================

@pytest.mark.parametrize(
    ("lang_code", "turns_script", "expected_cat", "expected_name"),
    [
        (
            "mr-IN",
            [
                "मराठी",
                "मला विद्यार्थी बस पाससाठी अपॉइंटमेंट बुक करायची आहे.",
                "नाशिक रोड",
                "11 डिसेंबर",
                "दहा वाजता",
                "माझं नाव राजेश कुलकर्णी आहे",
                "हो, बुक करा.",
            ],
            "student_pass",
            "राजेश कुलकर्णी",
        ),
        (
            "hi-IN",
            [
                "हिंदी",
                "मुझे स्टूडेंट पास के लिए अपॉइंटमेंट बुक करनी है।",
                "नाशिक रोड",
                "11 दिसंबर",
                "10:00",
                "मेरा नाम अमित शर्मा है",
                "हाँ, कन्फर्म कीजिए।",
            ],
            "student_pass",
            "अमित शर्मा",
        ),
        (
            "en-IN",
            [
                "English",
                "I want to book a bus pass appointment.",
                "Student Pass",
                "Nashik Road",
                "11 December",
                "10:00",
                "My name is Neha Deshmukh",
                "Yes, confirm the appointment.",
            ],
            "student_pass",
            "Neha Deshmukh",
        ),
    ],
)
def test_voicelink_e2e_booking_to_admin_api_no_raw_phone_leaks(
    isolated_voice_booking_env,
    caplog,
    lang_code,
    turns_script,
    expected_cat,
    expected_name,
):
    env = isolated_voice_booking_env
    storage: CallStorageEngine = env["storage"]
    svc: BusPassBookingService = env["svc"]
    ce: ContextEngine = env["ce"]
    raw_caller = "09876543210"
    canonical_caller = "+919876543210"
    call_sid = f"vl_book_{lang_code.replace('-', '_')}"

    # Subscribe to BookingEventBroker to prove booking.created is published cleanly
    loop = asyncio.new_event_loop()
    broker_q = svc.event_broker.subscribe(loop)

    caplog.set_level(logging.INFO)
    transcripts_iter = iter(turns_script)
    spoken_tts_outputs = []

    async def _fake_stt(**kwargs):
        try:
            txt = next(transcripts_iter)
        except StopIteration:
            txt = ""
        return {"transcript": txt, "language_code": lang_code}

    async def _fake_tts(*, text: str, language_code: str, output_audio_codec: str = "wav", **kwargs):
        spoken_tts_outputs.append(text)
        # Return valid short 8kHz mono WAV dict matching Sarvam tts_client.synthesize contract
        import io
        import wave

        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(8000)
            wf.writeframes(b"\x00\x00" * 160)
        return {
            "audio_base64": base64.b64encode(buf.getvalue()).decode("ascii"),
            "provider": "sarvam",
            "language_code": language_code,
        }

    from backend.app.api.voicelink_routes import stream_telephony_chunks_with_jitter_buffer as _orig_stream_chunks

    async def _fast_stream_with_mark(websocket, stream_sid, chunks, burst_count=4, pacing_interval=0.040):
        await _orig_stream_chunks(websocket, stream_sid, chunks, burst_count=max(len(chunks), 4), pacing_interval=0.0)
        await websocket.send_json({"event": "mark", "streamSid": stream_sid, "mark": {"name": "playback_done"}})

    with (
        patch.object(settings, "VOICELINK_AUTH_TOKEN", ""),
        patch("backend.app.services.conversation_context.context_engine", ce),
        patch("backend.app.api.voicelink_routes.context_engine", ce),
        patch("backend.app.services.pass_booking_service.pass_booking_service", svc),
        patch("backend.app.api.voicelink_routes.call_storage", storage),
        patch("backend.app.api.voicelink_routes.stt_client.transcribe", new=AsyncMock(side_effect=_fake_stt)),
        patch("backend.app.api.voicelink_routes.tts_client.synthesize", new=AsyncMock(side_effect=_fake_tts)),
        patch("backend.app.api.voicelink_routes.stream_telephony_chunks_with_jitter_buffer", side_effect=_fast_stream_with_mark),
        patch("backend.app.api.admin.bookings_routes.pass_booking_service", svc),
        patch("backend.app.api.admin.auth_users_routes.call_storage", storage),
        patch("backend.app.core.admin_auth.call_storage", storage),
        patch.object(
            call_restriction_service,
            "check_daily_call_limit",
            return_value=CallCheckResult(
                allowed=True,
                status="allowed",
                connected_count=0,
                remaining_calls=3,
                normalized_phone=canonical_caller,
                masked_phone="+91XXXXXX3210",
            ),
        ),
        patch.object(
            call_restriction_service,
            "register_connected_call",
            new=AsyncMock(
                return_value=CallConnectResult(
                    allowed=True,
                    status="connected",
                    connected_count=1,
                    remaining_calls=2,
                )
            ),
        ),
        patch.object(call_restriction_service, "register_call_disconnect", return_value=None),
    ):
        client = TestClient(app)

        inc = client.post(
            "/api/telephony/exotel/incoming",
            json={"CallSid": call_sid, "CallFrom": raw_caller},
        )
        assert inc.status_code == 200

        with client.websocket_connect("/api/telephony/exotel/stream") as ws:
            ws.send_json({
                "event": "start",
                "streamSid": f"st_{call_sid}",
                "start": {
                    "stream_sid": f"st_{call_sid}",
                    "call_sid": call_sid,
                    "from": raw_caller,
                    "media_format": {"encoding": "audio/x-raw", "sample_rate": 8000},
                },
            })
            _await_media_packet(ws)  # Wait deterministically for initial greeting packet
            import time
            time.sleep(0.05)

            for _ in turns_script:
                _send_voicelink_utterance(ws)
                _await_media_packet(ws)  # Wait deterministically until turn reply audio packet arrives
                time.sleep(0.05)

            # Hang up cleanly
            ws.send_json({"event": "stop", "streamSid": f"st_{call_sid}"})
        time.sleep(0.05)

        # Verify draft cleared cleanly upon completion + subsequent disconnect doesn't leave stale state
        assert ce.get_context(call_sid) is None

        # Verify booking persisted in shared Phase 1 DB & visible in existing Admin API
        ensure_bootstrap_admin()
        login_resp = client.post(
            "/api/admin/auth/login",
            json={
                "username": settings.ADMIN_BOOTSTRAP_USERNAME,
                "password": settings.get_effective_bootstrap_password(),
            },
        )
        assert login_resp.status_code == 200, login_resp.text
        admin_hdr = {"Authorization": f"Bearer {login_resp.json()['access_token']}"}
        assert client.get("/api/admin/bookings/stream").status_code == 401
        list_resp = client.get("/api/admin/bookings?status=CONFIRMED", headers=admin_hdr)
        assert list_resp.status_code == 200
        data = list_resp.json()
        assert data["total"] == 1
        bk = data["items"][0]
        assert bk["applicant_name"] == expected_name
        assert bk["pass_category"] == expected_cat
        assert bk["center_code"] == "NASHIK-ROAD"
        assert bk["slot_date"] == "2026-12-11"
        assert bk["start_time"] == "10:00"
        assert bk["source_channel"] == "telephony_exotel"
        assert bk["phone_masked"] == "+91XXXXXX3210"
        assert bk["phone_verified"] is False
        assert bk["call_id"] == call_sid

        # Verify spoken TTS confirmation announced booking ref chars & time
        ref_suffix = bk["booking_ref"].split("-")[-1]
        spoken_join = " ".join(spoken_tts_outputs)
        assert " ".join(ref_suffix) in spoken_join

        # Verify booking.created SSE event emitted
        ev = loop.run_until_complete(asyncio.wait_for(broker_q.get(), timeout=1.0))
        assert ev["event"] == "booking.created"
        assert ev["data"]["booking_ref"] == bk["booking_ref"]
        svc.event_broker.unsubscribe(loop, broker_q)
        loop.close()

        # Verify zero raw mobile number leaks in logs or persisted call transcripts
        log_dump = "\n".join(rec.getMessage() for rec in caplog.records)
        assert "9876543210" not in log_dump
        conn = storage._get_connection()
        turns_text = json.dumps(
            [dict(r) for r in conn.execute("SELECT user_text, bot_response, speech_text FROM call_transcripts WHERE call_id = ?", (call_sid,)).fetchall()]
        )
        conn.close()
        assert "9876543210" not in turns_text
        assert bk["booking_ref"] in turns_text

    conversation_manager.remove_session(call_sid)


def test_voicelink_disconnect_mid_draft_clears_state_for_next_call_and_preserves_complaints(isolated_voice_booking_env):
    env = isolated_voice_booking_env
    storage: CallStorageEngine = env["storage"]
    svc: BusPassBookingService = env["svc"]
    ce: ContextEngine = env["ce"]
    canonical_caller = "+919822334455"

    # Caller 1 disconnects mid-draft (before final confirmation) -> ZERO booking written
    sid_1 = "vl_disc_1"
    with ce.session_lock(sid_1):
        ctx1 = ce.get_or_create_context(sid_1, language="mr-IN", caller_phone=canonical_caller)
        ctx1.language_locked = True
        ce.save_context(ctx1)
    ce.process_turn(sid_1, "मला विद्यार्थी पाससाठी अपॉइंटमेंट बुक करायची आहे", language="mr-IN")
    assert ce.get_context(sid_1).booking_draft.pass_category == "student_pass"

    # STT noise / repeat retry mid-draft preserves booking progress & clean response history
    ce.process_turn(sid_1, "", language="mr-IN")
    rep = ce.process_turn(sid_1, "परत सांगा", language="mr-IN")
    assert rep["intent"] == "repeat"
    assert ce.get_context(sid_1).booking_draft.pass_category == "student_pass"
    turns_snap = ce.get_context(sid_1).recent_turns
    assert all(not t.get("is_placeholder") for t in turns_snap)

    # Simulate disconnect cleanup
    ce.clear_booking_draft(sid_1)
    ce.save_caller_memory(canonical_caller, sid_1)
    ce.clear_context(sid_1)
    assert svc.list_bookings()["total"] == 0

    # Caller calls back -> NO stale booking_draft carried over!
    sid_2 = "vl_disc_2"
    ce.attach_returning_context(canonical_caller, sid_2)
    ctx2 = ce.get_or_create_context(sid_2, language="mr-IN", caller_phone=canonical_caller)
    assert getattr(ctx2, "booking_draft", None) is None

    # Complaint lifecycle stays unaffected on normal calls
    cmp_turn = ce.process_turn("vl_cmp_only", "माझी बॅग बसमध्ये हरवली आहे", language="mr-IN")
    assert cmp_turn["intent"] == "helpline_complaint"


# =============================================================================
# 6. BUG A & BUG B Targeted Tests + Real Call Scenario Replays
# =============================================================================

@pytest.mark.parametrize("phrase", ["हो", "हो.", "होय।", "हो, बुक करा.", "हाँ।", "हाँ, कन्फर्म कीजिए।", "Yes.", "Yes, confirm.", "Confirm the appointment.", '"हो."', "“Yes.”"])
def test_bug_a_affirmative_punctuation_patterns_accepted(phrase):
    from backend.app.services.voice_bookings import _norm_text, is_booking_affirmative

    assert is_booking_affirmative(phrase) is True, f"Expected affirmative for {phrase!r} (norm={_norm_text(phrase)!r})"


@pytest.mark.parametrize("phrase", ["नाही.", "नको.", "No.", "थांबा जरा.", "हो, पण...", "हो, पण मला बदलायचं आहे", "पुढच्या आठवड्यात"])
def test_bug_a_rejects_negations_and_ambiguous_confirmations(phrase):
    from backend.app.services.voice_bookings import is_booking_affirmative

    assert is_booking_affirmative(phrase) is False, f"Must not confirm on {phrase!r}"


def test_bug_a_norm_text_preserves_decimal_time_and_strips_sentence_dot():
    from backend.app.services.voice_bookings import _norm_text, extract_requested_hhmm

    assert _norm_text("हो.") == "हो"
    assert _norm_text("हो, पण...") == "हो पण"
    assert extract_requested_hhmm("10.30") == "10:30"


def test_bug_a_state_aware_confirmation_and_idempotency(isolated_voice_booking_env):
    env = isolated_voice_booking_env
    svc: BusPassBookingService = env["svc"]
    ce: ContextEngine = env["ce"]
    sid = "bug_a_state_check"

    ce.process_turn(sid, "मला विद्यार्थी पाससाठी अपॉइंटमेंट बुक करायची आहे.", language="mr-IN")
    # Saying 'हो.' outside AWAIT_FINAL_CONFIRMATION must NEVER confirm a booking
    r_non_final = ce.process_turn(sid, "हो.", language="mr-IN")
    assert r_non_final["intent"] == "pass_booking"
    assert ce.get_context(sid).booking_draft.state == "COLLECT_PASS_CENTER"
    assert svc.list_bookings()["total"] == 0

    ce.process_turn(sid, "नाशिक रोड", language="mr-IN")
    ce.process_turn(sid, "11 डिसेंबर", language="mr-IN")
    ce.process_turn(sid, "सकाळी 10 वाजता", language="mr-IN")
    ce.process_turn(sid, "माझं नाव विनायक पाटील आहे", language="mr-IN")
    assert ce.get_context(sid).booking_draft.state == "AWAIT_FINAL_CONFIRMATION"

    # Ambiguous 'हो, पण...' and 'थांबा जरा.' must ask for clarification and NOT commit
    r_caveat = ce.process_turn(sid, "हो, पण...", language="mr-IN")
    assert r_caveat["intent"] == "pass_booking"
    assert ce.get_context(sid).booking_draft.state == "AWAIT_FINAL_CONFIRMATION"
    assert svc.list_bookings()["total"] == 0

    r_wait = ce.process_turn(sid, "थांबा जरा.", language="mr-IN")
    assert ce.get_context(sid).booking_draft.state == "AWAIT_FINAL_CONFIRMATION"
    assert svc.list_bookings()["total"] == 0

    # Clear 'हो.' in AWAIT_FINAL_CONFIRMATION enters COMMIT_BOOKING and commits exactly once
    r_ok = ce.process_turn(sid, "हो.", language="mr-IN")
    assert r_ok["intent"] == "pass_booking_commit"
    assert ce.get_context(sid).booking_draft.state == "COMMIT_BOOKING"
    assert ce.get_context(sid).metadata.get("pending_booking_commit") is True

    res1 = maybe_commit_voice_booking(
        call_id=sid,
        ctx_session=ce.get_context(sid),
        caller_phone="09000000079",
        language="mr-IN",
        channel="telephony_exotel",
        booking_service=svc,
    )
    assert res1 is not None and res1["committed"] is True
    assert svc.list_bookings()["total"] == 1

    # Repeated confirmation / replay cannot create a duplicate booking
    res2 = maybe_commit_voice_booking(
        call_id=sid,
        ctx_session=ce.get_context(sid),
        caller_phone="09000000079",
        language="mr-IN",
        channel="telephony_exotel",
        booking_service=svc,
    )
    assert res2 is None
    assert svc.list_bookings()["total"] == 1


@pytest.mark.parametrize(
    "utterance",
    [
        "मागच्या कॉलमध्ये कॉल कट झाला",
        "तीन मिनिटांनी कॉल कट होऊन गेला",
        "पेमेंट घेतली होती आता अगोदरच्या कॉलमध्ये आपण पेमेंट घेण्यासाठी सगळी प्रोसेस केली होती पण तीन मिनिटामुळे कॉल कट होऊन गेला.",
        "मागील वेळी कॉल अचानक कट झाला होता.",
    ],
)
def test_bug_b_historical_cut_explanations_never_terminate(isolated_voice_booking_env, utterance):
    ce: ContextEngine = isolated_voice_booking_env["ce"]

    # Standalone call (no active booking)
    sid_free = "bug_b_hist_free"
    res_free = ce.process_turn(sid_free, utterance, language="mr-IN")
    assert res_free["intent"] != "termination"
    assert res_free["is_terminated"] is False

    # Active booking draft call
    sid_bk = "bug_b_hist_bk"
    ce.process_turn(sid_bk, "मला स्लॉट बुक करायचा आहे.", language="mr-IN")
    assert ce.get_context(sid_bk).booking_draft is not None
    res_bk = ce.process_turn(sid_bk, utterance, language="mr-IN")
    assert res_bk["intent"] == "pass_booking"
    assert res_bk["is_terminated"] is False
    assert ce.get_context(sid_bk).booking_draft is not None


@pytest.mark.parametrize(
    "phrase",
    [
        "आता कॉल बंद करा",
        "आता कॉल बंद करा.",
        "कॉल कट करा",
        "मला आता बोलायचे नाही",
        "Goodbye.",
    ],
)
def test_bug_b_explicit_current_termination_requests_still_terminate(isolated_voice_booking_env, phrase):
    ce: ContextEngine = isolated_voice_booking_env["ce"]
    sid = "bug_b_term_cmd"
    ce.clear_context(sid)
    res = ce.process_turn(sid, phrase, language="mr-IN")
    assert res["intent"] == "termination"
    assert res["is_terminated"] is True


def test_bug_b_ambiguous_termination_asks_clarification_instead_of_hangup(isolated_voice_booking_env):
    ce: ContextEngine = isolated_voice_booking_env["ce"]
    sid = "bug_b_ambig_term"
    ce.process_turn(sid, "मला विद्यार्थी पाससाठी अपॉइंटमेंट बुक करायची आहे.", language="mr-IN")
    res = ce.process_turn(sid, "कॉल बंद करू का?", language="mr-IN")
    assert res["intent"] == "termination_clarification"
    assert res["is_terminated"] is False
    assert ce.get_context(sid).booking_draft is not None


def _run_voicelink_call_replay(
    *,
    env,
    call_sid: str,
    caller_raw: str,
    canonical_caller: str,
    lang_code: str,
    turns_script,
):
    """Shared deterministic VoiceLink E2E test harness mirroring real carrier calls."""
    storage: CallStorageEngine = env["storage"]
    svc: BusPassBookingService = env["svc"]
    ce: ContextEngine = env["ce"]

    transcripts_iter = iter(turns_script)
    spoken_outputs = []
    turn_intents = []

    async def _fake_stt(**kwargs):
        try:
            txt = next(transcripts_iter)
        except StopIteration:
            txt = ""
        return {"transcript": txt, "language_code": lang_code}

    async def _fake_tts(*, text: str, language_code: str, **kwargs):
        import io
        import wave

        spoken_outputs.append(text)
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(8000)
            wf.writeframes(b"\x00\x00" * 160)
        return {"audio_base64": base64.b64encode(buf.getvalue()).decode("ascii"), "provider": "sarvam", "language_code": language_code}

    from backend.app.api.voicelink_routes import stream_telephony_chunks_with_jitter_buffer as _orig_stream_chunks

    async def _fast_stream_with_mark(websocket, stream_sid, chunks, burst_count=4, pacing_interval=0.040):
        await _orig_stream_chunks(websocket, stream_sid, chunks, burst_count=max(len(chunks), 4), pacing_interval=0.0)
        await websocket.send_json({"event": "mark", "streamSid": stream_sid, "mark": {"name": "playback_done"}})

    with (
        patch.object(settings, "VOICELINK_AUTH_TOKEN", ""),
        patch("backend.app.services.conversation_context.context_engine", ce),
        patch("backend.app.api.voicelink_routes.context_engine", ce),
        patch("backend.app.services.pass_booking_service.pass_booking_service", svc),
        patch("backend.app.api.voicelink_routes.call_storage", storage),
        patch("backend.app.api.voicelink_routes.stt_client.transcribe", new=AsyncMock(side_effect=_fake_stt)),
        patch("backend.app.api.voicelink_routes.tts_client.synthesize", new=AsyncMock(side_effect=_fake_tts)),
        patch("backend.app.api.voicelink_routes.stream_telephony_chunks_with_jitter_buffer", side_effect=_fast_stream_with_mark),
        patch("backend.app.api.admin.bookings_routes.pass_booking_service", svc),
        patch("backend.app.api.admin.auth_users_routes.call_storage", storage),
        patch("backend.app.core.admin_auth.call_storage", storage),
        patch.object(
            call_restriction_service,
            "check_daily_call_limit",
            return_value=CallCheckResult(
                allowed=True,
                status="allowed",
                connected_count=0,
                remaining_calls=5,
                normalized_phone=canonical_caller,
                masked_phone="+91XXXXXX0079",
            ),
        ),
        patch.object(
            call_restriction_service,
            "register_connected_call",
            new=AsyncMock(
                return_value=CallConnectResult(allowed=True, status="connected", connected_count=1, remaining_calls=4)
            ),
        ),
        patch.object(call_restriction_service, "register_call_disconnect", return_value=None),
    ):
        client = TestClient(app)
        assert client.post("/api/telephony/exotel/incoming", json={"CallSid": call_sid, "CallFrom": caller_raw}).status_code == 200
        with client.websocket_connect("/api/telephony/exotel/stream") as ws:
            ws.send_json({
                "event": "start",
                "streamSid": f"st_{call_sid}",
                "start": {"stream_sid": f"st_{call_sid}", "call_sid": call_sid, "from": caller_raw, "media_format": {"encoding": "audio/x-raw", "sample_rate": 8000}},
            })
            _await_media_packet(ws)
            import time
            time.sleep(0.05)

            for _ in turns_script:
                _send_voicelink_utterance(ws)
                _await_media_packet(ws)
                time.sleep(0.05)

            ws.send_json({"event": "stop", "streamSid": f"st_{call_sid}"})
        time.sleep(0.05)

        ensure_bootstrap_admin()
        login_resp = client.post(
            "/api/admin/auth/login",
            json={"username": settings.ADMIN_BOOTSTRAP_USERNAME, "password": settings.get_effective_bootstrap_password()},
        )
        assert login_resp.status_code == 200
        admin_hdr = {"Authorization": f"Bearer {login_resp.json()['access_token']}"}
        admin_list = client.get("/api/admin/bookings?status=CONFIRMED", headers=admin_hdr).json()

    conn = storage._get_connection()
    transcripts = [dict(r) for r in conn.execute("SELECT turn_index, user_text, bot_response, intent FROM call_transcripts WHERE call_id = ? ORDER BY turn_index ASC", (call_sid,)).fetchall()]
    call_rec = conn.execute("SELECT * FROM call_records WHERE provider_call_id = ?", (call_sid,)).fetchone()
    conn.close()
    conversation_manager.remove_session(call_sid)
    return {
        "admin_list": admin_list,
        "transcripts": transcripts,
        "call_rec": dict(call_rec) if call_rec else None,
        "spoken_outputs": spoken_outputs,
    }


def test_replay_call1_affirmative_dot_commits_booking_to_admin_api(isolated_voice_booking_env):
    env = isolated_voice_booking_env
    svc: BusPassBookingService = env["svc"]
    # Add Local Demo Center with 10:30 slot on 2026-12-10 mirroring live Call 1
    demo_center = svc.create_center(
        code="LOCAL-DEMO",
        name="Local Demo Center",
        address="Local Testing Only",
        open_time="09:00",
        close_time="11:30",
        working_days=[0, 1, 2, 3, 4, 5, 6],
        slot_duration_minutes=30,
        default_slot_capacity=5,
    )
    svc.generate_slots(center_id=demo_center["center_id"], date_from="2026-12-10", date_to="2026-12-10")

    turns = [
        "मराठी.",
        "मला बस पासची माहिती हवी आहे.",
        "विद्यार्थी पास.",
        "मला स्लॉट बुक करायचा आहे.",
        "पास.",
        "विद्यार्थी पास.",
        "लोकल डेमो",
        "10 तारखेला।",
        "साडेदहा ते अकरा वाजता.",
        "विनायक पाटील.",
        "हो.",
        "हो.",  # Second confirmation turn must never create duplicate booking
    ]
    out = _run_voicelink_call_replay(
        env=env,
        call_sid="replay_call_1_f6477",
        caller_raw="09000000079",
        canonical_caller="+919000000079",
        lang_code="mr-IN",
        turns_script=turns,
    )
    assert out["admin_list"]["total"] == 1
    bk = out["admin_list"]["items"][0]
    assert bk["applicant_name"] == "विनायक पाटील"
    assert bk["pass_category"] == "student_pass"
    assert bk["center_code"] == "LOCAL-DEMO"
    assert bk["slot_date"] == "2026-12-10"
    assert bk["start_time"] == "10:30"
    assert bk["source_channel"] == "telephony_exotel"
    assert any(bk["booking_ref"] in (t["bot_response"] or "") for t in out["transcripts"])


def test_replay_call2_historical_cut_explanation_does_not_hang_up(isolated_voice_booking_env):
    env = isolated_voice_booking_env
    turns = [
        "महाराज.",
        "मी बस स्पॉट बुक करण्यासाठी पाठवलं होतं.",
        "हो।",
        "पेमेंट घेतली होती आता अगोदर आपण अगोदरच्या कॉलमध्ये आपण पेमेंट घेण्यासाठी सगळी प्रोसेस केली होती पण तीन मिनिटाच्या तीन मिनिटामुळे कॉल कट होऊन गेला.",
        "विद्यार्थी पास.",  # Confirms call remained active and booking continued cleanly
    ]
    out = _run_voicelink_call_replay(
        env=env,
        call_sid="replay_call_2_fe7c9",
        caller_raw="09000000079",
        canonical_caller="+919000000079",
        lang_code="mr-IN",
        turns_script=turns,
    )
    intents = [t["intent"] for t in out["transcripts"] if t["turn_index"] > 0]
    assert "termination" not in intents
    # Turn 4 & Turn 5 both processed without hanging up, and Turn 5 moved forward to center prompt
    assert any("केंद्र" in (t["bot_response"] or "") for t in out["transcripts"] if t["turn_index"] == 5)
    assert out["admin_list"]["total"] == 0


# =============================================================================
# 7. Critical Voice Pipeline Tests: VAD, Echo Guard, STT Gate, Ack Loop & Lang Retry
# =============================================================================

@pytest.mark.asyncio
async def test_pipeline_silence_static_and_dc_hum_produce_no_stt_call():
    """Silence, DC hum, and high-ZCR static WAVs are rejected before Sarvam API call."""
    from backend.app.integrations.sarvam.stt import SarvamSTTClient
    from backend.app.services.audio_codec import analyze_pcm16_segment, pcm_to_wav

    client = SarvamSTTClient(api_key="dummy-key-test")

    # 1. Pure silence PCM (600ms @ 16kHz)
    silence_pcm = b"\x00\x00" * 9600
    m_sil = analyze_pcm16_segment(silence_pcm, sample_rate=16000)
    assert m_sil["is_probable_speech"] is False
    assert m_sil["reason"] == "silence_or_dc"

    # 2. 50Hz line hum (low ZCR < 0.008)
    hum_samples = [int(2500 * math.sin(2.0 * math.pi * 50.0 * i / 16000.0)) for i in range(9600)]
    hum_pcm = struct.pack(f"<{len(hum_samples)}h", *hum_samples)
    m_hum = analyze_pcm16_segment(hum_pcm, sample_rate=16000)
    assert m_hum["is_probable_speech"] is False
    assert m_hum["reason"] == "static_or_hum"

    # 3. White static / Nyquist alternation (ZCR ~ 1.0 > 0.45)
    static_samples = [2500 if (i % 2 == 0) else -2500 for i in range(9600)]
    static_pcm = struct.pack(f"<{len(static_samples)}h", *static_samples)
    m_stat = analyze_pcm16_segment(static_pcm, sample_rate=16000)
    assert m_stat["is_probable_speech"] is False

    # 4. Short 2-frame burst (40ms) padded with 560ms silence -> rejected (voiced_ms=40 < 160)
    voiced_40ms = [int(3000 * math.sin(2.0 * math.pi * 500.0 * i / 16000.0)) for i in range(640)]
    burst_pcm = struct.pack("<640h", *voiced_40ms) + (b"\x00\x00" * 8960)
    m_burst = analyze_pcm16_segment(burst_pcm, sample_rate=16000)
    assert m_burst["is_probable_speech"] is False
    assert m_burst["reason"] == "insufficient_voiced_duration"

    with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_http:
        res_sil = await client.transcribe(pcm_to_wav(silence_pcm, 16000), language_code="mr-IN")
        res_hum = await client.transcribe(pcm_to_wav(hum_pcm, 16000), language_code="mr-IN")
        res_stat = await client.transcribe(pcm_to_wav(static_pcm, 16000), language_code="mr-IN")
        assert res_sil["transcript"] == ""
        assert res_hum["transcript"] == ""
        assert res_stat["transcript"] == ""
        mock_http.assert_not_awaited()

    # 5. Genuine short 200ms 500Hz tone MUST pass speech analysis
    short_speech = [int(3000 * math.sin(2.0 * math.pi * 500.0 * i / 16000.0)) for i in range(3200)]
    m_ok = analyze_pcm16_segment(struct.pack("<3200h", *short_speech), sample_rate=16000)
    assert m_ok["is_probable_speech"] is True
    assert m_ok["reason"] == "valid_speech"


def test_pipeline_voicelink_silence_background_and_short_burst_never_trigger_stt(isolated_voice_booking_env):
    """Streaming silence, soft background noise, or 2-frame bursts over VoiceLink never call STT or create acks."""
    env = isolated_voice_booking_env
    storage: CallStorageEngine = env["storage"]
    ce: ContextEngine = env["ce"]
    call_sid = "vl_silence_guard_1"
    stt_mock = AsyncMock(return_value={"transcript": "हो.", "language_code": "mr-IN"})

    async def _fake_tts(*, text: str, language_code: str, **kwargs):
        import io
        import wave

        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(8000)
            wf.writeframes(b"\x00\x00" * 160)
        return {"audio_base64": base64.b64encode(buf.getvalue()).decode("ascii"), "provider": "sarvam", "language_code": language_code}

    from backend.app.api.voicelink_routes import stream_telephony_chunks_with_jitter_buffer as _orig_stream_chunks

    async def _fast_stream_with_mark(websocket, stream_sid, chunks, burst_count=4, pacing_interval=0.040):
        await _orig_stream_chunks(websocket, stream_sid, chunks, burst_count=max(len(chunks), 4), pacing_interval=0.0)
        await websocket.send_json({"event": "mark", "streamSid": stream_sid, "mark": {"name": "playback_done"}})

    # Low background hum amplitude=300 (rms < threshold) + brief 2-frame pop
    noise_b64 = _make_voice_pcm_chunk(amplitude=300)
    pop_b64 = _make_voice_pcm_chunk(amplitude=2500)
    silence_b64 = _make_silence_pcm_chunk()

    with (
        patch.object(settings, "VOICELINK_AUTH_TOKEN", ""),
        patch("backend.app.services.conversation_context.context_engine", ce),
        patch("backend.app.api.voicelink_routes.context_engine", ce),
        patch("backend.app.api.voicelink_routes.call_storage", storage),
        patch("backend.app.api.voicelink_routes.stt_client.transcribe", new=stt_mock),
        patch("backend.app.api.voicelink_routes.tts_client.synthesize", new=AsyncMock(side_effect=_fake_tts)),
        patch("backend.app.api.voicelink_routes.stream_telephony_chunks_with_jitter_buffer", side_effect=_fast_stream_with_mark),
        patch.object(call_restriction_service, "check_daily_call_limit", return_value=CallCheckResult(allowed=True, status="allowed", connected_count=0, remaining_calls=5, normalized_phone="+919876543210", masked_phone="+91XXXXXX3210")),
        patch.object(call_restriction_service, "register_connected_call", new=AsyncMock(return_value=CallConnectResult(allowed=True, status="connected", connected_count=1, remaining_calls=4))),
        patch.object(call_restriction_service, "register_call_disconnect", return_value=None),
    ):
        client = TestClient(app)
        with client.websocket_connect("/api/telephony/exotel/stream") as ws:
            ws.send_json({
                "event": "start",
                "streamSid": f"st_{call_sid}",
                "start": {"stream_sid": f"st_{call_sid}", "call_sid": call_sid, "from": "09876543210", "media_format": {"encoding": "audio/x-raw", "sample_rate": 8000}},
            })
            _await_media_packet(ws)
            # Send pure silence + soft noise + tiny 2-frame click + silence
            for _ in range(25):
                ws.send_json({"event": "media", "media": {"payload": silence_b64}})
            for _ in range(25):
                ws.send_json({"event": "media", "media": {"payload": noise_b64}})
            for _ in range(2):
                ws.send_json({"event": "media", "media": {"payload": pop_b64}})
            for _ in range(25):
                ws.send_json({"event": "media", "media": {"payload": silence_b64}})
            ws.send_json({"event": "stop", "streamSid": f"st_{call_sid}"})

    assert stt_mock.await_count == 0
    conversation_manager.remove_session(call_sid)


def test_pipeline_tts_echo_vs_genuine_barge_in(isolated_voice_booking_env):
    """TTS echo does not barge in; sustained loud caller speech after grace period triggers barge-in clear."""
    env = isolated_voice_booking_env
    storage: CallStorageEngine = env["storage"]
    ce: ContextEngine = env["ce"]
    call_sid = "vl_barge_in_guard_1"
    received_events = []

    stt_mock = AsyncMock(return_value={"transcript": "विद्यार्थी पास माहिती द्या.", "language_code": "mr-IN"})

    async def _fast_tts(*, text: str, language_code: str, **kwargs):
        import io
        import wave

        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(8000)
            wf.writeframes(b"\x00\x00" * 320)
        return {"audio_base64": base64.b64encode(buf.getvalue()).decode("ascii"), "provider": "sarvam", "language_code": language_code}

    # Simulate ongoing greeting playback until cancelled by genuine barge-in (yields without blocking event loop)
    from backend.app.api.voicelink_routes import stream_telephony_chunks_with_jitter_buffer as _orig_stream_chunks

    async def _sustained_stream(websocket, stream_sid, chunks, burst_count=4, pacing_interval=0.040):
        await _orig_stream_chunks(websocket, stream_sid, chunks[:1], burst_count=1, pacing_interval=0.0)
        if chunks and len(chunks) >= 1 and stt_mock.await_count == 0:
            # Stay active playing initial greeting so barge-in can interrupt it cleanly
            await asyncio.sleep(2.0)
        await websocket.send_json({"event": "mark", "streamSid": stream_sid, "mark": {"name": "playback_done"}})

    # Soft echo amplitude=1150 (rms8k->16k ~ 805 < 1200 barge-in threshold), loud human speech amplitude=5000 (rms ~ 3502)
    echo_b64 = _make_voice_pcm_chunk(amplitude=1150)
    loud_b64 = _make_voice_pcm_chunk(amplitude=5000)
    silence_b64 = _make_silence_pcm_chunk()

    with (
        patch.object(settings, "VOICELINK_AUTH_TOKEN", ""),
        patch("backend.app.api.voicelink_routes._BARGE_IN_GRACE_SECONDS", 0.05),
        patch("backend.app.services.conversation_context.context_engine", ce),
        patch("backend.app.api.voicelink_routes.context_engine", ce),
        patch("backend.app.api.voicelink_routes.call_storage", storage),
        patch("backend.app.api.voicelink_routes.stt_client.transcribe", new=stt_mock),
        patch("backend.app.api.voicelink_routes.tts_client.synthesize", new=AsyncMock(side_effect=_fast_tts)),
        patch("backend.app.api.voicelink_routes.stream_telephony_chunks_with_jitter_buffer", side_effect=_sustained_stream),
        patch.object(call_restriction_service, "check_daily_call_limit", return_value=CallCheckResult(allowed=True, status="allowed", connected_count=0, remaining_calls=5, normalized_phone="+919876543210", masked_phone="+91XXXXXX3210")),
        patch.object(call_restriction_service, "register_connected_call", new=AsyncMock(return_value=CallConnectResult(allowed=True, status="connected", connected_count=1, remaining_calls=4))),
        patch.object(call_restriction_service, "register_call_disconnect", return_value=None),
    ):
        client = TestClient(app)
        with client.websocket_connect("/api/telephony/exotel/stream") as ws:
            ws.send_json({
                "event": "start",
                "streamSid": f"st_{call_sid}",
                "start": {"stream_sid": f"st_{call_sid}", "call_sid": call_sid, "from": "09876543210", "media_format": {"encoding": "audio/x-raw", "sample_rate": 8000}},
            })
            # Receive initial greeting media packet while _sustained_stream stays active
            first_pkt = ws.receive_json()
            assert first_pkt["event"] == "media"

            # 1. Soft echo (both inside and after grace period) must NOT barge in
            for _ in range(10):
                ws.send_json({"event": "media", "media": {"payload": echo_b64}})
            import time as real_time
            real_time.sleep(0.08)
            for _ in range(10):
                ws.send_json({"event": "media", "media": {"payload": echo_b64}})

            # 2. Genuine loud caller speech (>1200 RMS for 7+ frames) triggers barge-in 'clear' & STT
            for _ in range(24):
                ws.send_json({"event": "media", "media": {"payload": loud_b64}})
            for _ in range(20):
                ws.send_json({"event": "media", "media": {"payload": silence_b64}})

            # Read outbound events until reply playback finishes after 'clear'
            while True:
                msg = ws.receive_json()
                ev = msg.get("event")
                received_events.append(ev)
                if ev == "mark" and (msg.get("mark") or {}).get("name") == "playback_done":
                    break

            ws.send_json({"event": "stop", "streamSid": f"st_{call_sid}"})

    assert "clear" in received_events
    assert stt_mock.await_count == 1
    conversation_manager.remove_session(call_sid)


def test_pipeline_repeated_ack_loop_and_language_retry_guards(isolated_voice_booking_env):
    """Repeated 'हो.' must not start booking, lock language prematurely, or replay identical replies forever."""
    env = isolated_voice_booking_env
    svc: BusPassBookingService = env["svc"]
    ce: ContextEngine = env["ce"]
    sid = "ack_loop_guard_1"

    ctx = ce.get_or_create_context(sid, language="mr-IN")
    assert ctx.awaiting_language_selection is True
    assert ctx.language_locked is False

    # Turn 1: 'हो.' should still match acknowledgment on Turn 1 without initiating booking or locking language
    r1 = ce.process_turn(sid, "हो.", language="mr-IN")
    assert r1["intent"] == "acknowledgment"
    assert ctx.booking_draft is None
    assert svc.list_bookings()["total"] == 0
    assert ctx.awaiting_language_selection is True
    assert ctx.language_locked is False

    # Turn 2: Second consecutive 'हो.' triggers helpful bus info vs pass appointment clarification
    r2 = ce.process_turn(sid, "हो.", language="mr-IN")
    assert r2["intent"] == "acknowledgment_clarification"
    assert r2["response_text"] != r1["response_text"]
    assert "बस मार्ग" in r2["response_text"] and "पास अपॉइंटमेंट" in r2["response_text"]
    assert ctx.booking_draft is None
    assert svc.list_bookings()["total"] == 0

    # Turn 3: Third consecutive 'ओके.' varies prompt again instead of identical loop
    r3 = ce.process_turn(sid, "ओके.", language="mr-IN")
    assert r3["intent"] == "acknowledgment_clarification"
    assert r3["response_text"] != r2["response_text"]
    assert ctx.booking_draft is None

    # Turn 4: Caller says meaningful route/complaint/booking query -> resets counter and answers normally
    r4 = ce.process_turn(sid, "माझी बॅग बसमध्ये हरवली आहे", language="mr-IN")
    assert r4["intent"] == "helpline_complaint"
    assert ctx.consecutive_ack_count == 0

    # Language selection retry: 'महाराज.' on fresh awaiting_language_selection call retries language instead of route_search
    sid_lang = "lang_retry_guard_1"
    ce.get_or_create_context(sid_lang, language="mr-IN")
    rl = ce.process_turn(sid_lang, "महाराज.", language="mr-IN")
    assert rl["intent"] == "language_selection_retry"
    assert rl["is_terminated"] is False
    assert ce.get_context(sid_lang).awaiting_language_selection is True
    assert ce.get_context(sid_lang).language_locked is False

    # Explicit 'मराठी' succeeds cleanly after retry
    rl2 = ce.process_turn(sid_lang, "मराठी", language="mr-IN")
    assert rl2["intent"] == "language_choice_mr"
    assert ce.get_context(sid_lang).language_locked is True
    assert ce.get_context(sid_lang).awaiting_language_selection is False
