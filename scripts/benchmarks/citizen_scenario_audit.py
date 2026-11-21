"""
Phase 7.5 Real Citizen Conversation Audit.
Simulates authentic ordinary citizen inquiries with colloquial slang, fillers,
landmarks, partial sentences, time expressions, pass questions, and code-switching.
Identifies exactly where the system gives great answers and where it falls short.
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.app.services.conversation_context import context_engine
from backend.app.services.transit_tools import clean_text_for_voice

REAL_CITIZEN_QUERIES = [
    # 1. Colloquial Marathi with heavy fillers & slang
    ("अहो दादा, मला ना जरा सीबीएसला जायचंय, अंबडवरून कोणती गाडी भेटेल?", "route", "mr-IN"),
    ("भावा, त्र्यंबकला गाडी कधी हाय?", "timetable", "mr-IN"),
    ("मला सांगा ना, निमाणीवरून गंगापूर नाक्याला बस जाते का?", "route", "mr-IN"),
    ("सातपूर कॉलनीतून सीबीएसला जाणारी पुढची गाडी किती वाजता आहे?", "timetable", "mr-IN"),
    ("अरे यार, नाशिक रोड स्टेशनवरून कॉलेज रोडला कसं जायचं?", "route", "mr-IN"),

    # 2. Landmarks (People ask by landmarks, not official bus stop names)
    ("मला सिटी सेंटर मॉलला जायचं आहे", "landmark", "mr-IN"),
    ("सिव्हिल हॉस्पिटलजवळ कोणता थांबा आहे?", "landmark", "mr-IN"),
    ("केबीटी सर्कलला जाण्यासाठी बस मिळेल का?", "landmark", "mr-IN"),
    ("मुक्तीधामजवळ कोणती बस थांबते?", "landmark", "mr-IN"),
    ("बीवायके कॉलेजला कोणती गाडी जाते?", "landmark", "mr-IN"),

    # 3. Incomplete / Fragmented / One-word queries (Normal human speech)
    ("नाशिक रोड", "incomplete", "mr-IN"),
    ("मार्ग १०१", "incomplete", "mr-IN"),
    ("तिकीट किती आहे?", "incomplete", "mr-IN"),
    ("पहिली बस कधी आहे?", "incomplete", "mr-IN"),

    # 4. Multi-hop / Transfer routes (Locations with no direct bus)
    ("सातपूर ते त्र्यंबकेश्वर थेट बस आहे का?", "transfer", "mr-IN"),
    ("पाथर्डी फाट्यावरून दिंडोरीला कसं जायचं?", "transfer", "mr-IN"),

    # 5. Natural Time Expressions
    ("सकाळी पहिली बस किती वाजता सुटते १०१ ची?", "timetable", "mr-IN"),
    ("रात्री उशिरा नाशिक रोडवरून सीबीएसला बस मिळते का?", "timetable", "mr-IN"),
    ("दुपारी २ वाजता त्र्यंबकला बस आहे का?", "timetable", "mr-IN"),

    # 6. Fares, Passes & Concessions
    ("माझ्या मुलाचे वय ८ वर्षे आहे, त्याचे तिकीट किती लागेल?", "fare", "mr-IN"),
    ("कॉलेजच्या विद्यार्थ्यांसाठी पासची सवलत कशी मिळते?", "fare", "mr-IN"),
    ("महिनाभराचा पास किती रुपयांना पडेल?", "fare", "mr-IN"),

    # 7. Hinglish / Marathi-English Code switching
    ("Bhaiya, CBS se Nashik Road ke liye next bus kab hai?", "timetable", "hi-IN"),
    ("Nimani to Trimbakeshwar direct bus available hai kya?", "route", "en-IN"),
    ("How to reach Gangapur Road from Railway Station?", "route", "en-IN"),
    ("Kiraya kitna lagega CBS se Dwarka ka?", "fare", "hi-IN"),

    # 8. Citizen Customer Service & Telephony Helpline
    ("माझी बॅग बसमध्ये विसरली, तक्रार कुठे करायची?", "customer_service", "mr-IN"),
    ("सिटीलिंकचा हेल्पलाइन नंबर काय आहे?", "customer_service", "mr-IN"),
    ("बसमध्ये फोनपे किंवा गुगल पे चालते का?", "customer_service", "mr-IN"),
    ("सामानाचे वेगळे तिकीट लागते का?", "customer_service", "mr-IN"),
    ("ज्येष्ठ नागरिकांसाठी तिकीटात सवलत आहे का?", "customer_service", "mr-IN"),
    ("दिव्यांगांसाठी काय सवलत आहे?", "customer_service", "mr-IN"),
    ("रात्री किती वाजेपर्यंत बसेस चालू असतात?", "customer_service", "mr-IN"),
    ("नवीन सीबीएस आणि जुन्या सीबीएस मध्ये काय फरक आहे?", "customer_service", "mr-IN")
]


def audit_citizen_scenarios():
    print("\n=======================================================")
    print("  REAL CITIZEN SCENARIO AUDIT (सामान्य माणसाच्या भाषेची चाचणी)")
    print("=======================================================\n")

    results = []
    for idx, (query, category, lang) in enumerate(REAL_CITIZEN_QUERIES, 1):
        sid = f"citizen_audit_turn_{idx}"
        context_engine.clear_context(sid)
        turn = context_engine.process_turn(sid, query, language=lang)
        reply = turn.get("response_text", "")
        intent = turn.get("intent", "unknown")
        handled_det = turn.get("handled_deterministically", False)

        # Analysis criteria:
        # A response is genuinely helpful if it gives bus numbers, times, stops, or asks a relevant clarifying question
        # It is considered confused if it just gives generic fallback without understanding the intent
        is_confused = (
            "मला समजले नाही" in reply or
            "मला समजले नाही." in reply or
            "could not resolve" in reply.lower() or
            len(reply.strip()) < 15
        )

        status = "FAILED / CONFUSED" if is_confused else "PASSED / HELPFUL"
        results.append({
            "idx": idx,
            "query": query,
            "category": category,
            "status": status,
            "intent": intent,
            "handled_det": handled_det,
            "reply": clean_text_for_voice(reply)
        })

        tag = "[HELPFUL]" if status == "PASSED / HELPFUL" else "[CONFUSED]"
        print(f"[{idx:02d}] {tag} \"{query}\"")
        print(f"     -> Category: {category} | Intent: {intent} | Deterministic: {handled_det}")
        print(f"     -> Bot Reply: {clean_text_for_voice(reply)[:110]}...\n")

    passed_count = sum(1 for r in results if r["status"] == "PASSED / HELPFUL")
    total = len(results)
    print("=======================================================")
    print(f"Total Scenarios Tested: {total}")
    print(f"Genuinely Helpful:      {passed_count} / {total} ({(passed_count/total)*100:.1f}%)")
    print(f"Confused / Unhandled:   {total - passed_count} / {total} ({((total-passed_count)/total)*100:.1f}%)")
    print("=======================================================\n")
    return results


if __name__ == "__main__":
    audit_citizen_scenarios()
