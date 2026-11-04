# CityLinc Multilingual Calling Agent: Final Audit Report
**Date:** 2026-11-04  
**Project Workspace:** `D:\Calling Agent New`  
**Telephony Provider:** Exotel Voicebot Applet (`raw/slin` Linear PCM 16-bit 8000 Hz, mono)  
**Speech Stack:** Sarvam AI (`saaras:v4` STT, `bulbul:v3` TTS)  
**Supported Languages:** Marathi (`mr-IN`), Hindi (`hi-IN`), English (`en-IN`)  
**Auditor:** Principal Voice AI Engineer, Senior Python/FastAPI Architect

---

## 1. Executive Summary

This audit represents a comprehensive end-to-end evaluation and production-grade remediation of the CityLinc Multilingual Calling Agent. The system provides real-time Nashik public bus transit information (120 routes, 3,547 timetable trips, 1,187 stations) over telephone calls via Exotel and browser WebSockets.

During live telephone testing, critical defects were encountered:
1. **Digital Screeching / Static Noise ("Kir Kir Awaj"):** Outbound audio was previously modulated as 8-bit G.711 A-law bytes into a 16-bit Linear PCM audio pipeline, resulting in severe waveform distortion.
2. **Inbound Speech Failure:** Inbound telephony packets were erroneously run through an A-law decoding lookup table despite already being 16-bit Linear PCM, rendering speech unintelligible to Sarvam STT.
3. **Blocking Playout & Barge-in Starvation:** Outbound audio streaming was blocking the main WebSocket receive loop, starving incoming frames and preventing interruption.
4. **Current Location vs. Trip Origin State Confusion:** The conversation engine immediately treated physical location declarations ("मी आता केबीटी सर्कल जवळ उभा आहे") as confirmed trip origins and failed to extract subsequent destinations ("मला पंचवटी जायचंय").
5. **Generic Word Hijacking:** Words like "कुठे", "थांबा", "बस", and "मार्ग" erroneously matched station IDs (such as CBS and Mumbai Naka).
6. **HTTP 405 Method Not Allowed:** Exotel applet entered with `https://` failed on `/stream` because only `@router.websocket("/stream")` was mounted.

All root causes were identified, fixed, and verified with 82 passing automated unit, integration, telephony, and conversational test cases.

---

## 2. Scope of Audit & Codebase Inspection

| Component | Relevant Source Files | Findings & Status |
| :--- | :--- | :--- |
| **Telephony WebSocket Bridge** | [`voicelink_routes.py`](file:///d:/Calling%20Agent%20New/backend/app/api/voicelink_routes.py) | Remediated to 16-bit Linear PCM (`raw/slin`), 3200-byte chunks, 190ms pacing, decoupled playback task, HTTP GET/POST handler on `/stream`. |
| **Audio Codec & Resampling** | [`audio_codec.py`](file:///d:/Calling%20Agent%20New/backend/app/services/audio_codec.py) | Added 3200-byte PCM chunking with 320-byte alignment, energy RMS calculation, and odd-buffer boundary protection. |
| **Conversation State Machine** | [`conversation_context.py`](file:///d:/Calling%20Agent%20New/backend/app/services/conversation_context.py) | Added explicit tracking for `current_location`, `trip_origin`, `destination`, `boarding_point`, and `conversation_state`. Implemented natural location acknowledgement. |
| **Transit Route Engine** | [`route_engine.py`](file:///d:/Calling%20Agent%20New/backend/app/services/route_engine.py) | Expanded `GENERIC_TRANSIT_TOKENS` to prevent "कुठे", "थांबा", "बस", "मार्ग" from matching stations; blocked identical origin/destination routes. |
| **Call Restrictions** | [`call_restriction_service.py`](file:///d:/Calling%20Agent%20New/backend/app/services/call_restriction_service.py) | Verified 3 calls/day in IST and 180s duration watchdog with clean carrier hangup. |
| **Speech Integrations** | [`stt.py`](file:///d:/Calling%20Agent%20New/backend/app/integrations/sarvam/stt.py), [`tts.py`](file:///d:/Calling%20Agent%20New/backend/app/integrations/sarvam/tts.py) | Live Sarvam key activated and validated with live audio synthesis. |

---

## 3. High-Priority Defects Remediated

### P0 - Critical Defects
- **Audio Codec Mismatch:** Exotel Voicebot slin protocol requires 16-bit signed Linear PCM at 8000 Hz, little-endian, mono. Replaced A-law LUT conversions with direct 16-bit PCM pass-through.
- **WebSocket Playout Decoupling:** Outbound audio streaming is now executed in a cancellable background `asyncio.Task`, allowing real-time barge-in (`clear` events and user speech energy detection).
- **Exotel HTTP Endpoint Support:** Added `@router.api_route("/stream", methods=["GET", "POST"])` returning JSON/XML stream metadata so entering `https://.../api/telephony/exotel/stream` in Exotel does not return HTTP 405.

### P1 - Conversation & Transit Defects
- **Location vs. Origin State:** User declaring "मी आता KBT Circle जवळ उभा आहे" receives:
  `"अच्छा! तुम्ही सध्या KBT Circle (Boarding: Thatte Nagar / Vidya Vikas Circle) जवळ आहात. तुम्हाला तिथून कुठे जायचे आहे?"`
  Setting `current_location` and state `AWAITING_DESTINATION`.
- **Destination Extraction:** Follow-up "मला पंचवटी जायचंय" extracts "Panchavati", confirms origin from current location, and returns route details starting with:
  `"नक्की! Kbt Circle पासून Panchavati जाण्यासाठी योग्य बस मार्ग शोधतो."`
- **Rejection of Identical Origin and Destination:** "KBT Circle ते KBT Circle" informs caller that both points are identical and requests a distinct destination.
- **Generic Token Sanitization:** "कुठे", "थांबा", "बस", "मार्ग" return `CLARIFICATION` and 0 matched stations.

