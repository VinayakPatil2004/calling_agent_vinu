"""
Permanent Automated Regression Test for Authentic Colloquial Marathi / Hindi Citizen Queries.
Ensures real-world citizen phrasing, inverted syntax, local landmarks, pass questions,
and route schedules are never degraded in future updates.
"""
import pytest
from backend.app.services.conversation_context import context_engine
from backend.app.services.transit_tools import clean_text_for_voice

TEST_CITIZEN_CASES = [
    # 1. Colloquial Inverted Marathi
    ("अहो दादा, मला ना जरा सीबीएसला जायचंय, अंबडवरून कोणती गाडी भेटेल?", "mr-IN", ["Ambad", "Cbs", "328A", "211"]),
    ("भावा, त्र्यंबकला गाडी कधी हाय?", "mr-IN", ["Trimbak", "ला जायचे आहे", "प्रवास सुरू करणार"]),
    ("मला सांगा ना, निमाणीवरून गंगापूर नाक्याला बस जाते का?", "mr-IN", ["Nimani", "Gangapur", "331G"]),
    ("सातपूर कॉलनीतून सीबीएसला जाणारी पुढची गाडी किती वाजता आहे?", "mr-IN", ["Satpur", "Cbs", "328T"]),
    ("अरे यार, नाशिक रोड स्टेशनवरून कॉलेज रोडला कसं जायचं?", "mr-IN", ["Nashik Road", "College Road", "202"]),

    # 2. Local Landmarks
    ("मला सिटी सेंटर मॉलला जायचं आहे", "mr-IN", ["सिटी सेंटर मॉल", "ला जायचे आहे"]),
    ("मुक्तीधामजवळ कोणती बस थांबते?", "mr-IN", ["Muktidham", "प्रमुख बस मार्ग", "130I"]),
    ("बीवायके कॉलेजला कोणती गाडी जाते?", "mr-IN", ["BYK College", "ला जायचे आहे"]),

    # 3. Route Number & Timetable Queries
    ("मार्ग १०१", "mr-IN", ["मार्ग 101", "Tapovan To Gangapur Gaon", "38 थांबे"]),
    ("सकाळी पहिली बस किती वाजता सुटते १०१ ची?", "mr-IN", ["मार्ग 101", "पहिली बस", "Tapovan Terminus"]),

    # 4. Fares, Passes & Concessions
    ("माझ्या मुलाचे वय ८ वर्षे आहे, त्याचे तिकीट किती लागेल?", "mr-IN", ["५ वर्षांखालील", "अर्धे तिकीट"]),
    ("कॉलेजच्या विद्यार्थ्यांसाठी पासची सवलत कशी मिळते?", "mr-IN", ["विद्यार्थी पास", "५०", "सवलत", "६६.६०"]),
    ("महिनाभराचा पास किती रुपयांना पडेल?", "mr-IN", ["मासिक पास", "२,१००"]),

    # 5. Hinglish & Hindi Prepositions
    ("Bhaiya, CBS se Nashik Road ke liye next bus kab hai?", "hi-IN", ["Cbs", "Nashik Road", "202"]),
    ("Nimani to Trimbakeshwar direct bus available hai kya?", "en-IN", ["Nimani", "Trimbak", "245A"]),
    ("Kiraya kitna lagega CBS se Dwarka ka?", "hi-IN", ["Cbs", "Dwarka"]),

    # 6. Citizen Customer Service & Telephony Helpline
    ("माझी बॅग बसमध्ये विसरली, तक्रार कुठे करायची?", "mr-IN", ["हेल्पलाइन", "1800 233 0088", "नियंत्रण कक्षात"]),
    ("सिटीलिंकचा हेल्पलाइन नंबर काय आहे?", "mr-IN", ["1800 233 0088", "0253-2578500"]),
    ("बसमध्ये फोनपे किंवा गुगल पे चालते का?", "mr-IN", ["UPI", "PhonePe", "चलो"]),
    ("सामानाचे वेगळे तिकीट लागते का?", "mr-IN", ["१५ किलो", "अर्धे तिकीट"]),
    ("ज्येष्ठ नागरिकांसाठी तिकीटात सवलत आहे का?", "mr-IN", ["६५ वर्षे", "ज्येष्ठ नागरिक"]),
    ("दिव्यांगांसाठी काय सवलत आहे?", "mr-IN", ["दिव्यांग", "UDID", "मोफत"]),
    ("रात्री किती वाजेपर्यंत बसेस चालू असतात?", "mr-IN", ["10:30", "11:00", "5:30"]),
    ("नवीन सीबीएस आणि जुन्या सीबीएस मध्ये काय फरक आहे?", "mr-IN", ["जुने सीबीएस", "नवीन सीबीएस", "MSRTC"])
]


@pytest.mark.parametrize("query,lang,expected_substrings", TEST_CITIZEN_CASES)
def test_authentic_citizen_dialog(query, lang, expected_substrings):
    sid = f"citizen_test_{abs(hash(query))}"
    context_engine.clear_context(sid)
    res = context_engine.process_turn(sid, query, language=lang)
    reply = clean_text_for_voice(res.get("response_text", ""))

    # Ensure response is not a generic fallback
    assert "मला समजले नाही" not in reply, f"Failed on query: {query}"
    assert "could not resolve" not in reply.lower(), f"Failed on query: {query}"

    # Ensure expected keywords appear in the response
    for kw in expected_substrings:
        assert kw.lower() in reply.lower(), f"Expected '{kw}' in reply for query '{query}'. Reply: '{reply}'"


def test_telephony_repeat_clarification():
    sid = "test_telephony_repeat_sess"
    context_engine.clear_context(sid)
    t1 = context_engine.process_turn(sid, "अंबडवरून सीबीएसला जाणारी बस कोणती?", language="mr-IN")
    assert "Ambad" in t1["response_text"]
    assert "Cbs" in t1["response_text"]

    t2 = context_engine.process_turn(sid, "परत सांगा, मला ऐकू आले नाही", language="mr-IN")
    assert t2["intent"] == "repeat"
    assert "पुन्हा सांगतो" in t2["response_text"]
    assert "Ambad" in t2["response_text"]
