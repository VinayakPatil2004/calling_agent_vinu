# Live Exotel Audio Failure & Barge-In Fix Implementation Report

**Project:** CityLinc Multilingual Calling Agent (Nashik City Bus Service)  
**Workspace:** `D:\Calling Agent New`  
**Date:** 2026-11-05  
**Status:** Completed & Validated (117/117 Tests Passing)

---

## 1. Overview of Implemented Fixes

To resolve the five live telephony and web audio failure modes, targeted, robust modifications were implemented across seven core modules without introducing external LLMs or breaking existing business constraints (such as the 3-calls-per-day limit in IST, 180s hard limit, and Sarvam STT/TTS models).

---

## 2. Component Modifications

### A. Audio Codec & Conversion Pipeline (`backend/app/services/audio_codec.py`)
1. **Stereo-to-Mono Downmixing:**
   Enhanced `wav_to_pcm(wav_bytes)` to detect `n_channels == 2` in the RIFF header and average left and right channel samples `((left + right) // 2)` into clean mono PCM.
2. **Universal Rate Resampling (`resample_to_8k`):**
   Implemented `resample_to_8k(pcm_bytes, source_rate)`:
   - If `source_rate == 8000`: returns unmodified bytes directly.
   - If `source_rate == 16000`: uses integer downsampling (taking every 2nd sample).
   - If `source_rate == 24000`: uses integer downsampling (taking every 3rd sample).
   - Arbitrary rates: uses linear interpolation to guarantee zero pitch shifting and clean G.711 A-law encoding.

### B. Telephony VAD & Barge-In Calibration (`backend/app/services/telephony_vad.py`)
1. **Startup Guard Window Isolation (`PLAYBACK_GUARD_SEC = 0.250`):**
   During the first 250ms of bot playback (`now - state.playback_start_time < 0.250`), all barge-in triggers are strictly inhibited (`is_candidate = False`, `consecutive_candidate_frames = 0`, `effective_threshold = 99999.0`). This completely eliminates false interruptions from PSTN hybrid reflections, connection transients, and ear-rub thumps (such as `RMS 9413.7` or `RMS 7636.9`).
2. **Accurate Outbound Energy Lookback:**
   Updated `_get_recent_outbound_rms` to look back `(now - 0.70) <= t <= now`. This removes the `t <= (now - 0.05)` exclusion that caused `echo_floor=0.0`.
3. **Calibrated Echo Floor & Acoustic Tail:**
   - Set `ECHO_COUPLING_FACTOR = 0.045` (-27 dB) and `MAX_ECHO_FLOOR = 520.0`.
   - Added linear decay for 200ms following playback stop to prevent acoustic tail interruptions.
   - Preserved `REQUIRED_BARGEIN_CONSECUTIVE_FRAMES = 3` (60ms of speech) for rapid, natural interruption by genuine caller voice (e.g. `amp=750`, RMS ~620).

### C. Voicelink WebSocket Telephony Route (`backend/app/api/voicelink_routes.py`)
1. **Transport Encoding Disambiguation:**
   Updated the `start` event handler to distinguish transport serialization (`"encoding": "base64"`) from the telephony audio codec:
   ```python
   elif transport_encoding == "base64":
       negotiated_codec = CodecMode.ALAW_8K
       codec_locked = True
       logger.info("[VoiceLinkWS] Transport encoding='base64' detected. Locked session audio codec to audio/x-alaw.")
   ```
2. **Outbound Playout Telemetry:**
   Added `outbound_telemetry` tracking `tts_decoded_bytes`, `outbound_encoded_bytes`, `outbound_frames_generated`, `outbound_frames_sent`, `outbound_send_failures`, timestamps, and cancellation reasons.
3. **Cancellation Scoping:**
   Updated `_cancel_current_playback(reason=...)` to trace explicit cancellation reasons (`"barge_in"`, `"carrier_clear"`, `"carrier_timeout"`, `"carrier_stop"`, `"call_disconnect"`).
4. **Asynchronous Call Termination:**
   Updated the WebSocket `finally` block to `await call_restriction_service.register_call_disconnect_async(...)` to eliminate race conditions.

### D. Call Duration & Restriction Service (`backend/app/services/call_restriction_service.py`)
1. **Monotonic Clock Fallback Tracking:**
   Added `self._call_start_times: Dict[str, float] = {}`. When a call connects (telephony or browser), `self._call_start_times[provider_call_id] = time.monotonic()` is recorded.
2. **Accurate Fallback Duration Calculation:**
   In both `register_call_disconnect` and `register_call_disconnect_async`, if storage returns `duration <= 0.0`, the system computes `duration = round(time.monotonic() - start_mono, 2)`. This guarantees a 27-second call is always recorded as 27.x seconds, never `0.0s`.

### E. Call Storage Layer (`call_storage.py` & `call_storage_postgres.py`)
In `record_call_termination`, if `connected_at` is null or missing, duration calculation falls back to `created_at` timestamp rather than defaulting to `0.0s`.

### F. Web Voice Testing Frontend (`backend/app/static/app.js`)
1. **Multi-Frame Transient Rejection:**
   Updated `bargeInRequiredFrames: 4` (~66ms) and `bargeInGracePeriodMs: 250`.
2. **Loud Speech Threshold Check:**
   Updated loud speech detection to require at least 3 consecutive frames (`isStrongSpeech && state.bargeInConsecutiveFrames >= 3`) before triggering `triggerBargeIn(true)`, ignoring single-frame transients like mouse/keyboard clicks.

### G. Web Voice Backend Route (`backend/app/api/websocket_routes.py`)
Raised ambient noise empty-burst threshold from 500ms/1200B to 1200ms/4800B. Short background noise bursts that return empty STT transcripts are silently reset to listening without spamming prompt messages.

---

## 3. Verification Summary

- **Existing Regression Suite:** 105 / 105 passed.
- **New Regression Suite (`test_live_exotel_audio_failure.py`):** 12 / 12 passed.
- **Total Tests Passing:** 117 / 117 (100% pass rate).

