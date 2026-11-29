import time
import pytest
from backend.app.services.conversation_context import context_engine
from backend.app.services.citylinc_knowledge import normalize_stt_phonetics


def test_cross_call_memory_reconnection_flow():
    """
    Validates Phase 7 Cross-Call Memory:
    1. Caller places Call 1 and inquires about CBS to Nashik Road.
    2. Call 1 is disconnected (carrier timeout / network drop).
    3. Caller memory is cached with 30-minute rolling TTL.
    4. Caller places Call 2 from the same phone number within 30 minutes.
    5. Bot recognizes returning caller and generates Smart Reconnection Greeting.
    6. Returning caller asks follow-up query without restating origin or destination.
    """
    phone = "+919373900079"
    session_1 = "call_1_provider_sid_123"

    # Call 1: user asks for CBS to Nashik Road
    ctx_1 = context_engine.get_or_create_context(session_1, language="mr-IN")
    q1 = normalize_stt_phonetics("मला सीबीएस ते नाशिक रोड जायचं आहे.")
    r1 = context_engine.process_turn(session_1, q1, language="mr-IN")
    assert ctx_1.origin is not None
    assert ctx_1.destination is not None
    assert "दोनशे दोन" in r1["speech_text"] or "202" in r1["speech_text"] or "उपलब्ध" in r1["speech_text"]

    # Call 1 disconnects: context is saved to caller memory
    context_engine.save_caller_memory(phone, session_1)
    context_engine.clear_context(session_1)  # Clear session 1 table

    # Call 2 connects 30 seconds later from same phone number
    session_2 = "call_2_provider_sid_456"
    returning_ctx = context_engine.attach_returning_context(phone, session_2)
    assert returning_ctx is not None
    assert returning_ctx.session_id == session_2
    assert "सीबीएस" in returning_ctx.origin or "CBS" in returning_ctx.origin
    assert "नाशिक रोड" in returning_ctx.destination or "Nashik Road" in returning_ctx.destination

    # Check Smart Reconnection Greeting
    reconnect_greeting = context_engine.generate_reconnection_greeting(returning_ctx, lang="mr-IN")
    assert "कट झाला होता" in reconnect_greeting or "विचारत होता" in reconnect_greeting
    assert "तिथूनच पुढे बोलायचे का" in reconnect_greeting or "पुढे" in reconnect_greeting

    # Caller affirms: "होय"
    r2_aff = context_engine.process_turn(session_2, "होय", language="mr-IN")
    assert "प्रवासाबाबत बोलत आहात" in r2_aff["speech_text"] or "वेळ जाणून घ्यायची" in r2_aff["speech_text"]

    # Caller asks next bus timing without naming stops: "पुढची बस कधी आहे?"
    r2_timing = context_engine.process_turn(session_2, "पुढची बस कधी आहे?", language="mr-IN")
    assert r2_timing["intent"] in ("next_bus", "timetable")
    assert len(r2_timing["speech_text"]) > 10
    # Must answer timing for CBS -> Nashik Road (Route 202/203) without asking where they want to go
    assert "कुठून कुठे" not in r2_timing["speech_text"]


def test_cross_call_memory_fare_inquiry_flow():
    """
    Validates cross-call memory for bus pass inquiries:
    1. Caller discusses student bus pass in Call 1.
    2. Call drops.
    3. Call 2 connects: greets caller about bus pass inquiry.
    """
    phone = "+919876543210"
    session_1 = "call_pass_sid_001"

    ctx_1 = context_engine.get_or_create_context(session_1, language="mr-IN")
    q1 = normalize_stt_phonetics("मला स्टुडंट पास काढायचा आहे, त्याबद्दल माहिती द्या.")
    r1 = context_engine.process_turn(session_1, q1, language="mr-IN")
    assert r1["intent"] == "fare"

    # Disconnect
    context_engine.save_caller_memory(phone, session_1)
    context_engine.clear_context(session_1)

    # Reconnect
    session_2 = "call_pass_sid_002"
    returning_ctx = context_engine.attach_returning_context(phone, session_2)
    assert returning_ctx is not None
    assert returning_ctx.last_intent == "fare"

    greeting = context_engine.generate_reconnection_greeting(returning_ctx, lang="mr-IN")
    assert "बस पास" in greeting
    assert "कट झाला होता" in greeting


def test_cross_call_memory_expiration():
    """Verifies that caller context older than TTL (1800s) expires and is ignored."""
    phone = "+919111222333"
    session = "expired_sid_999"

    ctx = context_engine.get_or_create_context(session, language="mr-IN")
    ctx.origin = "गंगापूर नाका"
    ctx.destination = "शालिमार"
    context_engine.save_caller_memory(phone, session)

    # Artificially age the context beyond 1800 seconds (e.g. 1900 seconds)
    context_engine.caller_memory[phone].last_active = time.time() - 1900

    # Attempt to retrieve returning context
    res = context_engine.get_returning_caller_context(phone, max_age_seconds=1800)
    assert res is None  # Must expire cleanly


def test_cross_call_memory_negation_purge_flow():
    """
    Validates Conflict Fix 1:
    1. Call 1: user asks CBS to Nashik Road.
    2. Call 1 disconnects -> saved in caller memory.
    3. Call 2 connects -> reconnect greeting asking if user wants to continue CBS to Nashik Road.
    4. User says 'No.' / 'नाही' rejecting the previous trip.
    5. Active journey is cleared AND caller memory is purged.
    6. Call 2 disconnects.
    7. Call 3 connects -> MUST NOT ask about CBS to Nashik Road again!
    """
    phone = "+919422001122"
    session_1 = "call_1_trip_sid"

    # Call 1: establishes CBS -> Nashik Road
    ctx_1 = context_engine.get_or_create_context(session_1, language="mr-IN")
    ctx_1.caller_phone = phone
    context_engine.process_turn(session_1, "मला सीबीएस ते नाशिक रोड जायचं आहे.", language="mr-IN")
    assert ctx_1.origin is not None
    assert ctx_1.destination is not None

    # Call 1 disconnects
    context_engine.save_caller_memory(phone, session_1)
    context_engine.clear_context(session_1)

    # Call 2 connects: returning caller detected
    session_2 = "call_2_reconnect_sid"
    ret_ctx = context_engine.attach_returning_context(phone, session_2)
    assert ret_ctx is not None
    assert ret_ctx.caller_phone == phone

    # Greeting offers to continue
    greeting = context_engine.generate_reconnection_greeting(ret_ctx, lang="mr-IN")
    assert "सीबीएस" in greeting
    assert "नाशिक रोड" in greeting

    # User explicitly says "No." (or "नाही")
    neg_resp = context_engine.process_turn(session_2, "No.", language="mr-IN")
    assert neg_resp["intent"] == "negation"

    # Journey context must be cleared from session 2
    ctx_2 = context_engine.get_context(session_2)
    assert ctx_2.origin is None
    assert ctx_2.destination is None

    # Call 2 disconnects
    context_engine.save_caller_memory(phone, session_2)
    context_engine.clear_context(session_2)

    # Call 3 connects: caller memory MUST BE EMPTY for this phone number!
    session_3 = "call_3_fresh_sid"
    res_3 = context_engine.attach_returning_context(phone, session_3)
    assert res_3 is None  # Old trip was successfully purged!


def test_granular_bus_pass_queries():
    """Validates Conflict Fix 2: Granular pass responses instead of dumping full catalog."""
    sid = "test_pass_granular_sid"
    context_engine.get_or_create_context(sid, language="mr-IN")

    # 1. 1-Day Pass (user asks: 'एका दिवसाचा ओपन एंडेड पास काढायचा आहे.')
    r1 = context_engine.process_turn(sid, "एका दिवसाचा ओपन एंडेड पास काढायचा आहे.", language="mr-IN")
    assert r1["intent"] == "fare"
    assert "१ दिवसाचा अमर्यादित ओपन पास" in r1["speech_text"] or "110" in r1["speech_text"] or "एकशे दहा" in r1["speech_text"]
    # Must NOT dump quarterly or half-yearly pass
    assert "त्रैमासिक" not in r1["speech_text"]
    assert "अर्धवार्षिक" not in r1["speech_text"]

    # 2. 1-Day Pass variant ('एका दिवसाचा पास काढायचा आहे.')
    r2 = context_engine.process_turn(sid, "एका दिवसाचा पास काढायचा आहे.", language="mr-IN")
    assert "१ दिवसाचा अमर्यादित ओपन पास" in r2["speech_text"] or "एकशे दहा" in r2["speech_text"]

    # 3. Monthly Pass ('मासिक पास कितीचा आहे?')
    r3 = context_engine.process_turn(sid, "मासिक पास कितीचा आहे?", language="mr-IN")
    assert "३० दिवसांचा मासिक पास" in r3["speech_text"] or "दोन हजार शंभर" in r3["speech_text"]
    assert "त्रैमासिक" not in r3["speech_text"]

    # 4. Weekly Pass ('७ दिवसांचा पास सांगा')
    r4 = context_engine.process_turn(sid, "७ दिवसांचा पास सांगा", language="mr-IN")
    assert "७ दिवसांचा" in r4["speech_text"] or "पाचशे तीस" in r4["speech_text"]


def test_number_formatter_comma_pronunciation():
    """Validates Conflict Fix 3: Indian comma numbers are pronounced correctly, not broken into pieces."""
    from backend.app.services.number_formatter import format_text_for_speech

    # Test ₹2,100 -> 'दोन हजार शंभर रुपये' (NOT 'दोन रुपये,१००')
    t1 = format_text_for_speech("मासिक पास ₹२,१०० आहे.", lang="mr-IN")
    assert "दोन हजार शंभर रुपये" in t1
    assert "दोन रुपये,१००" not in t1
    assert "दोन रुपये" not in t1

    # Test ₹5,250 -> 'पाच हजार दोनशे पन्नास रुपये' (NOT 'पाच रुपये,२५०')
    t2 = format_text_for_speech("त्रैमासिक पास ₹५,२५० आहे.", lang="mr-IN")
    assert "पाच हजार दोनशे पन्नास रुपये" in t2
    assert "पाच रुपये" not in t2

    # Test ₹9,450 -> 'नऊ हजार चारशे पन्नास रुपये'
    t3 = format_text_for_speech("अर्धवार्षिक पास ₹९,४५० आहे.", lang="mr-IN")
    assert "नऊ हजार चारशे पन्नास रुपये" in t3


def test_universal_particles_preserve_context_language():
    """Validates Conflict Fix 4: Universal particles ('No.', 'Yes', 'Ok') do not flip session language."""
    from backend.app.services.language_detector import language_detector

    # "No." in Marathi conversation MUST remain mr-IN
    d1 = language_detector.detect(text="No.", context_language="mr-IN")
    assert d1.language == "mr-IN"

    # "Yes" in Marathi conversation MUST remain mr-IN
    d2 = language_detector.detect(text="Yes", context_language="mr-IN")
    assert d2.language == "mr-IN"

    # "Ok" in Hindi conversation MUST remain hi-IN
    d3 = language_detector.detect(text="Ok", context_language="hi-IN")
    assert d3.language == "hi-IN"


def test_turn7_and_turn8_real_call_regression():
    """
    Validates Live Call 0d4d21ed4884fe86b911bc6932c51abp Regression:
    - Turn 7: 'एका दिवसात पास काढायचा आहे असं बोललंय मी' must match 1-Day Pass (NOT 7-Day pass via 'दिवसात' -> 'सात').
    - Turn 8: 'अरे, एक दिवसाचा पास काढायचा आहे मला' must NOT parse 'मला' as destination suffix '...ला'
      and must return 1-Day Pass info instead of failing route search for 'एक दिवसाचा पास काढायचा आहे म'.
    """
    from backend.app.services.conversation_context import context_engine
    import uuid

    sid = str(uuid.uuid4())

    # Turn 7 Regression
    res_t7 = context_engine.process_turn(sid, "एका दिवसात पास काढायचा आहे असं बोललंय मी", language="mr-IN")
    assert res_t7["intent"] == "fare"
    assert "१ दिवसाचा" in res_t7["speech_text"] or "११०" in res_t7["speech_text"] or "एकशे दहा" in res_t7["speech_text"]
    assert "७ दिवसांचा" not in res_t7["speech_text"]
    assert "५३०" not in res_t7["speech_text"]

    # Turn 8 Regression
    res_t8 = context_engine.process_turn(sid, "अरे, एक दिवसाचा पास काढायचा आहे मला", language="mr-IN")
    assert res_t8["intent"] == "fare"
    assert "१ दिवसाचा" in res_t8["speech_text"] or "११०" in res_t8["speech_text"] or "एकशे दहा" in res_t8["speech_text"]
    assert "हे ठिकाण सापडले नाही" not in res_t8["speech_text"]

    # Trailing pronoun destination test
    sid2 = str(uuid.uuid4())
    res_dest = context_engine.process_turn(sid2, "नाशिक रोडला जायचं आहे मला", language="mr-IN")
    assert res_dest["intent"] == "route_search"
    ctx2 = context_engine.get_context(sid2)
    assert ctx2.destination == "नाशिक रोड"


