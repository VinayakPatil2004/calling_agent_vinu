# Operational Runbook 09: Deployment Failure & Crashloop
**Document ID**: `RUNBOOK_09_DEPLOYMENT_FAILURE.md`  
**Severity**: SEV-1 (Critical)  
**Target RTO**: `< 5m`  
**Author**: `@router` (Telephony & Incident Lead)

---

## 1. Symptoms & Triggers
- New container release fails to start or enters `CrashLoopBackOff`.
- Missing fail-closed environment variables (`REDIS_PASSWORD`, `POLICY_ADMIN_API_KEY`).
- Incompatible datastore schema causing startup exceptions.

---

## 2. Immediate Containment
1. If deployment was initiated against live traffic, execute Carrier SIP Diversion to human desk:
   ```bash
   curl -s -X POST http://localhost:8000/api/telephony/exotel/emergency-diversion \
     -H "X-Admin-Key: $POLICY_ADMIN_API_KEY" \
     -d '{"action": "divert_to_pstn", "reason": "deployment_crashloop"}'
   ```

---

## 3. Triage & Diagnosis
1. Inspect container exit code and standard error:
   ```bash
   docker inspect citylinc-staging-backend --format='{{.State.ExitCode}} : {{.State.Error}}'
   docker logs --tail 50 citylinc-staging-backend
   ```

---

## 4. Rollback Execution (SOP-RB-01)
1. Checkout previous certified stable release tag:
   ```bash
   git checkout tags/v1.0.0-phase-j1-gate3-certified
   ```
2. Rebuild and deploy container image:
   ```bash
   docker compose -f docker-compose.staging.yml build --no-cache citylinc-backend
   docker compose -f docker-compose.staging.yml up -d
   ```
3. Run automated canary smoke test:
   ```bash
   python scripts/run_staging_concurrency_validation.py
   ```
4. Release carrier diversion once all tests report 100% green.
