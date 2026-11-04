# Implementation Changelog - Conversation Intelligence & Telephony Hardening

**Release Phase:** Phase 4.9 Conversation Intelligence Remediation  
**Date:** 2026-11-04  
**Author:** Principal Voice AI Engineer  

---

## 1. Key Changes by Component

### `backend/app/services/language_detector.py`
- Added comprehensive Marathi functional markers (`मी`, `आता`, `फक्त`, `तिकडे`, `चाललंय`, `कस काय`, `सांग`, `बोला`, `विसरलो`, `तक्रार`).
- Elevated Marathi strong differentiator weight to +4.
- Implemented contextual language continuity bonus (+2 for `mr-IN` when no strong Hindi markers appear).
- Prevents colloquial Marathi transcripts (e.g. `मला फक्त आता...`) from flipping to Hindi.

### `backend/app/services/conversation_context.py`
- Expanded intent taxonomy with 16 canonical intent categories (`GREETING`, `GENERAL_CONVERSATION`, `GOODBYE`, `JOURNEY_PLANNING`, `ROUTE_ENQUIRY`, `BUS_TIMING_ENQUIRY`, `FARE_ENQUIRY`, `STOP_LOCATION_ENQUIRY`, `BUS_AVAILABILITY_ENQUIRY`, `SERVICE_INFORMATION`, `COMPLAINT`, `LOST_AND_FOUND`, `ACCESSIBILITY_ENQUIRY`, `LANGUAGE_CHANGE`, `CLARIFICATION`, `UNKNOWN`).
- Prioritized full Origin-Destination (`parsed_od`) detection before single-destination inquiries to resolve Bug 4 (`दत्त मंदिरपासून शालीमारकडे कोणती बस जाते?`).
- Fixed `ROUTE_QUERY` single-destination slot transitions to set `AWAITING_ORIGIN` politely.
- Implemented mid-conversation topic switching (e.g. `आधी मला बसची वेळ सांगा` preserves destination and shifts to timing).
- Implemented fare distance estimation and tariff calculation via `fare_service.compute_stage_fare()` for inquiries like `CBS ते पंचवटी भाडं किती आहे?`.
- Implemented bounded clarification policy (Turn 1: polite short repetition request; Turn 2+: topic menu, helpline 1800-22-5555, and reset state to `INITIAL`).

### `backend/app/api/voicelink_routes.py`
- Integrated `language_detector.detect(caller_text, stt_language=stt_res.get("language_code"), context_language=session.current_language)` into `_process_caller_speech`.
- Guaranteed that session language is never overwritten by STT noise.
- Guaranteed that TTS speech synthesis matches the verified caller language.
- Added structured per-turn observability logging.

### `backend/.env`
- Configured active Sarvam AI API key: `sk_jwzhud6p_Ns5DHW2EFNglhYwtTsSlGP8A`.
- Verified live STT and TTS connectivity with HTTP 200 responses.

### `tests/test_conversation_intelligence_audit.py`
- Created comprehensive 24-test suite validating all 16 canonical intents, Examples A-G verbatim, Marathi language integrity, and bounded clarification policy.

---

## 2. Regression Test Summary
- `tests/test_conversation_intelligence_audit.py`: 24/24 Passed
- `tests/test_conversation_state_machine.py`: 8/8 Passed
- `tests/test_marathi_hindi_route_understanding.py`: 10/10 Passed
- `tests/test_telephony_vad_calibration.py`: 13/13 Passed
- `tests/test_audio_format_exotel.py`: 8/8 Passed
- `tests/test_language_detector.py`: 10/10 Passed
- `tests/test_voicelink_telephony_suite.py`: 12/12 Passed
- **Total Tests Verified:** 85/85 Passed
