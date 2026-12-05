# Operational Runbook 01: Total Service Unavailability
**Document ID**: `RUNBOOK_01_SERVICE_UNAVAILABLE.md`  
**Severity**: SEV-1 (Critical)  
**Target RTO**: `< 60s` (Carrier Diversion) / `< 15m` (Full Restoration)  
**Author**: `@router` (Telephony & Incident Lead)

---

## 1. Symptoms & Triggers
- Inbound webhook `/incoming` returning HTTP 5xx or timing out (>5s).
- Telephony carrier reporting 0 successful WebSocket handshakes for >60s.
- `GET /health` unreachable or returning non-200 status.

---

## 2. Immediate Containment (T < 60s)
Execute Carrier SIP Diversion to route 100% of commuter calls to the municipal human transit call center:
```bash
curl -s -X POST http://localhost:8000/api/telephony/exotel/emergency-diversion \
  -H "X-Admin-Key: $POLICY_ADMIN_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"action": "divert_to_pstn", "reason": "service_unavailable"}'
```

---

## 3. Triage & Diagnosis
1. Inspect container states:
   ```bash
   docker ps -a --filter "name=citylinc"
   ```
2. Check backend crash logs:
   ```bash
   docker logs --tail 100 citylinc-staging-backend
   ```
3. Verify host memory and disk:
   ```bash
   free -h && df -h
   ```

---

## 4. Remediation & Recovery
1. Restart container stack if exited:
   ```bash
   docker compose -f docker-compose.staging.yml restart citylinc-backend
   ```
2. Confirm healthcheck returns HTTP 200:
   ```bash
   curl -s http://localhost:8000/health | jq .
   ```
3. Release emergency diversion to resume pilot telephony:
   ```bash
   curl -s -X POST http://localhost:8000/api/telephony/exotel/emergency-diversion \
     -H "X-Admin-Key: $POLICY_ADMIN_API_KEY" \
     -d '{"action": "resume_pilot_traffic"}'
   ```
