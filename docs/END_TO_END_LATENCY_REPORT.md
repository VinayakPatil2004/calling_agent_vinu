# End-to-End Latency Benchmark & Performance Report

**Audit Date:** 2026-11-04  
**Pipeline:** Full Inbound Audio $\rightarrow$ VAD $\rightarrow$ Sarvam STT $\rightarrow$ Deterministic Dialogue Logic $\rightarrow$ Sarvam TTS $\rightarrow$ 20ms Packet Serialization  
**Audio Format:** 8kHz G.711 A-law mono (Inbound / Outbound Telephony Standard)  
**STT Model:** Sarvam `saaras:v4`  
**TTS Model:** Sarvam `bulbul:v3` (Speaker: `shubh`)  

---

## 1. Measured Component-by-Component Latency Breakdown

Using live cloud APIs and simulated Exotel telephony packets for the utterance:  
**Caller:** *"मला पंचवटीला जायचं आहे"*  
**Agent:** *"नक्की! तुम्हाला पंचवटी ला जायचे आहे. तुम्ही सध्या कुठून निघणार आहात?"*

```
[Inbound Audio Packet: 160B PCMA]
   │
   ├─► Stage 1: Capture, VAD, 8k->16k Resampling ───►  18.83 ms
   │
   ├─► Stage 2: Sarvam STT (saaras:v4 API) ────────► 492.28 ms
   │
   ├─► Stage 3: Language Detect & Dialogue Logic ───►  47.39 ms
   │
   ├─► Stage 4: Sarvam TTS (bulbul:v3 API) ────────► 1365.07 ms
   │
   └─► Stage 5: Outbound 16k->8k Encode & Chunking ─►  15.65 ms
                                                      ─────────
       TOTAL Time-to-First-Audio (TTFP):             1939.24 ms (~1.94s)
```

---

## 2. Granular Stage Analysis

| Stage # | Stage Name | Implementation Detail | Measured Latency | Budget Limit | Telephony Assessment |
|---|---|---|:---:|:---:|---|
| **Stage 1** | **Audio Capture & VAD** | G.711 A-law 8kHz $\rightarrow$ 16-bit linear PCM, resampling to 16kHz, WebRTC VAD + physical crest factor verification | **18.83 ms** | 50 ms | **EXCELLENT** (Negligible CPU overhead; zero backlog) |
| **Stage 2** | **Speech-to-Text (STT)** | Sarvam `saaras:v4` cloud HTTPS multipart upload & inference | **492.28 ms** | 700 ms | **HEALTHY** (Sub-500ms network roundtrip from India region) |
| **Stage 3** | **Dialogue & Intent Logic** | Deterministic intent taxonomy, language continuity check, transit graph search, slot update | **47.39 ms** | 100 ms | **SUPERIOR** (Zero external LLM latency; in-memory graph evaluation) |
| **Stage 4** | **Text-to-Speech (TTS)** | Sarvam `bulbul:v3` cloud HTTPS synthesis (36.4 KB audio received) | **1365.07 ms** | 1500 ms | **ACCEPTABLE** (Dominant latency contributor; 1.36s for ~4.5s of speech) |
| **Stage 5** | **Outbound Serialization** | 16kHz WAV decode $\rightarrow$ 8kHz linear PCM $\rightarrow$ A-law compression $\rightarrow$ 160-byte 20ms chunking | **15.65 ms** | 30 ms | **EXCELLENT** (Instantaneous packetization) |

---

## 3. Playback & Streaming Pacing Metrics

- **First Audio Packet Delivery:** **1.94 seconds** from the moment caller stops speaking.
- **Synthesized Outbound Speech Duration:** **4.52 seconds** of natural audio.
- **Outbound Packet Count:** **227 packets** of 160 bytes each.
- **Pacing Interval:** 20.0 milliseconds between packets.
- **Pacing Mechanism:** Asynchronous loop with `asyncio.sleep(0.020)` ensuring continuous, buffer-safe audio playback on Exotel without buffer overflow or underflow.

---

## 4. Latency Optimization Observations & Recommendations

1. **Deterministic Logic Advantage:** Because the agent is 100% deterministic (no Gemini / OpenAI conversational engine), logic execution takes under 50ms.
2. **TTS Chunk Streaming:** Sarvam TTS currently returns complete audio per utterance via HTTPS REST. If Sarvam introduces a WebSocket audio streaming endpoint in the future, Time-to-First-Audio can drop to ~800ms.
3. **Conversational Comfort:** In PSTN telephony, a turnaround latency of 1.5s to 2.0s feels natural and prevents the bot from talking over the caller before they finish their sentence.

