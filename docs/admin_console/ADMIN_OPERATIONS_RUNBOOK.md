# CityLinc AI — Admin Console Operations Runbook

**Municipality:** NMSCDCL / Nashik CityLinc  
**Main Physical Helpline (Undisturbed):** `0253-2570000`  
**Implementation Status:** Implemented & Verified  

---

## 1. Daily Operations SOP

1. **Morning Health Check (`/admin/health`):**
   - Verify **Database (SQLite WAL)** status is `healthy` (`journal_mode=wal`).
   - Confirm **PILOT_MODE_ENABLED = false** governance banner is active.
   - Verify STT, TTS, and LLM circuit breakers are `CLOSED`. If any breaker shows `OPEN`, check external quota/connectivity and review whether an operational incident should be declared.
2. **Operations Overview (`/admin/`):**
   - Monitor daily calls, completion rate, failed/rejected calls, pending complaints, SLA breaches, and active sessions.
3. **Complaint SLA Triage (`/admin/complaints`):**
   - Filter by `SLA Breached` and `CRITICAL` / `HIGH` priority first.
   - Progress complaints sequentially: `NEW -> UNDER_REVIEW -> ASSIGNED -> IN_PROGRESS -> RESOLVED -> CLOSED`.
   - Never skip states; use comments to record depot follow-ups or passenger callbacks.

---

## 2. Query Intelligence Human-in-the-Loop Workflow (`/admin/query-intelligence`)

1. Click **Sync New Breakdowns** (`POST /api/admin/query-intelligence/sync`) to ingest unresolved/out-of-domain transcripts and low-score call evaluations.
2. Review each utterance alongside its linked `call_id`.
3. Only click **Approve & Promote** after confirming an accurate CityLinc intent (e.g., `pass_inquiry`, `route_search`, `fare`).
   - Approval promotes the correction into `semantic_corrections_cache` (`status='approved'`) and reloads `context_engine.semantic_corrections`.
4. Reject off-topic spam or ambient noise so it never enters live voice routing.

---

## 3. Operational Incident Handling (`/admin/incidents`)

1. If `/admin/health` reports a `degraded` or `unavailable` subsystem (e.g., `stt` circuit breaker `OPEN` or Redis disconnected), declare an incident (`SEV-1`..`SEV-4`) via **+ Declare Incident**.
2. Track mitigation (`OPEN -> INVESTIGATING -> MITIGATED -> RESOLVED -> CLOSED`), posting chronological updates as field teams respond.
3. Incidents are retained permanently (`DELETE` disabled) for post-mortem accountability.

---

## 4. Security & Audit Compliance Procedures (`/admin/users`, `/admin/audit-logs`)

- **Role Revocation:** Changing a user's role or clicking **Deactivate** immediately invalidates all active JWT sessions in `admin_sessions`.
- **Audit Export:** Auditors (`AUDITOR_READ_ONLY`) or `SUPER_ADMIN` may export CSV/JSON audit logs with actor, action, resource type, and date filters.
- **PII Protection:** Do not paste unmasked 10-digit mobile numbers into complaint notes; server-side PII scrubbing masks mobile numbers and tokens automatically while preserving `0253-2570000`.
