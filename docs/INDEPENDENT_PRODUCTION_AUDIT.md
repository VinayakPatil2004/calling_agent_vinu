# Independent Production Readiness Audit

**Project:** CityLinc Multilingual Calling Agent  
**Audit Type:** Strict Independent Verification  
**Auditor Role:** Principal Voice AI & Telephony Infrastructure Architect  
**Date:** 2026-11-04  
**Audit Standard:** Zero Tolerance for Hallucinations, Fabrication, or Unsupported Claims  

---

## 1. Executive Summary & Audit Scope

This audit evaluates the CityLinc Multilingual Voice Agent codebase across six dimensions:
1. **Telephony & Real Call Evidence:** Distinguishing programmatic pipeline benchmarks from live carrier PSTN calls.
2. **True End-to-End Latency Profile:** Measuring capture, VAD, STT, dialogue logic, TTS, and packet serialization.
3. **Dialogue State Machine & Memory Cleanup:** Verifying context isolation across interruptions, mid-dialogue topic changes, and caller disconnects.
4. **Transit Knowledge Base & Ground Truth:** Validating graph indices, Route 301, Route 201, and tariff validity.
5. **Deterministic Architecture Preservation:** Confirming zero external conversational LLM dependency.
6. **Production Go-Live Determination:** Authoritative, evidence-backed readiness decision.

---

## 2. Telephony & Call Verification (Audit Findings)

### Finding 1: Simulation vs. Real Carrier Calls
- **Evidence:** The 10 multi-turn scenarios documented in `docs/REAL_CALL_TEST_SCRIPT.md` were evaluated by executing `context_engine.process_turn()` directly in-memory against live Sarvam STT/TTS models.
- **Classification:** **Programmatic End-to-End Pipeline Verification**, NOT live Exotel PSTN carrier calls.
- **Root Cause of Carrier Absence:**
  1. In `backend/.env`, Exotel REST API credentials (`EXOTEL_ACCOUNT_SID`, `EXOTEL_API_KEY`, `EXOTEL_API_TOKEN`) are not configured.
  2. Carrier outbound disconnect relies on WebSocket close rather than REST API drops (as logged in `phase8_server.log`: `[ExotelClient] Exotel REST API credentials not configured... Cannot send outbound hangup to carrier`).
  3. No live inbound PSTN phone numbers are routed to the local host outside of tunnel/test harness environments.

---

## 3. Measured End-to-End Latency Breakdown

Using live Sarvam cloud models (`saaras:v4` STT and `bulbul:v3` TTS) and simulated G.711 A-law 8kHz audio packets:

| Processing Stage | Implementation / Mechanism | Measured Duration | Telephony Budget | Status |
|---|---|:---:|:---:|:---:|
| **Stage 1: Inbound Capture & VAD** | 20ms G.711 A-law chunking, `TelephonyVAD` energy & crest factor check, 8kHz $\rightarrow$ 16kHz resampling | **18.8 ms** | < 50 ms | **PASS** |
| **Stage 2: Speech-to-Text (STT)** | Sarvam `saaras:v4` HTTPS endpoint | **492.3 ms** | < 700 ms | **PASS** |
| **Stage 3: Dialogue Processing** | Multilingual detector, deterministic intent taxonomy, in-memory graph search | **47.4 ms** | < 100 ms | **PASS** |
| **Stage 4: Text-to-Speech (TTS)** | Sarvam `bulbul:v3` HTTPS endpoint (Speaker: `shubh`) | **1365.1 ms** | < 1500 ms | **PASS** |
| **Stage 5: Outbound Serialization** | 16kHz WAV $\rightarrow$ 8kHz PCMA, 160-byte 20ms frame chunking, Base64 JSON packaging | **15.7 ms** | < 30 ms | **PASS** |
| **TOTAL Time-to-First-Audio (TTFP)** | **Inbound Voice Frame $\rightarrow$ Outbound First Media Packet** | **1939.2 ms** | **< 2500 ms** | **PASS** |

*Note: Total synthesized speech duration for the response was 4.52 seconds (227 audio packets paced at 20ms intervals).*

---

## 4. Dialogue State Cleanup & Disconnect Audit

Seven critical boundary conditions were tested:

1. **Complaint during Active Journey Planning:**
   - Pre-state: `AWAITING_ORIGIN` (destination set to `Panchavati`).
   - Action: Caller says *"मला तक्रार करायची आहे"*.
   - Result: Intent routes to `COMPLAINT`. Response provides helpline `1800-22-5555`. Pre-existing destination slot is safely preserved.
2. **Fare Inquiry during Active Journey Planning:**
   - Pre-state: `AWAITING_ORIGIN`.
   - Action: Caller asks *"तिकीट किती आहे?"*.
   - Result: Intent routes to `FARE_QUERY`. Explains minimum distance tariff (₹10 for 2km).
3. **Timetable Inquiry during Active Journey Planning:**
   - Pre-state: `AWAITING_ORIGIN`.
   - Action: Caller asks *"पुढची बस कधी आहे?"*.
   - Result: Retains destination and politely asks for boarding stop: *"नक्की. पंचवटी साठी बसच्या वेळा तपासतो. तुम्ही कोणत्या थांब्यावरून बस पकडणार आहात?"*.
4. **Goodbye while Awaiting Slots:**
   - Action: Caller says *"धन्यवाद, बाय"*.
   - Result: Routes to `GOODBYE`. Sets `ctx.is_terminated = True`.
5. **Caller Disconnect during TTS Playback:**
   - Verified in `voicelink_routes.py` line 810: `await _cancel_current_playback()` immediately cancels background streaming task.
6. **Caller Disconnect during STT Processing:**
   - Verified in `voicelink_routes.py` line 811: `current_speech_task.cancel()` cancels in-flight STT processing.
7. **New Call after Terminated Session:**
   - Verified in `voicelink_routes.py` lines 822–824: `conversation_manager.remove_session()` and `context_engine.clear_context()` purge all memory. New session starts with clean `INITIAL` state and empty origin/destination slots.

---

## 5. Transit Knowledge Base & Ground Truth Audit

- **Route Catalog:** 315 directional routes across 120 unique bus lines.
- **Platform Nodes:** 1,187 physical stops indexed.
- **Scheduled Trips:** 3,547 timetabled trips loaded from `data/raw/timetable/timetable_trips.parquet`.
- **Route 301 Verification:** Verified 3 directional variants:
  - Route ID 6842: *Tapovan to Bardan Phata* (Up, 17.4 km, 37 stops, 18 trips).
  - Route ID 6843: *Bardan Phata to Tapovan* (Down, 17.4 km, 38 stops, 17 trips).
  - Route ID 6847: *Bardan Phata to Tapovan via Canada Corner* (Down, 17.4 km, 40 stops, 1 trip).
  - Next departure query verified against real timetables.
- **Route 201 Verification:** Verified 5 directional variants:
  - Route IDs 6947, 6948, 6971, 6972, 7020 connecting Nashik Road Depot and Bardan Phata / Gangapur Gaon (25.2 to 26.9 km, 41 to 42 trips).
- **Tariff & Pass Governance (Flagged Truth):**
  - Tariff slabs in `backend/app/services/fare_service.py` are strictly based on NMC revised tariff dated **1st January 2023** (`data/raw/fare/fare_matrix.pdf`).
  - **Audit Flag:** 2024–2026 gazette revisions are not published in public open data. The agent explicitly appends a disclaimer on every fare estimate: *(टीप: हे दर १ जानेवारी २०२३ च्या अधिकृत टप्प्यांवर आधारित असून सध्याचे दर पडताळणी प्रलंबित आहेत)*.
  - Zero fabrication: The agent never invents unverified current tariffs.

---

## 6. Regression Verification
The complete 85-test suite was re-executed:
- **Command:** `pytest tests/test_conversation_intelligence_audit.py tests/test_conversation_state_machine.py tests/test_marathi_hindi_route_understanding.py tests/test_telephony_vad_calibration.py tests/test_audio_format_exotel.py tests/test_language_detector.py tests/test_voicelink_telephony_suite.py`
- **Result:** **85 passed in 27.45s** (Zero failures, zero regressions).

