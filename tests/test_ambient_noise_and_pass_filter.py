"""
test_ambient_noise_and_pass_filter.py
Rigorous verification of Fix 1 (Bus Pass False Trigger Elimination) and
Fix 2 (Relevance Gatekeeper / Ambient Noise Filtering).
"""
import pytest
import asyncio
from backend.app.services.conversation_context import context_engine
from backend.app.integrations.llm.client import llm_client


def test_bus_pass_false_trigger_elimination():
    """
    Asserts that Hindi/Marathi spatial postpositions ('के पास', 'उनके पास', 'मेरे पास', 'जवळपास', 'आसपास')
    never trigger the bus pass fare card.
    """
    # 1. User's exact reported sentence:
    user_reported = "पर कब जाना क्या उनके पास?"
    assert not context_engine.is_genuine_bus_pass_query(user_reported), (
        f"'{user_reported}' falsely identified as bus pass query!"
    )
    res = context_engine.process_turn("test_pass_1", user_reported, language="hi-IN")
    assert res["intent"] != "fare", f"Expected intent != 'fare', got '{res['intent']}'"
    assert res["intent"] == "ambient_noise"
    assert res["ignore_playback"] is True

    # 2. Additional locative / non-transit phrases with 'पास':
    false_positives = [
        "स्टॉप के पास कोई दुकान है क्या",
        "मेरे पास पैसे नहीं हैं",
        "उसके पास गाड़ी है",
        "हमारे पास समय नहीं है",
        "वो अस्पताल के पास रहते हैं",
        "जवळपास काही आहे का",
        "आसपास कोई होटल है",
        "कॉलेज के पास चाय की टपरी है",
        "टाइमपास नका करू",
        "passport हरवला आहे",
    ]
    for text in false_positives:
        assert not context_engine.is_genuine_bus_pass_query(text), (
            f"False positive bus pass trigger for: '{text}'"
        )


def test_genuine_bus_pass_queries():
    """
    Asserts that genuine transit pass queries in Marathi, Hindi, and English
    are accurately identified and return the official CityLinc pass information.
    """
    genuine_queries = [
        ("मला मासिक बस पास पाहिजे", "mr-IN"),
        ("विद्यार्थी पास कसा काढायचा?", "mr-IN"),
        ("बस पास दर काय आहेत?", "mr-IN"),
        ("pass kitne ka hai?", "hi-IN"),
        ("मुझे 30 दिन का बस पास चाहिए", "hi-IN"),
        ("CityLinc monthly bus pass rate", "en-IN"),
        ("सिटिलिंक पास का किराया कितना है", "hi-IN"),
        ("मासिक पास कितीचा आहे", "mr-IN"),
    ]
    for text, lang in genuine_queries:
        assert context_engine.is_genuine_bus_pass_query(text), (
            f"Genuine bus pass query missed: '{text}'"
        )
        res = context_engine.process_turn(f"test_pass_gen_{hash(text)}", text, language=lang)
        assert res["intent"] == "fare", f"Expected 'fare' for '{text}', got '{res['intent']}'"
        assert res["ignore_playback"] is False
        assert any(term in res["response_text"] for term in ["पास", "Pass", "₹", "सवलत"]), (
            f"Bus pass response missing expected pass details: {res['response_text']}"
        )


def test_ambient_noise_filtering_silence():
    """
    Asserts that off-domain background chatter (the user's reported office/room noise)
    is classified as 'ambient_noise' and produces silent responses (ignore_playback=True).
    """
    reported_ambient_samples = [
        "तो अपने खुद जाके मिलेगा।",
        "अब करेंगे वो।",
        "आप जैसे मीटिंग फिक्स।",
        "चहा घेतला का?",
        "उद्या फोन करतो.",
        "आज खूप पाऊस पडत आहे.",
        "कल क्या करना है?",
        "lunch break कब है?",
    ]
    for text in reported_ambient_samples:
        assert not context_engine.is_transit_relevant(text), (
            f"Utterance '{text}' incorrectly marked as transit relevant!"
        )
        res = context_engine.process_turn(f"test_amb_{hash(text)}", text, language="hi-IN")
        assert res["intent"] == "ambient_noise", f"Expected 'ambient_noise' for '{text}', got '{res['intent']}'"
        assert res["ignore_playback"] is True
        assert res["speech_text"] == ""
        assert res["chat_text"] == ""


def test_genuine_transit_queries_remain_active():
    """
    Asserts that valid passenger queries (destinations, locations, fares, timings)
    are NOT suppressed and work deterministically with full accuracy.
    """
    transit_samples = [
        ("मला सीबीएस वरून निमाणी जायचं आहे", "route_search", "mr-IN"),
        ("मी आता सीसीएम जवळ उभा आहे.", "location_declaration", "mr-IN"),
        ("मी केबीटी सर्कलजवळ उभा आहे", "location_declaration", "mr-IN"),
        ("नाशिक रोड स्टेशनसाठी बस", "route_search", "mr-IN"),
        ("भाडं किती आहे?", "fare", "mr-IN"),
        ("नमस्कार", "greeting", "mr-IN"),
        ("थैंक यू", "thanks", "mr-IN"),
        ("रूट 201 ची वेळ काय आहे", "timetable", "mr-IN"),
    ]
    for text, expected_intent, lang in transit_samples:
        assert context_engine.is_transit_relevant(text), (
            f"Genuine transit query '{text}' falsely marked as non-relevant!"
        )
        res = context_engine.process_turn(f"test_tran_{hash(text)}", text, language=lang)
        assert res["intent"] == expected_intent, (
            f"For '{text}', expected intent '{expected_intent}', got '{res['intent']}'"
        )
        assert res["ignore_playback"] is False
        assert len(res["speech_text"]) > 0


@pytest.mark.asyncio
async def test_llm_client_silence_on_ambient_noise():
    """
    Asserts that LLMClient returns empty string ('') when asked to generate a response
    for an off-domain ambient noise utterance, ensuring zero phantom speech playback.
    """
    messages = [{"role": "user", "content": "तो अपने खुद जाके मिलेगा।"}]
    response = await llm_client.generate_response(messages, language_code="hi-IN")
    assert response == "", f"Expected empty string for ambient chatter, got '{response}'"
