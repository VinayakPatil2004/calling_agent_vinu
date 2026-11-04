# Production Readiness & Deployment Checklist
**Project:** CityLinc Multilingual Calling Agent (`D:\Calling Agent New`)  
**Evaluation Date:** 2026-11-04  
**Current Status:** **PRODUCTION-READY FOR FIELD TELEPHONY TESTING**

---

## 1. Production Readiness Scorecard

| Domain | Criteria | Status | Notes |
| :--- | :--- | :---: | :--- |
| **Audio Stability** | Linear PCM 16-bit 8kHz slin protocol | PASS | 3200-byte chunks, 190ms pacing, zero static. |
| **Barge-in / Echo** | Interruption & audio queue management | PASS | Decoupled playback task cancelled on speech onset or clear event. |
| **Speech Recognition** | Sarvam STT `saaras:v4` integration | PASS | Live key configured, natural VAD endpointing (~500ms trailing silence). |
| **Speech Synthesis** | Sarvam TTS `bulbul:v3` integration | PASS | Live key configured, 82.9k chars audio verified without quota errors. |
| **Conversation State** | Location vs Origin vs Destination | PASS | Explicit `current_location` state; no premature route searches. |
| **Route Pathfinding** | Direct & connecting bus search | PASS | 120 routes, 3,547 trips verified from PostgreSQL Supabase & local dataset. |
| **Transit Filtering** | Generic tokens blocked | PASS | "कुठे", "थांबा", "बस", "मार्ग" match 0 stations and return clarification. |
| **Call Limits** | 3 calls/day & 180s duration | PASS | Enforced asynchronously; daily reset in Asia/Kolkata timezone. |
| **Observability** | Structured per-turn telemetry | PASS | Logs STT, logic, TTS, and total latency with masked caller numbers. |
| **Automated Testing** | Unit, regression, telephony test suite | PASS | 82 passed, 0 failed across test suite. |

---

## 2. Measurable Latency Profile

Based on benchmark runs:
- **Audio Capture & VAD Endpointing:** 500ms - 600ms trailing silence.
- **Sarvam STT (`saaras:v4`):** 750ms - 1100ms.
- **Deterministic Transit Routing & Context State:** 1ms - 8ms.
- **Sarvam TTS (`bulbul:v3`):** 900ms - 1400ms.
- **Total Conversational Turn Latency:** ~2.2s - 3.1s from user speech end to first audio playback.

---

## 3. Deployment & Operational Runbook

### Prerequisites
- Python 3.11+ / 3.14 virtual environment: `.\venv`
- Valid Sarvam AI API Key configured in `backend/.env`: `SARVAM_API_KEY=...`
- Supabase PostgreSQL credentials configured in `backend/.env`
- Port 8000 free and accessible

### Startup Commands

**Terminal 1 (Backend Application):**
```powershell
cd "D:\Calling Agent New"
.\venv\Scripts\python.exe -m uvicorn backend.app.main:app --host 0.0.0.0 --port 8000 --reload
```

**Terminal 2 (Cloudflare Public Tunnel):**
```powershell
cloudflared tunnel --url http://127.0.0.1:8000
```

### Exotel Flow Builder Configuration
In the Voicebot Applet:
Enter the active WebSocket stream URL:
```text
wss://<your-active-subdomain>.trycloudflare.com/api/telephony/exotel/stream
```
*(Alternatively, entering `https://<your-active-subdomain>.trycloudflare.com/api/telephony/exotel/stream` also works seamlessly via the new HTTP endpoint).*

---

## 4. Remaining External Dependencies
1. **Dynamic Cloudflare Tunnel Subdomain:** Because a free trycloudflare tunnel assigns a new subdomain upon restart, the Exotel Voicebot Applet URL must be updated whenever the tunnel restarts (or a persistent named tunnel should be configured for production).
2. **Third-Party Telephony Latency:** Carrier PSTN line delays and Sarvam cloud network latency constitute external dependencies.
3. **Daily Limit Watchdog:** Each caller phone is allowed 3 calls per calendar day (IST). In testing, use fresh numbers or test fixtures to avoid hitting the daily limit.

