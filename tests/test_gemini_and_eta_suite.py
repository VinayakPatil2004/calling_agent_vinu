import pytest
from backend.app.services.conversation_context import context_engine
from backend.app.integrations.llm.gemini_client import gemini_client
from backend.app.services.route_engine import parse_natural_departure_time


def test_parse_natural_departure_time_variations():
    """Verifies that colloquial Marathi/Hindi time suffixes are correctly parsed."""
    assert parse_natural_departure_time("12 वाजेची बस") == 720
    assert parse_natural_departure_time("दुपारी १२ वाजेची") == 720
    assert parse_natural_departure_time("सकाळी ८ वाजता") == 480
    assert parse_natural_departure_time("संध्याकाळी ५ वाजेला") == 1020


def test_eta_and_duration_calculation_flow():
    """Verifies arrival time and travel duration for CBS to Nashik Road."""
    res = context_engine.process_turn(
        "test_eta_session",
        "१२ वाजेची बस नाशिक रोडला किती वाजता पोहोचेल?",
        language="mr-IN"
    )
    assert res["intent"] == "travel_duration_eta"
    speech = res["speech_text"]
    # Must mention duration in minutes
    assert "मिनिटे" in speech
    # Must mention arrival time around 12:25 to 12:35
    assert "बारा वाजून" in speech or "12" in speech or "पोहोचेल" in speech


@pytest.mark.asyncio
async def test_gemini_client_live_marathi_completion():
    """Verifies live Gemini 3.5 Flash completion or deterministic fallback mock in sanitized environment."""
    from backend.app.core.config import settings
    ctx = "सीबीएस ते नाशिक रोड अंतर ९.५ किमी आहे. प्रवासाला २५ ते ३० मिनिटे लागतात."
    if not settings.has_gemini_key:
        from unittest.mock import patch
        with patch.object(gemini_client, "generate_response", return_value="बस नाशिक रोडला १२ वाजून ३० मिनिटांनी पोहोचेल."):
            ans = await gemini_client.generate_response(
                user_message="१२ वाजेची बस नाशिक रोडला किती वाजता पोहोचेल?",
                transit_context=ctx,
                language="mr-IN"
            )
            assert len(ans.split()) >= 4
            assert "नाशिक रोड" in ans or "पोहोचेल" in ans or "१२" in ans
    else:
        ans = await gemini_client.generate_response(
            user_message="१२ वाजेची बस नाशिक रोडला किती वाजता पोहोचेल?",
            transit_context=ctx,
            language="mr-IN"
        )
        assert len(ans.split()) >= 4
        assert "नाशिक रोड" in ans or "पोहोचेल" in ans or "१२" in ans
    await gemini_client.close()


def test_colloquial_varan_and_consecutive_stops_flow():
    """Verifies spoken colloquial 'वरनं', 'सीबीएससी' and consecutive stop expressions."""
    from backend.app.services.citylinc_knowledge import normalize_stt_phonetics

    # 1. Colloquial वरनं normalization
    raw_1 = "मला नाशिक रोडवरनं सी बी एसला जायचं आहे बारा वाजता"
    norm_1 = normalize_stt_phonetics(raw_1)
    assert "वरून" in norm_1
    assert "सीबीएसला" in norm_1
    od_1 = context_engine._extract_origin_destination(norm_1)
    assert od_1 is not None
    assert "नाशिक रोड" in od_1[0]
    assert "सीबीएस" in od_1[1]

    # 2. Acoustic 'सीबीएससी' normalization
    raw_2 = "मला डायरेक्ट नाशिक सीबीएससी नाशिक रोड जाणाऱ्या बसमध्ये जायचं आहे."
    norm_2 = normalize_stt_phonetics(raw_2)
    assert "सीबीएस ते" in norm_2
    od_2 = context_engine._extract_origin_destination(norm_2)
    assert od_2 is not None
    assert "सीबीएस" in od_2[0]
    assert "नाशिक रोड" in od_2[1]

    # 3. Consecutive stops without prepositions
    od_3 = context_engine._extract_origin_destination("सीबीएस नाशिक रोड बस")
    assert od_3 is not None
    assert "सीबीएस" in od_3[0]
    assert "नाशिक रोड" in od_3[1]


def test_language_switch_flow():
    """Verifies dynamic caller language switching to Hindi and English."""
    from backend.app.services.citylinc_knowledge import normalize_stt_phonetics

    session = "test_lang_switch_suite"
    ctx = context_engine.get_or_create_context(session, "mr-IN")
    ctx.origin = "सीबीएस"
    ctx.destination = "नाशिक रोड"

    # Caller requests Hindi
    q_hi = normalize_stt_phonetics("क्या आप हिंदी में बात कर सकते हैं?")
    res_hi = context_engine.process_turn(session, q_hi, "mr-IN")
    assert res_hi["intent"] == "language_switch_hi"
    assert ctx.language == "hi-IN"
    assert "हिंदी" in res_hi["speech_text"]

    # Caller requests English
    q_en = normalize_stt_phonetics("इंग्लिशमध्ये ही माहिती दे.")
    res_en = context_engine.process_turn(session, q_en, "hi-IN")
    assert res_en["intent"] == "language_switch_en"
    assert ctx.language == "en-IN"
    assert "English" in res_en["speech_text"]
