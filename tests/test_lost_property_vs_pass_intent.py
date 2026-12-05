"""
Regression tests ensuring:
1. Lost personal property reports ('माझा मोबाईल हरवला', 'माझी बॅग बसमध्ये हरवली')
   route to helpline/lost-and-found instead of bus-pass renewal, even after pass turns.
2. Intent-driven voice complaint registration automatically creates a deduplicated,
   PII-masked ticket in call_storage (visible in /api/admin/complaints) while ignoring
   pure helpline phone-number inquiries.
"""
from __future__ import annotations

import uuid

from backend.app.database.call_storage import call_storage
from backend.app.services.conversation_context import context_engine
from backend.app.services.hybrid_policy_engine import hybrid_policy_engine
from backend.app.services.voice_complaints import (
    append_ticket_confirmation,
    apply_voice_complaint_result,
    classify_voice_complaint,
    maybe_create_voice_complaint,
)


def test_lost_mobile_after_pass_discussion_routes_to_lost_and_found():
    sid = f"lost_mobile_{uuid.uuid4().hex[:8]}"
    context_engine.process_turn(sid, "मराठी.", language="mr-IN")
    context_engine.process_turn(sid, "एक दिवसाचा बस पास काढायचा आहे.", language="mr-IN")

    res = context_engine.process_turn(sid, "माझा मोबाईल हरवला", language="mr-IN")
    assert res["intent"] == "helpline_complaint"
    assert res["handled_deterministically"] is True
    assert "1800 233 0088" in res["response_text"]
    assert "डुप्लिकेट पास" not in res["response_text"]

    context_engine.sessions.pop(sid, None)


def test_policy_engine_distinguishes_lost_belonging_from_lost_bus_pass():
    lost_phone = hybrid_policy_engine.match("माझा मोबाईल हरवला", active_category="pass_issuance")
    assert lost_phone.matched is True
    assert lost_phone.policy_id == "HELPLINE_LOST_FOUND_007"

    lost_bag = hybrid_policy_engine.match("माझी बॅग बसमध्ये हरवली", active_category="pass_lifecycle")
    assert lost_bag.matched is True
    assert lost_bag.policy_id == "HELPLINE_LOST_FOUND_007"

    lost_pass = hybrid_policy_engine.match("माझा बस पास हरवला तर काय करू?", active_category="pass_issuance")
    assert lost_pass.matched is True
    assert lost_pass.policy_id == "PASS_RENEWAL_EXPIRY_014"


def test_voice_complaint_auto_creation_deduplication_and_filtering(isolated_test_db):
    # Pure info query should NOT auto-create a ticket
    assert classify_voice_complaint("helpline_complaint", "सिटीलिंकचा हेल्पलाइन नंबर काय आहे?") is None

    sid = f"cmp_voice_{uuid.uuid4().hex[:8]}"
    context_engine.process_turn(sid, "मराठी.", language="mr-IN")
    context_engine.process_turn(sid, "मी आता केबीटी सर्कल जवळ उभा आहे.", language="mr-IN")
    turn_res = context_engine.process_turn(sid, "माझा मोबाईल हरवला", language="mr-IN")
    ctx_obj = context_engine.get_context(sid)

    created_res = maybe_create_voice_complaint(
        call_id=sid,
        intent=turn_res["intent"],
        user_text="माझा मोबाईल हरवला",
        caller_phone="+919876543210",
        language="mr-IN",
        channel="telephony_exotel",
        ctx_session=ctx_obj,
    )
    assert created_res is not None
    assert created_res["created"] is True
    ticket_no = created_res["ticket_number"]
    assert ticket_no.startswith("CMP-")
    assert created_res["complaint"]["category"] == "lost_property"
    assert created_res["complaint"]["priority"] == "HIGH"
    assert created_res["complaint"]["call_id"] == sid
    assert "9876543210" not in (created_res["complaint"]["caller_masked"] or "")

    # Second complaint turn on the same call appends comment instead of duplicating ticket
    followup_res = maybe_create_voice_complaint(
        call_id=sid,
        intent="helpline_complaint",
        user_text="माझी बॅग बसमध्ये विसरली",
        caller_phone="+919876543210",
        language="mr-IN",
        channel="telephony_exotel",
        ctx_session=ctx_obj,
    )
    assert followup_res is not None
    assert followup_res["created"] is False
    assert followup_res["ticket_number"] == ticket_no

    listed = call_storage.list_complaints(q=ticket_no)
    assert listed["total"] == 1
    assert listed["items"][0]["ticket_number"] == ticket_no

    # Confirmation keeps ticket_number in transcript reply while keeping spoken TTS short (no long ID/numbers)
    base_msg = turn_res["response_text"]
    base_speech = turn_res["speech_text"]
    assert "1800" not in base_speech and "0253" not in base_speech
    r1, s1 = apply_voice_complaint_result(base_msg, base_speech, created_res, "mr-IN")
    assert ticket_no in r1 and "1800 233 0088" in r1
    assert ticket_no not in s1 and "तक्रार नोंदवली आहे" in s1

    r2, s2 = apply_voice_complaint_result(base_msg, base_speech, followup_res, "mr-IN")
    assert ticket_no in r2 and "आधीच" in r2 and "नियंत्रण कक्षात" not in r2
    assert ticket_no not in s2 and "आधीच नोंदवली आहे" in s2

    reply, speech = append_ticket_confirmation("मदतीसाठी कॉल करा.", "मदतीसाठी संपर्क साधा.", ticket_no, "mr-IN")
    assert ticket_no in reply and ticket_no not in speech

    context_engine.sessions.pop(sid, None)
