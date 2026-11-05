# Live Exotel Audio Failure & Barge-In Root Cause Audit

**Project:** CityLinc Multilingual Calling Agent (Nashik City Bus Service)  
**Workspace:** `D:\Calling Agent New`  
**Architecture:** Deterministic finite-state machine with Transit Graph, zero external LLMs  
**Telephony Transport:** Exotel Audio Streaming WebSocket (`/api/telephony/exotel/stream`)  
**Speech-to-Text (STT):** Sarvam `saaras:v4` (`mr-IN`, `hi-IN`, `en-IN`)  
**Text-to-Speech (TTS):** Sarvam `bulbul:v3` (`mr-IN`, `hi-IN`, `en-IN`)  
**Date:** 2026-11-05

---

## Executive Summary

Despite achieving a 105/105 pass rate in offline unit testing, live Exotel PSTN calls and browser-based audio testing exhibited five critical live audio defects:
1. **Audibility & Cancellation:** The caller could not hear the bot speak reliably.
2. **Self-Interruption (False Barge-In):** The bot interrupted its own TTS playback on frame 1–3 (< 60ms) due to immediate incoming bot audio reflection (`rms=9413.7`, `echo_floor=0.0`, `thresh=500.0`).
3. **Web Voice False Turn Triggers:** Background noise and single-frame audio transients (mouse/keyboard clicks) triggered false barge-ins and spam clarification prompts.
4. **Codec Warning:** Codec negotiation emitted warnings (`Unsupported codec requested: 'base64'. Falling back to audio/x-alaw.`).
5. **0.0s Call Duration:** Actual 27-second telephone calls were recorded as `0.0s` duration in PostgreSQL.

This document identifies the exact code-level root causes for each failure.

---

## 1. Root Cause 1: Self-Interruption on Outbound Playout Reflection

### The Failure Signature in Live Logs
```text
Unsupported codec requested: 'base64'.
Falling back to audio/x-alaw.

Stream START: codec=audio/x-alaw (locked=True)

Synthesized TTS audio: 244000 b64 chars

Enqueueing playout: 286 chunks (PCMA-160B, dur=20ms)

bot_speaking=True
rms=9413.7
echo_floor=0.0
thresh=500.0
candidate=True

[VoiceLinkWS Barge-In] INTERRUPT CONFIRMED!
Cancelling
```

### Exact Code-Level Mechanisms
1. **Echo History Lookback Exclusion (`telephony_vad.py`):**
   ```python
   # Old implementation in _get_recent_outbound_rms:
   valid = [r for t, r in state.recent_outbound_history if (now - 0.65) <= t <= (now - 0.05)]
   ```
   The upper bound `t <= (now - 0.05)` explicitly excluded all outbound audio chunks sent within the preceding 50ms. On frames 1–3 of playback, zero outbound chunks satisfied this condition. Consequently, `valid` was empty and `echo_floor` evaluated to `0.0`.

2. **Permissive Startup Guard Threshold (`telephony_vad.py`):**
   In the initial 220ms startup window (`PLAYBACK_GUARD_SEC`), the threshold was:
   ```python
   effective_min = 500.0 if in_guard_window else self.MIN_BARGEIN_RMS_BASE
   threshold = max(effective_min, state.noise_floor * 2.5, echo_floor * 1.15)
   ```
   Because `echo_floor` was `0.0`, `threshold` defaulted to `500.0`.

3. **PSTN Hybrid / Line Setup Reflection Spike:**
   When Exotel begins streaming outbound G.711 A-law media to the PSTN circuit, hybrid reflections, line power-on transients, and handset speakerphone coupling produce an immediate return signal measuring `RMS ~7,000–9,500` on the inbound stream.
   Because `9413.7 > 500.0`, the frame was classified as a genuine speech candidate. After 3 consecutive frames (60ms), `TelephonyVAD` declared `is_barge_in = True`, sent an Exotel `clear` packet, drained the playout queue, and aborted playback before the caller heard a single syllable.

---

## 2. Root Cause 2: Inaudible Bot Audio & Outbound Processing Pipeline

### Root Causes
1. **TTS Output Resampling & Stereo Downmixing (`audio_codec.py`):**
   Sarvam TTS `bulbul:v3` can return arbitrary sample rates (16kHz or 24kHz) and occasionally dual-channel (stereo) containers depending on model routing. Previously, `wav_to_pcm` assumed single-channel mono. If a stereo container arrived, interleaving doubled sample count and distorted pitch. Furthermore, resampling was hardcoded only for 16kHz to 8kHz, leaving 24kHz unhandled or improperly pitched.
2. **Playout Transmission Telemetry Visibility (`voicelink_routes.py`):**
   No telemetry tracked whether generated frames were actually sent over the WebSocket or dropped silently due to backpressure or closed client states.

---

## 3. Root Cause 3: Web Voice False Barge-In & Clarification Spam

### Root Causes
1. **Overly Sensitive Browser Barge-In Trigger (`app.js`):**
   ```javascript
   // Old logic in app.js
   const isStrongSpeech = (rms >= effectiveBargeThreshold * 1.35);
   if (!isEarlyPlayback || isStrongSpeech) {
     state.bargeInConsecutiveFrames++;
     if (state.bargeInConsecutiveFrames >= state.bargeInRequiredFrames || (isStrongSpeech && state.bargeInConsecutiveFrames >= 1)) {
       triggerBargeIn(true);
     }
   }
   ```
   A single transient frame (e.g., keyboard click, mouse tap, cough) where `rms >= 0.062` satisfied `isStrongSpeech && consecutiveFrames >= 1`, halting assistant playback instantly in under 16ms.
2. **Empty Audio Noise Burst Prompts (`websocket_routes.py`):**
   When non-vocal background noise (fan, breath, keystroke) opened the browser VAD, Sarvam STT returned an empty transcript (`""`). Previously, if audio duration was >= 500ms or payload >= 1200 bytes, `websocket_routes.py` treated it as unclear caller speech and responded with:
   *"तुमचा आवाज स्पष्ट ऐकू आला नाही. कृपया पुन्हा बोला."*
   This triggered conversational spam while the user was simply working at their desk.

---

## 4. Root Cause 4: Codec Negotiation Warning (`base64` vs Audio Codec)

### Root Cause
Exotel's WebSocket stream protocol transmits a `start` event containing:
```json
{
  "event": "start",
  "start": {
    "media_format": {
      "encoding": "base64",
      "sample_rate": 8000,
      "channels": 1
    }
  }
}
```
In Exotel's specification, `"encoding": "base64"` specifies the JSON transport serialization encoding, NOT the audio compression codec. The audio payload payload itself is standard 8kHz mono G.711 A-law (`PCMA`).
Because `voicelink_routes.py` checked:
```python
raw_encoding = str(media_format.get("encoding", "")).strip().lower()
if "alaw" in raw_encoding or "pcma" in raw_encoding: ...
elif raw_encoding != "":
    logger.warning(f"Unsupported codec requested: '{raw_encoding}'. Falling back to audio/x-alaw.")
```
It logged a false warning on every single live call.

---

## 5. Root Cause 5: 0.0s Call Duration Despite 27s Live Call

### Root Cause
In `voicelink_routes.py` line 1085:
```python
# voicelink_routes.py (finally block)
call_restriction_service.register_call_disconnect(
    provider_call_id=call_id,
    termination_reason="carrier_disconnect"
)
```
1. `call_restriction_service.register_call_disconnect()` was a synchronous function.
2. When backing onto `PostgresCallStorageEngine`, `storage.record_call_termination` is an asynchronous coroutine (`inspect.iscoroutinefunction` is `True`).
3. Because synchronous `register_call_disconnect` could not `await` the coroutine, it spawned an un-awaited background task (`loop.create_task`) and immediately returned:
   ```python
   duration = 0.0
   self._terminated_calls[provider_call_id] = (0.0, "terminated")
   return 0.0, "terminated"
   ```
4. Even if PostgreSQL later executed the query, `connected_at` was missing or zero, and the in-memory cache had permanently recorded `0.0s`.

---

## Summary of Root Cause Mapping

| Symptom | Component | Exact Root Cause |
|---|---|---|
| Self-Interruption on TTS (<60ms) | `telephony_vad.py` | Outbound lookback window excluded last 50ms (`t <= now - 0.05`), setting `echo_floor=0.0` and `thresh=500.0`. |
| Outbound Audibility & Distortion | `audio_codec.py` | Missing stereo-to-mono downmixing; lack of arbitrary rate resampling to 8kHz. |
| Web Voice False Barge-In | `app.js` | Single-frame transient (`consecutiveFrames >= 1`) triggered `triggerBargeIn(true)`. |
| Clarification Prompt Spam | `websocket_routes.py` | Noise bursts of 500ms–1200ms returning empty STT triggered repeat prompts instead of silent discard. |
| Codec Warning in Logs | `voicelink_routes.py` | Confused transport format `"encoding": "base64"` with telephony audio codec. |
| Call Duration Recorded as 0.0s | `call_restriction_service.py` & `voicelink_routes.py` | Un-awaited coroutine in synchronous disconnect returned hardcoded `0.0s`; missing monotonic clock fallback. |

