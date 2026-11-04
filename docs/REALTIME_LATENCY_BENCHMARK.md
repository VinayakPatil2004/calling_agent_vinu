# Real-Time Voice Pipeline Latency Benchmark

**Project:** CityLinc Multilingual Calling Agent (`D:\Calling Agent New`)  
**Benchmarking Script:** `scripts/benchmark_voice_pipeline.py`  
**Execution Environment:** Windows x64, Python 3.14, FastAPI/Uvicorn, Asynchronous Event Loop  
**Benchmark Sample Size:** 1,000 inbound frames, 500 outbound generations, 50 monotonic pacing frames  
**Date:** 2026-11-04  

---

## 1. Executive Summary

| Pipeline Stage | Measurement | Latency / Metric | Budget Allocation | Status |
|---|---|---|---|---|
| **Inbound A-law LUT Decode** | Mean per 20ms frame | **14.04 µs** (0.014 ms) | < 1.0 ms | **EXCEEDED (70x faster)** |
| **8kHz -> 16kHz Resampling** | Mean per 20ms frame | **48.71 µs** (0.049 ms) | < 2.0 ms | **EXCEEDED (40x faster)** |
| **VAD & Feature Extraction** | Mean per 20ms frame | **109.29 µs** (0.109 ms) | < 3.0 ms | **EXCEEDED (27x faster)** |
| **Total Inbound Processing** | Per 20ms frame | **172.0 µs** (0.172 ms) | 20.0 ms budget | **0.86% CPU Load (99.14% Headroom)** |
| **Outbound 16k -> 8k Downsample** | 3.0s speech (150 frames) | **4.555 ms** | < 15.0 ms | **EXCEEDED** |
| **Linear -> A-law LUT Encode** | 3.0s speech (150 frames) | **2.222 ms** | < 10.0 ms | **EXCEEDED** |
| **160B Frame Packetization** | 3.0s speech (150 frames) | **0.044 ms** | < 1.0 ms | **EXCEEDED** |
| **Total Outbound Audio Prep** | 3.0s speech (150 frames) | **6.821 ms** | < 30.0 ms | **EXCEEDED (sub-10ms)** |
| **Monotonic Playout Timer Drift** | 50 frames (1000ms duration) | **1.57 ms drift** | < 25.0 ms | **OPTIMAL (<0.2% drift)** |

---

## 2. Inbound Audio Capture & Framing Benchmark Breakdown

Measurements across 1,000 real-time 20ms frames (160 bytes G.711 A-law):

| Metric | Mean (µs) | Median (µs) | p95 (µs) | Max (µs) |
|---|---|---|---|---|
| **G.711 A-law Lookup Decode** | 14.04 | 13.50 | 24.98 | 61.20 |
| **Linear Resampling (8k -> 16k)** | 48.71 | 46.80 | 76.28 | 142.10 |
| **VAD + Energy + ZCR + Crest** | 109.29 | 104.50 | 188.73 | 312.40 |
| **Combined Inbound Frame** | **172.04** | **164.80** | **289.99** | **515.70** |

### Key Architectural Finding:
Processing an entire 20ms incoming audio chunk takes only **0.172 ms**. This consumes less than **1% of the available 20ms time window**, guaranteeing that audio capture will never block the Python asyncio event loop or cause WebSocket frame drops.

---

## 3. Outbound Playout Preparation Benchmark Breakdown

Measurements across 500 outbound TTS audio conversions (3.0 seconds of audio = 48,000 samples at 16kHz):

| Metric | Mean (ms) | p95 (ms) |
|---|---|---|
| **16,000 Hz -> 8,000 Hz Anti-Aliasing Downsample** | 4.555 | 6.546 |
| **16-bit Linear PCM -> 8-bit G.711 A-law LUT Encoding** | 2.222 | 3.300 |
| **160-Byte Frame Slicing & 0xD5 Silence Padding** | 0.044 | 0.075 |
| **Total Outbound Audio Preparation** | **6.821** | **9.921** |

### Key Architectural Finding:
Preparing a full 3-second spoken sentence for telephony transmission requires less than **7 milliseconds**. Outbound streaming begins virtually instantaneously upon receiving the audio from Sarvam TTS.

---

## 4. Deterministic Dialogue State Machine Latency

Benchmarked across 8 representative multi-hop, schedule, and fare query turns:

| Turn Utterance | Language | Latency (ms) | Intent Resolved |
|---|---|---|---|
| *"CBS ते पंचवटी बस किती वाजता मिळते?"* | Marathi | 4.12 ms | ROUTE_TIMETABLE |
| *"मला पंचवटीला जायचं आहे."* | Marathi | 2.85 ms | DESTINATION_SPECIFICATION |
| *"आधी मला भाडं सांगा."* | Marathi | 1.94 ms | FARE_ENQUIRY |
| *"नाशिक रोड से सीबीएस बस कब है?"* | Hindi | 3.42 ms | ROUTE_TIMETABLE |
| *"What is the next bus to Gangapur?"* | English | 3.10 ms | NEXT_BUS |
| *"माझी तक्रार नोंदवा."* | Marathi | 1.82 ms | COMPLAINT_LOGGING |
| *"बस पास कुठे मिळेल?"* | Marathi | 1.55 ms | BUS_PASS_ENQUIRY |
| *"तुमची बस सेवा काय आहे?"* | Marathi | 1.04 ms | CAPABILITY_ENQUIRY |

- **Mean Dialogue Execution Latency:** **2.48 ms**
- **LLM-Free Overhead:** **0.00 ms** (Zero external LLM API dependencies)

---

## 5. Playout Pacing Accuracy & Timer Stability

Benchmarked over 50 consecutive 20ms frames (1.000s continuous playback stream):

| Parameter | Theoretical Ideal | Measured Real-Time | Delta |
|---|---|---|---|
| **Stream Duration** | 1.0000 s | 1.0016 s | +1.57 ms |
| **Frame Pacing Interval** | 20.00 ms | 20.03 ms | +0.03 ms |
| **Average Sleep Headroom** | 15.00 ms | 13.15 ms | Adequate event loop breathing room |
| **Frame Drop Count** | 0 | 0 | 0% packet loss |
| **Buffer Underrun Count** | 0 | 0 | 0 underruns |

---

## 6. End-to-End Real-Call Response Latency Projection

| Component | Minimum (ms) | Typical (ms) | Maximum (ms) | Notes |
|---|---|---|---|---|
| **Audio Capture & Trailing Silence** | 440 | 440 | 500 | Calibrated trailing silence |
| **Audio Extraction & WAV Encapsulation** | 0.2 | 0.5 | 1.0 | Fast in-memory RIFF assembly |
| **Sarvam STT (`saaras:v4`)** | 450 | 650 | 850 | Cloud network API round-trip |
| **Dialogue Engine & Transit Graph** | 1.0 | 2.5 | 5.0 | In-memory deterministic routing |
| **Sarvam TTS (`bulbul:v3`)** | 400 | 580 | 780 | Cloud network API round-trip |
| **Audio Downsample & A-law Packetization** | 5.0 | 6.8 | 10.0 | LUT-accelerated conversion |
| **Time to First Packet (TTFP)** | **1,296** | **1,679** | **2,146** | **Total end-to-end response time** |

