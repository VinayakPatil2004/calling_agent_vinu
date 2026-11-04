# Multilingual Conversation Test Results

**Test Suite:** `tests/test_conversation_intelligence_audit.py` & `tests/test_conversation_state_machine.py`  
**Total Tests:** 32 (100% Passed)  
**Execution Timestamp:** 2026-11-04  

---

## 1. Intent Taxonomy Test Matrix (14 Tests)

| Intent Tested | Input Utterance | Expected Intent | Result |
|---|---|---|---|
| `GREETING` | "नमस्कार" / "नमस्ते" / "Hello" | `GREETING` | PASS |
| `GENERAL_CONVERSATION` | "काय चाललंय?" / "कसे आहात?" / "How are you?" | `GENERAL_CONVERSATION` | PASS |
| `SERVICE_INFORMATION` | "तुमची बस सेवा काय आहे?" / "What is CityLinc?" | `SERVICE_INFORMATION` | PASS |
| `BUS_AVAILABILITY_ENQUIRY` | "आज बस चालू आहेत का?" / "Are buses running today?" | `BUS_AVAILABILITY_ENQUIRY` | PASS |
| `COMPLAINT` | "मला एक तक्रार करायची आहे." / "I want to file a complaint" | `COMPLAINT` | PASS |
| `LOST_AND_FOUND` | "माझी बॅग बसमध्ये विसरली." / "I lost my bag on the bus" | `LOST_AND_FOUND` | PASS |
| `ACCESSIBILITY_ENQUIRY` | "अपंगांसाठी काही सुविधा आहे का?" / "Wheelchair facilities?" | `ACCESSIBILITY_ENQUIRY` | PASS |
| `STOP_LOCATION_ENQUIRY` | "CBS कुठे आहे?" / "Where is Nimani bus stop?" | `STOP_LOCATION_ENQUIRY` | PASS |
| `ROUTE_ENQUIRY` | "पंचवटीला कोणती बस जाते?" / "Which bus goes to Nashik Road?" | `ROUTE_ENQUIRY` | PASS |
| `BUS_TIMING_ENQUIRY` | "आधी मला बसची वेळ सांगा." / "पुढची बस कधी आहे?" | `BUS_TIMING_ENQUIRY` | PASS |
| `FARE_ENQUIRY` | "CBS ते पंचवटी भाडं किती आहे?" / "What is the bus fare?" | `FARE_QUERY` | PASS |
| `JOURNEY_PLANNING` | "निमाणी ते सीबीएस बस सांगा" | `ROUTE_QUERY` | PASS |
| `GOODBYE` | "धन्यवाद बाय" / "Goodbye" | `GOODBYE` | PASS |
| `LANGUAGE_CHANGE` | "मराठीत बोला" / "हिंदी में बात करो" / "Speak in English" | `LANGUAGE_CHANGE` | PASS |

---

## 2. Real-World Conversation Examples (Examples A-G Verbatim)

- **Example A (Greeting & Small Talk):** `"नमस्कार, कसे आहात?"` $\rightarrow$ *"सगळं छान! सांगा, सिटीलिंक बसबद्दल काही माहिती हवी आहे का?"* [PASS]
- **Example B (Service Profile):** `"तुमची बस सेवा काय आहे?"` $\rightarrow$ CityLinc profile [PASS]
- **Example C (Availability Status):** `"आज बस चालू आहेत का?"` $\rightarrow$ *"होय, सिटीलिंक बस सेवा नाशिक शहरात सर्व प्रमुख मार्गांवर नियमितपणे सुरू आहे..."* [PASS]
- **Example D (Destination without Origin):** `"मला पंचवटीला जायचं आहे"` $\rightarrow$ *"नक्की! तुम्हाला पंचवटी ला जायचे आहे. तुम्ही सध्या कुठून निघणार आहात?"* [PASS]
- **Example E (Route Enquiry):** `"पंचवटीला कोणती बस जाते?"` $\rightarrow$ *"पंचवटी साठी योग्य बस मार्ग तपासून सांगतो. तुम्ही कोणत्या ठिकाणाहून बस पकडणार आहात?"* [PASS]
- **Example F (Fare Enquiry):** `"CBS ते पंचवटी भाडं किती आहे?"` $\rightarrow$ *"CBS ते Panchavati प्रवासासाठी अंदाजे तिकीट भाडे ₹१७ आहे."* [PASS]
- **Example G (Topic Switch to Timing):** Caller in `AWAITING_ORIGIN` switches: `"आधी मला बसची वेळ सांगा."` $\rightarrow$ *"नक्की. Panchavati साठी बसच्या वेळा तपासतो. तुम्ही कोणत्या थांब्यावरून बस पकडणार आहात?"* [PASS]

---

## 3. Language Integrity Validation

- **Test:** Input transcript: `"मला फक्त आता मी फक्त आता तिकडे सरकार जडू ब बाया."`
- **STT Hint:** `hi-IN` (simulated misclassification)
- **Session Language:** `mr-IN`
- **Language Detector Output:** `mr-IN` (confidence 0.98)
- **Agent Response:** `"माफ करा, मला स्पष्ट ऐकू आले नाही. कृपया पुन्हा सांगाल का?"` (Marathi, not Hindi)
- **Result:** PASS.

