# Operational Runbook 06: Session Integrity & State Discontinuity
**Document ID**: `RUNBOOK_06_SESSION_INTEGRITY.md`  
**Severity**: SEV-2 (High)  
**Target RTO**: `< 15m`  
**Author**: `@router` (Telephony & Incident Lead)

---

## 1. Symptoms & Triggers
- ContextEngine logs `[StorageMode] Session running in local_unreplicated mode`.
- Commuter journey context (`origin`, `destination`) is lost mid-call or between turns.
- Prometheus alert: `RedisPoolDegraded` or `AntiHallucinationDegradedSpike`.

---

## 2. Immediate Containment
1. Confirm Phase H3 Anti-Hallucination Guardrail is active:
   - LLM speculation is suppressed on missing-context anaphoric queries.
   - Commuters hear polite localized clarification prompts in Marathi, Hindi, or English.
2. If Redis is unreachable, verify automatic fallback to local memory heap (`self._local`).

---

## 3. Triage & Diagnosis
1. Probe Redis container ping:
   ```bash
   docker exec citylinc-staging-redis redis-cli -a "$REDIS_PASSWORD" ping
   ```
2. Inspect Redis connected clients and memory:
   ```bash
   docker exec citylinc-staging-redis redis-cli -a "$REDIS_PASSWORD" INFO clients
   docker exec citylinc-staging-redis redis-cli -a "$REDIS_PASSWORD" INFO memory
   ```
3. Check `is_session_cluster_replicated` status in backend logs:
   ```bash
   docker logs --tail 200 citylinc-staging-backend | grep "storage_mode"
   ```

---

## 4. Remediation & Recovery
1. Restart Redis container if unresponsive:
   ```bash
   docker restart citylinc-staging-redis
   ```
2. Verify application reconnects with exponential backoff (`0.2s` -> `10.0s`).
3. Confirm active sessions transition back to `storage_mode: cluster_replicated`.
