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

### Defect 6: Shared Playback Cancellation Flag Cancelling New Caller Turn Processing (P0)

#### Mechanism:
- A single global `playback_cancelled_event` was previously shared between the outbound playout worker and the incoming speech task `_process_caller_speech()`.
- When barge-in fired, `_cancel_current_playback()` set `playback_cancelled_event.set()` to immediately halt the active outbound TTS playout.
- However, when the caller finished speaking and `_process_caller_speech()` commenced for the *new* turn, its entry guard checked:
  ```python
  if playback_cancelled_event.is_set():
      logger.info("Discarding speech processing because playback was cancelled")
      return
  ```
- Because `playback_cancelled_event` was only cleared inside `_start_playback()` (after STT, dialogue processing, and TTS synthesis had finished), the new caller turn was prematurely aborted before STT even began!
- This caused entire caller turns following an interruption to be completely dropped, creating the illusion of a frozen or unresponsive agent.

---

### Defect 7: Contradictory Silence Frame Count vs. Duration Endpointing (P0)

#### Mechanism:
- Telephony VAD endpointing checked:
  ```python
  if state.consecutive_silence_frames >= 14 or state.accumulated_silence_sec >= 0.440:
  ```
- With 20ms frames, `consecutive_silence_frames >= 14` evaluated to `14 * 0.020 = 280ms`.
- Even though the duration threshold was configured for 440ms, the `or` condition triggered endpointing at 280ms whenever 20ms frames were processed.
- Natural speech inter-word pauses (typically 200–350ms in spoken Marathi and Hindi) prematurely triggered endpointing, fragmenting compound sentences into truncated fragments.

---

### Defect 8: Premature `is_bot_speaking` Reset & Carrier Playback Tail Echo (P0)

#### Mechanism:
- `is_bot_speaking` was reset to `False` as soon as the playout queue popped the last audio chunk:
  ```python
  if playback_queue.empty():
      is_bot_speaking = False
  ```
- However, transmitting the last chunk to Exotel does not mean the user has finished hearing it. The last 20ms chunk must be transmitted, travel over the network, buffer in Exotel's media bridge, and play out through the caller's handset speaker (adding 50–100ms of carrier acoustic latency).
- Resetting `is_bot_speaking` prematurely caused the tail acoustic echo of the bot's own voice reflecting from the caller's earpiece/microphone to be evaluated by VAD as caller speech with high sensitivity, triggering an immediate false barge-in or self-interruption loop.

---

### Defect 9: High Minimum Utterance Floor Discarding Short Affirmative/Negative Answers (P1)

#### Mechanism:
- The utterance length gate required `len(utterance_pcm16k) >= 12,800` bytes (400ms at 16kHz 16-bit mono).
- Short monosyllabic and disyllabic responses in Marathi and Hindi (e.g. "हो" [yes], "नाही" [no], "ना" [no], "हं" [uh-huh], "२" [two], "CBS") often last between 200ms and 360ms.
- All such short, valid responses were discarded by the 400ms floor, causing the agent to ask the user to repeat themselves or fail to confirm options.

---

### Defect 10: Per-Packet Heuristic Codec Sniffing Inducing Decoding Flips (P1)

#### Mechanism:
- The inbound codec was previously guessed per-packet based on byte lengths (e.g., if length was 160 vs 320), switching between A-law and linear PCM mid-stream if Exotel sent variable batch sizes.
- This resulted in packet corruption whenever a linear PCM unit test sent 160-byte packets or Exotel sent 320-byte multi-frame A-law bursts.

---

### Defect 11: Playout Worker Abandoning Audio on Call Termination & Daily Limit (P1)

#### Mechanism:
- When a caller reached their daily call limit (3 calls/day), the route queued the farewell warning and immediately executed `await websocket.send_text(json.dumps({"event": "stop"}))` and closed the socket.
- The outbound playout queue was discarded before Exotel had time to receive and play out the warning message, causing callers to hear an abrupt hangup without explanation.

---

## 3. Summary of Root Causes and Impact

| # | Root Cause | Immediate Symptom | Impact Level |
|---|---|---|---|
| 1 | Inbound G.711 A-law passed as linear PCM | Garbage waveform, distorted VAD metrics, empty/garbled STT | P0 Critical |
| 2 | Inbound packet fragmentation / no 20ms slicer | Frame boundary errors, erratic VAD evaluation | P0 Critical |
| 3 | Lack of pre-roll ring buffer during silence | First syllable clipped ("ंचवटी" instead of "पंचवटी") | P0 Critical |
| 4 | Fixed-frame silence endpointing (280ms) | Utterance truncated mid-sentence during natural pauses | P0 Critical |
| 5 | Competing playout tasks & sleep timer drift | Playback stutter, restart loops, stale responses | P0 Critical |
| 6 | Shared playback cancellation flag killing caller turn | New turns discarded following barge-in, bot unresponsiveness | P0 Critical |
| 7 | Contradictory `or` condition in silence endpointing | 280ms cut-off overriding intended 440ms endpointing | P0 Critical |
| 8 | Premature `is_bot_speaking` reset before acoustic tail | Self-interruption and false barge-in from bot audio tail | P0 Critical |
| 9 | 400ms minimum utterance floor | Short answers ("हो", "नाही", "२", "CBS") discarded | P1 High |
| 10 | Per-packet heuristic codec guessing | Mid-stream codec corruption on variable packet lengths | P1 High |
| 11 | Playout queue aborted on daily limit / hangup | Call disconnected before warning message played | P1 High |


