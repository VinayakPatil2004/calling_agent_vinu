# CityLinc Voice Agent — Backup & Disaster Recovery Standard Operating Procedure (SOP-BDR-01)

**Document ID**: `docs/operations/backup_and_disaster_recovery.md`  
**Classification**: Operational Engineering Runbook  
**Target Audience**: SREs, DevOps Engineers, On-Call Support  
**Last Verified**: November 29, 2026 (Phase J1 Gate 4)  
**Status**: **ACTIVE & CERTIFIED**

---

## 1. Objectives & Metrics Target

- **RTO (Recovery Time Objective)**: $\le 60\text{ seconds}$ for service restoration.
- **RPO (Recovery Point Objective)**: $0\text{ seconds}$ for committed call records and caller limits; $\le 1.0\text{ second}$ for Redis volatile memory.

---

## 2. Architecture & Data Layers

1. **Redis 7 In-Memory Cache**:
   - Volume: `redis_staging_data` (mounted at `/data` in Redis container).
   - Mode: AOF enabled (`appendonly yes`, `appendfsync everysec`).
   - Replay: Automatic on container start.
2. **SQLite Call Storage Database**:
   - Runtime Path: `/app/data/sqlite/call_records.db` (see [SQLITE_BACKUP_RESTORE.md](../deployment/SQLITE_BACKUP_RESTORE.md)).
   - Mode: WAL (`PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;`).
   - Backup: WAL-safe online snapshot via SQLite's native `.backup()` API (`scripts/sqlite_backup_restore.py`).
3. **Supervisor Policies & Semantic Corrections**:
   - Files: `data/citylinc_policies.json` + `/app/data/sqlite/call_records.db` table `semantic_corrections`.
   - Replay: Loaded dynamically into memory on worker startup.

---

## 3. Disaster Recovery Execution Procedures

### Step 1: Health Diagnostic & Failure Classification
```bash
# Check service dependencies
curl -s http://localhost:8000/health/dependencies | jq .
```
- If `checks.redis == "degraded"` or `"unavailable"` -> Execute **Section 4: Redis Outage Recovery**.
- If `checks.gtfs_dataset == "degraded"` -> Execute **Section 5: Transit Dataset Recovery**.
- If Database I/O errors occur -> Execute **Section 6: Database Restore**.

---

## 4. Redis Outage Recovery Protocol
1. Check Redis container status:
   ```bash
   docker compose ps citylinc-redis
   docker compose logs --tail=50 citylinc-redis
   ```
2. Restart Redis container:
   ```bash
   docker compose restart citylinc-redis
   ```
3. Verify Redis health:
   ```bash
   docker compose exec citylinc-redis redis-cli -a "${REDIS_PASSWORD}" ping
   # Expected: PONG
   ```
4. Verify application reconnection:
   - Worker `RedisConnectionManager` will automatically clear degraded mode within 0.4s of Redis answering `PING`.
   - Verify: `curl -s http://localhost:8000/health/dependencies | jq '.checks.redis'` must return `"healthy"`.

---

## 5. Transit Dataset Recovery Protocol
1. Inspect GTFS dataset presence:
   ```bash
   ls -la data/gtfs/
   ```
2. If corrupted or missing, checkout pristine Git version:
   ```bash
   git checkout origin/main -- data/gtfs/
   ```
3. Restart application workers:
   ```bash
   docker compose restart citylinc-voice
   ```

---

## 6. Database Restoration Protocol
1. Stop application workers to release WAL file locks:
   ```bash
   docker compose stop citylinc-backend
   ```
2. Verify SQLite database integrity:
   ```bash
   sqlite3 /app/data/sqlite/call_records.db "PRAGMA integrity_check;"
   ```
3. If corruption detected, restore using the WAL-safe runbook ([SQLITE_BACKUP_RESTORE.md](../deployment/SQLITE_BACKUP_RESTORE.md)) and remove stale `-wal`/`-shm` sidecars before replacing `/app/data/sqlite/call_records.db`.
4. Restart application workers:
   ```bash
   docker compose start citylinc-backend
   ```
5. Confirm operational readiness:
   ```bash
   curl -s http://localhost:8000/health/ready | jq .
   # Expected: {"readiness": true, "status": "healthy"}
   ```
