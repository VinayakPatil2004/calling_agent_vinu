"""
Multi-Worker Policy Synchronization & Broadcast Service.
Supports Redis Pub/Sub for propagating policy reloads across multiple Uvicorn worker processes.
Hardened with:
1. Unique worker UUID (prevents PID collision in containerized / Kubernetes clusters).
2. Resilient exponential backoff reconnect loop with health monitoring.
3. Subscription readiness confirmation (_ready_event and wait_until_ready).
4. Authoritative cluster generation tracking in Redis for missed-event reconciliation on reconnect.
5. Subscriber count inspection and explicit degraded partial-success reporting (0 subscribers reached).
6. Graceful standalone fallback when Redis is unconfigured or absent.
"""
import os
import uuid
import json
import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import datetime
try:
    from zoneinfo import ZoneInfo
    IST = ZoneInfo("Asia/Kolkata")
except Exception:
    from datetime import timezone, timedelta
    IST = timezone(timedelta(hours=5, minutes=30))
from typing import Optional, Dict, Any, Callable, List
from backend.app.core.config import settings
from backend.app.services.hybrid_policy_engine import hybrid_policy_engine

logger = logging.getLogger("citylinc.policy.broadcast")

try:
    import redis.asyncio as aioredis
    HAS_REDIS = True
except ImportError:
    HAS_REDIS = False
    aioredis = None

RELOAD_CHANNEL = "citylinc:policy:reload"
AUTHORITATIVE_GEN_KEY = "citylinc:policy:authoritative_generation"
CLUSTER_GEN_COUNTER_KEY = "citylinc:policy:generation_counter"
DISTRIBUTED_RELOAD_LOCK = "citylinc:policy:reload_lock"

# Atomic Compare-And-Set (CAS) Lua script for stale rollback race prevention (Round 19 Hardened)
LUA_ATOMIC_ROLLBACK_CAS = """
local key = KEYS[1]
local alloc_gen = tonumber(ARGV[1])
local prev_gen = tonumber(ARGV[2])
local rollback_payload = ARGV[3]

local current_raw = redis.call('GET', key)
if not current_raw then
    -- Round 19 (P0/P1 Task 3): Do NOT treat missing authoritative key as automatic rollback success!
    -- Return conflict_missing_key to fail closed and retain degraded state.
    return cjson.encode({status = 'conflict_missing_key'})
end

local ok, current_data = pcall(cjson.decode, current_raw)
local curr_gen = nil
if ok and type(current_data) == 'table' then
    curr_gen = tonumber(current_data['generation_id'])
end

if not curr_gen then
    return cjson.encode({status = 'conflict_corrupt', raw = tostring(current_raw)})
end

if curr_gen == alloc_gen then
    redis.call('SET', key, rollback_payload)
    return cjson.encode({status = 'rolled_back', current_gen = curr_gen, target_gen = prev_gen})
elseif curr_gen == prev_gen then
    return cjson.encode({status = 'idempotent', current_gen = curr_gen})
elseif curr_gen > alloc_gen then
    return cjson.encode({status = 'superseded', current_gen = curr_gen})
else
    return cjson.encode({status = 'conflict_drift', current_gen = curr_gen})
end
"""


class PolicyBroadcastService:
    """Manages multi-worker reload synchronization across clustered Uvicorn processes."""

    def __init__(self, worker_id: Optional[str] = None, policy_engine: Optional[Any] = None):
        # Unique worker identity: avoids container PID collisions
        self.worker_id: str = worker_id or f"worker_{os.getpid()}_{uuid.uuid4().hex[:8]}"
        self.engine = policy_engine or hybrid_policy_engine
        self.redis_client = None
        self.subscriber_task: Optional[asyncio.Task] = None
        self._is_running = False
        
        # Readiness events: separate subscription from authoritative generation readiness
        self._subscription_ready_event = asyncio.Event()
        self._generation_ready_event = asyncio.Event()
        self._ready_event = self._generation_ready_event  # Backward-compatibility alias

        # Health, degradation & rollback recovery tracking
        self.is_degraded: bool = False
        self.last_error: Optional[str] = None
        self.cluster_consistency_degraded: bool = False
        self.unresolved_reconciliation: Optional[Dict[str, Any]] = None

        self.connection_state: str = "standalone"  # "connected", "reconnecting", "connecting", "standalone"
        self.reconnect_count: int = 0
        self.last_event_at: Optional[datetime] = None
        self._local_listeners: List[Callable[[Dict[str, Any]], None]] = []

    @property
    def is_configured(self) -> bool:
        """Returns True if Redis is configured (explicit client provided or URL configured)."""
        return bool(self.redis_client is not None or (HAS_REDIS and bool(settings.REDIS_URL)))

    async def wait_until_ready(self, timeout: float = 5.0) -> bool:
        """
        Waits until clustered worker achieves full operational readiness:
        1. Redis Pub/Sub subscription confirmed.
        2. Authoritative cluster generation reconciled and verified against local engine.
        Returns True if fully ready, False on timeout or unrecovered degradation.
        """
        if not self.is_configured:
            return True
        try:
            await asyncio.wait_for(self._generation_ready_event.wait(), timeout=timeout)
            return not self.is_degraded and not self.cluster_consistency_degraded
        except asyncio.TimeoutError:
            logger.warning(f"[PolicyBroadcast] Worker {self.worker_id} readiness wait timed out ({timeout}s).")
            return False

    async def wait_until_subscribed(self, timeout: float = 5.0) -> bool:
        """Waits until Redis Pub/Sub subscription is confirmed."""
        if not self.is_configured:
            return True
        try:
            await asyncio.wait_for(self._subscription_ready_event.wait(), timeout=timeout)
            return True
        except asyncio.TimeoutError:
            logger.warning(f"[PolicyBroadcast] Worker {self.worker_id} subscription wait timed out ({timeout}s).")
            return False

    async def start(self):
        """Starts the Redis Pub/Sub background listener with automatic reconnect."""
        if not self.is_configured:
            self.connection_state = "standalone"
            self._subscription_ready_event.set()
            self._generation_ready_event.set()
            self._ready_event.set()
            logger.info(
                f"[PolicyBroadcast] Worker {self.worker_id} operating in standalone mode "
                f"(Redis not configured or dependency absent). Local atomic swaps active."
            )
            return

        self._is_running = True
        self.connection_state = "connecting"
        self._subscription_ready_event.clear()
        self._generation_ready_event.clear()
        self._ready_event.clear()
        self.subscriber_task = asyncio.create_task(self._listen_loop())
        logger.info(f"[PolicyBroadcast] Worker {self.worker_id} launched subscriber task for channel '{RELOAD_CHANNEL}'.")

    async def _reconcile_authoritative_generation(self, max_retries: int = 3) -> bool:
        """
        Queries Redis for authoritative generation key and enforces exact cluster consistency.
        Requirements (Round 17):
        1. Automatic Rollback Recovery: If unresolved rollback is pending, automatically executes
           reconcile_unresolved_rollback() with bounded retry before evaluating cluster generation.
        2. Exact Generation Invariant:
           - cluster_gen == current_gen: Fully synchronized. Marks ready.
           - cluster_gen > current_gen: Stale worker. Forward reconciles via reload_policies.
           - cluster_gen < current_gen: Local worker drifted ahead of cluster store.
             MUST NOT report ready. Marks worker DEGRADED, records drift error, withholds readiness.
        """
        if not self.redis_client:
            self._generation_ready_event.clear()
            self._ready_event.clear()
            return False

        # 1. Automatic Rollback Recovery: Wire recovery directly into reconnect lifecycle
        if self.unresolved_reconciliation and not self.unresolved_reconciliation.get("resolved"):
            recovered = await self.reconcile_unresolved_rollback(max_retries=max_retries)
            if not recovered:
                self.is_degraded = True
                self.last_error = f"Automatic rollback recovery failed: {self.unresolved_reconciliation.get('rollback_error')}"
                self._generation_ready_event.clear()
                self._ready_event.clear()
                return False

        try:
            raw_data = await self.redis_client.get(AUTHORITATIVE_GEN_KEY)
            if not raw_data:
                # Fresh cluster without authoritative key yet: local initial snapshot is authoritative
                self._generation_ready_event.set()
                self._ready_event.set()
                self.is_degraded = False
                return True

            data = json.loads(raw_data)
            cluster_gen = data.get("generation_id", 0)
            current_snap = getattr(self.engine, "current_snapshot", None)
            current_gen = getattr(current_snap, "generation_id", 0) if current_snap else 0

            # EXACT EQUALITY INVARIANT
            if cluster_gen == current_gen:
                self._generation_ready_event.set()
                self._ready_event.set()
                self.is_degraded = False
                self.last_error = None
                return True

            if cluster_gen > current_gen:
                logger.info(
                    f"[PolicyBroadcast] Worker {self.worker_id} detected stale generation "
                    f"(local={current_gen}, cluster={cluster_gen}). Reconciling directly to cluster generation {cluster_gen}..."
                )
                reload_success = False
                last_err = None
                for attempt in range(max_retries):
                    try:
                        reload_res = self.engine.reload_policies(target_generation=cluster_gen)
                        if getattr(reload_res, "success", True) and self.engine.current_generation_id == cluster_gen:
                            reload_success = True
                            break
                        else:
                            last_err = getattr(reload_res, "error", None) or f"Snapshot failed to advance to {cluster_gen} (cur={self.engine.current_generation_id})"
                    except Exception as ex:
                        last_err = str(ex)

                    if attempt < max_retries - 1:
                        await asyncio.sleep(0.05 * (2 ** attempt))

                if reload_success:
                    self.last_event_at = datetime.now(IST)
                    self._generation_ready_event.set()
                    self._ready_event.set()
                    self.is_degraded = False
                    self.last_error = None
                    logger.info(f"[PolicyBroadcast] Worker {self.worker_id} successfully reconciled to cluster generation {cluster_gen}.")
                    return True
                else:
                    self.is_degraded = True
                    self.last_error = f"Authoritative reconciliation failed: {last_err}"
                    self._generation_ready_event.clear()
                    self._ready_event.clear()
                    logger.error(f"[PolicyBroadcast] Worker {self.worker_id} generation reconciliation failed: {last_err}")
                    return False
            else:
                # cluster_gen < current_gen: Local worker has drifted ahead of cluster authoritative store!
                # STRICT INVARIANT (Round 17): Must NOT report generation-ready. Withhold readiness and mark degraded!
                self.is_degraded = True
                self.last_error = (
                    f"Cluster generation drift detected: local worker generation ({current_gen}) is ahead of "
                    f"authoritative Redis generation ({cluster_gen}). Withholding readiness to prevent split-brain."
                )
                self._generation_ready_event.clear()
                self._ready_event.clear()
                logger.error(f"[PolicyBroadcast] Worker {self.worker_id}: {self.last_error}")
                return False
        except Exception as e:
            self.is_degraded = True
            self.last_error = f"Reconciliation exception: {e}"
            self._generation_ready_event.clear()
            self._ready_event.clear()
            logger.warning(f"[PolicyBroadcast] Worker {self.worker_id} generation reconciliation exception: {e}")
            return False

    async def _listen_loop(self):
        """
        Continuously listens for reload messages broadcast across workers.
        Enforces automatic exponential backoff reconnection if Redis disconnects.
        """
        retry_delay = 1.0
        max_delay = 30.0

        while self._is_running:
            try:
                self.connection_state = "connecting"
                if self.redis_client is None:
                    self.redis_client = aioredis.from_url(settings.REDIS_URL, decode_responses=True)

                pubsub = self.redis_client.pubsub()
                await pubsub.subscribe(RELOAD_CHANNEL)
                self.connection_state = "connected"
                self._subscription_ready_event.set()
                retry_delay = 1.0  # Reset delay on successful connection
                logger.info(f"[PolicyBroadcast] Worker {self.worker_id} successfully subscribed to '{RELOAD_CHANNEL}'.")

                # Authoritative reconciliation MUST succeed before marking worker generation ready
                reconciled = await self._reconcile_authoritative_generation()
                if not reconciled:
                    logger.warning(
                        f"[PolicyBroadcast] Worker {self.worker_id} initial authoritative reconciliation incomplete or failed. "
                        f"Worker marked degraded."
                    )

                while self._is_running:
                    message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                    if message and message.get("type") == "message":
                        payload_raw = message.get("data", "{}")
                        try:
                            payload = json.loads(payload_raw)
                        except Exception:
                            payload = {"raw": payload_raw}

                        origin_worker_id = payload.get("origin_worker_id")
                        origin_pid = payload.get("origin_pid")
                        target_gen = payload.get("generation_id")

                        # Avoid duplicate redundant reload on origin worker
                        if origin_worker_id != self.worker_id:
                            curr_gen = self.engine.current_generation_id
                            if target_gen is not None and target_gen <= curr_gen:
                                logger.info(
                                    f"[PolicyBroadcast] Worker {self.worker_id} skipping redundant/stale reload signal "
                                    f"(target_gen={target_gen} <= curr_gen={curr_gen}). Idempotent skip."
                                )
                            else:
                                logger.info(
                                    f"[PolicyBroadcast] Worker {self.worker_id} received cluster reload signal "
                                    f"(origin_worker_id={origin_worker_id}, pid={origin_pid}, target_generation={target_gen}, "
                                    f"requested_by={payload.get('requested_by', 'admin')}). Executing atomic reload..."
                                )
                                reload_success = False
                                last_err = None
                                max_retries = 3
                                for attempt in range(max_retries):
                                    try:
                                        reload_res = self.engine.reload_policies(target_generation=target_gen)
                                        if getattr(reload_res, "success", True) and self.engine.current_generation_id == target_gen:
                                            reload_success = True
                                            break
                                        else:
                                            last_err = getattr(reload_res, "error", None) or f"Target generation mismatch (target={target_gen}, current={self.engine.current_generation_id})"
                                    except Exception as ex:
                                        last_err = str(ex)

                                    if attempt < max_retries - 1:
                                        await asyncio.sleep(0.05 * (2 ** attempt))

                                if reload_success:
                                    self.last_event_at = datetime.now(IST)
                                    self.is_degraded = False
                                    self.last_error = None
                                else:
                                    self.is_degraded = True
                                    self.last_error = f"Subscriber reload failed: {last_err}"
                                    logger.error(
                                        f"[PolicyBroadcast] Worker {self.worker_id} failed to reload target generation {target_gen}: {last_err}. Worker marked degraded."
                                    )

                        for listener in self._local_listeners:
                            try:
                                listener(payload)
                            except Exception as e:
                                logger.error(f"[PolicyBroadcast] Listener error: {e}")
                    await asyncio.sleep(0.01)
            except asyncio.CancelledError:
                break
            except Exception as e:
                self._subscription_ready_event.clear()
                self._generation_ready_event.clear()
                self._ready_event.clear()
                self.connection_state = "reconnecting"
                self.reconnect_count += 1
                logger.warning(
                    f"[PolicyBroadcast] Worker {self.worker_id} subscriber disconnected: {e}. "
                    f"Reconnecting in {retry_delay:.1f}s (reconnect #{self.reconnect_count})..."
                )
                if self.redis_client:
                    try:
                        await self.redis_client.close()
                    except Exception:
                        pass
                    self.redis_client = None

                await asyncio.sleep(retry_delay)
                retry_delay = min(retry_delay * 2, max_delay)

    @asynccontextmanager
    async def _acquire_cluster_lock(self):
        """
        Acquires a distributed cluster-wide Redis lock.
        FAIL-CLOSED (Round 19 P0/P1 Task 2):
        - When Redis is configured, redis_client.lock() MUST exist and be callable.
        - If lock method is missing or not callable, raises RuntimeError immediately.
          Never silently proceeds without a lock in clustered mode!
        - If lock acquisition fails or times out, raises RuntimeError immediately.
        - Yields only when the distributed lock is actively held.
        - In standalone mode (when Redis is NOT configured), yields directly.
        """
        if not self.is_configured:
            yield
            return

        if not self.redis_client or not hasattr(self.redis_client, "lock") or not callable(getattr(self.redis_client, "lock")):
            logger.error(f"[PolicyBroadcast] Worker {self.worker_id}: Redis client lacks required 'lock' method in clustered mode.")
            raise RuntimeError("Configured Redis client does not support distributed locking (missing lock method). Clustered reload rejected.")

        lock = self.redis_client.lock(DISTRIBUTED_RELOAD_LOCK, timeout=10.0, blocking_timeout=5.0)
        if asyncio.iscoroutine(lock):
            lock = await lock
        acquired = False
        try:
            acquired = await lock.acquire()
        except Exception as lock_err:
            logger.error(f"[PolicyBroadcast] Worker {self.worker_id} lock acquisition error: {lock_err}")
            raise RuntimeError(f"Distributed reload lock acquisition error: {lock_err}") from lock_err

        if not acquired:
            logger.error(f"[PolicyBroadcast] Worker {self.worker_id} lock acquisition timed out (concurrent reload active).")
            raise RuntimeError("Distributed reload lock timed out; reload rejected to prevent race conditions.")

        try:
            yield
        finally:
            if acquired:
                try:
                    await lock.release()
                except Exception as rel_err:
                    logger.warning(f"[PolicyBroadcast] Worker {self.worker_id} lock release warning: {rel_err}")

    async def publish_reload(self, requested_by: str = "admin", client_ip: str = "internal") -> Dict[str, Any]:
        """
        Publishes a policy reload event to all workers via Redis Pub/Sub.
        In clustered mode, acquires distributed lock and atomically allocates cluster generation via Redis INCR.
        FAIL-CLOSED:
        - Missing lock() or lock failure aborts reload.
        - Missing incr() or INCR failure aborts reload without local fallback.
        - Authoritative write failure rolls back local snapshot to prevent silent drift.
        Returns detailed, distinct local vs cluster status.
        """
        broadcast_sent = False
        broadcast_error = None
        subscribers_reached = 0

        if self.is_configured:
            try:
                if self.redis_client is None:
                    self.redis_client = aioredis.from_url(settings.REDIS_URL, decode_responses=True)

                async with self._acquire_cluster_lock():
                    # 1. Atomic cluster generation allocation via Redis INCR
                    curr_local_gen = getattr(self.engine, "current_generation_id", 0)
                    if not hasattr(self.redis_client, "incr") or not callable(getattr(self.redis_client, "incr")):
                        broadcast_error = "Configured Redis client does not support atomic increment (missing incr method). Reload aborted."
                        logger.error(f"[PolicyBroadcast] Worker {self.worker_id}: {broadcast_error}")
                        return {
                            "status": "failed",
                            "local_reload_status": "aborted",
                            "cluster_broadcast_status": "failed",
                            "subscribers_reached": 0,
                            "generation_id": curr_local_gen,
                            "policy_count": len(self.engine.policies),
                            "loaded_at": self.engine.current_snapshot.loaded_at.isoformat() if self.engine.current_snapshot else datetime.now(IST).isoformat(),
                            "worker_id": self.worker_id,
                            "worker_pid": os.getpid(),
                            "broadcast_sent": False,
                            "broadcast_error": broadcast_error,
                            "cluster_consistency_degraded": self.cluster_consistency_degraded,
                            "unresolved_reconciliation": self.unresolved_reconciliation,
                            "mode": "redis_cluster_incr_missing"
                        }

                    try:
                        await self.redis_client.set(CLUSTER_GEN_COUNTER_KEY, curr_local_gen, nx=True)
                        allocated_gen = await self.redis_client.incr(CLUSTER_GEN_COUNTER_KEY)
                    except Exception as incr_err:
                        broadcast_error = f"Atomic cluster generation allocation failed: {incr_err}"
                        logger.error(f"[PolicyBroadcast] Worker {self.worker_id}: {broadcast_error}")
                        return {
                            "status": "failed",
                            "local_reload_status": "aborted",
                            "cluster_broadcast_status": "failed",
                            "subscribers_reached": 0,
                            "generation_id": curr_local_gen,
                            "policy_count": len(self.engine.policies),
                            "loaded_at": self.engine.current_snapshot.loaded_at.isoformat() if self.engine.current_snapshot else datetime.now(IST).isoformat(),
                            "worker_id": self.worker_id,
                            "worker_pid": os.getpid(),
                            "broadcast_sent": False,
                            "broadcast_error": broadcast_error,
                            "cluster_consistency_degraded": self.cluster_consistency_degraded,
                            "unresolved_reconciliation": self.unresolved_reconciliation,
                            "mode": "redis_cluster_incr_failed"
                        }

                    # 2. Update authoritative generation key in Redis BEFORE local engine swap.
                    # This guarantees that if writing to Redis fails, the local engine remains 100% untouched
                    # preventing silent drift where one worker is ahead of the cluster.
                    try:
                        await self.redis_client.set(
                            AUTHORITATIVE_GEN_KEY,
                            json.dumps({
                                "generation_id": allocated_gen,
                                "origin_worker_id": self.worker_id,
                                "timestamp": datetime.now(IST).isoformat()
                            })
                        )
                    except Exception as key_err:
                        broadcast_error = f"Authoritative cluster generation write failed: {key_err}"
                        logger.error(
                            f"[PolicyBroadcast] Worker {self.worker_id}: {broadcast_error}. "
                            f"Aborting reload before local engine swap to prevent silent drift."
                        )
                        return {
                            "status": "failed",
                            "local_reload_status": "aborted",
                            "cluster_broadcast_status": "failed",
                            "subscribers_reached": 0,
                            "generation_id": curr_local_gen,
                            "policy_count": len(self.engine.policies),
                            "loaded_at": self.engine.current_snapshot.loaded_at.isoformat() if self.engine.current_snapshot else datetime.now(IST).isoformat(),
                            "worker_id": self.worker_id,
                            "worker_pid": os.getpid(),
                            "broadcast_sent": False,
                            "broadcast_error": broadcast_error,
                            "cluster_consistency_degraded": self.cluster_consistency_degraded,
                            "unresolved_reconciliation": self.unresolved_reconciliation,
                            "mode": "redis_cluster_auth_write_failed"
                        }

                    # 3. Authoritative key is committed in Redis; execute local reload targeting allocated_gen
                    reload_res = self.engine.reload_policies(target_generation=allocated_gen)
                    snap = self.engine.current_snapshot

                    # P1-1 VERIFICATION: Check whether reload actually succeeded and requested generation is active!
                    if self.engine.current_generation_id != allocated_gen or not getattr(reload_res, "success", True):
                        err_reason = getattr(reload_res, "error", None) or getattr(self.engine, "last_reload_error", "Unknown engine reload failure")
                        logger.error(
                            f"[PolicyBroadcast] Worker {self.worker_id}: Local engine reload failed ({err_reason}). "
                            f"Current gen={self.engine.current_generation_id} != target={allocated_gen}. "
                            f"Aborting broadcast and reconciling Redis authoritative key back to {curr_local_gen}."
                        )
                        # Reconcile authoritative key in Redis back to previous cluster generation with bounded retries
                        rollback_success = False
                        rollback_err = None
                        for attempt in range(3):
                            try:
                                await self.redis_client.set(
                                    AUTHORITATIVE_GEN_KEY,
                                    json.dumps({
                                        "generation_id": curr_local_gen,
                                        "origin_worker_id": self.worker_id,
                                        "reverted_due_to": "local_engine_reload_failure",
                                        "error": str(err_reason),
                                        "timestamp": datetime.now(IST).isoformat()
                                    })
                                )
                                rollback_success = True
                                break
                            except Exception as rev_err:
                                rollback_err = rev_err
                                if attempt < 2:
                                    await asyncio.sleep(0.05 * (2 ** attempt))

                        if not rollback_success:
                            self.cluster_consistency_degraded = True
                            self.unresolved_reconciliation = {
                                "previous_generation": curr_local_gen,
                                "allocated_generation": allocated_gen,
                                "rollback_error": str(rollback_err),
                                "failed_at": datetime.now(IST).isoformat(),
                                "resolved": False
                            }
                            logger.critical(
                                f"[PolicyBroadcast] Worker {self.worker_id} CRITICAL: Authoritative key rollback failed: {rollback_err}. "
                                f"Cluster consistency marked DEGRADED."
                            )
                        else:
                            self.cluster_consistency_degraded = False
                            self.unresolved_reconciliation = None

                        return {
                            "status": "failed",
                            "local_reload_status": "failed",
                            "cluster_broadcast_status": "aborted",
                            "subscribers_reached": 0,
                            "generation_id": self.engine.current_generation_id,
                            "policy_count": len(self.engine.policies),
                            "loaded_at": snap.loaded_at.isoformat() if snap else datetime.now(IST).isoformat(),
                            "worker_id": self.worker_id,
                            "worker_pid": os.getpid(),
                            "broadcast_sent": False,
                            "broadcast_error": f"Local policy engine reload failed: {err_reason}. Broadcast aborted and authoritative store reconciliation {'succeeded' if rollback_success else 'failed (cluster degraded)'}.",
                            "cluster_consistency_degraded": self.cluster_consistency_degraded,
                            "unresolved_reconciliation": self.unresolved_reconciliation,
                            "mode": "redis_cluster_local_reload_failed"
                        }

                    count = int(reload_res)
                    broadcast_payload = {
                        "action": "reload",
                        "generation_id": allocated_gen,
                        "policy_count": count,
                        "origin_worker_id": self.worker_id,
                        "origin_pid": os.getpid(),
                        "requested_by": requested_by,
                        "client_ip": client_ip,
                        "timestamp": datetime.now(IST).isoformat()
                    }

                    # 4. Broadcast to cluster channel
                    try:
                        pub_res = await self.redis_client.publish(RELOAD_CHANNEL, json.dumps(broadcast_payload))
                        subscribers_reached = int(pub_res) if isinstance(pub_res, (int, str)) and str(pub_res).isdigit() else 0
                        broadcast_sent = True
                        self.last_event_at = datetime.now(IST)
                        logger.info(
                            f"[PolicyBroadcast] Worker {self.worker_id} published reload event to '{RELOAD_CHANNEL}' "
                            f"(generation={allocated_gen}, subscribers_reached={subscribers_reached})."
                        )
                    except Exception as pub_err:
                        broadcast_error = f"Redis cluster unreachable: {pub_err}"
                        logger.error(f"[PolicyBroadcast] Worker {self.worker_id}: {broadcast_error}")
            except RuntimeError as lock_err:
                broadcast_error = str(lock_err)
                logger.error(f"[PolicyBroadcast] Clustered reload rejected: {broadcast_error}")
                curr_local_gen = getattr(self.engine, "current_generation_id", 0)
                return {
                    "status": "failed",
                    "local_reload_status": "rejected",
                    "cluster_broadcast_status": "failed",
                    "subscribers_reached": 0,
                    "generation_id": curr_local_gen,
                    "policy_count": len(self.engine.policies),
                    "loaded_at": self.engine.current_snapshot.loaded_at.isoformat() if self.engine.current_snapshot else datetime.now(IST).isoformat(),
                    "worker_id": self.worker_id,
                    "worker_pid": os.getpid(),
                    "broadcast_sent": False,
                    "broadcast_error": broadcast_error,
                    "mode": "redis_cluster_lock_rejected"
                }
            except Exception as e:
                broadcast_error = str(e)
                logger.error(f"[PolicyBroadcast] Clustered reload aborted: {e}")
                curr_local_gen = getattr(self.engine, "current_generation_id", 0)
                return {
                    "status": "failed",
                    "local_reload_status": "aborted",
                    "cluster_broadcast_status": "failed",
                    "subscribers_reached": 0,
                    "generation_id": curr_local_gen,
                    "policy_count": len(self.engine.policies),
                    "loaded_at": self.engine.current_snapshot.loaded_at.isoformat() if self.engine.current_snapshot else datetime.now(IST).isoformat(),
                    "worker_id": self.worker_id,
                    "worker_pid": os.getpid(),
                    "broadcast_sent": False,
                    "broadcast_error": broadcast_error,
                    "mode": "redis_cluster_aborted"
                }
        else:
            # Standalone single-worker fallback (ONLY when explicitly not configured for Redis)
            reload_res = self.engine.reload_policies()
            snap = self.engine.current_snapshot
            if not getattr(reload_res, "success", True):
                err_reason = getattr(reload_res, "error", None) or getattr(self.engine, "last_reload_error", "Unknown engine reload failure")
                logger.error(f"[PolicyBroadcast] Standalone reload failed: {err_reason}")
                return {
                    "status": "failed",
                    "local_reload_status": "failed",
                    "cluster_broadcast_status": "standalone",
                    "subscribers_reached": 0,
                    "generation_id": snap.generation_id,
                    "policy_count": len(snap.policies),
                    "loaded_at": snap.loaded_at.isoformat(),
                    "worker_id": self.worker_id,
                    "worker_pid": os.getpid(),
                    "broadcast_sent": False,
                    "broadcast_error": f"Local policy engine reload failed: {err_reason}",
                    "mode": "standalone_worker_failed"
                }

            count = int(reload_res)
            broadcast_payload = {
                "action": "reload",
                "generation_id": snap.generation_id,
                "policy_count": count,
                "origin_worker_id": self.worker_id,
                "origin_pid": os.getpid(),
                "requested_by": requested_by,
                "client_ip": client_ip,
                "timestamp": datetime.now(IST).isoformat()
            }

        # 3. Notify any in-process listeners
        for listener in self._local_listeners:
            try:
                listener(broadcast_payload)
            except Exception as e:
                logger.error(f"[PolicyBroadcast] Local listener error: {e}")

        # 4. Formulate explicit status: local success vs cluster broadcast
        if not self.is_configured:
            overall_status = "reloaded"
            cluster_status = "standalone"
            mode = "standalone_worker"
        elif broadcast_sent:
            if subscribers_reached == 0:
                overall_status = "partial_success"
                cluster_status = "no_subscribers"
                mode = "redis_cluster_no_subscribers"
            else:
                overall_status = "reloaded"
                cluster_status = "published"
                mode = "redis_cluster"
        else:
            overall_status = "partial_success"
            cluster_status = "failed"
            mode = "redis_cluster_degraded"

        return {
            "status": overall_status,
            "local_reload_status": "success",
            "cluster_broadcast_status": cluster_status,
            "subscribers_reached": subscribers_reached,
            "generation_id": snap.generation_id,
            "policy_count": count,
            "loaded_at": snap.loaded_at.isoformat(),
            "worker_id": self.worker_id,
            "worker_pid": os.getpid(),
            "broadcast_sent": broadcast_sent,
            "broadcast_error": broadcast_error,
            "mode": mode
        }

    async def reconcile_unresolved_rollback(self, max_retries: int = 3) -> bool:
        """
        Attempts to recover cluster consistency by re-executing pending authoritative key rollback.
        Hardened for Round 18 (P1-A Atomic Rollback Recovery & Distributed Invariants):
        - Acquires distributed reload lock (_acquire_cluster_lock()) during rollback recovery.
        - Uses Redis Lua script or atomic compare-and-set (CAS) operation:
          * Checks current generation in AUTHORITATIVE_GEN_KEY.
          * Rolls back only if current generation == allocated_generation (the failed attempt).
          * If current generation == previous_generation: treats as idempotently already completed (returns True).
          * If current generation > allocated_generation: a newer successful generation was committed by another reload!
            NEVER overwrites it. Marks unresolved_reconciliation as superseded/resolved without overwriting newer generation.
          * Records reconciliation conflicts if current generation is an unexpected drift.
        - Maintains cluster_consistency_degraded = True until exact consistency is proven restored.
        - Verifies final state using Redis read-back.
        - Returns True if reconciled, idempotent, superseded, or none pending; False otherwise.
        """
        if not self.unresolved_reconciliation or self.unresolved_reconciliation.get("resolved"):
            self.cluster_consistency_degraded = False
            return True
        if not self.redis_client:
            return False

        prev_gen = self.unresolved_reconciliation["previous_generation"]
        allocated_gen = self.unresolved_reconciliation.get("allocated_generation", prev_gen + 1)
        last_err = None

        for attempt in range(max_retries):
            try:
                # Round 19 (P0/P1 Task 2): Enforce mandatory distributed lock in clustered mode
                async with self._acquire_cluster_lock():
                    payload = json.dumps({
                        "generation_id": prev_gen,
                        "origin_worker_id": self.worker_id,
                        "reverted_due_to": "authoritative_rollback_recovery",
                        "timestamp": datetime.now(IST).isoformat()
                    })

                    cas_status = None
                    curr_gen = None
                    cas_executed = False

                    # 1. Prefer Redis Lua CAS as the authoritative atomic implementation
                    last_infra_err = None
                    if hasattr(self.redis_client, "eval") and callable(getattr(self.redis_client, "eval")):
                        try:
                            eval_res = await self.redis_client.eval(
                                LUA_ATOMIC_ROLLBACK_CAS,
                                1,
                                AUTHORITATIVE_GEN_KEY,
                                str(allocated_gen),
                                str(prev_gen),
                                payload
                            )
                            if eval_res and isinstance(eval_res, (str, bytes, dict)):
                                if isinstance(eval_res, (bytes, bytearray)):
                                    eval_res = eval_res.decode("utf-8")
                                cas_data = json.loads(eval_res) if isinstance(eval_res, str) else eval_res
                                cas_status = cas_data.get("status")
                                curr_gen = cas_data.get("current_gen")
                                cas_executed = True
                        except Exception as lua_err:
                            logger.warning(
                                f"[PolicyBroadcast] Worker {self.worker_id} Lua CAS execution exception: {lua_err}; "
                                f"attempting atomic WATCH/MULTI/EXEC fallback."
                            )
                            cas_executed = False
                            # Distinguish Redis network/connectivity failure from Lua script inability
                            exc_name = type(lua_err).__name__.lower()
                            is_conn_err = isinstance(lua_err, (ConnectionError, ConnectionResetError, TimeoutError, OSError, asyncio.TimeoutError)) or any(
                                term in exc_name for term in ("connection", "timeout", "refused", "reset", "brokenpipe", "network")
                            )
                            if is_conn_err:
                                raise lua_err
                            last_infra_err = lua_err

                    # 2. Genuinely atomic alternative: Redis WATCH / MULTI / EXEC transaction with bounded retries
                    if not cas_executed:
                        if hasattr(self.redis_client, "pipeline") and callable(getattr(self.redis_client, "pipeline")):
                            try:
                                pipe = self.redis_client.pipeline(transaction=True)
                                watch_retries = 3
                                for w_attempt in range(watch_retries):
                                    try:
                                        await pipe.watch(AUTHORITATIVE_GEN_KEY)
                                        raw_val = await pipe.get(AUTHORITATIVE_GEN_KEY)
                                        if not raw_val:
                                            # Round 19 Task 3: Missing key is NOT automatic success!
                                            cas_status = "conflict_missing_key"
                                            await pipe.unwatch()
                                            cas_executed = True
                                            break

                                        parsed_data = json.loads(raw_val) if isinstance(raw_val, str) else raw_val
                                        obs_gen = None
                                        if isinstance(parsed_data, dict):
                                            try:
                                                obs_gen = int(parsed_data.get("generation_id", 0))
                                            except (ValueError, TypeError):
                                                obs_gen = None

                                        if obs_gen is None:
                                            cas_status = "conflict_corrupt"
                                            await pipe.unwatch()
                                            cas_executed = True
                                            break

                                        curr_gen = obs_gen
                                        if obs_gen == allocated_gen:
                                            pipe.multi()
                                            pipe.set(AUTHORITATIVE_GEN_KEY, payload)
                                            exec_res = await pipe.execute()
                                            if exec_res is not None:
                                                cas_status = "rolled_back"
                                                cas_executed = True
                                                break
                                            # Concurrent modification occurred (WatchError / None exec_res)
                                        elif obs_gen == prev_gen:
                                            cas_status = "idempotent"
                                            await pipe.unwatch()
                                            cas_executed = True
                                            break
                                        elif obs_gen > allocated_gen:
                                            cas_status = "superseded"
                                            await pipe.unwatch()
                                            cas_executed = True
                                            break
                                        else:
                                            cas_status = "conflict_drift"
                                            await pipe.unwatch()
                                            cas_executed = True
                                            break
                                    except Exception as watch_err:
                                        is_watch_err = "WatchError" in type(watch_err).__name__
                                        if is_watch_err and w_attempt < watch_retries - 1:
                                            await asyncio.sleep(0.02 * (2 ** w_attempt))
                                            continue
                                        raise watch_err
                                    finally:
                                        try:
                                            await pipe.reset()
                                        except Exception:
                                            pass
                            except Exception as pipe_err:
                                logger.error(
                                    f"[PolicyBroadcast] Worker {self.worker_id} atomic WATCH/MULTI/EXEC fallback failed: {pipe_err}."
                                )
                                cas_executed = False
                                exc_name = type(pipe_err).__name__.lower()
                                is_conn_err = isinstance(pipe_err, (ConnectionError, ConnectionResetError, TimeoutError, OSError, asyncio.TimeoutError)) or any(
                                    term in exc_name for term in ("connection", "timeout", "refused", "reset", "brokenpipe", "network")
                                )
                                if is_conn_err:
                                    raise pipe_err
                                last_infra_err = pipe_err

                    # 3. Round 19 P0/P1 Task 1: If NO safe atomic mechanism is available, FAIL CLOSED!
                    # Unconditional SET is strictly prohibited!
                    if not cas_executed:
                        if last_infra_err is not None:
                            raise last_infra_err
                        logger.error(
                            f"[PolicyBroadcast] Worker {self.worker_id}: No safe atomic compare-and-set mechanism available "
                            f"(Lua and WATCH both unavailable/failed). FAILING CLOSED to prevent data corruption."
                        )
                        raise RuntimeError(
                            "No safe atomic CAS mechanism available for rollback recovery. Unconditional SET strictly prohibited."
                        )

                    # 4. Evaluate CAS outcome & verify with Redis read-back
                    if cas_status == "rolled_back":
                        raw_check = await self.redis_client.get(AUTHORITATIVE_GEN_KEY)
                        if not raw_check:
                            raise RuntimeError("Verification read-back returned empty key after rollback set.")
                        check_data = json.loads(raw_check) if isinstance(raw_check, str) else raw_check
                        if check_data.get("generation_id") != prev_gen:
                            raise RuntimeError(
                                f"Verification mismatch: expected generation {prev_gen}, got {check_data.get('generation_id')}"
                            )
                        self.unresolved_reconciliation["resolved"] = True
                        self.unresolved_reconciliation["resolved_at"] = datetime.now(IST).isoformat()
                        self.unresolved_reconciliation["status"] = "rolled_back"
                        self.cluster_consistency_degraded = False
                        logger.info(
                            f"[PolicyBroadcast] Worker {self.worker_id} successfully verified & recovered authoritative rollback to gen {prev_gen}."
                        )
                        return True

                    elif cas_status == "idempotent":
                        raw_check = await self.redis_client.get(AUTHORITATIVE_GEN_KEY)
                        if raw_check:
                            check_data = json.loads(raw_check) if isinstance(raw_check, str) else raw_check
                            if check_data.get("generation_id") != prev_gen:
                                raise RuntimeError(
                                    f"Idempotent verification mismatch: expected generation {prev_gen}, got {check_data.get('generation_id')}"
                                )
                        self.unresolved_reconciliation["resolved"] = True
                        self.unresolved_reconciliation["resolved_at"] = datetime.now(IST).isoformat()
                        self.unresolved_reconciliation["status"] = "idempotent"
                        self.cluster_consistency_degraded = False
                        logger.info(
                            f"[PolicyBroadcast] Worker {self.worker_id} rollback recovery idempotently complete (already at gen {prev_gen})."
                        )
                        return True

                    elif cas_status == "superseded":
                        raw_check = await self.redis_client.get(AUTHORITATIVE_GEN_KEY)
                        confirmed_gen = curr_gen
                        if raw_check:
                            try:
                                check_data = json.loads(raw_check) if isinstance(raw_check, str) else raw_check
                                confirmed_gen = int(check_data.get("generation_id", curr_gen))
                            except Exception:
                                pass
                        self.unresolved_reconciliation["resolved"] = True
                        self.unresolved_reconciliation["superseded"] = True
                        self.unresolved_reconciliation["superseded_by_generation"] = confirmed_gen
                        self.unresolved_reconciliation["resolved_at"] = datetime.now(IST).isoformat()
                        self.unresolved_reconciliation["status"] = "superseded"
                        self.cluster_consistency_degraded = False
                        logger.info(
                            f"[PolicyBroadcast] Worker {self.worker_id} rollback recovery superseded: "
                            f"cluster generation is {confirmed_gen} (> {allocated_gen}). Retaining newer generation without overwrite."
                        )
                        return True

                    elif cas_status == "conflict_missing_key":
                        conflict_msg = (
                            f"Authoritative generation key '{AUTHORITATIVE_GEN_KEY}' is missing in Redis during rollback recovery. "
                            f"State loss or uninitialized cluster detected. Retaining degraded state to prevent resurrection of stale generation."
                        )
                        self.unresolved_reconciliation["conflict"] = conflict_msg
                        self.unresolved_reconciliation["status"] = "conflict_missing_key"
                        self.unresolved_reconciliation["rollback_error"] = conflict_msg
                        self.cluster_consistency_degraded = True
                        logger.error(f"[PolicyBroadcast] Worker {self.worker_id}: {conflict_msg}")
                        return False

                    elif cas_status == "conflict_corrupt":
                        conflict_msg = (
                            f"Authoritative generation key '{AUTHORITATIVE_GEN_KEY}' contains corrupt or non-JSON payload during rollback recovery. "
                            f"Retaining degraded state to prevent data corruption."
                        )
                        self.unresolved_reconciliation["conflict"] = conflict_msg
                        self.unresolved_reconciliation["status"] = "conflict_corrupt"
                        self.unresolved_reconciliation["rollback_error"] = conflict_msg
                        self.cluster_consistency_degraded = True
                        logger.error(f"[PolicyBroadcast] Worker {self.worker_id}: {conflict_msg}")
                        return False

                    else:
                        conflict_msg = (
                            f"Reconciliation conflict: unexpected cluster generation drift (current={curr_gen}, "
                            f"allocated={allocated_gen}, previous={prev_gen})"
                        )
                        self.unresolved_reconciliation["conflict"] = conflict_msg
                        self.unresolved_reconciliation["status"] = cas_status or "conflict"
                        self.unresolved_reconciliation["rollback_error"] = conflict_msg
                        self.cluster_consistency_degraded = True
                        logger.error(f"[PolicyBroadcast] Worker {self.worker_id}: {conflict_msg}")
                        return False

            except Exception as e:
                last_err = e
                logger.warning(f"[PolicyBroadcast] Retry authoritative rollback attempt {attempt+1}/{max_retries} failed: {e}")
                if attempt < max_retries - 1:
                    await asyncio.sleep(0.05 * (2 ** attempt))

        logger.error(f"[PolicyBroadcast] All {max_retries} authoritative rollback recovery attempts failed: {last_err}")
        self.unresolved_reconciliation["rollback_error"] = str(last_err)
        self.cluster_consistency_degraded = True
        return False

    def get_health_status(self) -> Dict[str, Any]:
        """Returns diagnostic health metrics of the broadcast subscriber."""
        is_ready = (self._generation_ready_event.is_set() and not self.is_degraded and not self.cluster_consistency_degraded) if self.is_configured else True
        return {
            "worker_id": self.worker_id,
            "worker_pid": os.getpid(),
            "is_configured": self.is_configured,
            "is_ready": is_ready,
            "is_healthy": is_ready and not self.is_degraded and not self.cluster_consistency_degraded,
            "is_subscription_ready": self._subscription_ready_event.is_set() if self.is_configured else True,
            "is_generation_ready": self._generation_ready_event.is_set() if self.is_configured else True,
            "is_degraded": self.is_degraded,
            "cluster_consistency_degraded": self.cluster_consistency_degraded,
            "unresolved_reconciliation": self.unresolved_reconciliation,
            "connection_state": self.connection_state if self.is_configured else "standalone",
            "reconnect_count": self.reconnect_count,
            "last_error": self.last_error,
            "last_event_at": self.last_event_at.isoformat() if self.last_event_at else None
        }

    async def stop(self):
        """Stops the subscriber and closes Redis connection."""
        self._is_running = False
        self._subscription_ready_event.clear()
        self._generation_ready_event.clear()
        self._ready_event.clear()
        if self.subscriber_task:
            self.subscriber_task.cancel()
            try:
                await self.subscriber_task
            except asyncio.CancelledError:
                pass
            self.subscriber_task = None
        if self.redis_client:
            try:
                await self.redis_client.close()
            except Exception:
                pass
            self.redis_client = None
        self.connection_state = "standalone"


policy_broadcast_service = PolicyBroadcastService()
