# Runbook 02: Redis Outage & Safe Degraded Fallback

**Severity:** SEV-2 (High) / SEV-1 if cluster-wide session lockup  
**Component:** Distributed State (`backend/app/services/conversation_context.py`)  
**Alert:** `CityLincRedisPoolDegraded` / `citylinc_redis_connected == 0`  
**Runbook Owner:** Lead SRE & Distributed State Architect  

---

## 1. Symptoms & Detection
- Alert `CityLincRedisPoolDegraded` fires in Prometheus (`citylinc_redis_connected == 0`).
- Health endpoint `GET /health/dependencies` reports `"redis": "degraded"`.
- Logs emit `[ContextEngine] Redis unavailable; entering safe degraded mode (storage_mode='local_unreplicated')`.
- Telephony calls continue to operate deterministically via in-memory Python dictionaries without call dropping.

---

## 2. Impact Analysis
- **Active Calls**: Protected. Inbound calls are handled locally per Uvicorn worker.
- **Cross-Worker State**: In-flight calls routed to a *different* worker on mid-call reconnection cannot access historical session context.
- **Anti-Hallucination Guardrail**: Automatically activated. Any anaphoric follow-up query without prior context returns polite localized clarification prompts (`DEGRADED_CONTEXT_RECOVERY_PROMPTS`), preventing fabricated transit routes.

---

## 3. Diagnostic Steps
1. Verify Redis container status:
   ```bash
   docker ps -f name=citylinc-staging-redis
   ```
2. Inspect Redis container logs:
   ```bash
   docker logs --tail 50 citylinc-staging-redis
   ```
3. Test Redis connectivity from application container:
   ```bash
   docker exec citylinc-staging-backend python -c "
   import redis
   r = redis.Redis(host='citylinc-staging-redis', port=6379, socket_timeout=1.0)
   print('Ping:', r.ping())
   "
   ```
4. Check connection pool utilization:
   ```bash
   curl -s http://localhost:8000/health/dependencies | jq .dependencies.redis
   ```

---

## 4. Remediation & Recovery Protocol
1. **Restart Isolated Redis Container**:
   ```bash
   docker restart citylinc-staging-redis
   ```
2. **Verify Auto-Healing Without Application Reboot**:
   The `RedisConnectionManager` uses exponential backoff (0.2s to 10.0s). Once Redis responds to `PING`, connection pool automatically recovers to `healthy` within 10 seconds.
3. **Verify Health Endpoint Restoration**:
   ```bash
   curl -s http://localhost:8000/health/dependencies | jq .checks.redis
   # Expected output: "healthy"
   ```
4. **DO NOT FLUSH DATABASE**:
   Never execute `FLUSHALL` or `FLUSHDB` in production. Redis session data is protected by 900s / 1800s TTLs and does not require manual clearing.

---

## 5. Escalation Criteria
- If Redis fails to restart within 5 minutes, declare **SEV-1**.
- Activate carrier diversion to human transit desk if multi-worker state divergence exceeds 10% of calls.
