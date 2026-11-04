# CityLinc Final Regression Test Results

**Date:** 2026-11-04  
**Environment:** Python 3.14.4 on Windows (Virtualenv `.\venv`)  
**Backend:** FastAPI / Uvicorn  
**Telephony:** Exotel Media Streams (`/api/telephony/exotel/stream`)  
**STT/TTS Provider:** Sarvam AI (`saaras:v4`, `bulbul:v3`)  
**Total Regression Test Count:** 85  
**Result:** **85 PASSED / 0 FAILED** (100% Pass Rate)  
**Execution Duration:** 25.95 seconds  

---

## 1. Test Suite Summary Table

| Test Suite File | Domain Covered | Tests | Passed | Failed | Status |
|---|---|:---:|:---:|:---:|:---:|
| `tests/test_conversation_intelligence_audit.py` | 16-Intent Taxonomy, Dialogue State Transitions, Examples A-G, Language Continuity, Bounded Clarification | 24 | 24 | 0 | **PASS** |
| `tests/test_conversation_state_machine.py` | Location Declaration, Slot Filling, Negation Correction, Inverted Prepositions | 8 | 8 | 0 | **PASS** |
| `tests/test_marathi_hindi_route_understanding.py` | Colloquial Fillers, Oblique Cases (*दत्त मंदिरपासून शालीमारकडे*), Station Resolution | 10 | 10 | 0 | **PASS** |
| `tests/test_telephony_vad_calibration.py` | Barge-in Sensitivity, Acoustic Echo Immunity, Energy Ratios, Preroll Integrity | 13 | 13 | 0 | **PASS** |
| `tests/test_audio_format_exotel.py` | 8kHz G.711 A-law / 16kHz PCM Conversions, 20ms Frame Chunking, Odd-Byte Resilience | 8 | 8 | 0 | **PASS** |
| `tests/test_language_detector.py` | Devanagari Lexicon Disambiguation, Hinglish/Romanized Detection, Acoustic Weighting | 10 | 10 | 0 | **PASS** |
| `tests/test_voicelink_telephony_suite.py` | Exotel WebSocket Lifecycle, 3 Calls/Day Limit, 180s Cutoff, Idempotent Webhooks | 12 | 12 | 0 | **PASS** |
| **TOTAL** | **Complete CityLinc Telephony & Intelligence Pipeline** | **85** | **85** | **0** | **100% PASS** |

---

## 2. Infrastructure & Service Verification

- **Application Startup:** Verified clean import and startup of `backend.app.main:app`.
- **Health Check (`GET /health`):**
  - HTTP Status: `200 OK`
  - Response:
    ```json
    {
      "status": "healthy",
      "service": "CityLinc Multilingual Voice Agent",
      "sarvam_api_key_configured": true,
      "timetables_loaded": 3547,
      "routes_loaded": 120
    }
    ```
- **Sarvam AI Connectivity:**
  - TTS Synthesis (`bulbul:v3`): Verified live endpoint connectivity; successfully synthesized audio base64 payload.
  - STT Transcription (`saaras:v4`): Verified live endpoint connectivity; audio transcription returned language `mr-IN` and matched ground truth text.
  - API Key Safety: Validated without printing credentials.
- **Exotel WebSocket Configuration:**
  - Inbound: G.711 A-law (PCMA) 8kHz mono $\rightarrow$ 16kHz linear PCM resampling.
  - Outbound: 16kHz WAV $\rightarrow$ 8kHz PCMA mono chunked into 160-byte 20ms frames $\rightarrow$ base64 JSON payload.
  - Barge-in Cancellation: Confirmed transmission of `{"event": "clear", "stream_sid": ...}` on speech detection during playback.

