# Operational Runbook 08: Security Incident & PII Leakage
**Document ID**: `RUNBOOK_08_SECURITY_INCIDENT.md`  
**Severity**: SEV-1 (Critical) / SEV-2 (High)  
**Target RTO**: `< 15m` Containment / `< 6h` Regulatory Disclosure  
**Author**: `@router` (Telephony & Incident Lead)

---

## 1. Symptoms & Triggers
- Raw 10-digit Indian mobile number (`+9198...`) appears unmasked in application logs.
- Unauthorized admin API key attempt on `/api/policies/*`.
- Cross-Origin Resource Sharing (CORS) wildcard access attempt.

---

## 2. Immediate Containment
1. Invalidate and rotate application secret tokens immediately:
   ```bash
   export POLICY_ADMIN_API_KEY=$(openssl rand -hex 24)
   export REDIS_PASSWORD=$(openssl rand -hex 24)
   ```
2. Re-create containers with updated secrets:
   ```bash
   docker compose -f docker-compose.staging.yml up -d --force-recreate
   ```

---

## 3. Triage & Diagnosis
1. Search log volumes for unmasked phone patterns:
   ```bash
   grep -E "\+91[0-9]{10}" /var/log/citylinc/*.log
   ```
2. Inspect unauthorized request IP addresses from reverse proxy logs.

---

## 4. Remediation & Regulatory Reporting
1. Sanitize affected logs:
   ```bash
   sed -i -E 's/\+91([0-9]{2})[0-9]{6}([0-9]{2})/\+91\1XXXXXX\2/g' /var/log/citylinc/*.log
   ```
2. Log breach entry in municipal Data Protection Register (Digital Personal Data Protection Act compliance).
