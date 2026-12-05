# CityLinc AI — Admin Console RBAC & Security Architecture

**Implementation Status:** Implemented & Verified  

---

## 1. Authentication & Session Security

- **Password Hashing (`hashlib.scrypt`):** Uses CSPRNG 16-byte random salt (`N=16384, r=8, p=1, dklen=32`) and constant-time comparison (`hmac.compare_digest`). No plaintext passwords are ever stored or returned.
- **JWT Transport (`python-jose` HS256):** Tokens carry `sub` (user_id), `username`, `role`, `jti`, `sid` (session_id), `iat`, `exp`.
- **Fail-Closed Secrets (`backend/app/main.py`):** In `production` or `staging` environments, missing or default `ADMIN_JWT_SECRET` or `POLICY_ADMIN_API_KEY` rejects application startup with `ValueError`.
- **Session Revocation (`admin_sessions`):** Every request checks `admin_sessions.revoked == 0` and expiration timestamp. Logging out, deactivating a user, changing a user's role, or changing password immediately revokes active sessions.

---

## 2. Role-Based Access Control (6 Municipal Roles)

Enforcement is performed strictly on the backend via `require_roles(...)` in `backend/app/core/admin_auth.py` (frontend menu filtering is UX-only).

| Role | Read Access | Write Access | Explicit Restrictions |
|:---|:---|:---|:---|
| `SUPER_ADMIN` | All 10 modules | All writable modules (Complaints, QI, Incidents, Users/RBAC) | Cannot deactivate/demote self or last active `SUPER_ADMIN` |
| `OPERATIONS_MANAGER` | All 10 modules | Complaints, Query Intelligence, Incidents | `403` on user creation/role mutation (`POST/PATCH /users`) |
| `COMPLAINT_OFFICER` | Overview, Calls, Complaints, Analytics, Knowledge | Complaints lifecycle, assign, comments | `403` on Incidents, QI mutations, Users |
| `CALL_REVIEWER` | Overview, Calls, Query Intelligence, Analytics, Knowledge | Query Intelligence sync, review, reload | `403` on Complaints, Incidents, Users |
| `SYSTEM_OPERATOR` | Overview, Analytics, Health, Incidents, Knowledge | Incidents lifecycle & updates, QI cache reload | `403` on Complaints, Users, QI approve |
| `AUDITOR_READ_ONLY` | All 10 modules (incl. Audit Logs, Users) | **None** | `403` enforced globally on EVERY `POST`/`PUT`/`PATCH`/`DELETE` (except own `/auth/login` & `/auth/logout`) |

---

## 3. PII Masking & Secret Redaction

- **Default Caller Masking:** `mask_caller_identifier` masks 10-digit/E.164 phone numbers (`+91987XXXXX210`) at API serialization time, even for legacy unmasked database entries.
- **Free-Text Scrubbing (`mask_pii_text`):** Redacts Indian mobile numbers, emails, and Bearer/API tokens (`sk_live_...`, `token=...`) from transcripts, termination reasons, complaint descriptions, and audit details while leaving the CityLinc landline helpline `0253-2570000` legible.
- **No Raw Audio Retention:** Audio is neither recorded nor stored on disk for the admin console; existing `recording_url` metadata from Exotel is surfaced only if already present.
- **Secret Isolation:** `/api/admin/health` inspects key presence booleans only — never returning `SARVAM_API_KEY`, `DATABASE_URL` passwords, or `EXOTEL_API_TOKEN`.

---

## 4. Append-Only Audit Logging

Every sensitive administrative event writes an immutable row in `admin_audit_logs` via `record_admin_audit_log(...)`:
- `LOGIN_SUCCESS`, `LOGIN_FAILED`, `LOGIN_DENIED_INACTIVE`, `LOGOUT`
- `USER_CREATED`, `USER_UPDATED`
- `CALL_TRANSCRIPT_VIEWED`
- `COMPLAINT_CREATED`, `COMPLAINT_TRANSITIONED`, `COMPLAINT_ASSIGNED`, `COMPLAINT_COMMENTED`, `COMPLAINTS_EXPORTED`
- `QI_SYNC`, `QI_APPROVE`, `QI_REJECT`, `QI_PROMOTE`, `QI_DISMISS`, `QI_CACHE_RELOADED`
- `INCIDENT_CREATED`, `INCIDENT_UPDATED`, `INCIDENT_UPDATE_ADDED`
- `ANALYTICS_EXPORTED`

All audit detail payloads pass through `sanitize_audit_details()` to strip passwords, tokens, and raw phone numbers before database commit.
