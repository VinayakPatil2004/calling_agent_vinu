# Operational Runbook 05: WebSocket Telephony Stream Instability & Early Media Jitter
**CityLinc Multilingual Real-Time Voice Agent (Nashik Transit)**  
**Owner:** Speech Systems Lead (`@speech`)  
**Severity Level:** **SEV-2 (Medium/High Impact)**  
**Alert Trigger:** `AudioPreBufferOverflow` / `WebSocketStreamDisconnectSpike` (Disconnects > 5% over 5m)

---

## 1. Overview & Incident Description

Telephony carriers (Exotel/VoiceLink) establish a full-duplex WebSocket connection (`/api/telephony/exotel/stream`) to stream real-time audio. Network congestion or carrier gateway bugs can cause:
1. **Out-of-Order Early RTP Media**: Audio arriving before the JSON `start` control handshake.
2. **Buffer Overflows**: Inbound audio packets arriving faster than VAD processing, exceeding buffer bounds.
3. **Severe Packet Jitter / Choppy Audio**: UDP transport delay causing choppy playback or missing frames.

---

## 2. Immediate Mitigation (First 5 Minutes)

### Step 2.1: Inspect Early Media Buffer & Memory Overflow Logs
Check if callers are suffering from pre-start audio drops:
```bash
tail -n 200 logs/citylinc.log | grep -E "pre_start_pcm16k_buffer|Inbound PCM buffer exceeded"
```
- If `Inbound PCM buffer exceeded 320KB; trimming oldest frames` is firing repeatedly: Callers are generating continuous noise without VAD silence boundaries. Proceed to Step 2.2.

### Step 2.2: Check Event Loop Saturation & Worker Load
Telephony WebSockets require an unblocked asyncio event loop:
```bash
# Check worker CPU and thread load
top -b -n 1 | grep uvicorn
```
If a single Uvicorn worker PID is pegged at 100% CPU:
```bash
# Gracefully recycle the saturated worker
kill -HUP <WORKER_PID>
```
Uvicorn multi-worker supervisor will spawn a fresh worker while peer workers handle active connections.

### Step 2.3: Verify Carrier WebSocket Network Socket Settings
Ensure operating system TCP buffers and file descriptor limits are not exhausted:
```bash
ulimit -n
netstat -s | grep -i "buffer errors"
```

---

## 3. Diagnostic Procedure

### 3.1 Trace Connection Handshake Query Parameters
Check whether CallSid and caller phone numbers are propagating cleanly in connection query parameters:
```bash
tail -n 200 logs/citylinc.log | grep "Inherited CallSid from connection query params"
```
If query params are missing, verify that carrier `/incoming` webhook is formulating the URL correctly:
`wss://.../stream?call_sid=...&caller=...`

### 3.2 Prometheus Jitter & Buffer Metrics
```promql
# Telephony Buffer Overflow Rate
sum(rate(citylinc_audio_buffer_overflows_total[5m]))

# Active WebSocket Streams per Worker
sum(citylinc_active_telephony_streams) by (worker_pid)
```

---

## 4. Recovery & Verification Checklist

- [ ] Zero `Inbound PCM buffer exceeded 320KB` warnings in logs.
- [ ] Pre-start 32KB circular buffer successfully flushes upon `start` event receipt.
- [ ] Event loop lag across all 4 Uvicorn workers remains < 15ms.
- [ ] Jitter buffer transmission interval steady at 20ms pacing.
- [ ] Test call verifies crisp, bidirectional streaming without frame drops or acoustic stutter.
