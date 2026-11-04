"""
Tests for CityLinc Real-World Conversation Intelligence Audit & Fix (Phase 4.9).
Validates:
1. Full 16-Intent Deterministic Classification Taxonomy
2. Conversation Flow & Dialogue State Transitions (Examples A-G verbatim)
3. Language Preservation (Marathi callers never receive Hindi responses)
4. Bounded Clarification Policy (Turns 1 and 2+)
5. Topic Switching & Negation Corrections
"""
import pytest
from backend.app.services.conversation_context import context_engine, SessionTransitContext
from backend.app.services.language_detector import language_detector


class TestIntentTaxonomy:
    """Verifies deterministic recognition across all 16 canonical intent categories."""

    def test_greeting(self):
        ctx = context_engine.get_or_create_context("test_greet", "mr-IN")
        assert context_engine.detect_intent("नमस्कार", ctx) == "GREETING"
        assert context_engine.detect_intent("नमस्ते", ctx) == "GREETING"
        assert context_engine.detect_intent("Hello", ctx) == "GREETING"

    def test_general_conversation(self):
        ctx = context_engine.get_or_create_context("test_chitchat", "mr-IN")
        assert context_engine.detect_intent("काय चाललंय?", ctx) == "GENERAL_CONVERSATION"
        assert context_engine.detect_intent("कसे आहात?", ctx) == "GENERAL_CONVERSATION"
        assert context_engine.detect_intent("क्या हाल है?", ctx) == "GENERAL_CONVERSATION"
        assert context_engine.detect_intent("How are you?", ctx) == "GENERAL_CONVERSATION"

    def test_service_information(self):
        ctx = context_engine.get_or_create_context("test_service_info", "mr-IN")
        assert context_engine.detect_intent("तुमची बस सेवा काय आहे?", ctx) == "SERVICE_INFORMATION"
        assert context_engine.detect_intent("सिटीलिंक काय आहे?", ctx) == "SERVICE_INFORMATION"
        assert context_engine.detect_intent("बस सेवा कधी सुरू होते?", ctx) == "SERVICE_INFORMATION"
        assert context_engine.detect_intent("What is CityLinc?", ctx) == "SERVICE_INFORMATION"

    def test_bus_availability(self):
        ctx = context_engine.get_or_create_context("test_avail", "mr-IN")
        assert context_engine.detect_intent("आज बस चालू आहेत का?", ctx) == "BUS_AVAILABILITY_ENQUIRY"
        assert context_engine.detect_intent("बसेस सुरू आहेत का?", ctx) == "BUS_AVAILABILITY_ENQUIRY"
        assert context_engine.detect_intent("क्या आज बसें चल रही हैं?", ctx) == "BUS_AVAILABILITY_ENQUIRY"
        assert context_engine.detect_intent("Are buses running today?", ctx) == "BUS_AVAILABILITY_ENQUIRY"

    def test_complaint(self):
        ctx = context_engine.get_or_create_context("test_complaint", "mr-IN")
        assert context_engine.detect_intent("मला एक तक्रार करायची आहे.", ctx) == "COMPLAINT"
        assert context_engine.detect_intent("शिकायत दर्ज करनी है", ctx) == "COMPLAINT"
        assert context_engine.detect_intent("I want to file a complaint", ctx) == "COMPLAINT"

    def test_lost_and_found(self):
        ctx = context_engine.get_or_create_context("test_lost", "mr-IN")
        assert context_engine.detect_intent("माझी बॅग बसमध्ये विसरली.", ctx) == "LOST_AND_FOUND"
        assert context_engine.detect_intent("मेरा बैग बस में छूट गया", ctx) == "LOST_AND_FOUND"
        assert context_engine.detect_intent("I lost my bag in the bus", ctx) == "LOST_AND_FOUND"

    def test_accessibility_enquiry(self):
        ctx = context_engine.get_or_create_context("test_access", "mr-IN")
        assert context_engine.detect_intent("अपंगांसाठी काही सुविधा आहे का?", ctx) == "ACCESSIBILITY_ENQUIRY"
        assert context_engine.detect_intent("दिव्यांगों के लिए क्या सुविधा है?", ctx) == "ACCESSIBILITY_ENQUIRY"
        assert context_engine.detect_intent("Is there wheelchair access on buses?", ctx) == "ACCESSIBILITY_ENQUIRY"

    def test_stop_location_enquiry(self):
        ctx = context_engine.get_or_create_context("test_stop_loc", "mr-IN")
        assert context_engine.detect_intent("CBS कुठे आहे?", ctx) == "STOP_LOCATION_ENQUIRY"
        assert context_engine.detect_intent("नासिक रोड स्टेशन कहाँ है?", ctx) == "STOP_LOCATION_ENQUIRY"
        assert context_engine.detect_intent("Where is Nimani bus stop?", ctx) == "STOP_LOCATION_ENQUIRY"

    def test_route_enquiry(self):
        ctx = context_engine.get_or_create_context("test_route_enq", "mr-IN")
        assert context_engine.detect_intent("पंचवटीला कोणती बस जाते?", ctx) == "ROUTE_ENQUIRY"
        assert context_engine.detect_intent("सीबीएस के लिए कौन सी बस जाती है?", ctx) == "ROUTE_ENQUIRY"
        assert context_engine.detect_intent("Which bus goes to Nashik Road?", ctx) == "ROUTE_ENQUIRY"

    def test_bus_timing_enquiry(self):
        ctx = context_engine.get_or_create_context("test_timing", "mr-IN")
        assert context_engine.detect_intent("आधी मला बसची वेळ सांगा.", ctx) == "BUS_TIMING_ENQUIRY"
        assert context_engine.detect_intent("पुढची बस कधी आहे?", ctx) in ("TIMETABLE_QUERY", "BUS_TIMING_ENQUIRY")
        assert context_engine.detect_intent("When is the next bus?", ctx) in ("TIMETABLE_QUERY", "BUS_TIMING_ENQUIRY")

    def test_fare_enquiry(self):
        ctx = context_engine.get_or_create_context("test_fare", "mr-IN")
        assert context_engine.detect_intent("CBS ते पंचवटी भाडं किती आहे?", ctx) == "FARE_QUERY"
        assert context_engine.detect_intent("किराया कितना है?", ctx) == "FARE_QUERY"
        assert context_engine.detect_intent("What is the bus fare?", ctx) == "FARE_QUERY"

    def test_journey_planning_full_od(self):
        ctx = context_engine.get_or_create_context("test_full_od", "mr-IN")
        assert context_engine.detect_intent("निमाणी ते सीबीएस बस सांगा", ctx) == "ROUTE_QUERY"
        assert context_engine.detect_intent("I want to go from CBS to Nashik Road", ctx) == "ROUTE_QUERY"

    def test_goodbye(self):
        ctx = context_engine.get_or_create_context("test_bye", "mr-IN")
        assert context_engine.detect_intent("धन्यवाद बाय", ctx) == "GOODBYE"
        assert context_engine.detect_intent("अलविदा", ctx) == "GOODBYE"
        assert context_engine.detect_intent("Goodbye", ctx) == "GOODBYE"

    def test_language_change(self):
        ctx = context_engine.get_or_create_context("test_lang_chg", "mr-IN")
        assert context_engine.detect_intent("हिंदी में बात करो", ctx) == "LANGUAGE_CHANGE"
        assert context_engine.detect_intent("मराठीत बोला", ctx) == "LANGUAGE_CHANGE"
        assert context_engine.detect_intent("Speak in English", ctx) == "LANGUAGE_CHANGE"


class TestExamplesVerbatim:
    """Tests Examples A through G specified in the conversation intelligence requirements."""

    def test_example_a_greeting_and_smalltalk(self):
        """Example A: 'नमस्कार, कसे आहात?' -> Polite friendly greeting/chitchat."""
        sess_id = "test_ex_a"
        context_engine.clear_context(sess_id)
        res = context_engine.process_turn(sess_id, "नमस्कार, कसे आहात?", language="mr-IN")
        assert res["handled_deterministically"] is True
        assert any(w in res["response_text"] for w in ["छान", "नमस्कार", "मदत"])
        # Must not ask for origin/destination
        assert "कुठून कुठे" not in res["response_text"]

    def test_example_b_service_info(self):
        """Example B: 'तुमची बस सेवा काय आहे?' -> Informative CityLinc profile."""
        sess_id = "test_ex_b"
        context_engine.clear_context(sess_id)
        res = context_engine.process_turn(sess_id, "तुमची बस सेवा काय आहे?", language="mr-IN")
        assert res["handled_deterministically"] is True
        assert "सिटीलिंक" in res["response_text"]
        assert "कुठून कुठे" not in res["response_text"]

    def test_example_c_bus_availability(self):
        """Example C: 'आज बस चालू आहेत का?' -> Availability status."""
        sess_id = "test_ex_c"
        context_engine.clear_context(sess_id)
        res = context_engine.process_turn(sess_id, "आज बस चालू आहेत का?", language="mr-IN")
        assert res["handled_deterministically"] is True
        assert "सुरू आहे" in res["response_text"] or "चालू आहे" in res["response_text"] or "सुरू आहेत" in res["response_text"] or "चालू आहेत" in res["response_text"]
        assert "कुठून कुठे" not in res["response_text"]

    def test_example_d_destination_without_origin(self):
        """Example D: 'मला पंचवटीला जायचं आहे' -> Set destination, ask for origin."""
        sess_id = "test_ex_d"
        context_engine.clear_context(sess_id)
        res = context_engine.process_turn(sess_id, "मला पंचवटीला जायचं आहे", language="mr-IN")
        assert res["handled_deterministically"] is True
        ctx = context_engine.get_context(sess_id)
        assert ctx.destination is not None
        assert ctx.conversation_state == "AWAITING_ORIGIN"
        assert "पंचवटी" in res["response_text"]
        assert "कुठून निघणार" in res["response_text"] or "प्रवास सुरू" in res["response_text"]

    def test_example_e_route_enquiry(self):
        """Example E: 'पंचवटीला कोणती बस जाते?' -> Identifies destination, asks boarding location."""
        sess_id = "test_ex_e"
        context_engine.clear_context(sess_id)
        res = context_engine.process_turn(sess_id, "पंचवटीला कोणती बस जाते?", language="mr-IN")
        assert res["handled_deterministically"] is True
        assert res["intent"] == "ROUTE_ENQUIRY"
        ctx = context_engine.get_context(sess_id)
        assert ctx.conversation_state == "AWAITING_ORIGIN"
        assert "पंचवटी" in res["response_text"]
        assert "ठिकाणाहून बस पकडणार" in res["response_text"] or "कुठून निघणार" in res["response_text"]

    def test_example_f_fare_enquiry(self):
        """Example F: 'CBS ते पंचवटी भाडं किती आहे?' -> Computes and provides fare."""
        sess_id = "test_ex_f"
        context_engine.clear_context(sess_id)
        res = context_engine.process_turn(sess_id, "CBS ते पंचवटी भाडं किती आहे?", language="mr-IN")
        assert res["handled_deterministically"] is True
        assert "भाडे" in res["response_text"] or "₹" in res["response_text"]
        # Must not ask for origin/destination since both were provided
        assert "कुठून कुठे" not in res["response_text"]

    def test_example_g_topic_switch_to_timing(self):
        """Example G: After asking for destination, caller switches: 'आधी मला बसची वेळ सांगा.'"""
        sess_id = "test_ex_g"
        context_engine.clear_context(sess_id)
        # Turn 1: Caller mentions Panchavati
        context_engine.process_turn(sess_id, "मला पंचवटीला जायचं आहे", language="mr-IN")
        ctx = context_engine.get_context(sess_id)
        assert ctx.conversation_state == "AWAITING_ORIGIN"

        # Turn 2: Topic switch to timing
        res = context_engine.process_turn(sess_id, "आधी मला बसची वेळ सांगा.", language="mr-IN")
        assert res["handled_deterministically"] is True
        assert "वेळ" in res["response_text"]
        assert "पंचवटी" in res["response_text"]
        assert "कुठून कुठे" not in res["response_text"]


class TestLanguageIntegrity:
    """Verifies that Marathi calls never silently switch to Hindi fallback speech."""

    def test_marathi_colloquial_speech_detected_as_marathi(self):
        """Production transcript that previously flipped to Hindi: 'मला फक्त आता मी फक्त आता तिकडे सरकार जडू ब बाया.'"""
        raw_text = "मला फक्त आता मी फक्त आता तिकडे सरकार जडू ब बाया."
        # Even if Sarvam STT mistakenly returns language_code="hi-IN"
        det = language_detector.detect(raw_text, stt_language="hi-IN", context_language="mr-IN")
        assert det.language == "mr-IN"
        assert det.confidence > 0.8

    def test_marathi_caller_clarification_in_marathi(self):
        """When Marathi utterance is unclear, clarification response must be Marathi."""
        sess_id = "test_mr_clarif"
        context_engine.clear_context(sess_id)
        # Unclear input
        res = context_engine.process_turn(sess_id, "मला फक्त आता मी फक्त आता तिकडे सरकार जडू ब बाया.", language="mr-IN")
        assert res["intent"] == "CLARIFICATION"
        # Must NOT contain Hindi markers (मुझे, समझ, नहीं, आया)
        assert "मुझे" not in res["response_text"]
        assert "नहीं आया" not in res["response_text"]
        # Must be in Marathi
        assert "माफ करा" in res["response_text"] or "ऐकू आले नाही" in res["response_text"]


class TestBoundedClarificationPolicy:
    """Verifies bounded clarification policy: max 2 attempts then offers menu & helpline."""

    def test_two_consecutive_clarifications_offer_menu_and_helpline(self):
        sess_id = "test_bounded_clarif"
        context_engine.clear_context(sess_id)

        # Attempt 1: Incomprehensible utterance
        res1 = context_engine.process_turn(sess_id, "क्षज्ञश्र त्रज्ञ", language="mr-IN")
        assert res1["intent"] == "CLARIFICATION"
        assert "माफ करा, मला स्पष्ट ऐकू आले नाही" in res1["response_text"]

        # Attempt 2: Another incomprehensible utterance
        res2 = context_engine.process_turn(sess_id, "अ आ इ ई उ ऊ", language="mr-IN")
        assert res2["intent"] == "CLARIFICATION"
        assert "१८००-२२-५५५५" in res2["response_text"] or "1800-22-5555" in res2["response_text"]
        assert "अडचण येत आहे" in res2["response_text"]

        # State must be reset to INITIAL
        ctx = context_engine.get_context(sess_id)
        assert ctx.conversation_state == "INITIAL"
        assert ctx.clarification_count == 0
