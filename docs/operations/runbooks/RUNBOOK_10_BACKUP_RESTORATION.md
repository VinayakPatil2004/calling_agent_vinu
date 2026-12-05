# Operational Runbook 10: Backup Restoration & Disaster Recovery
**Document ID**: `RUNBOOK_10_BACKUP_RESTORATION.md`  
**Severity**: SEV-1 (Critical)  
**Target RTO**: `< 15m` | **Target RPO**: `< 1h`  
**Author**: `@router` (Telephony & Incident Lead)

---

## 1. Symptoms & Triggers
- Redis Append-Only File (AOF) corruption or host disk storage failure.
- Complete loss of active session state or GTFS timetable SQLite database.

---

## 2. Immediate Containment
1. Trigger Carrier SIP Diversion to human operator PBX to prevent callers encountering database errors:
   ```bash
   curl -s -X POST http://localhost:8000/api/telephony/exotel/emergency-diversion \
     -H "X-Admin-Key: $POLICY_ADMIN_API_KEY" \
     -d '{"action": "divert_to_pstn", "reason": "database_disaster_recovery"}'
   ```

---

## 3. Disaster Recovery Execution
1. Stop the Redis container:
   ```bash
   docker stop citylinc-staging-redis
   ```
2. Locate the latest verified snapshot in `/var/backups/citylinc/`:
   ```bash
   LATEST_BACKUP=$(ls -lt /var/backups/citylinc/redis_appendonly_*.aof.gz | head -n 1 | awk '{print $9}')
   echo "Restoring from: $LATEST_BACKUP"
   ```
3. Extract AOF manifest and append-only files to the Redis data volume:
   ```bash
   gunzip -c "$LATEST_BACKUP" > /data/appendonlydir/appendonly.aof.manifest
   ```
4. Restart Redis container:
   ```bash
   docker start citylinc-staging-redis
   ```
5. Confirm persistence health:
   ```bash
   docker exec citylinc-staging-redis redis-cli -a "$REDIS_PASSWORD" INFO persistence
   ```
   Verify `aof_last_bgrewrite_status:ok`.

---

## 4. Verification & Traffic Resumption
1. Run session reliability test suite:
   ```bash
   python -m pytest tests/test_phase_h2_session_reliability.py
   ```
2. Resume pilot telephony traffic:
   ```bash
   curl -s -X POST http://localhost:8000/api/telephony/exotel/emergency-diversion \
     -H "X-Admin-Key: $POLICY_ADMIN_API_KEY" \
     -d '{"action": "resume_pilot_traffic"}'
   ```
