# Operational Runbook 04: TTS Outage & Audio Synthesis Failure
**CityLinc Multilingual Real-Time Voice Agent (Nashik Transit)**  
**Owner:** Speech Systems Lead (`@speech`)  
**Severity Level:** **SEV-2 (High Impact) / SEV-1 if Static Fallback Fails**  
**Alert Trigger:** `TTSFailureBoundarySpike` (TTS cloud failure rate > 5% over 2 minutes)

---

## 1. Overview & Incident Description

This runbook guides on-call engineers when the Text-to-Speech (TTS) synthesis pipeline fails to generate outbound audio packets for caller delivery.

### Critical Failure Modes:
1. **Cloud TTS API Outage**: External synthesis endpoint times out or returns HTTP 500/503.
2. **Audio Transcoding Failure**: Failure during linear PCM to G.711 A-law compression or sample-rate downsampling (16kHz -> 8kHz).
3. **Dead Air Risk**: If downstream TTS fails and no cached audio is served within 1.5 seconds, callers assume the call has terminated.

---

## 2. Immediate Mitigation (First 5 Minutes)

### Step 2.1: Verify Emergency Static Audio Fallback
Confirm that the emergency static audio cache is delivering pre-rendered PCMA chunks to callers:
```bash
# Verify audio_cache has loaded pre-rendered WAV
python -c "
from backend.app.services.audio_cache import audio_cache, SYSTEM_SERVICE_UNAVAILABLE_MR
wav, dur = audio_cache.get_wav_audio(SYSTEM_SERVICE_UNAVAILABLE_MR)
assert wav is not None, 'Static audio cache empty!'
print(f'Static audio verified: {len(wav)} bytes, {dur:.2f}s duration')
"
```
If the cache is functional, callers will hear:
*"क्षमस्व, सिटीलिंक सेवा तात्पुरती अनुपलब्ध आहे. कृपया थोड्या वेळाने पुन्हा प्रयत्न करा."* with **0ms dead air**.

### Step 2.2: Verify DynamicTTSCache Hit Ratio & In-Memory Status
Check if `DynamicTTSCache` is actively absorbing requests:
```bash
python -c "
from backend.app.services.dynamic_tts_cache import dynamic_tts_cache
stats = dynamic_tts_cache.get_stats()
print(stats)
"
```
If disk cache index is locked or corrupted:
```bash
# Clear corrupted memory cache and resync disk index
python -c "
from backend.app.services.dynamic_tts_cache import dynamic_tts_cache
dynamic_tts_cache.clear(memory_only=True)
dynamic_tts_cache._sync_disk_index()
"
```

### Step 2.3: Force Failover to Edge TTS Service
If cloud Indic TTS is unresponsive:
```bash
export TTS_PRIMARY_PROVIDER=edge_tts
docker exec citylinc-app kill -HUP 1
```

---

## 3. Diagnostic Procedure

### 3.1 Inspect Application Logs for Synthesis Errors
```bash
tail -n 200 logs/citylinc.log | grep -E "\[VoiceLinkWS\].*TTS|\[DynamicTTSCache\]|audio_cache"
```
Key signatures:
- `[VoiceLinkWS] Recovery prompt speech failed, falling back to static audio` $\to$ Cloud TTS failed; emergency audio cache engaged.
- `[VoiceLinkWS] Audio decode/resample error on ingress` $\to$ Codec downsampling fault.
- `TTS synthesis timeout after 1.8s` $\to$ Cloud synthesis latency degradation.

### 3.2 Prometheus Metrics Inspection
```promql
# TTS Synthesis Failure Rate
sum(rate(citylinc_tts_requests_total{status="failure"}[5m])) 
/ 
sum(rate(citylinc_tts_requests_total[5m])) * 100

# TTS Cache Hit Rate (Target > 60%)
sum(rate(citylinc_tts_cache_hits_total[5m])) 
/ 
sum(rate(citylinc_tts_requests_total[5m])) * 100
```

---

## 4. Recovery & Verification Checklist

- [ ] Cloud TTS endpoint verified reachable via probe request.
- [ ] `DynamicTTSCache` hit rate recovers above 60%.
- [ ] Turnaround time (TTFT) on synthesized turns returns to < 250ms.
- [ ] Zero unhandled audio streaming exceptions in logs.
- [ ] Test call verifies fluent Marathi transit speech with natural prosody.
