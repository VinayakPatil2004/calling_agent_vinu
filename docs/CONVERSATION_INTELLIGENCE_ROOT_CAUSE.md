# Conversation Intelligence Root Cause Analysis

**Project:** CityLinc Multilingual Calling Agent  
**Module:** Natural Conversation Management & Dialogue Understanding  
**Date:** 2026-11-04  
**Severity:** P0  

---

## 1. Executive Summary

During real-world Exotel telephony testing of the CityLinc calling agent, caller transcripts revealed severe conversational defects:
1. The agent repeatedly demanded origin and destination (*"तुम्हाला कुठून कुठे जायचं आहे?"*) regardless of the caller's actual inquiry.
2. The agent failed to recognize general questions, service information inquiries, bus availability inquiries, and complaints.
3. The conversation state machine became trapped in `AWAITING_DESTINATION` or `AWAITING_ORIGIN`, failing to adapt when callers changed topics.
4. Marathi callers received Hindi fallback responses (*"मुझे समझ नहीं आया। कृपया बताएं कि आपको..."*).

---

## 2. Root Cause 1: Hindi Fallback Leakage in Marathi Conversations

### Defect
When a caller spoke Marathi (e.g. `मला फक्त आता मी फक्त आता तिकडे सरकार जडू ब बाया.`), the agent responded in Hindi (`मुझे समझ नहीं आया...`).

### Root Cause
1. **Sarvam STT Acoustic Misclassification:** Sarvam's `saaras:v4` STT frequently returned `language_code: "hi-IN"` for colloquial Marathi audio transcribed in Devanagari script.
2. **Blind STT Language Acceptance:** In `backend/app/api/voicelink_routes.py` (line 506), `detected_lang = stt_res.get("language_code", "mr-IN")` was passed directly to `context_engine.process_turn` and stored as the active session language without linguistic verification.
3. **Marker Lexicon Omissions:** The internal `LanguageDetector` lacked colloquial Marathi functional words (*मी*, *आता*, *फक्त*, *तिकडे*, *चाललंय*, *कस काय*, *सांग*, *बोला*, *विसरलो*, *तक्रार*).

### Solution Implemented
- Updated `language_detector.py` with expanded Marathi conversational markers and elevated differential scoring (+4).
- Added contextual continuity weighting (+2 for `mr-IN` if no counter-evidence exists).
- Routed STT transcripts through `language_detector.detect(caller_text, stt_language=..., context_language=...)` in `voicelink_routes.py`.

---

## 3. Root Cause 2: Forced Origin-Destination Demands

### Defect
Any utterance not strictly parsed as a 2-stop route query or POI query triggered the clarification handler, which contained a hardcoded prompt demanding origin and destination.

### Root Cause
1. **Incomplete Intent Taxonomy:** The classifier only had route queries, bus pass queries, timetable queries, and simple greetings. General questions, service availability, stops, and complaints had no dedicated classifiers and fell into `CLARIFICATION`.
2. **Aggressive Place Resolution Fallback:** Global fallback resolved individual words against the stop database. Single words matching aliases caused the agent to assume the caller was planning a journey from that stop and transition to `AWAITING_DESTINATION`.
3. **Hardcoded Clarification String:** `CLARIFICATION` returned:
   `"मला समजले नाही. कृपया तुम्हाला कुठून कुठे जायचे आहे ते सांगा (उदा. 'निमाणी ते सीबीएस')"` regardless of the user's inquiry.

### Solution Implemented
- Expanded intent taxonomy to 16 canonical categories including `GENERAL_CONVERSATION`, `SERVICE_INFORMATION`, `BUS_AVAILABILITY_ENQUIRY`, `COMPLAINT`, `LOST_AND_FOUND`, `ACCESSIBILITY_ENQUIRY`, `STOP_LOCATION_ENQUIRY`, and `ROUTE_ENQUIRY`.
- Standalone stop names in `INITIAL` state are treated as `STOP_LOCATION_ENQUIRY` rather than automatically initiating journey planning.
- Decoupled `CLARIFICATION` from journey planning.

---

## 4. Root Cause 3: Dialogue State Traps & Topic Switching Failures

### Defect
When the agent was in `AWAITING_ORIGIN` or `AWAITING_DESTINATION`, if the caller asked a different question (e.g. `आधी मला बसची वेळ सांगा.`), the state machine remained locked in journey planning.

### Root Cause
1. In `detect_intent`, state machine handlers prioritized slot completion over global intent recognition.
2. Intent aliases in `IntentStr` conflated `ROUTE_ENQUIRY` with `ROUTE_QUERY`, preventing separate routing logic.

### Solution Implemented
- Disjointed intent aliases in `IntentStr`.
- Prioritized explicit question intents (`TIMETABLE_QUERY`, `FARE_QUERY`, `BUS_AVAILABILITY_ENQUIRY`, etc.) over slot accumulation.
- Context-aware topic switching: If destination is already known, timing enquiry seamlessly offers:
  `"नक्की. {destination} साठी बसच्या वेळा तपासतो. तुम्ही कोणत्या थांब्यावरून बस पकडणार आहात?"`.

---

## 5. Root Cause 4: Unbounded Clarification Loops

### Defect
Garbled transcripts or background noise trapped callers in repetitive clarification loops.

### Solution Implemented
Implemented a bounded 2-turn clarification policy:
- **Turn 1:** Short polite request in active language:
  `"माफ करा, मला स्पष्ट ऐकू आले नाही. कृपया पुन्हा सांगाल का?"`
- **Turn 2+:** Topic menu, helpline 1800-22-5555, and state reset to `INITIAL`:
  `"मला समजण्यात अडचण येत आहे. आपण बस मार्ग, वेळापत्रक, भाडे किंवा बस पासबद्दल विचारू शकता. अधिक मदतीसाठी १८००-२२-५५५५ वर संपर्क करू शकता."`

