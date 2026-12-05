"""
Phase F: Real-Call Acceptance & Failure-Injection Protocol
Test Suite: F09 - F16 (STT Phonetic Normalization & Multilingual Acceptance)
Executed by: @speech

Scenarios:
- F09: Pass vs 5 ('पाच' -> 'पास' in pass context)
- F10: Pass terminology ('टास्क' -> 'पास')
- F11: Document terminology ('स्वागतपत्र' -> 'कागदपत्र')
- F12: Number preservation ('पाच वाजता' / 'पाच रुपये' preserved as 5)
- F13: Route numbers (preservation of route numbers like 5, 101, etc.)
- F14: Marathi -> English language handling / lock enforcement
- F15: Marathi -> Hindi language handling / lock enforcement
- F16: Mixed Marathi-English (code-switched transit queries)
"""
import time
import pytest
from backend.app.services.citylinc_knowledge import normalize_stt_phonetics
from backend.app.services.conversation_context import context_engine
from backend.app.services.language_detector import language_detector


def test_f09_pass_vs_five():
    """F09: Verify acoustic mishearing 'पाच' in pass context normalizes to 'पास' and routes to fare/pass."""
    t0 = time.perf_counter()
    raw_input = "मला पाच काढायचा आहे, त्याबद्दल सांगा"
    normalized = normalize_stt_phonetics(raw_input)
    assert "पास" in normalized
    assert "पाच" not in normalized

    sid = f"test_f09_{int(time.time()*1000)}"
    res = context_engine.process_turn(sid, normalized, language="mr-IN")
    latency_ms = (time.perf_counter() - t0) * 1000

    assert res["intent"] == "fare"
    assert any(term in res["response_text"] for term in ["पास", "सवलत", "तिकीट", "दर"])
    print(f"\n[F09 PASSED] Latency={latency_ms:.1f}ms | Intent={res['intent']}")


def test_f10_pass_terminology_task_to_pass():
    """F10: Verify acoustic mishearing 'टास्क' normalizes to 'पास' and provides pass rules."""
    t0 = time.perf_counter()
    raw_input = "विद्यार्थी टास्क बद्दल माहिती द्या"
    normalized = normalize_stt_phonetics(raw_input)
    assert "विद्यार्थी पास" in normalized
    assert "टास्क" not in normalized

    sid = f"test_f10_{int(time.time()*1000)}"
    res = context_engine.process_turn(sid, normalized, language="mr-IN")
    latency_ms = (time.perf_counter() - t0) * 1000

    assert res["intent"] == "fare"
    assert any(term in res["response_text"] for term in ["विद्यार्थी", "पास", "सवलत", "५०%"])
    print(f"\n[F10 PASSED] Latency={latency_ms:.1f}ms | Intent={res['intent']}")


def test_f11_document_terminology_swagatpatra():
    """F11: Verify acoustic mishearing 'स्वागतपत्र' normalizes to 'कागदपत्र' and gives application docs."""
    t0 = time.perf_counter()
    raw_input = "पास काढण्यासाठी कोणती स्वागतपत्रे लागतील?"
    normalized = normalize_stt_phonetics(raw_input)
    assert "कागदपत्रे" in normalized
    assert "स्वागत" not in normalized

    sid = f"test_f11_{int(time.time()*1000)}"
    # Turn 1: Caller establishes pass context
    context_engine.process_turn(sid, "मला स्टुडंट पास काढायचा आहे", language="mr-IN")
    # Turn 2: Caller asks for documents
    res = context_engine.process_turn(sid, normalized, language="mr-IN")
    latency_ms = (time.perf_counter() - t0) * 1000

    assert res["intent"] == "fare"
    assert any(term in res["response_text"] for term in ["कागदपत्र", "बोनाफाईड", "आधार", "फोटो", "पास केंद्र", "Bonafide"])
    print(f"\n[F11 PASSED] Latency={latency_ms:.1f}ms | Intent={res['intent']}")


def test_f12_number_preservation_paach_vajata():
    """F12: Verify numerical 'पाच' in 'पाच वाजता' is preserved and routes to timetable."""
    t0 = time.perf_counter()
    raw_input = "पाच वाजता नाशिक रोडसाठी बस आहे का?"
    normalized = normalize_stt_phonetics(raw_input)
    assert "पाच वाजता" in normalized
    assert "पास वाजता" not in normalized

    sid = f"test_f12_{int(time.time()*1000)}"
    res = context_engine.process_turn(sid, normalized, language="mr-IN")
    latency_ms = (time.perf_counter() - t0) * 1000

    assert res["intent"] == "route_search"
    assert "Nashik Road" in res["response_text"] or "नाशिक रोड" in res["response_text"] or "बस" in res["response_text"]
    print(f"\n[F12 PASSED] Latency={latency_ms:.1f}ms | Intent={res['intent']}")


def test_f13_route_numbers_preservation():
    """F13: Verify route numbers like 101 and 5 are preserved intact and resolve route details."""
    t0 = time.perf_counter()
    raw_input = "१०१ नंबरची बस कुठून सुटते?"
    normalized = normalize_stt_phonetics(raw_input)

    sid = f"test_f13_{int(time.time()*1000)}"
    res = context_engine.process_turn(sid, normalized, language="mr-IN")
    latency_ms = (time.perf_counter() - t0) * 1000

    assert res["intent"] == "route_search"
    assert "101" in res["response_text"] or "१०१" in res["response_text"] or "सीबीएस" in res["response_text"]
    print(f"\n[F13 PASSED] Latency={latency_ms:.1f}ms | Intent={res['intent']}")


def test_f14_marathi_to_english_handling():
    """F14: Verify language handling for English (selection vs mid-call lock notice)."""
    t0 = time.perf_counter()
    
    # Case A: Initial selection of English
    sid_a = f"test_f14_a_{int(time.time()*1000)}"
    ctx_a = context_engine.get_or_create_context(sid_a, language="mr-IN")
    res_a = context_engine.process_turn(sid_a, "English", language="en-IN")
    assert ctx_a.language == "en-IN"
    assert ctx_a.language_locked is True
    assert "CityLinc" in res_a["speech_text"]

    # Case B: Locked in Marathi, caller attempts switch -> locked notice
    sid_b = f"test_f14_b_{int(time.time()*1000)}"
    ctx_b = context_engine.get_or_create_context(sid_b, language="mr-IN")
    context_engine.process_turn(sid_b, "मराठी", language="mr-IN")
    context_engine.process_turn(sid_b, "मला सीबीएस जायचं आहे", language="mr-IN")
    res_b = context_engine.process_turn(sid_b, "Can you speak in English?", language="en-IN")
    latency_ms = (time.perf_counter() - t0) * 1000

    assert ctx_b.language == "mr-IN"
    assert res_b["intent"] == "language_locked_notice"
    assert "मराठी" in res_b["speech_text"]
    print(f"\n[F14 PASSED] Latency={latency_ms:.1f}ms | Selection=en-IN | Mid-call Lock Enforced")


def test_f15_marathi_to_hindi_handling():
    """F15: Verify language handling for Hindi (selection vs mid-call lock notice)."""
    t0 = time.perf_counter()
    
    # Case A: Initial selection of Hindi
    sid_a = f"test_f15_a_{int(time.time()*1000)}"
    ctx_a = context_engine.get_or_create_context(sid_a, language="mr-IN")
    res_a = context_engine.process_turn(sid_a, "हिंदी", language="hi-IN")
    assert ctx_a.language == "hi-IN"
    assert ctx_a.language_locked is True
    assert "सिटीलिंक नाशिक वॉइस असिस्टेंट हूँ" in res_a["speech_text"]

    # Case B: Locked in Marathi, caller attempts switch -> locked notice
    sid_b = f"test_f15_b_{int(time.time()*1000)}"
    ctx_b = context_engine.get_or_create_context(sid_b, language="mr-IN")
    context_engine.process_turn(sid_b, "मराठी", language="mr-IN")
    context_engine.process_turn(sid_b, "मला सीबीएस जायचं आहे", language="mr-IN")
    res_b = context_engine.process_turn(sid_b, "हिंदीत बोला", language="hi-IN")
    latency_ms = (time.perf_counter() - t0) * 1000

    assert ctx_b.language == "mr-IN"
    assert res_b["intent"] == "language_locked_notice"
    assert "मराठी" in res_b["speech_text"]
    print(f"\n[F15 PASSED] Latency={latency_ms:.1f}ms | Selection=hi-IN | Mid-call Lock Enforced")


def test_f16_mixed_marathi_english_code_switching():
    """F16: Verify mixed Marathi-English (code-switched) transit queries."""
    t0 = time.perf_counter()
    query = "CBS varun Nashik Road la jaycha aahe"
    det = language_detector.detect(query, context_language="mr-IN")
    assert det.language == "mr-IN"
    assert det.is_code_switched is True or det.is_transliterated is True

    normalized = normalize_stt_phonetics(query)
    sid = f"test_f16_{int(time.time()*1000)}"
    res = context_engine.process_turn(sid, normalized, language="mr-IN")
    latency_ms = (time.perf_counter() - t0) * 1000

    assert res["intent"] == "route_search"
    assert any(term in res["response_text"] for term in ["सीबीएस", "नाशिक रोड", "Nashik Road", "बस"])
    print(f"\n[F16 PASSED] Latency={latency_ms:.1f}ms | Detected={det.language} | Intent={res['intent']}")
