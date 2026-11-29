import pytest
from backend.app.services.citylinc_knowledge import normalize_stt_phonetics
from backend.app.services.conversation_context import context_engine, SessionTransitContext


def test_stt_phonetic_normalization_english_pass():
    """Verifies Sarvam STT telephony acoustic confusions of 'pass' are mapped to 'pass'."""
    assert "pass information" in normalize_stt_phonetics("I need past information. So can you please tell me?").lower()
    assert "pass information" in normalize_stt_phonetics("Last information.").lower()
    assert "pass information" in normalize_stt_phonetics("Class information.").lower()
    assert "student pass" in normalize_stt_phonetics("Student past information.").lower()
    assert "student pass" in normalize_stt_phonetics("student last").lower()


def test_stt_phonetic_normalization_marathi_citylinc_and_cbs():
    """Verifies Sarvam STT mishearings of CityLinc and CBS are corrected."""
    assert "सीबीएस" in normalize_stt_phonetics("प्रत्येक टीबीएस नाशिक रोड जायचं आहे.")
    assert "cbs" in normalize_stt_phonetics("going to tbs").lower()
    assert "सिटीलिंक" in normalize_stt_phonetics("मला सेटलिंगबद्दल माहिती हवी आहे.")
    assert "सिटीलिंक" in normalize_stt_phonetics("मला सेटलिंक विषयी सांगा.")
    assert "CityLinc" in normalize_stt_phonetics("I want settling bus info.")


def test_is_genuine_bus_pass_query_devanagari_word_boundaries():
    """
    CRITICAL TEST: Verifies that Devanagari words ending with matras (like 'काढायचा')
    do NOT trigger false regex boundary collisions with Hindi/Marathi postpositions (e.g., 'पास का').
    """
    assert context_engine.is_genuine_bus_pass_query("मला पास काढायचा आहे, त्याबद्दल माहिती हवी आहे.") is True
    assert context_engine.is_genuine_bus_pass_query("मला स्टुडंट पास काढायचा आहे.") is True
    assert context_engine.is_genuine_bus_pass_query("pass information") is True
    assert context_engine.is_genuine_bus_pass_query("student pass rate") is True

    # Spatial postpositions MUST NOT match
    assert context_engine.is_genuine_bus_pass_query("सिटी सेंटर मॉल के पास बस स्टॉप") is False
    assert context_engine.is_genuine_bus_pass_query("माझ्या घराच्या आसपास") is False


def test_pass_application_flow():
    """Verifies that asking how to apply for a pass routes to fare with application instructions."""
    session_id = "test_pass_app_sess"
    # User first asks about pass
    turn1 = context_engine.process_turn(session_id, "मला स्टुडंट पास काढायचा आहे.", language="mr-IN")
    assert turn1["intent"] == "fare"
    assert "विद्यार्थी पास" in turn1["response_text"] or "५०%" in turn1["response_text"]

    # User then asks how to apply
    turn2 = context_engine.process_turn(session_id, "मी कसं अप्लाय करू शकतो?", language="mr-IN")
    assert turn2["intent"] == "fare"
    assert "सीबीएस" in turn2["response_text"] or "पास केंद्र" in turn2["response_text"]
    assert "बोनाफाईड" in turn2["response_text"] or "Bonafide" in turn2["response_text"]


def test_termination_call_cut_and_farewell():
    """Verifies termination phrases like 'कॉल कट करना' trigger call termination."""
    res1 = context_engine.process_turn("term_test_1", "कॉल कट करना", language="hi-IN")
    assert res1["is_terminated"] is True
    assert res1["intent"] == "termination"

    res2 = context_engine.process_turn("term_test_2", "call cut", language="en-IN")
    assert res2["is_terminated"] is True
    assert res2["intent"] == "termination"

    res3 = context_engine.process_turn("term_test_3", "कॉल कट करा", language="mr-IN")
    assert res3["is_terminated"] is True
    assert res3["intent"] == "termination"


def test_citylinc_general_inquiry():
    """Verifies general inquiries about CityLinc service return helpful assistant intro."""
    res = context_engine.process_turn("citylinc_info_sess", "मला सेटलिंगबद्दल माहिती हवी आहे.", language="mr-IN")
    assert res["intent"] == "general"
    assert "CityLinc" in res["response_text"] or "सिटीलिंक" in res["response_text"]
    assert "मार्ग, वेळापत्रक" in res["response_text"]
