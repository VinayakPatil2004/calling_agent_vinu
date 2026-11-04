# Root Cause Analysis (RCA) - Production Calling Agent
**Project:** CityLinc Multilingual Calling Agent (`D:\Calling Agent New`)  
**Date:** 2026-11-04  
**Severity Classification:** P0 (Critical Service Blocker)

---

## Issue 1: Audio "Kir Kir" Screeching Digital Noise & Static

### Symptoms
When a caller answers the telephone call from Exotel, intense digital screeching and metallic noise occurs. The greeting voice is distorted or inaudible.

### Root Cause
1. **Audio Codec Encoding Error:** The carrier endpoint in [`voicelink_routes.py`](file:///d:/Calling%20Agent%20New/backend/app/api/voicelink_routes.py) previously converted synthesized 8kHz Linear PCM audio into 8-bit G.711 A-law (`linear_to_alaw`), chunking it in 320-byte chunks.
2. However, the Exotel Voicebot Applet audio driver expects **16-bit signed Linear PCM (slin/raw)** at 8000 Hz.
3. Interpreting 8-bit non-linear logarithmic companded bytes as 16-bit signed integers caused chaotic waveform clipping (+32767/-32768) at 4000 Hz, producing deafening digital static.

### Fix Applied
- Removed `linear_to_alaw` encoding on outbound frames.
- Re-encoded outbound stream to direct 16-bit Linear PCM (`raw/slin`) at 8000 Hz, mono.
- Chunks sized to 3,200 bytes (200ms at 8kHz 16-bit mono) aligned to 320 bytes.
- Pacing adjusted to 190ms (95% of 200ms duration) to maintain jitter-free playback.

---

## Issue 2: Inbound Caller Speech Unrecognized / Empty Transcripts

### Symptoms
Caller speech was transcribed as blank or gibberish. Logs showed 0 words returned or STT timeouts.

### Root Cause
1. Inbound telephony audio from Exotel was passed through `alaw_to_linear(raw_audio)`.
2. Because the incoming payload was already 16-bit Linear PCM, passing it through the 8-bit A-law lookup table scrambled every byte pair, turning natural Marathi/Hindi speech into high-entropy noise.
3. Audio chunking previously accumulated a fixed arbitrary slice of 48,000 bytes (1.5 seconds) without silence endpointing, frequently chopping words in half.

### Fix Applied
- Inbound audio payload is treated directly as 16-bit Linear PCM at 8000 Hz.
- Upsampled to 16,000 Hz via `resample_8k_to_16k` with odd-byte boundary guard.
- Implemented natural Voice Activity Detection (VAD) with speech onset (RMS >= 380) and ~500ms trailing silence endpointing, sending complete natural sentences to Sarvam STT.

---

## Issue 3: Current Location vs. Trip Origin State Confusion

### Symptoms
Caller: *"मी आता केबीटी सर्कल जवळ उभा आहे."*  
Agent: *"समजले, सुरुवातीचा थांबा 'KBT Circle' नोंदवला आहे. तुम्हाला कोठे जायचे आहे ते सांगा."*  
Caller: *"मला पंचवटी जायचंय."*  
Agent: Fails to resolve destination and repeats generic clarification.

### Root Cause
1. **Physical Location Postposition Regex:** The location regex required `(?:जवळ|येथे|वर|पाशी|मध्ये)\s*आहे` immediately adjacent without accounting for gendered Marathi verbs ("उभा आहे", "उभी आहे", "थांबलो आहे").
2. The regex failed to match, falling back to singleton place resolution, which immediately registered KBT Circle as a confirmed trip origin rather than a physical current location.
3. Destination extraction in Marathi lacked regex coverage for bare verb forms ("मला पंचवटी जायचंय") and Hindi Devanagari danda punctuation (`।`).

### Fix Applied
- Updated `loc_match` regexes across Marathi, Hindi, and English to recognize standing/proximity phrasing ("उभा आहे", "उभी आहे", "खड़ा हूँ", "standing near").
- Set `ctx.current_location`, state `AWAITING_DESTINATION`, and respond with:
  `"अच्छा! तुम्ही सध्या {ctx.current_location_display} जवळ आहात. तुम्हाला तिथून कुठे जायचे आहे?"`
- Updated destination extractor to support bare inflections ("जायचंय", "जायचे आहे", "जाना है।", "destination पंचवटी").
- When destination is supplied, origin is confirmed from `current_location` and the journey planner responds with:
  `"नक्की! {ctx.current_location} पासून {dest} जाण्यासाठी योग्य बस मार्ग शोधतो."`

---

## Issue 4: Generic Words Treated as Bus Stops

### Symptoms
Caller saying "कुठे" (where) or "बस" or "मार्ग" triggered route search to CBS or Mumbai Naka.

### Root Cause
`LOCATION_ALIASES` contained aliases like "city bus station" and "मुंबई नाका मार्ग". In Pass 2 of `resolve_place()`, substring containment checked `clean_q in a`. Words like "bus" and "मार्ग" matched those aliases.

### Fix Applied
Added "bus", "बस", "गाडी", "रूट", "मार्ग", "कुठे", "कहाँ", "where", "थांबा", "stop" to `GENERIC_TRANSIT_TOKENS`. If query matches any token in `GENERIC_TRANSIT_TOKENS`, `resolve_place()` immediately returns with 0 matched station IDs.

