# CityLinc — Staging Deployment Runbook

> **Scope:** Dedicated, isolated Staging environment ONLY.
> Strictly separated from Production VPS, Production DB/volumes, Production domains, and Production telephony flows.
> Use placeholder domains (`staging.example.invalid`) only until an authorized Staging host is provisioned.

---

## 1. Prerequisites

- Dedicated Staging Linux host (not the Production VPS).
- Docker Engine (`>= 24.x`) and Docker Compose v2 (`docker compose version`).
- Nginx reverse proxy with TLS termination (`deploy/nginx/citylinc.conf`).
- Verified repository checkout matching the approved remediation branch/commit.

---

## 2. Staging vs Production Separation Policy

- **Compose File:** Use `docker-compose.staging.yml` (never `docker-compose.prod.yml`).
- **Volumes & Networks:** Staging uses isolated volumes (`redis_staging_data`, `sqlite_staging_data`, `tts_staging_cache`, `audio_staging_cache`, `app_staging_logs`) and network (`citylinc-staging-net`).
- **Hostnames & Secrets:** Generate completely independent secrets for Staging; never reuse Production `.env.production` secrets, JWT keys, Redis passwords, or domains.
- **Database Authority:** Staging runs authoritative SQLite WAL mode at `/app/data/sqlite/call_records.db` with `DATABASE_URL=` (empty) so optional PostgreSQL replication stays disabled.

---

## 3. Environment Preparation & Secret Generation

1. Copy `.env.staging.example` to `.env.staging` on the staging host (`chmod 600 .env.staging`, never commit `.env.staging`).
2. Generate strong operator secrets locally on the staging host without logging them:
   ```bash
   # URL-safe Redis password (hex satisfies [A-Za-z0-9._~-])
   openssl rand -hex 24
   # ADMIN_JWT_SECRET (>= 32 chars)
   openssl rand -hex 32
   # POLICY_ADMIN_API_KEY (>= 16 chars) and VOICELINK_AUTH_TOKEN (>= 16 chars)
   openssl rand -hex 24
   # ADMIN_BOOTSTRAP_PASSWORD (>= 12 chars, distinct from dev default)
   openssl rand -base64 18
   ```
3. Required Staging variable groups:
   - **Runtime:** `ENVIRONMENT=staging`, `SESSION_STORE_BACKEND=redis`, `UVICORN_WORKERS=1`, `STAGING_BIND_PORT=8000`
   - **Database:** `CALL_RECORDS_DB_PATH=/app/data/sqlite/call_records.db`, `SQLITE_REQUIRE_EXISTING_DB`, `DATABASE_URL=`
   - **Security (Fail-Closed):** `REDIS_PASSWORD`, `ADMIN_JWT_SECRET`, `POLICY_ADMIN_API_KEY`, `WEBHOOK_AUTH_REQUIRED=true`, `VOICELINK_AUTH_TOKEN`, `ALLOWED_ORIGINS`, `ALLOWED_HOSTS`, `FORWARDED_ALLOW_IPS=127.0.0.1`, `ADMIN_TRUSTED_PROXY_IPS=127.0.0.1`
   - **Feature Kill Switch:** `PASS_BOOKING_ENABLED=false`
   - **Admin Bootstrap (first start only):** `ADMIN_BOOTSTRAP_ENABLED=true`, `ADMIN_BOOTSTRAP_USERNAME`, `ADMIN_BOOTSTRAP_PASSWORD`
   - **AI & Telephony:** `SARVAM_API_KEY`, `GEMINI_API_KEY`, `EXOTEL_*` (staging account/flow only when authorized)

---

## 4. First-Start SQLite Initialization vs Subsequent Restarts

1. **First Start (empty `sqlite_staging_data` volume):**
   - Set `SQLITE_REQUIRE_EXISTING_DB=false` in `.env.staging`.
   - Start services; `CallStorageEngine._ensure_db_initialized()` creates `/app/data/sqlite/call_records.db` in WAL mode with foreign keys enabled and initializes all core tables plus `pass_centers`, `pass_slots`, `pass_bookings`, and `pass_booking_history`.
   - Confirm database file exists and is non-zero bytes inside `sqlite_staging_data`.
2. **All Subsequent Restarts:**
   - Update `.env.staging` to `SQLITE_REQUIRE_EXISTING_DB=true`.
   - Recreate container cleanly; startup will now **fail closed** if `/app/data/sqlite/call_records.db` is ever missing or empty (preventing silent creation of a blank DB on volume detachment).
   - Never delete an existing persistent database to work around startup checks.

---

## 5. Docker Compose Validation & Image Build

```bash
# Validate Compose YAML interpolation cleanly before starting
docker compose --env-file .env.staging -f docker-compose.staging.yml config --quiet

# Build staging image using Dockerfile.prod (includes React Admin Console SPA)
docker compose --env-file .env.staging -f docker-compose.staging.yml build citylinc-backend

# Start staging Redis + single-worker backend
docker compose --env-file .env.staging -f docker-compose.staging.yml up -d
```

- **Loopback Binding:** Backend publishes only `127.0.0.1:${STAGING_BIND_PORT:-8000}:8000`; Redis exposes zero host ports.
- **Worker Topology:** `UVICORN_WORKERS=1` is mandatory initially because `BookingEventBroker` is process-local; scaling workers beyond `1` requires Redis Pub/Sub fan-out implementation and dedicated cross-worker SSE tests.

---

## 6. Reverse Proxy, WebSocket, and SSE Requirements

Use `deploy/nginx/citylinc.conf` (adapting `<staging-domain>` placeholders for TLS):

- TLS termination on `:443`, HTTP->HTTPS redirect on `:80`.
- Dedicated WebSocket block `location ~ ^/(api/telephony/exotel/stream|ws/)` (`proxy_http_version 1.1`, `Upgrade`/`Connection`, `proxy_buffering off`, `proxy_read_timeout 300s`).
- Dedicated Admin SSE block `location = /api/admin/bookings/stream` (`proxy_buffering off`, `proxy_cache off`, `gzip off`, `proxy_read_timeout 300s`, `proxy_send_timeout 300s`, HTTP/1.1 keepalive).
- Trusted proxy IP (`127.0.0.1`) matches `FORWARDED_ALLOW_IPS` and `ADMIN_TRUSTED_PROXY_IPS`.

---

## 7. Health, Metrics, and Kill-Switch Verification

```bash
curl -fsS http://127.0.0.1:8000/health
curl -fsS http://127.0.0.1:8000/health/live
curl -fsS http://127.0.0.1:8000/health/ready
curl -fsS http://127.0.0.1:8000/health/dependencies
curl -fsS http://127.0.0.1:8000/metrics
```

Verify:
- `citylinc_redis_connected 1`
- `citylinc_sqlite_healthy 1`
- `citylinc_pass_booking_enabled 0` while `PASS_BOOKING_ENABLED=false`
- Admin Console loads at `https://<staging-domain>/admin` and `/ticket-pass` displays the `PASS_BOOKING_ENABLED=false` disabled banner cleanly.

### Bus Pass Booking Feature Gate (`PASS_BOOKING_ENABLED`)

- Defaults strictly to `false` (even if unset).
- While `false`: new admin bookings, voice bookings, holds, hold confirmations, alt-slot acceptances, and reschedules return server-side `503 PASS_BOOKING_DISABLED` (voice responds politely without booking). Existing bookings remain viewable, exportable, cancellable, check-in/completable/no-showable.
- Enable (`PASS_BOOKING_ENABLED=true`) **only** after authorized Staging pass centers, hours, holidays, and UAT sign-offs are approved.

---

## 8. Backup, Restore & Rollback

- **Backup & Restore:** Follow [SQLITE_BACKUP_RESTORE.md](./SQLITE_BACKUP_RESTORE.md) using WAL-safe online `.backup()`. Never copy live `.db` without online backup or restore staging snapshots into Production.
- **Rollback:** Keep the previous known-good image tag and preserve `sqlite_staging_data` and `redis_staging_data` volumes cleanly without pruning. Restore `SQLite` snapshot only if schema/data damage occurred; verify `/health`, `/health/dependencies`, and Admin Console read-only checks before reopening staging test traffic.
