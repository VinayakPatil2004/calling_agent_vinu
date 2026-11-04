# Audio Pipeline Deep Root Cause Analysis (RCA)

**Project:** CityLinc Multilingual Calling Agent (`D:\Calling Agent New`)  
**Telephony Provider:** Exotel (Voicebot Applet)  
**STT Engine:** Sarvam `saaras:v4`  
**TTS Engine:** Sarvam `bulbul:v3`  
**Classification:** P0 — Voice Pipeline Capture, Chunking, Playout & Buffering  
**Date:** 2026-11-04  

---

## 1. Executive Summary

During live Exotel telephony calls, users observed:
1. Incomplete STT transcripts with truncated or missing first syllables (e.g. caller saying "पंचवटी" or "केबीटी सर्कल" was transcribed as "वटी" or omitted entirely).
2. Repetitive playback cancellations and restarts where the greeting or agent response would stutter, cut off prematurely, or play multiple conflicting responses.
3. Excessive false interruptions triggered by brief acoustic noise, ambient line transients, or the bot's own acoustic echo.
4. Premature sentence truncation when callers paused naturally between words (inter-word pause).

A comprehensive architectural and binary-level trace of the audio streaming pipeline was conducted across `backend/app/api/voicelink_routes.py`, `backend/app/services/telephony_vad.py`, and `backend/app/services/audio_codec.py`. Four distinct root causes were identified and definitively resolved.

---

## 2. In-Depth Root Cause Analysis

### Defect 1: Inbound Raw G.711 A-law Passed Directly to Linear VAD and Resampler without Decoding

#### Data Flow Before Fix:
```text
Exotel Media Packet (160B / 320B A-law)
       │
       ▼ (Base64 Decode)
raw_audio (bytes of 8-bit logarithmic PCMA)
       ├─────────────────────────────────────────┐
       ▼                                         ▼
telephony_vad.process_inbound_chunk       resample_8k_to_16k(raw_audio)
(Unpacked as `<h` 16-bit signed shorts!)  (Linear interpolation of raw A-law)
       ▼                                         ▼
Corrupted RMS, ZCR, Crest Factor          High-Entropy Garbled Audio sent to STT
```

#### Detailed Mechanism:
- Exotel sends audio in ITU-T G.711 A-law format (8,000 Hz, 8-bit mono companded, 1 byte/sample).
- In `backend/app/api/voicelink_routes.py` (lines 699–712):
  ```python
  raw_audio = base64.b64decode(b64_payload)
  decision = telephony_vad.process_inbound_chunk(
      state=vad_state,
      raw_pcm8k=raw_audio,  # BUG: A-law passed directly to PCM function!
      is_bot_speaking=is_bot_speaking
  )
  pcm16k = resample_8k_to_16k(raw_audio)  # BUG: Resampling raw companded bytes!
  ```
- In `telephony_vad.py`, line 122:
  ```python
  samples = struct.unpack(f"<{num_samples}h", raw_pcm8k[:num_samples * 2])
  ```
  `struct.unpack('<h')` interprets two adjacent 8-bit non-linear logarithmic bytes as a single 16-bit signed integer. This caused:
  - Synthetic high-frequency spikes and random waveform distortion.
  - Zero-crossing rate (ZCR) and crest factor values became wildly inaccurate.
  - Upsampling via `resample_8k_to_16k(raw_audio)` interpolated non-linear companded data as if it were linear voltage levels, delivering garbled static to Sarvam STT.

---

### Defect 2: Inbound Frame Fragmentation & Missing Exact 20ms Frame Slicing

#### Mechanism:
- Exotel streaming sends packets that can arrive as 160 bytes (20ms) or 320 bytes (40ms), or fragmented across network transport boundaries.
- WebRTC VAD (`webrtcvad.Vad`) requires exact sub-frame lengths: at 8kHz 16-bit PCM, 20ms is exactly 160 samples = 320 bytes.
- When variable or fragmented packet sizes arrived without an inbound accumulator, sub-frame chunking in VAD could be mismatched, leading to dropped frame remainders or partial frame evaluations.

---

### Defect 3: Missing Rolling Pre-Roll Buffer for First Syllable Preservation

#### Mechanism:
- Indian languages (Marathi, Hindi) frequently begin utterances with unvoiced plosives, stops, or nasal consonants (e.g. "क", "प", "न", "त").
- In human speech, these initial consonants have lower acoustic energy (~140–220 RMS) than trailing vowels (>600 RMS).
- The baseline VAD required candidate threshold crossing before appending audio to `inbound_pcm16k_buffer`.
- As a consequence, the first 40–80ms of the caller's speech (the crucial leading consonant or first syllable) was dropped before candidate speech was confirmed. Sarvam STT received "ंचवटी" instead of "पंचवटी", causing route resolution failures and clarification fallbacks.

---

### Defect 4: Unbounded Trailing Silence Calculation on 20ms Frames

#### Mechanism:
- In `telephony_vad.py`, `SILENCE_FRAMES_ENDPOINT` was statically set to 14 frames.
- When frames were processed in 40ms units, 14 frames represented 560ms of silence.
- However, when processed in standard telephony 20ms units, 14 frames represented only 280ms!
- A natural 300ms pause between words in conversational Marathi (e.g. "मला [pause 300ms] पंचवटीला जायचे आहे") triggered premature `is_utterance_complete = True`, slicing the user's sentence in half.

---

### Defect 5: Outbound Playout Race Conditions, Sleep Drift, and Stale Task Collisions

#### Mechanism:
- Playout workers were spawned using `asyncio.create_task(_playout_worker(...))` without a centralized queue.
- When `_start_playback` was called while an existing playback was underway, `current_playback_task.cancel()` was called but not awaited.
- Because asyncio task cancellation yields asynchronously, two concurrent `_playout_worker` instances ran simultaneously, interleaving audio frames sent to the Exotel WebSocket.
- The outbound pacing relied on `await asyncio.sleep(0.190)`. On Windows, standard sleep has timer resolution jitter between 10ms and 15ms. Over a 5-second TTS playback, timer drift accumulated up to 120ms, causing carrier buffer underruns and playback stutter.
- When a caller interrupted the bot, any in-flight background `_process_caller_speech` task for a previous turn continued running, completed TTS synthesis, and invoked `_start_playback`, playing outdated audio over the new turn.

---

## 3. Summary of Root Causes and Impact

| # | Root Cause | Immediate Symptom | Impact Level |
|---|---|---|---|
| 1 | Inbound G.711 A-law passed as linear PCM | Garbage waveform, distorted VAD metrics, empty/garbled STT | P0 Critical |
| 2 | Inbound packet fragmentation / no 20ms slicer | Frame boundary errors, erratic VAD evaluation | P0 Critical |
| 3 | Lack of pre-roll ring buffer during silence | First syllable clipped ("ंचवटी" instead of "पंचवटी") | P0 Critical |
| 4 | Fixed-frame silence endpointing (280ms) | Utterance truncated mid-sentence during natural pauses | P0 Critical |
| 5 | Competing playout tasks & sleep timer drift | Playback stutter, restart loops, stale responses | P0 Critical |
