import pytest
from backend.app.services.conversation_context import context_engine


def test_upfront_language_selection_marathi():
    """Verifies that selecting 'मराठी' locks conversation to mr-IN throughout."""
    sid = "test_lang_lock_mr"
    ctx = context_engine.get_or_create_context(sid, language="mr-IN")
    assert ctx.awaiting_language_selection is True
    assert ctx.language_locked is False

    # Turn 1: Caller chooses 'मराठी'
    r1 = context_engine.process_turn(sid, "मराठी", language="mr-IN")
    assert r1["intent"] == "language_choice_mr"
    assert ctx.language == "mr-IN"
    assert ctx.language_locked is True
    assert ctx.awaiting_language_selection is False
    assert "मी सिटीलिंक नाशिक व्हॉइस असिस्टंट आहे" in r1["speech_text"]

    # Turn 2: Caller asks for a route
    r2 = context_engine.process_turn(sid, "मला सीबीएस ते नाशिक रोड जायचं आहे", language="mr-IN")
    assert r2["intent"] == "route_search"
    assert ctx.language == "mr-IN"

    # Turn 3: Caller tries to switch language mid-call ("हिंदीत बोला")
    r3 = context_engine.process_turn(sid, "हिंदीत बोला", language="hi-IN")
    # Must reject mid-call switch and enforce locked language
    assert r3["intent"] == "language_locked_notice"
    assert ctx.language == "mr-IN"
    assert "मराठी" in r3["speech_text"]


def test_upfront_language_selection_hindi():
    """Verifies that selecting 'हिंदी' locks conversation to hi-IN throughout."""
    sid = "test_lang_lock_hi"
    ctx = context_engine.get_or_create_context(sid, language="mr-IN")

    # Turn 1: Caller chooses 'हिंदी'
    r1 = context_engine.process_turn(sid, "हिंदी", language="hi-IN")
    assert r1["intent"] == "language_choice_hi"
    assert ctx.language == "hi-IN"
    assert ctx.language_locked is True
    assert "मैं सिटीलिंक नाशिक वॉइस असिस्टेंट हूँ" in r1["speech_text"]

    # Turn 2: Caller asks for bus pass
    r2 = context_engine.process_turn(sid, "1 दिन का पास कितने का है?", language="hi-IN")
    assert r2["intent"] == "fare"
    assert ctx.language == "hi-IN"
    assert "110" in r2["speech_text"] or "एक सौ दस" in r2["speech_text"]

    # Turn 3: Caller tries to switch to English mid-call
    r3 = context_engine.process_turn(sid, "Can you speak in English?", language="en-IN")
    assert r3["intent"] == "language_locked_notice"
    assert ctx.language == "hi-IN"


def test_upfront_language_selection_english():
    """Verifies that selecting 'English' locks conversation to en-IN throughout."""
    sid = "test_lang_lock_en"
    ctx = context_engine.get_or_create_context(sid, language="mr-IN")

    # Turn 1: Caller chooses 'English'
    r1 = context_engine.process_turn(sid, "English", language="en-IN")
    assert r1["intent"] == "language_choice_en"
    assert ctx.language == "en-IN"
    assert ctx.language_locked is True
    assert "CityLinc Nashik Voice Assistant" in r1["speech_text"]

    # Turn 2: Route inquiry
    r2 = context_engine.process_turn(sid, "bus from CBS to Nashik Road", language="en-IN")
    assert r2["intent"] == "route_search"
    assert ctx.language == "en-IN"


def test_direct_transit_query_autolocks_language():
    """
    If caller directly asks their journey on Turn 1 without saying language name,
    the system auto-locks to the query language and immediately answers the route.
    """
    sid = "test_autolock_query"
    ctx = context_engine.get_or_create_context(sid, language="mr-IN")

    r1 = context_engine.process_turn(sid, "मला सीबीएस ते नाशिक रोड जायचं आहे.", language="mr-IN")
    assert r1["intent"] == "route_search"
    assert ctx.language == "mr-IN"
    assert ctx.language_locked is True
    assert ctx.awaiting_language_selection is False
    assert "दोनशे दोन" in r1["speech_text"] or "202" in r1["speech_text"] or "उपलब्ध" in r1["speech_text"]
