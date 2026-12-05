# CityLinc AI — Admin Console Database Design

**Engine:** SQLite 3 with `PRAGMA journal_mode=WAL`, `PRAGMA synchronous=NORMAL`, `PRAGMA foreign_keys=ON`, 30s busy timeout  
**Module:** `backend/app/database/call_storage.py` (`CallStorageEngine._ensure_db_initialized`)  
**Implementation Status:** Implemented & Verified  

---

## 1. Existing Tables Preserved (7 Tables)

All existing calling-agent tables remain structurally unchanged with non-destructive migrations preserved:
1. `daily_call_counters` (`caller_hash`, `ist_date`, `connected_count`, `updated_at`)
2. `call_records` (`record_id`, `provider_call_id` UNIQUE, `caller_hash`, `caller_masked`, `ist_date`, `status`, `connected_at`, `disconnected_at`, `deadline_at`, `duration_seconds`, `termination_reason`, `idempotency_key`, `stream_sid`, `detected_language`, `recording_url`, `summary`, `created_at`, `updated_at`)
3. `active_sessions` (`session_id`, `caller_phone`, `client_ip`, `language`, `session_data`, `last_active`, `created_at`)
4. `call_transcripts` (`id`, `call_id`, `turn_index`, `role`, `user_text`, `bot_response`, `speech_text`, `language`, `intent`, `latency_ms`, `created_at`)
5. `call_analytics` (`metric_date`, `total_calls`, `connected_calls`, `rejected_calls`, `total_duration_seconds`, `avg_duration_seconds`, `languages_json`, `intents_json`, `updated_at`)
6. `call_evaluations` (`evaluation_id`, `call_id`, `overall_rating`, `satisfaction_score`, `summary`, `breakdowns_count`, `eval_details_json`, `created_at`)
7. `semantic_corrections_cache` (`correction_id`, `user_utterance`, `normalized_utterance` UNIQUE, `detected_intent`, `corrected_intent`, `corrected_slots_json`, `source_call_id`, `confidence`, `status`, `hit_count`, `created_at`, `last_hit_at`)

---

## 2. Additive Admin Console Schema (8 New Tables)

```mermaid
erDiagram
    admin_users ||--o{ admin_sessions : "owns"
    complaints ||--o{ complaint_history : "logs"
    incidents ||--o{ incident_updates : "tracks"
    call_records ||--o{ complaints : "linked via call_id"
    call_records ||--o{ query_intelligence_items : "surfaced via call_id"

    admin_users {
        TEXT user_id PK
        TEXT username UNIQUE
        TEXT email UNIQUE
        TEXT full_name
        TEXT password_hash
        TEXT role
        INTEGER is_active
        TEXT created_at
        TEXT updated_at
        TEXT last_login_at
    }

    admin_sessions {
        TEXT session_id PK
        TEXT user_id FK
        TEXT token_jti UNIQUE
        INTEGER revoked
        TEXT expires_at
        TEXT ip_address
        TEXT user_agent
        TEXT created_at
        TEXT last_seen_at
    }

    complaints {
        TEXT complaint_id PK
        TEXT ticket_number UNIQUE
        TEXT call_id
        TEXT caller_masked
        TEXT category
        TEXT priority
        TEXT status
        TEXT title
        TEXT description
        TEXT route_number
        TEXT stop_name
        TEXT assigned_to_user_id
        TEXT sla_due_at
        INTEGER sla_breached
        TEXT resolution_notes
        TEXT created_by_user_id
        TEXT created_at
        TEXT updated_at
        TEXT resolved_at
        TEXT closed_at
    }

    complaint_history {
        TEXT history_id PK
        TEXT complaint_id FK
        TEXT from_status
        TEXT to_status
        TEXT action
        TEXT actor_user_id
        TEXT actor_username
        TEXT assigned_to_user_id
        TEXT notes
        TEXT created_at
    }

    query_intelligence_items {
        TEXT item_id PK
        TEXT source_type
        TEXT source_ref_id
        TEXT call_id
        TEXT utterance
        TEXT detected_intent
        TEXT suggested_intent
        TEXT language
        REAL confidence
        TEXT category
        TEXT status
        TEXT reviewer_user_id
        TEXT review_notes
        TEXT created_at
        TEXT updated_at
        TEXT reviewed_at
    }

    incidents {
        TEXT incident_id PK
        TEXT incident_number UNIQUE
        TEXT title
        TEXT description
        TEXT severity
        TEXT status
        TEXT subsystem
        TEXT assigned_to_user_id
        TEXT started_at
        TEXT mitigated_at
        TEXT resolved_at
        TEXT closed_at
        TEXT resolution_summary
        TEXT created_by_user_id
        TEXT created_at
        TEXT updated_at
    }

    incident_updates {
        TEXT update_id PK
        TEXT incident_id FK
        TEXT from_status
        TEXT to_status
        TEXT severity
        TEXT actor_user_id
        TEXT actor_username
        TEXT note
        TEXT created_at
    }

    admin_audit_logs {
        TEXT audit_id PK
        TEXT actor_user_id
        TEXT actor_username
        TEXT actor_role
        TEXT action
        TEXT resource_type
        TEXT resource_id
        TEXT method
        TEXT path
        INTEGER status_code
        TEXT ip_address
        TEXT correlation_id
        TEXT details_json
        TEXT created_at
    }
```

---

## 3. Indexes & Integrity Guarantees

- **Indexes Created:**
  - `idx_admin_users_role (role, is_active)`
  - `idx_admin_sessions_user (user_id, revoked)`, `idx_admin_sessions_expires (expires_at)`
  - `idx_complaints_status (status, priority, created_at)`, `idx_complaints_assigned (assigned_to_user_id, status)`, `idx_complaints_call (call_id)`, `idx_complaints_sla (sla_due_at, sla_breached)`
  - `idx_complaint_history_complaint (complaint_id, created_at)`
  - `idx_qi_status (status, category, created_at)`, `idx_qi_call (call_id)`, `idx_qi_source (source_type, source_ref_id)`
  - `idx_incidents_status (status, severity, started_at)`, `idx_incidents_subsystem (subsystem, status)`
  - `idx_incident_updates_incident (incident_id, created_at)`
  - `idx_audit_logs_created (created_at DESC)`, `idx_audit_logs_actor (actor_username, created_at DESC)`, `idx_audit_logs_resource (resource_type, resource_id, created_at DESC)`
- **Cascade & Foreign Keys:** `admin_sessions.user_id -> admin_users.user_id ON DELETE CASCADE`, `complaint_history.complaint_id -> complaints.complaint_id ON DELETE CASCADE`, `incident_updates.incident_id -> incidents.incident_id ON DELETE CASCADE`.
- **SLA Calculation:** Default SLA deadlines from creation timestamp: `CRITICAL` = +4h, `HIGH` = +24h, `MEDIUM` = +48h, `LOW` = +72h. Open overdue complaints automatically sync `sla_breached = 1`.
