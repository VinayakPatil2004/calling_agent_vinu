# CityLinc Multilingual Real-Time Voice Agent

A production-grade, low-latency, multilingual voice agent for the **CityLinc Nashik Bus Service (NMPML)**, supporting **Marathi (`mr-IN`)**, **Hindi (`hi-IN`)**, and **English (`en-IN`)**.

Engineered for dual-mode consumption: **Web Commuter Browser Interface** and **Telephony Trunk Integration (SIP / 8kHz PCMA VoiceLink)**.

---

## 🏛️ Core Architecture (3-Tier Hybrid AI)

```mermaid
flowchart TD
    User(["Commuter (Web Browser / 1800 Telephony Call)"]) --> InputGate["Audio Ingestion & Acoustic Tuning<br/>(150-3400Hz Bandpass, 600ms VAD, Jitter Buffer)"]
    InputGate --> STT["Sarvam Speech-to-Text (saaras:v4)"]
    STT --> NLU{"Tier 1: Deterministic Transit Engine<br/>(&lt; 5ms, Zero-Hallucination)"}
    
    NLU -- "Known Route / Fare / Pass / Helpline" --> FastPath["CityLinc Ground Truth Knowledge<br/>(315 Routes, 1,187 Stops, Passes, Helpline)"]
    NLU -- "Complex / Conversational Inquiry" --> Tier2["Tier 2: LLM Tool Calling<br/>(Groq LLaMA 3.3 70B / OpenAI GPT-4o-mini)"]
    
    Tier2 --> TransitTools["Authoritative Transit Tools<br/>(search_bus_route, get_timetable, calculate_fare)"]
    TransitTools --> Tier2
    Tier2 -- "Cloud Provider Outage / Timeout" --> Tier3["Tier 3: Local Semantic Fallback"]
    
    FastPath & Tier2 & Tier3 --> VoiceSanitizer["clean_text_for_voice<br/>(Markdown Stripper & Speech Formatter)"]
    VoiceSanitizer --> TTS{"TTS Engine / Pre-Cached Audio"}
    TTS --> Outbound["Outbound Audio Stream<br/>(Opus / PCMA + Instant Barge-In Cancellation)"]
    Outbound --> User
```

1. **Tier 1 (Deterministic Fast-Path)**: Handles routes, stops, schedules, fares, bus passes, and municipal customer helplines in **< 5ms** with 100% ground-truth accuracy.
2. **Tier 2 (Hybrid LLM with Tool Calling)**: Orchestrates Groq LLaMA 3.3 70B (`llama-3.3-70b-versatile`, TTFT ~200ms) with OpenAI GPT-4o-mini backup. Functions are constrained to 4 authoritative tools, preventing hallucinated bus routes or fares.
3. **Tier 3 (Local Semantic Fallback & Circuit Breakers)**: Pre-cached audio assets and local fallback heuristics ensure **zero dead air** even if external APIs face outages or rate limits.

---

## 🎙️ Key Features

- **Dual Ingestion Channels**:
  - **Browser WebSockets**: Real-time microphone capture with client-side VAD, instant interruption/barge-in, and interactive leaflet map integration.
  - **Telephony VoiceLink (`/api/voicelink/*`)**: Native 8kHz PCMA (G.711 A-law) telecom stream with speech bandpass filtering (150–3400Hz) and anti-jitter burst buffers.
- **Citizen Customer Service & Helpline Coverage**:
  - **Lost Baggage / हरवलेले सामान**: Official Nashik depot helpline (`1800 233 0088` / `0253-2578500`) and complaint procedures.
  - **Senior Citizen & Divyang Passes**: 50% concession guidelines, age verification rules, and application centers.
  - **Luggage & Baggage Rules**: Free allowance up to 15 kg; excess luggage ₹10 per ticket.
  - **Digital Payments**: UPI QR code payment acceptance across all conductors.
  - **Operating Hours**: Daily bus schedule range from 06:00 AM to 10:30 PM.
  - **Old vs New CBS Distinction**: Clear routing differentiation between New CBS (Thakkar Bazaar / Trimbak corridor) and Old CBS (Central Stand).
  - **Telephony Repeat ("परत सांगा")**: Instant verbatim replay of the previous turn when callers ask to repeat.
- **Scalable State & Multi-Worker Session Engine**:
  - SQLite WAL mode backing multi-process uvicorn workers with automated TTL session janitor.
  - Anonymous IP rate-limiting (5 web sessions/day/IP) to prevent abuse while allowing unlimited telephony calls.
- **WebRTC Evolution Plan**:
  - Hardware AEC, UDP/SRTP transport, and sub-second TTFA (< 1.0s end-to-end) detailed in [WebRTC Architecture Plan](file:///d:/calling%20agent%20%20vinu/calling_agent_vinu/docs/webrtc_architecture_plan.md).

---

## 🚀 Quick Start

### 1. Install Dependencies
```bash
pip install -r requirements.txt
```

### 2. Configure Environment Variables
Copy `.env.example` to `backend/.env`:
```env
SARVAM_API_KEY="your-sarvam-api-key"
SARVAM_STT_MODEL="saaras:v4"
SARVAM_TTS_MODEL="bulbul:v3"
GROQ_API_KEY="your-groq-api-key"
OPENAI_API_KEY="your-openai-api-key"
DEFAULT_LANGUAGE="mr-IN"
HOST="0.0.0.0"
PORT=8000
AUDIO_CACHE_DIR="data/cache/audio"
RATE_LIMIT_WEB_SESSIONS_PER_DAY=5
```
> *Note: If LLM or Sarvam keys are unset, the system runs with deterministic transit intelligence and pre-cached audio fallbacks.*

### 3. Launch the Server
```bash
python -m uvicorn backend.app.main:app --host 0.0.0.0 --port 8000 --reload
```

### 4. Access the Browser Client
Navigate to `http://localhost:8000/` in Chrome or Edge.

---

## 🧪 Testing, Audits & Benchmarks

The project is governed by strict CI/CD and automated stress test suites:

```bash
# 1. Run the entire offline test suite (279 unit & integration tests)
python -m pytest -q

# 2. Run Citizen Customer Service Real-World Benchmark (34 live scenarios)
python scripts/benchmarks/citizen_scenario_audit.py

# 3. Run Concurrency Stress Harness (50 simultaneous Web & Telephony callers)
python scripts/benchmarks/stress_concurrency.py

# 4. Run Memory Leak & 1,000-Turn Longevity Audit
python scripts/benchmarks/memory_leak_audit.py

# 5. Run Web Audio Capture & VAD Lifecycle Test
node tests/test_app_capture_lifecycle.js
```

---

## 📁 Project Structure

```
├── backend/
│   └── app/
│       ├── main.py                     # FastAPI app initialization & lifespans
│       ├── api/
│       │   ├── websocket_routes.py     # Browser real-time voice & map channel
│       │   ├── voicelink_routes.py     # 8kHz PCMA Telephony trunk channel
│       │   └── rest_routes.py          # Health & diagnostics endpoints
│       ├── core/                       # Config, rate limits, structured logging
│       ├── integrations/
│       │   ├── sarvam/                 # Sarvam STT (saaras:v4) & TTS (bulbul:v3)
│       │   └── llm/                    # Groq LLaMA 3.3 70B & OpenAI GPT-4o-mini
│       ├── services/
│       │   ├── route_engine.py         # Network graph & 315-route lookup
│       │   ├── conversation_context.py # NLU, state machine & 8 helpline handlers
│       │   ├── acoustic_tuner.py       # Speech bandpass, silence VAD & jitter buffer
│       │   ├── transit_tools.py        # Authoritative tool calling definitions
│       │   ├── circuit_breaker.py      # Error budgeting & provider failovers
│       │   ├── audio_cache.py          # Pre-rendered PCMA/WAV fallback audio
│       │   └── session_store.py        # Multi-worker SQLite WAL session manager
│       └── static/                     # Web Audio, VAD, leaflet map, app.js
├── data/
│   ├── raw/                            # Timetables, route networks & fare rules
│   └── reports/                        # Production certification & profiling reports
├── docs/                               # Phase specifications & WebRTC blueprint
│   ├── phase.md                        # Master phase tracking roadmap
│   ├── phase1.md - phase7.md           # Engineering specifications & verification
│   └── webrtc_architecture_plan.md     # WebRTC UDP audio transport blueprint
├── scripts/benchmarks/                 # Concurrency, latency, memory & truth audits
└── tests/                              # 279 automated deterministic tests
```

---

## 📑 Roadmap & Phase Documentation

- **[Master Phases Roadmap](file:///d:/calling%20agent%20%20vinu/calling_agent_vinu/docs/phase.md)**: Overview of all completed engineering phases.
- **[Phase 1: Security & Repo Cleanliness](file:///d:/calling%20agent%20%20vinu/calling_agent_vinu/docs/phase1.md)**
- **[Phase 2: Test Suite Determinism](file:///d:/calling%20agent%20%20vinu/calling_agent_vinu/docs/phase2.md)**
- **[Phase 3: Core Crash-Proofing & Fallbacks](file:///d:/calling%20agent%20%20vinu/calling_agent_vinu/docs/phase3.md)**
- **[Phase 4: Scalable Session & State Engine](file:///d:/calling%20agent%20%20vinu/calling_agent_vinu/docs/phase4.md)**
- **[Phase 5: Acoustic Tuning & Telephony Buffer](file:///d:/calling%20agent%20%20vinu/calling_agent_vinu/docs/phase5.md)**
- **[Phase 6: Hybrid AI & Tool Calling](file:///d:/calling%20agent%20%20vinu/calling_agent_vinu/docs/phase6.md)**
- **[Phase 7: Full Stress Audit & Production Certification](file:///d:/calling%20agent%20%20vinu/calling_agent_vinu/docs/phase7.md)**
- **[Phase 8: WebRTC Real-Time Media Architecture](file:///d:/calling%20agent%20%20vinu/calling_agent_vinu/docs/webrtc_architecture_plan.md)**






Username: admin
Password: CityLinc@Admin2026!