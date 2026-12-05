"""
Phase 2 — Intent, Multilingual Normalization, Loop-Breaker & Complaint Bus Follow-up Tests.

All tests run strictly offline against an isolated temporary SQLite DB and fresh session contexts
(never mutating data/call_records.db).
"""
from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from backend.app.database.call_storage import CallStorageEngine
from backend.app.services import voice_complaints
from backend.app.services.citylinc_knowledge import (
    detect_intercity_destination,
    normalize_stt_phonetics,
)
from backend.app.services.conversation_context import ContextEngine
from backend.app.services.language_detector import language_detector


@pytest.fixture()
def ctx_mgr() -> ContextEngine:
    return ContextEngine()


@pytest.fixture()
def isolated_storage(tmp_path: Path) -> CallStorageEngine:
    return CallStorageEngine(db_path=tmp_path / "phase2_isolated.db")


class TestComplaintBusNumberFollowup:
    def test_complaint_followup_updates_existing_ticket_instead_of_route_info_dump(
        self, ctx_mgr: ContextEngine, isolated_storage: CallStorageEngine
    ):
        sid = "p2_cmp_followup_1"
        call_id = "call_p2_cmp_followup_1"

        with patch("backend.app.database.call_storage.call_storage", isolated_storage), patch.object(
            voice_complaints, "call_storage", isolated_storage
        ):
            # Turn 1: Unrelated route query (131) before complaint
            r1 = ctx_mgr.process_turn(sid, "१३१ नंबर बसची माहिती द्या", language="mr-IN")
            assert not r1["is_terminated"]
            ctx = ctx_mgr.get_context(sid)
            assert ctx is not None
            assert ctx.selected_rno == "131"

            # Turn 2: Lost phone complaint (must NOT stamp unrelated 131 on complaint)
            user_t2 = "माझा मोबाईल हरवला आहे."
            r2 = ctx_mgr.process_turn(sid, user_t2, language="mr-IN")
            assert r2["intent"] == "helpline_complaint"
            ctx = ctx_mgr.get_context(sid)
            assert ctx is not None
            assert ctx.pending_complaint_bus is True

            cmp2 = voice_complaints.maybe_create_voice_complaint(
                call_id=call_id,
                intent=r2["intent"],
                user_text=user_t2,
                caller_phone="+919800000001",
                language="mr-IN",
                channel="voice_call",
                ctx_session=ctx,
            )
            assert cmp2 and cmp2["created"] is True
            assert cmp2["complaint"]["route_number"] is None
            ticket_num = cmp2["ticket_number"]

            reply2, speech2 = voice_complaints.apply_voice_complaint_result(
                r2["response_text"], r2.get("speech_text", r2["response_text"]), cmp2, "mr-IN"
            )
            assert "बस क्रमांक सांगा" in speech2
            assert ticket_num in reply2

            # Turn 3: Caller replies with trailing punctuation "201."
            user_t3 = "201."
            r3 = ctx_mgr.process_turn(sid, user_t3, language="mr-IN")
            assert r3["intent"] == "helpline_complaint"
            ctx = ctx_mgr.get_context(sid)
            assert ctx is not None
            assert ctx.pending_complaint_bus is False
            assert ctx.metadata.get("complaint_bus_followup") == "201"
            # Must NOT dump bus 201 route timetable details
            assert "थांबे" not in r3["response_text"]
            assert "तिकीट" not in r3["response_text"]

            cmp3 = voice_complaints.maybe_create_voice_complaint(
                call_id=call_id,
                intent=r3["intent"],
                user_text=user_t3,
                caller_phone="+919800000001",
                language="mr-IN",
                channel="voice_call",
                ctx_session=ctx,
            )
            assert cmp3 and cmp3["updated_bus_number"] == "201"
            assert cmp3["ticket_number"] == ticket_num

            stored = isolated_storage.get_complaint_detail(cmp2["complaint"]["complaint_id"])
            assert stored is not None
            assert stored["route_number"] == "201"
            assert any("201" in (h.get("notes") or "") for h in stored.get("history", []))

            reply3, speech3 = voice_complaints.apply_voice_complaint_result(
                r3["response_text"], r3.get("speech_text", r3["response_text"]), cmp3, "mr-IN"
            )
            assert "201" in reply3
            assert ticket_num in reply3
            assert "201" in speech3

    def test_pending_complaint_bus_yields_to_genuine_bus_timing_question(
        self, ctx_mgr: ContextEngine
    ):
        sid = "p2_cmp_topic_switch"
        r1 = ctx_mgr.process_turn(sid, "माझी बॅग बसमध्ये राहिली आहे", language="mr-IN")
        assert r1["intent"] == "helpline_complaint"

        r2 = ctx_mgr.process_turn(sid, "201 ची वेळ सांगा", language="mr-IN")
        assert r2["intent"] != "helpline_complaint"
        ctx = ctx_mgr.get_context(sid)
        assert ctx is not None
        assert ctx.pending_complaint_bus is False


class TestTerminationAndLanguageBoundaries:
    @pytest.mark.parametrize(
        "utterance",
        [
            "बसला खूप उशीर झाला",
            "पैसे कट झाले तिकीट नाही आले",
            "तिकीट नाही मिळाले पण पैसे कट झाले",
        ],
    )
    def test_complaints_never_falsely_terminate(
        self, ctx_mgr: ContextEngine, utterance: str
    ):
        sid = f"p2_no_term_{hash(utterance)}"
        res = ctx_mgr.process_turn(sid, utterance, language="mr-IN")
        assert res["is_terminated"] is False
        assert res["intent"] != "termination"

    @pytest.mark.parametrize("utterance", ["बाय", "फोन कट करा", "काम झालं", "झाले."])
    def test_real_termination_phrases_still_terminate(
        self, ctx_mgr: ContextEngine, utterance: str
    ):
        sid = f"p2_term_{hash(utterance)}"
        res = ctx_mgr.process_turn(sid, utterance, language="mr-IN")
        assert res["is_terminated"] is True
        assert res["intent"] == "termination"

    def test_turn1_english_school_does_not_hijack_language(
        self, ctx_mgr: ContextEngine
    ):
        sid = "p2_english_school_turn1"
        ctx = ctx_mgr.get_or_create_context(sid, language="mr-IN")
        ctx.awaiting_language_selection = True
        ctx_mgr.save_context(ctx)

        res = ctx_mgr.process_turn(sid, "मला english school थांब्यावर जायचं आहे", language="mr-IN")
        assert res["intent"] not in ("language_choice_en", "language_switch_en")
        updated = ctx_mgr.get_context(sid)
        assert updated is not None
        assert updated.language == "mr-IN"

    def test_explicit_english_choice_on_turn1_still_works(
        self, ctx_mgr: ContextEngine
    ):
        sid = "p2_english_choice_turn1"
        ctx = ctx_mgr.get_or_create_context(sid, language="mr-IN")
        ctx.awaiting_language_selection = True
        ctx_mgr.save_context(ctx)

        res = ctx_mgr.process_turn(sid, "English", language="mr-IN")
        assert res["intent"] == "language_choice_en"
        assert ctx_mgr.get_context(sid).language == "en-IN"

    def test_language_detector_boundaries_and_roman_marathi(self):
        # Devanagari "से" inside "पैसे" must NOT classify Marathi text as Hindi
        assert language_detector.detect("पैसे कट झाले").language == "mr-IN"
        # "ahead" contains substring "ahe" -> must NOT force Marathi on English sentence
        assert language_detector.detect("which bus goes ahead from cbs").language == "en-IN"
        # Roman Marathi fare question
        assert language_detector.detect("tikit kiti ahe").language == "mr-IN"


class TestContextPreservationAndPermissionDisputes:
    def test_location_declaration_preserves_pending_destination(
        self, ctx_mgr: ContextEngine
    ):
        sid = "p2_dest_first_loc_second"
        r1 = ctx_mgr.process_turn(sid, "मला नाशिक रोडला जायचंय", language="mr-IN")
        assert r1["is_terminated"] is False
        ctx = ctx_mgr.get_context(sid)
        assert ctx is not None
        assert ctx.destination is not None
        assert "नाशिक रोड" in ctx.destination or "nashik" in ctx.destination.lower()

        r2 = ctx_mgr.process_turn(sid, "मी आता केबीटी सर्कल जवळ उभा आहे", language="mr-IN")
        assert r2["is_terminated"] is False
        ctx2 = ctx_mgr.get_context(sid)
        assert ctx2 is not None
        assert ctx2.destination is not None
        assert ctx2.route_search_completed is True

    def test_permission_refusal_routes_to_complaint_not_pass_catalog(
        self, ctx_mgr: ContextEngine
    ):
        sid = "p2_permission_refusal"
        res = ctx_mgr.process_turn(sid, "बस पास बदलण्याची परमिशन नाही.", language="mr-IN")
        assert res["intent"] == "helpline_complaint"
        assert "₹११०" not in res["response_text"]
        assert "₹२,१००" not in res["response_text"]

    def test_pass_lost_question_does_not_misroute_to_helpline(
        self, ctx_mgr: ContextEngine
    ):
        sid = "p2_pass_lost"
        res = ctx_mgr.process_turn(sid, "माझा बस पास हरवला तर काय करू?", language="mr-IN")
        assert res["intent"] != "helpline_complaint"


class TestRomanMarathiHinglishAndNormalization:
    def test_roman_marathi_fare(self, ctx_mgr: ContextEngine):
        res = ctx_mgr.process_turn("p2_roman_fare", "tikit kiti ahe?", language="mr-IN")
        assert res["intent"] == "fare"

    def test_roman_marathi_lost_bag(self, ctx_mgr: ContextEngine):
        res = ctx_mgr.process_turn("p2_roman_bag", "mazya bag bas madhe rahili", language="mr-IN")
        assert res["intent"] == "helpline_complaint"

    def test_roman_marathi_od_route_search(self, ctx_mgr: ContextEngine):
        res = ctx_mgr.process_turn(
            "p2_roman_od", "cbs te nashik road bus kadhi ahe", language="mr-IN"
        )
        assert res["intent"] == "route_search"

    def test_hinglish_lost_mobile(self, ctx_mgr: ContextEngine):
        res = ctx_mgr.process_turn("p2_hinglish_lost", "mera mobile bus me kho gaya", language="hi-IN")
        assert res["intent"] == "helpline_complaint"

    def test_first_bus_not_falsely_flagged_intercity(
        self, ctx_mgr: ContextEngine
    ):
        assert detect_intercity_destination("kal subah first bus kab hai") is None
        res = ctx_mgr.process_turn("p2_first_bus", "kal subah first bus kab hai", language="hi-IN")
        assert res["intent"] != "intercity_out_of_domain"

    def test_last_bus_not_rewritten_to_pass_bus(self):
        assert "need pass" not in normalize_stt_phonetics("last bus kadhi ahe").lower()


class TestRepeatedQueryLoopBreaker:
    def test_consecutive_duplicate_query_varies_response(
        self, ctx_mgr: ContextEngine
    ):
        sid = "p2_dup_loop"
        r1 = ctx_mgr.process_turn(sid, "सीबीएस ते द्वारका बस सांगा", language="mr-IN")
        r2 = ctx_mgr.process_turn(sid, "सीबीएस ते द्वारका बस सांगा", language="mr-IN")
        assert r1["response_text"]
        assert r2["response_text"]
        assert r2["response_text"] != r1["response_text"]

    def test_explicit_repeat_still_echoes_previous_response(
        self, ctx_mgr: ContextEngine
    ):
        sid = "p2_explicit_repeat"
        r1 = ctx_mgr.process_turn(sid, "१३१ नंबर बस कुठे जाते", language="mr-IN")
        r2 = ctx_mgr.process_turn(sid, "परत सांगा", language="mr-IN")
        assert r2["intent"] == "repeat"
        assert r1["response_text"] in r2["response_text"]
