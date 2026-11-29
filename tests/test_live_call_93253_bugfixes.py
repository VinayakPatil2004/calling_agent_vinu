"""
Regression test suite for live telephony call +919325300079:
1. Bus pass inflected query 'मला पासबद्दल इन्फॉर्मेशन दे' classified as fare / genuine pass (not ambient_noise/silent).
2. Question 'आता मागची बस कोणती विचारली तुला?' recognized as conversation_recall (not hijacked as destination).
3. Telephony STT phonetic misrecognition 'सिरीयस' normalized to 'सीबीएस' and resolves route from KBT Circle.
4. When destination route fails on unknown place, context destination does not lock or trap caller on 'Yes'.
"""
import pytest
from backend.app.services.conversation_context import context_engine
from backend.app.services.citylinc_knowledge import normalize_stt_phonetics


def test_bus_pass_inflected_queries_not_ambient():
    """Verify 'मला पासबद्दल इन्फॉर्मेशन दे' is detected as fare/transit pass and transit relevant."""
    session_id = "test_pass_inflected_01"
    ctx = context_engine.get_or_create_context(session_id)
    ctx.language = "mr-IN"

    queries = [
        "मला पासबद्दल इन्फॉर्मेशन दे",
        "मला पासबद्दल माहिती हवी आहे",
        "मला पासविषयी सांगा",
        "पास कसा काढायचा",
        "मला पाससाठी किती पैसे लागतील",
    ]

    for q in queries:
        assert context_engine.is_genuine_bus_pass_query(q) is True, f"Failed genuine pass query: {q}"
        assert context_engine.is_transit_relevant(q, ctx=ctx) is True, f"Failed transit relevance: {q}"
        intent = context_engine.detect_intent(q, ctx)
        assert intent == "fare", f"Expected fare intent for '{q}', got '{intent}'"


def test_question_not_hijacked_as_destination():
    """Verify conversational questions like 'आता मागची बस कोणती विचारली तुला?' do not hijack destination."""
    session_id = "test_recall_question_01"
    ctx = context_engine.get_or_create_context(session_id)
    ctx.origin = "kbt circle"
    ctx.origin_display = "KBT Circle"
    ctx.destination = "cbs"
    ctx.destination_display = "CBS"
    ctx.language = "mr-IN"

    q = "आता मागची बस कोणती विचारली तुला?"
    extracted_dest = context_engine._extract_single_destination(q)
    assert extracted_dest is None, f"Destination should NOT be extracted from question, got '{extracted_dest}'"

    intent = context_engine.detect_intent(q, ctx)
    assert intent == "conversation_recall", f"Expected conversation_recall, got '{intent}'"

    res = context_engine.process_turn(session_id, q, language="mr-IN")
    assert res["intent"] == "conversation_recall"
    assert "KBT Circle" in res["response_text"] or "CBS" in res["response_text"] or "आठवते" in res["response_text"]


def test_sirius_phonetic_normalization_to_cbs():
    """Verify telephony mishearing 'सिरीयस' / 'सिरियस' maps phonetically to CBS."""
    inputs = [
        "मला सिरीयस जायचं आहे",
        "मला सिरियस जायचं आहे",
        "सिरीयसला",
        "सिरीयस वरून"
    ]
    for inp in inputs:
        norm = normalize_stt_phonetics(inp)
        assert "सीबीएस" in norm, f"Failed to normalize '{inp}' to include 'सीबीएस', got '{norm}'"

    # Test route lookup with 'मला सिरीयस जायचं आहे' from KBT Circle
    session_id = "test_sirius_cbs_route_01"
    ctx = context_engine.get_or_create_context(session_id)
    context_engine.process_turn(session_id, "मी आता केबीटी सर्कल जवळ उभा आहे.", language="mr-IN")

    res = context_engine.process_turn(session_id, "मला सिरीयस जायचं आहे.", language="mr-IN")
    assert res["intent"] == "route_search"
    # KBT Circle to CBS route should succeed (either direct or transfer)
    assert "CBS" in res["response_text"] or "सीबीएस" in res["response_text"] or "मार्ग" in res["response_text"]
    assert "सापडले नाही" not in res["response_text"]


def test_destination_does_not_lock_on_unresolvable_place():
    """Verify that unresolvable destination does not lock in context, preventing infinite affirmation loop."""
    session_id = "test_no_lock_loop_01"
    ctx = context_engine.get_or_create_context(session_id)
    context_engine.process_turn(session_id, "मी आता केबीटी सर्कल जवळ उभा आहे.", language="mr-IN")
    assert ctx.origin is not None

    # Unknown nonsense place
    res1 = context_engine.process_turn(session_id, "मला झ्झ्झ्झ् जायचं आहे.", language="mr-IN")
    assert "सापडले नाही" in res1["response_text"]
    assert ctx.destination is None, f"Destination should be None after unresolvable search, got {ctx.destination}"

    # Caller says 'Yes' / 'हो'
    res2 = context_engine.process_turn(session_id, "Yes", language="mr-IN")
    assert res2["intent"] == "acknowledgment"
    # Must NOT mention the unresolvable place
    assert "झ्झ्झ्झ्" not in res2["response_text"]
    # Should politely ask where user wants to go from KBT Circle
    assert "केबीटी" in res2["response_text"] or "KBT" in res2["response_text"] or "कोठे जायचे" in res2["response_text"]


def test_pass_issuance_where_to_buy_followup():
    """Verify follow-up inquiries like 'कुठून काढू मी? कसा काढू?' correctly explain issuance from conductor / CBS counters."""
    session_id = "test_pass_issuance_flow"
    ctx = context_engine.get_or_create_context(session_id)

    # Turn 1: 1-Day pass inquiry
    res1 = context_engine.process_turn(session_id, "1 दिवसाचा पास काढायचा आहे.", language="mr-IN")
    assert "₹११०" in res1["response_text"] or "110" in res1["response_text"]

    # Turn 2: Where to buy
    res2 = context_engine.process_turn(session_id, "कुठून काढू मी? कसा काढू?", language="mr-IN")
    assert res2["intent"] == "fare"
    assert not res2["ignore_playback"]
    assert "वाहक" in res2["response_text"] or "कंडक्टर" in res2["response_text"] or "काउंटर" in res2["response_text"] or "सीबीएस" in res2["response_text"]

    # Turn 3: Repeated where to buy
    res3 = context_engine.process_turn(session_id, "एका दिवसाचा पास मी कुठून काढू?", language="mr-IN")
    assert res3["intent"] == "fare"
    assert not res3["ignore_playback"]
    assert "वाहक" in res3["response_text"] or "कंडक्टर" in res3["response_text"] or "काउंटर" in res3["response_text"]

    # Turn 4: Conversational follow-up
    res4 = context_engine.process_turn(session_id, "हो ते तू सांगितलं आता जस्ट ऐकलं मी, कुठून काढू?", language="mr-IN")
    assert res4["intent"] == "fare"
    assert not res4["ignore_playback"]
    assert "वाहक" in res4["response_text"] or "कंडक्टर" in res4["response_text"] or "काउंटर" in res4["response_text"]

