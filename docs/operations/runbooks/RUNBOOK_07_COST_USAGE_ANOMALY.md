# Operational Runbook 07: Telephony & Cloud Cost / Usage Anomaly
**CityLinc Multilingual Real-Time Voice Agent (Nashik Transit)**  
**Owner:** Speech Systems Lead (`@speech`)  
**Severity Level:** **SEV-3 (Moderate Economic Impact) / Escalates to SEV-2 if Burn Rate > 5x**  
**Alert Trigger:** `CloudCostAnomalySpike` / `GenerativeLLMBypassRatioHigh` (LLM traffic > 15% of total turns)

---

## 1. Overview & Baseline Economics

CityLinc's production architecture is designed to minimize cloud inference costs:
- **Target Unit Economics**: **₹0.18–₹0.24 per conversational turn**; **₹0.74–₹0.96 per call**.
- **Tier 1 & Tier 2 Absorption**: Over **96% of commuter queries** must be resolved by in-memory policy templates and the local GTFS route graph at **₹0.00 cloud model cost**.
- **TTS Caching**: Over **65% of audio output** must be absorbed by `DynamicTTSCache` at **₹0.00 synthesis cost**.
- **Call Duration Cap**: Enforced at **180 seconds** per call via `call_restriction_service.py`.

A cost anomaly occurs when callers bypass local deterministic engines, cloud LLM invocation spikes (>15%), or callers exploit connection loops to run up telephony carrier minutes.

---

## 2. Immediate Mitigation (First 15 Minutes)

### Step 2.1: Verify Call Duration Watchdog Enforcement
Ensure that calls exceeding 180 seconds are forcefully terminated:
```bash
python -c "
from backend.app.services.call_restriction_service import call_restriction_service
print('Active calls being tracked:', len(call_restriction_service.active_calls))
"
```
If runaway calls exist, trigger manual termination:
```bash
# Force timeout on active call ID
python -c "
import asyncio
from backend.app.services.call_restriction_service import call_restriction_service
asyncio.run(call_restriction_service.force_disconnect_call('<CALL_ID>', reason='emergency_cost_cap'))
"
```

### Step 2.2: Inspect Query Routing Distribution
Check the ratio between deterministic and generative turns:
```bash
python -c "
from backend.app.services.call_evaluator import call_storage
turns = call_storage.get_recent_turns(limit=100)
sources = [t.get('response_source') for t in turns]
from collections import Counter
print(Counter(sources))
"
```
- If `"gemini_llm"` represents > 15% of turns: Commuters are asking questions outside transit policy scope, or GTFS place name resolution has degraded. Proceed to Step 2.3.

### Step 2.3: Tighten Safe Degraded Mode & LLM Invocation Gate
Temporarily clamp LLM invocation to protect budget:
```bash
# Force deterministic policy & GTFS only mode
export DISABLE_TIER3_LLM=true
docker exec citylinc-app kill -HUP 1
```

---

## 3. Diagnostic Procedure

### 3.1 Prometheus Cost & Ingestion Metrics Query
```promql
# Generative LLM Bypass Ratio (Target < 10%)
sum(rate(citylinc_turn_routed_total{tier="tier3_llm"}[15m]))
/
sum(rate(citylinc_turn_routed_total[15m])) * 100

# Telephony Ingress Minutes Spike
sum(rate(citylinc_telephony_duration_seconds_total[15m])) / 60
```

### 3.2 Audit Top Non-Deterministic Queries
Inspect queries triggering Tier 3 generative inference:
```sql
-- Query recent LLM invocations in call storage
SELECT user_text, intent, latency_ms 
FROM call_turns 
WHERE response_source = 'gemini_llm' 
ORDER BY id DESC LIMIT 20;
```
Identify patterns:
- Are callers repeating anaphoric phrases (*"त्यासाठी काय लागेल?"*)? If yes, verify `is_anaphoric_follow_up` regex.
- Are commuters asking about an unindexed bus route? Update `data/citylinc_policies.json` or GTFS indices.

---

## 4. Recovery & Verification Checklist

- [ ] Generative LLM bypass ratio stabilizes below 10% of total turns.
- [ ] `DynamicTTSCache` hit rate returns to > 65%.
- [ ] 180s call duration watchdog verified actively terminating long calls.
- [ ] Daily caller limit (max 3 calls/day per phone) verified rejecting repetitive calls with Marathi warning message.
- [ ] Average cost per call drops back to expected range (₹0.74–₹0.96).
