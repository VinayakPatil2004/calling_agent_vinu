# CityLinc Calling Agent — Data Flow Diagram (DFD) Level 1

**Project:** CityLinc Multilingual Calling Agent (`D:\Calling Agent New`)  
**Architecture:** 100% LLM-Free Deterministic Real-Time Voice Agent  
**Document Type:** Systems Engineering & Data Flow Specification  
**Status:** Production Verified Architecture  

---

## 1. Executive Summary

This document specifies the **Data Flow Diagram (DFD) Level 1** for the CityLinc Multilingual Calling Agent platform. 

The system operates as a zero-external-LLM, high-throughput voice agent that processes real-time audio streams from telephony (Exotel) and web browser interfaces, performs deterministic Marathi, Hindi, and English natural language understanding, queries a local transit network graph (1,187 stations, 315 routes, 3,547 timetable trips), and streams paced audio responses back with sub-2-second end-to-end latency and full barge-in interruption capability.

---

## 2. Context Diagram (DFD Level 0) Overview

Before examining Level 1 processes, the Context Diagram defines the system boundary and external entities:

```mermaid
flowchart LR
    %% External Entities
    E1["Caller<br>(PSTN Handset / Phone)"]
    E2["Web User<br>(Browser Mic / UI)"]
    E3["Exotel Telephony Gateway<br>(PSTN Bridge & Webhooks)"]
    E4["Sarvam AI Cloud<br>(STT saaras:v4 & TTS bulbul:v3)"]
    E5["Transit Authority / Admin<br>(Monitoring Dashboard)"]

    %% Core System
    SYS["0.0<br>CityLinc Multilingual<br>Calling Agent System"]

    %% Data Flows
    E1 <-->|"Voice Audio (PSTN Call)"| E3
    E3 -->|"Inbound Webhook & WebSocket Media (G.711 A-law 8kHz)"| SYS
    SYS -->|"Outbound WebSocket Audio (G.711 A-law 160B Chunks) & Clear Events"| E3
    E2 <-->|"Raw 16kHz PCM Audio & UI Events"| SYS
    SYS -->|"Audio Buffer (16kHz WAV)"| E4
    E4 -->|"Transcript Text & Language Hint"| SYS
    SYS -->|"Response Text (Marathi / Hindi / English)"| E4
    E4 -->|"Synthesized Speech Audio (16kHz WAV)"| SYS
    SYS -->|"Aggregated Metrics & Call Reports"| E5
```

---

## 3. Data Flow Diagram Level 1 (DFD Level 1)

The following diagram decomposes Process `0.0` into six modular sub-processes, mapping interactions between external entities, business logic engines, and six durable database data stores:

```mermaid
flowchart TD
    %% =========================================================================
    %% EXTERNAL ENTITIES
    %% =========================================================================
    subgraph ENTITIES["External Entities"]
        EXOTEL["External Entity: Exotel Telephony Gateway"]
        BROWSER["External Entity: Web Browser Client"]
        SARVAM["External Entity: Sarvam AI Speech Cloud"]
        ADMIN["External Entity: Supervisor / Dashboard"]
    end

    %% =========================================================================
    %% DATA STORES
    %% =========================================================================
    subgraph STORES["Data Stores (PostgreSQL / SQLite)"]
        D1[("D1: Daily Call Limits<br>[daily_call_counters]")]
        D2[("D2: Call Sessions & Turns<br>[call_sessions, call_turns]")]
        D3[("D3: Intelligence & Events<br>[intent_logs, call_events]")]
        D4[("D4: Transit Network Graph<br>[stations, routes, route_stops, timetables, places]")]
        D5[("D5: Fare & Pass Catalogue<br>[fare_rules, bus_pass_products]")]
        D6[("D6: System Telemetry<br>[system_errors]")]
    end

    %% =========================================================================
    %% PROCESSES (LEVEL 1)
    %% =========================================================================

    P1["1.0<br>Call Ingestion &<br>Rate Enforcement"]
    P2["2.0<br>Audio Ingestion, Framing<br>& VAD Barge-In Engine"]
    P3["3.0<br>Speech Recognition &<br>Language Identification"]
    P4["4.0<br>Conversational Logic &<br>Transit Graph Resolution"]
    P5["5.0<br>Speech Synthesis &<br>Monotonic Playout Pacing"]
    P6["6.0<br>Session Audit,<br>Lifecycle & Error Tracking"]

    %% =========================================================================
    %% DATA FLOWS (P1: CALL INGESTION)
    %% =========================================================================
    EXOTEL -->|"1. Inbound Webhook (Call SID, Caller Phone, From)"| P1
    P1 -->|"2. Check & Atomic Increment Daily Calls (IST)"| D1
    D1 -->|"3. Counter State (Allowed: <=3, Rejected: >3)"| P1
    P1 -->|"4. Initialize Session (caller_hash, masked_phone)"| D2
    P1 -->|"5. Accept WSS Connection OR Limit Audio Stream"| EXOTEL

    %% =========================================================================
    %% DATA FLOWS (P2: AUDIO FRAMING & VAD)
    %% =========================================================================
    EXOTEL -->|"6. Media Packets (Base64 A-law 8kHz)"| P2
    BROWSER -->|"6b. Linear PCM16 Frames"| P2
    P2 -->|"7. Log Barge-In Interrupt Event"| D3
    P2 -->|"8. Pre-roll Buffer + Utterance Assembly (~440ms Silence)"| P3
    P2 -.->|"Barge-In Signal (Clear Outbound Queue)"| P5

    %% =========================================================================
    %% DATA FLOWS (P3: SPEECH RECOGNITION)
    %% =========================================================================
    P3 -->|"9. WAV Audio Buffer (16kHz 16-bit Mono)"| SARVAM
    SARVAM -->|"10. STT Transcript + Language Hint (saaras:v4)"| P3
    P3 -->|"11. Normalized User Utterance + Language Code"| P4

    %% =========================================================================
    %% DATA FLOWS (P4: CONVERSATIONAL LOGIC & TRANSIT GRAPH)
    %% =========================================================================
    P4 -->|"12. Log NLU Intent & Extracted Entities"| D3
    P4 -->|"13. Query Station, Route, Timetable, Hospital"| D4
    D4 -->|"14. Timetable Departures, Frequencies, Stops"| P4
    P4 -->|"15. Query Fare Distance Slabs & Bus Pass Rates"| D5
    D5 -->|"16. Adult/Child Fare (₹), Pass Prices"| P4
    P4 -->|"17. Deterministic Speech Text (Marathi / Hindi / English)"| P5
    P4 -->|"18. Record Conversational Turn (user_text, assistant_text)"| D2

    %% =========================================================================
    %% DATA FLOWS (P5: SPEECH SYNTHESIS & PLAYOUT)
    %% =========================================================================
    P5 -->|"19. Synthesize Request Text (bulbul:v3)"| SARVAM
    SARVAM -->|"20. Synthesized Audio (16kHz WAV)"| P5
    P5 -->|"21. Uniform 160B A-law Packets (20ms Deadline Paced)"| EXOTEL
    P5 -->|"21b. Web Audio Output"| BROWSER
    P5 -.->|"Playout Acoustic Echo Tracking"| P2

    %% =========================================================================
    %% DATA FLOWS (P6: SESSION AUDIT & TELEMETRY)
    %% =========================================================================
    P1 -.->|"Session Status Updates"| P6
    P2 -.->|"Audio Exceptions"| P6
    P3 -.->|"STT Failures"| P6
    P4 -.->|"State Machine Transition"| P6
    P5 -.->|"Playout Timing Drift"| P6
    P6 -->|"22. Capture Error Trace & Component Diagnostic"| D6
    P6 -->|"23. Update Final Duration & Disconnect Reason"| D2
    D2 -.->|"Aggregated Call Telemetry"| ADMIN
    D6 -.->|"System Health & Error Reports"| ADMIN
```

---

## 4. Detailed Process Specifications

### Process 1.0: Call Ingestion & Rate Enforcement
- **Description:** Receives incoming telephony calls and web sessions. Enforces caller privacy and telephony security.
- **Inputs:**
  - `Inbound Webhook`: HTTP POST from Exotel containing `CallSid`, `From` (caller phone number), and `CallType`.
  - `Browser WebSocket Connect`: HTTP Upgrade request with query parameter `session_id`.
- **Processing Logic:**
  - Normalizes phone numbers to standard E.164 (e.g., `+919876543210`).
  - Computes SHA-256 `caller_hash` and masks number as `+91 98*** **210`. Raw phone numbers are **never stored** in any database table.
  - Queries `D1: daily_call_counters` for `(caller_hash, ist_date)`.
  - If `connected_count >= 3`, marks call as `rejected_limit`, plays the Marathi daily limit warning message, awaits playout completion, and disconnects.
  - If `connected_count < 3`, establishes the WebSocket connection, creates a record in `D2: call_sessions` (`status='initiated'`), and initializes the 180s hard timeout watchdog.
- **Outputs:**
  - Call accepted / stream started (`session_id`, `provider_call_id`).
  - Initial greeting trigger.

---

### Process 2.0: Audio Ingestion, Framing & VAD Barge-In Engine
- **Description:** Real-time inbound audio streaming engine running over WebSocket. Decodes incoming carrier audio, performs 20ms uniform framing, WebRTC VAD classification, and barge-in interruption detection.
- **Inputs:**
  - Inbound WebSocket JSON messages: `{"event": "media", "media": {"payload": "<Base64 G.711 A-law 8kHz>"}}`.
- **Processing Logic:**
  - Base64 decodes and runs through lookup table (LUT) conversion from 8-bit logarithmic A-law to 16-bit linear PCM (`alaw_to_linear`).
  - Buffers linear PCM into an accumulation jitter buffer and slices into exact 20ms frames (160 samples = 320 bytes at 8kHz).
  - Resamples 8kHz frames to 16kHz for speech recognition.
  - Evaluates acoustic metrics: Root Mean Square (RMS) energy, Zero Crossing Rate (ZCR), crest factor, and WebRTC VAD probability.
  - **Barge-in Detection:** If bot is currently speaking (`is_bot_speaking = True`) and caller speaks with valid vocal energy exceeding the dynamic noise/echo floor for 3 consecutive frames (~120ms):
    1. Emits cancellation signal to Process 5.0 (`playback_generation += 1`, clear playout queue).
    2. Sends Exotel WebSocket `{"event": "clear", "stream_sid": "..."}` to stop carrier handset playout immediately.
    3. Logs interruption event into `D3: call_events`.
  - **Utterance Endpointing:** Maintains a 100ms rolling pre-roll buffer to preserve initial consonants. Collects caller speech frames until **authoritative trailing silence reaches 440ms** (`accumulated_silence_sec >= 0.435s`).
  - **Short Utterance Validation:** Accepts utterances down to 180ms (`MIN_UTTERANCE_BYTES = 5,760B`) provided vocal energy meets minimum vocal thresholds (RMS $\ge 220$ or peak $\ge 1200$).
- **Outputs:**
  - Complete, framed 16kHz PCM audio buffer forwarded to Process 3.0.

---

### Process 3.0: Speech Recognition & Language Identification
- **Description:** Transforms speech audio into high-accuracy multilingual text using Sarvam AI and identifies the conversational language.
- **Inputs:**
  - 16kHz 16-bit Mono WAV audio buffer from Process 2.0.
- **Processing Logic:**
  - Calls Sarvam AI `saaras:v4` REST STT API with acoustic model hints.
  - Receives raw transcript text and detected language score.
  - Runs trilingual language detection (`mr-IN`, `hi-IN`, `en-IN`):
    - Evaluates Devanagari Unicode scripts and Marathi-specific functional markers (e.g., "आहे", "कधी", "कुठे", "पाहिजे", "भाडं").
    - Applies contextual hysteresis (+2 score boost to current session language) to avoid mid-sentence flickering.
  - Updates `call_sessions.current_language` if the caller switches language explicitly.
- **Outputs:**
  - Cleaned transcript text and verified language code passed to Process 4.0.

---

### Process 4.0: Conversational Logic & Transit Graph Resolution
- **Description:** 100% deterministic, LLM-free conversation state machine and transit intelligence engine.
- **Inputs:**
  - User text and language code from Process 3.0.
  - Active conversation session context (slot values for origin, destination, intent).
- **Processing Logic:**
  - Classifies utterance into one of 16 canonical intents (`GREETING`, `CAPABILITY_ENQUIRY`, `CURRENT_LOCATION`, `DESTINATION_SPECIFICATION`, `ORIGIN_AND_DESTINATION`, `ROUTE_TIMETABLE`, `NEXT_BUS`, `BUS_FREQUENCY`, `DIRECT_ROUTE_CHECK`, `FARE_ENQUIRY`, `BUS_PASS_ENQUIRY`, `LOST_AND_FOUND`, `COMPLAINT_LOGGING`, `STOPPING_QUERY`, `AFFIRMATION`, `NEGATION`).
  - Logs intent classification details, extracted entities, and confidence score into `D3: intent_logs`.
  - **Transit Network Resolution:**
    - Resolves station names using phonetic matching and aliases in `D4: stations`, `places`, `place_aliases`, and `stop_aliases`.
    - Queries `D4: routes`, `route_stops`, and `timetable_trips` for direct routes, departure ETAs, and hop-by-hop transfers.
    - If origin and destination are specified, computes total corridor distance.
  - **Tariff & Bus Pass Resolution:**
    - Queries `D5: fare_rules` using cumulative distance against the 32 official tariff slabs (₹10 minimum, ₹30 max per 10km above 62km).
    - Queries `D5: bus_pass_products` for Open-Ended (₹110/day, ₹2,100/month) and Student Passes (50% concession).
  - Formulates natural, grammatically correct responses in native Marathi, Hindi, or English using verified transit templates.
  - Enforces bounded clarification guard: maximum 2 clarification attempts before offering operator assistance or default timetable alternatives.
- **Outputs:**
  - Final response text sent to Process 5.0 for speech synthesis.
  - Turn data (`user_text`, `assistant_text`, `intent`, `latency_ms`) written to `D2: call_turns`.

---

### Process 5.0: Speech Synthesis & Monotonic Playout Pacing
- **Description:** Converts assistant text to natural voice audio and streams paced packets to Exotel or Web Browser.
- **Inputs:**
  - Assistant response text from Process 4.0.
  - Stream session ID (`stream_sid`).
- **Processing Logic:**
  - Calls Sarvam AI `bulbul:v3` TTS API in the session's active language (`mr-IN`, `hi-IN`, or `en-IN`).
  - Receives 16kHz WAV audio, strips header to raw linear PCM, downsamples to 8,000 Hz, and encodes to G.711 A-law via `linear_to_alaw` lookup table.
  - Chunks audio into uniform 160-byte frames (exactly 20ms at 8kHz).
  - Enqueues chunks into a single-worker FIFO queue (`playback_queue`) tagged with `(generation_id, chunk_bytes, duration, stream_sid, is_last, completion_event)`.
  - **Monotonic Deadline Pacing:** Background loop paces outbound packets using hardware clock (`time.monotonic()`):
    `next_deadline += 0.020s` — reduces Windows timer drift from 120ms to under 1.6ms.
  - Base64 encodes each chunk into Exotel JSON: `{"event": "media", "stream_sid": "...", "media": {"payload": "..."}}`.
  - Maintains `is_bot_speaking = True` until the last chunk completes plus an 80ms acoustic propagation grace period.
- **Outputs:**
  - Paced 20ms audio packets streamed to `Exotel Telephony Gateway` or `Browser Client`.

---

### Process 6.0: Session Audit, Lifecycle & Error Tracking
- **Description:** Manages call termination, session metrics calculation, 180s hard timeout enforcement, and system observability.
- **Inputs:**
  - WebSocket disconnects, provider stop events, or 180-second timer trigger.
  - Runtime exceptions from audio, STT, TTS, or database layers.
- **Processing Logic:**
  - Calculates total connected call duration (`duration_seconds = disconnected_at - connected_at`).
  - Sets final call status (`completed`, `failed`, or `rejected_limit`) and `termination_reason` in `D2: call_sessions`.
  - If call connected successfully, commits the caller's incremented slot in `D1: daily_call_counters`.
  - Captures uncaught exceptions, network timeouts, and audio decode failures in `D6: system_errors` with full stack traces.
- **Outputs:**
  - Finalized session record in database.
  - Diagnostic error logs for operations and monitoring.

---

## 5. Data Store Dictionary

| Store ID | Name | Physical Tables | Data Retained | Retention Policy |
|---|---|---|---|---|
| **D1** | Daily Call Limits | `daily_call_counters` | `caller_hash`, `ist_date`, `connected_count` (0–3) | Rolled over daily at 00:00:00 IST |
| **D2** | Call Sessions & Turns | `call_sessions`, `call_turns` | Session status, duration, language, user text, assistant text, latency | Permanent historical audit trail |
| **D3** | Intelligence & Events | `intent_logs`, `call_events` | Raw utterances, classified intents, confidence, barge-in timestamps | Permanent analytics & training data |
| **D4** | Transit Network Graph | `stations`, `routes`, `route_stops`, `timetable_trips`, `stop_aliases`, `places`, `place_aliases` | Physical bus stops, routes, hop sequences, departures, landmark coordinates | Static master data (updated on GTFS release) |
| **D5** | Fare & Pass Catalogue | `fare_rules`, `bus_pass_products` | 32 distance tariff slabs, daily/monthly pass prices, concession rules | Static master data (updated on municipal tariff changes) |
| **D6** | System Telemetry | `system_errors` | Component, error type, error message, Python stack traces | Rotated every 90 days |

