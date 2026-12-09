# CityLinc — SQLite WAL Backup & Restore Runbook

> **Authoritative Runtime Path:** `/app/data/sqlite/call_records.db`
> - **Staging Volume:** `sqlite_staging_data:/app/data/sqlite` (`docker-compose.staging.yml`)
> - **Production Volume:** `sqlite_prod_data:/app/data/sqlite` (`docker-compose.prod.yml`)
>
> Never restore a Staging database backup into Production without separate change-control approval.

---

## 1. Critical Rules

1. **Never copy a live SQLite `.db` file blindly with `cp`** while the backend container is running: uncommitted WAL pages in `call_records.db-wal` and index state in `call_records.db-shm` will produce an inconsistent or corrupted backup.
2. **Always use SQLite's Online Backup API** (`sqlite3 .backup` or `scripts/sqlite_backup_restore.py backup`), which locks and checkpoints WAL state safely alongside live readers/writers.
3. **Never delete an existing persistent database** to force initialization. Use `SQLITE_REQUIRE_EXISTING_DB=true` after initial schema provisioning so a missing volume fails closed.
4. **Never log or print database contents, caller phone numbers, or transcripts** in backup job logs.

---

## 2. WAL-Safe Online Backup Procedure (Staging / Production Isolation Preserved)

Set explicit target variables (`ENV_SLUG=staging` with container `citylinc-staging-backend`, or operator-authorized environment):

```bash
BACKUP_DIR="/var/backups/citylinc/staging"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
BACKUP_FILE="${BACKUP_DIR}/call_records_${STAMP}.db"
mkdir -p "${BACKUP_DIR}"
chmod 700 "${BACKUP_DIR}"

# Method A: Using sqlite3 online .backup API inside container (to tmp, then copy out)
docker exec citylinc-staging-backend python /app/scripts/sqlite_backup_restore.py backup \
  --source /app/data/sqlite/call_records.db \
  --dest "/tmp/call_records_${STAMP}.db"
```

Or dry-run first:

```bash
python scripts/sqlite_backup_restore.py backup \
  --source /path/to/call_records.db \
  --dest /path/to/backup.db \
  --dry-run
```

*(Note: In containerized deployments, `scripts/` is excluded from the final image by `.dockerignore`; operators can mount `/app/scripts/sqlite_backup_restore.py` read-only during maintenance or run `sqlite3 "/app/data/sqlite/call_records.db" ".backup '/tmp/backup.db'"` via Python stdlib `sqlite3.Connection.backup()`.)*

Equivalent zero-script Python one-liner inside the running container:

```bash
docker exec citylinc-staging-backend python -c "
import sqlite3
src = sqlite3.connect('/app/data/sqlite/call_records.db', timeout=30.0)
dst = sqlite3.connect('/tmp/call_records_backup.db', timeout=30.0)
src.backup(dst)
dst.close()
src.close()
"
docker cp citylinc-staging-backend:/tmp/call_records_backup.db "${BACKUP_FILE}"
docker exec citylinc-staging-backend rm -f /tmp/call_records_backup.db
```

---

## 3. Mandatory Backup Verification (Integrity & Foreign Keys)

Run immediately on every snapshot before encrypting or storing off-host:

```bash
sqlite3 "${BACKUP_FILE}" "PRAGMA integrity_check;"
# Expected: ok

sqlite3 "${BACKUP_FILE}" "PRAGMA foreign_keys = ON; PRAGMA foreign_key_check;"
# Expected: empty output (0 violations)

sqlite3 "${BACKUP_FILE}" "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'pass_%' ORDER BY name;"
# Expected:
# pass_booking_history
# pass_bookings
# pass_centers
# pass_slots
```

Verify booking & audit-history row counts without exposing PII:

```bash
sqlite3 "${BACKUP_FILE}" "
SELECT 'pass_centers', COUNT(*) FROM pass_centers
UNION ALL SELECT 'pass_slots', COUNT(*) FROM pass_slots
UNION ALL SELECT 'pass_bookings', COUNT(*) FROM pass_bookings
UNION ALL SELECT 'pass_booking_history', COUNT(*) FROM pass_booking_history;
"
```

---

## 4. Encrypted Off-Host Storage & Retention Guidance

- **Operator Responsibility:** Encrypt every verified snapshot before leaving the host (e.g., `gpg --batch --yes --symmetric --cipher-algo AES256` or KMS-wrapped envelope encryption) and verify SHA-256 checksums (`sha256sum "${BACKUP_FILE}.gpg" > "${BACKUP_FILE}.gpg.sha256"`).
- **Storage Separation:** Keep Staging encrypted backups in a separate bucket/prefix from Production backups.
- **Suggested Retention:**
  - Hourly snapshots: retain 24 hours locally (encrypted).
  - Daily snapshots: retain 14 days (Staging) / 30 days (Production, off-host).
  - Pre-migration / pre-release snapshots: retain 90 days off-host.

---

## 5. Isolated Restore Procedure

**STRICT RULE:** Staging restore drill targets ONLY the Staging volume (`sqlite_staging_data`). Never restore a Staging backup into Production without separate written authorization.

1. Decrypt & verify checksum into an isolated staging temp path (never write directly over live volume first):
   ```bash
   sha256sum -c "${BACKUP_FILE}.gpg.sha256"
   gpg --decrypt --output "/tmp/restore_candidate.db" "${BACKUP_FILE}.gpg"
   sqlite3 "/tmp/restore_candidate.db" "PRAGMA integrity_check; PRAGMA foreign_keys = ON; PRAGMA foreign_key_check;"
   ```
2. Stop only the target staging backend container so no process holds `/app/data/sqlite/call_records.db-wal` / `-shm`:
   ```bash
   docker compose -f docker-compose.staging.yml stop citylinc-backend
   ```
3. Snapshot the existing damaged DB (for forensic analysis) and atomically replace `/app/data/sqlite/call_records.db` inside the staging volume, removing stale `-wal` and `-shm` sidecars belonging to the old file:
   ```bash
   # Mount sqlite_staging_data into a temporary maintenance container cleanly
   docker run --rm \
     -v sqlite_staging_data:/app/data/sqlite \
     -v /tmp:/restore_src:ro \
     alpine:3.20 sh -c '
       cp /app/data/sqlite/call_records.db "/app/data/sqlite/call_records.db.pre_restore.$(date -u +%Y%m%dT%H%M%SZ)" 2>/dev/null || true &&
       rm -f /app/data/sqlite/call_records.db-wal /app/data/sqlite/call_records.db-shm &&
       cp /restore_src/restore_candidate.db /app/data/sqlite/call_records.db &&
       chown 1000:1000 /app/data/sqlite/call_records.db &&
       chmod 640 /app/data/sqlite/call_records.db
     '
   ```
   *(Ensure UID `1000:1000` matches `appuser` in `Dockerfile.prod`.)*
4. Set `SQLITE_REQUIRE_EXISTING_DB=true` in staging `.env.staging`, then start `citylinc-backend`:
   ```bash
   docker compose -f docker-compose.staging.yml up -d citylinc-backend
   ```

---

## 6. Post-Restore Health & Verification Checklist

1. Container health & endpoints:
   ```bash
   curl -fsS http://127.0.0.1:8000/health
   curl -fsS http://127.0.0.1:8000/health/ready
   curl -fsS http://127.0.0.1:8000/health/dependencies
   ```
2. Verify SQLite integrity & Bus Pass tables + booking history parity on restored DB:
   - `PRAGMA integrity_check` returns `ok`.
   - `PRAGMA foreign_key_check` returns 0 rows.
   - `pass_centers`, `pass_slots`, `pass_bookings`, `pass_booking_history` counts match pre-backup audit metadata.
3. Verify Admin Console `/api/admin/bookings` returns restored records (`PASS_BOOKING_ENABLED=false` stays honored unless explicitly enabled).
