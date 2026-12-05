# Operational Runbook 03: STT Outage & Speech Recognition Degradation
**CityLinc Multilingual Real-Time Voice Agent (Nashik Transit)**  
**Owner:** Speech Systems Lead (`@speech`)  
**Severity Level:** **SEV-2 (Major Impact) / Escalates to SEV-1 if Fallback Exhausted**  
**Alert Trigger:** `STTTimeoutFallbackSpike` (STT error rate > 10% over 2 minutes)

---

## 1. Overview & Incident Description

This runbook guides on-call engineers when the primary automated speech recognition provider (Sarvam AI Saaras 8kHz Telephony STT) experiences service degradation, elevated latency (>1.5s), quota exhaustion (HTTP 402), or complete outage (HTTP 502/503/504).

### Expected Passenger Experience during Outage:
- If fallback functions normally: Commuter notices a brief 500ms latency increase; Marathi transcription continues via `free_stt_service.py`.
- If both primary and fallback fail: Commuter hears polite localized guidance: *"क्षमस्व, आपला आवाज स्पष्ट ऐकू आला नाही. कृपया पुन्हा बोला."*

---

## 2. Immediate Mitigation (First 5 Minutes)

### Step 2.1: Verify Circuit Breaker Status
Query the application health dependency endpoint:
```bash
curl -s http://127.0.0.1:8000/health/dependencies | jq .circuit_breakers.sarvam_api
```
- If `"state": "OPEN"`: The circuit breaker has automatically tripped and routed traffic to local fallback. Proceed to Step 2.2.
- If `"state": "CLOSED"` but timeouts are occurring: Manually trip the circuit breaker or force local STT mode.

### Step 2.2: Force Primary STT Failover to Local Fallback
If the cloud provider is flapping (intermittent 5xx causing caller frustration), force the application into local fallback mode:
```bash
# In staging / production environment
export SARVAM_STT_FORCE_FALLBACK=true
# Or restart container with fallback flag
docker exec citylinc-app kill -HUP 1
```

### Step 2.3: Check API Key Quota & Billing
Verify whether Sarvam API quota is exhausted:
```bash
# Test Sarvam API directly with health check probe
curl -s -X POST https://api.sarvam.ai/speech-to-text-translate \
  -H "api-subscription-key: $SARVAM_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model": "saaras:v1"}'
```
- If HTTP 402 / 429: Immediately execute quota top-up or rotate to secondary backup API key (`SARVAM_BACKUP_API_KEY`).

---

## 3. Diagnostic Procedure

### 3.1 Inspect Application Telephony Logs
Filter specifically for STT failure and circuit breaker transitions:
```bash
tail -n 200 logs/citylinc.log | grep -E "\[SarvamSTT\]|\[FreeSTT\]|sarvam_circuit_breaker"
```

Look for signature error messages:
- `[SarvamSTT] HTTP 402 Payment Required: Quota exhausted` $\to$ Billing replenishment required.
- `[SarvamSTT] Request timed out after 1.5s` $\to$ Upstream network degradation or cloud API latency spike.
- `[VoiceLinkWS] Base64 decode failed for media chunk` $\to$ Carrier audio stream corrupted.

### 3.2 Prometheus Metrics Query
Query Prometheus for STT error rate and latency percentiles:
```promql
# STT Failure Rate
sum(rate(citylinc_stt_requests_total{status="failure"}[5m])) 
/ 
sum(rate(citylinc_stt_requests_total[5m])) * 100

# STT P95 Latency
histogram_quantile(0.95, sum(rate(citylinc_stt_duration_seconds_bucket[5m])) by (le))
```

---

## 4. Recovery & Post-Incident Protocol

### Step 4.1: Resetting Circuit Breaker
Once Sarvam API health is confirmed restored:
1. Verify probe succeeds in `HALF_OPEN` state.
2. If manual reset is required:
```python
# Via interactive management console
from backend.app.services.circuit_breaker import sarvam_circuit_breaker
sarvam_circuit_breaker.reset()
```

### Step 4.2: Verification Checklist
- [ ] `/health/dependencies` reports `sarvam_api.state == "CLOSED"`.
- [ ] P95 STT transcription latency drops below 800ms.
- [ ] No `STTTimeoutFallbackSpike` alerts firing in Alertmanager.
- [ ] Test call via pilot number `0253-299XXXX` verifies instant transcription of *"सीबीएस ते नाशिक रोड"*.
