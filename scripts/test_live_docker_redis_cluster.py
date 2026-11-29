#!/usr/bin/env python3
"""
CityLinc Staging Live Cluster Verification Script.
Runs automated diagnostics against Docker Compose Staging environment (Redis 7 + Uvicorn Workers).
Validates:
1. TCP Socket Ping to Redis 7 container.
2. Atomic cluster generation allocation via Redis INCR (isolated diagnostic key).
3. Authoritative Generation KV persistence (isolated diagnostic key).
4. Pub/Sub Channel reach & active subscriber count via non-intrusive PUBSUB NUMSUB.
5. Strict 4-Worker Uvicorn Pool Live Convergence Verification via authenticated API.

Requirements (Round 18 Hardening & Certification):
- P1-E: Fail-closed admin credential security.
  - No hardcoded secret fallback keys in script.
  - Requires explicit POLICY_ADMIN_API_KEY from environment or --admin-key CLI argument.
  - In certification mode or when backend is required, fails closed immediately if key is missing.
  - Never logs or prints admin API keys in terminal logs.
- P1-B: Strict Reload API Response Validation:
  - HTTP 200 is NOT sufficient; strictly validates all payload fields:
    - status == 'reloaded'
    - local_reload_status == 'success'
    - cluster_broadcast_status == 'published'
    - broadcast_sent is True
    - valid numeric generation_id > 0
    - subscribers_reached >= required subscribers
  - Rejects 'failed', 'partial_success', 'no_subscribers', missing keys, malformed JSON, invalid IDs.
  - Any validation failure immediately halts certification and returns False.
- P1-C: Genuine Four-Worker Verification:
  - Multi-sample verification: sampling window >= 6s, >= 40 requests, requires repeated observations per PID.
  - Independently checks Docker container process inventory if Docker is available.
  - Tracks failed requests and sampling coverage; rejects incomplete sampling.
  - Verifies all four worker generations match target_generation and Redis authoritative generation.
  - Detects and rejects 5th worker, rejects 3 workers, rejects stale workers.

Usage:
    python scripts/test_live_docker_redis_cluster.py
    python scripts/test_live_docker_redis_cluster.py --staging-cert
"""
import os
import sys
import re
import json
import uuid
import shutil
import inspect
import asyncio
import subprocess
import urllib.request
import urllib.error
from typing import Dict, Tuple, Optional, List, Any, Set

try:
    import redis.asyncio as aioredis
    HAS_REDIS = True
except (ImportError, ModuleNotFoundError):
    HAS_REDIS = False
    import types
    def _unavailable_from_url(*args, **kwargs):
        raise RuntimeError("The 'redis' package is not installed. Install via pip install -r requirements-redis.txt.")
    aioredis = types.SimpleNamespace(from_url=_unavailable_from_url)

PROD_CHANNEL = "citylinc:policy:reload"
PROD_AUTH_KEY = "citylinc:policy:authoritative_generation"
PROD_COUNTER_KEY = "citylinc:policy:generation_counter"

# Canonical constants preserved for external references
CHANNEL = PROD_CHANNEL
AUTH_KEY = PROD_AUTH_KEY
COUNTER_KEY = PROD_COUNTER_KEY

REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")
BACKEND_URL = os.getenv("BACKEND_URL", "http://127.0.0.1:8000")
# P1-E: Do NOT hardcode any fallback administrative secret key!
ADMIN_KEY = os.getenv("POLICY_ADMIN_API_KEY", "")


class WorkerSampleResult(dict):
    """
    Dictionary mapping worker_pid -> latest generation_id,
    with attached sampling telemetry and per-PID observation counts.
    Subclasses dict for 100% backward compatibility with dict interfaces.
    """
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.pid_counts: Dict[int, int] = {}
        self.total_requests: int = 0
        self.successful_requests: int = 0
        self.failed_requests: int = 0
        self.failure_errors: List[str] = []
        self.sampling_coverage: float = 0.0
        self.sampling_duration: float = 0.0
        self.generation_observations: Dict[int, List[int]] = {}

    def __repr__(self):
        return f"WorkerSampleResult({super().__repr__()}, pid_counts={self.pid_counts}, failed={self.failed_requests})"


def validate_reload_response(
    reload_result: Any,
    min_subscribers: int = 1
) -> Tuple[bool, str]:
    """
    P1-B: Strict validation of policy reload API response.
    An HTTP 200 is NOT sufficient. Validates:
      - reload_result is a non-empty dictionary (not malformed JSON/string/list).
      - status == 'reloaded' (rejects 'failed', 'partial_success', 'error', etc.).
      - local_reload_status == 'success'.
      - cluster_broadcast_status == 'published' (rejects 'no_subscribers', 'failed', 'aborted', 'standalone').
      - broadcast_sent is True (boolean True strictly).
      - valid numeric generation_id > 0.
      - subscribers_reached >= min_subscribers (numeric integer >= min_subscribers).
    Returns (True, message) if valid, or (False, error_reason) on any rejection.
    """
    if not isinstance(reload_result, dict):
        return False, f"Malformed reload response: expected JSON object (dict), got {type(reload_result).__name__}"

    # Required fields check
    required_fields = [
        "status",
        "local_reload_status",
        "cluster_broadcast_status",
        "broadcast_sent",
        "generation_id",
        "subscribers_reached"
    ]
    missing_fields = [f for f in required_fields if f not in reload_result]
    if missing_fields:
        return False, f"Missing required fields in reload response: {missing_fields}"

    # 1. status validation
    status_val = reload_result.get("status")
    if status_val != "reloaded":
        return False, f"Strict status check failed: expected 'reloaded', got '{status_val}' (rejected status)"

    # 2. local_reload_status validation
    local_status = reload_result.get("local_reload_status")
    if local_status != "success":
        return False, f"Strict local_reload_status check failed: expected 'success', got '{local_status}'"

    # 3. cluster_broadcast_status validation
    cluster_status = reload_result.get("cluster_broadcast_status")
    if cluster_status != "published":
        return False, f"Strict cluster_broadcast_status check failed: expected 'published', got '{cluster_status}'"

    # 4. broadcast_sent validation
    broadcast_sent = reload_result.get("broadcast_sent")
    if broadcast_sent is not True:
        return False, f"Strict broadcast_sent check failed: expected True (bool), got {broadcast_sent!r}"

    # 5. generation_id validation (numeric > 0, reject booleans or non-integers)
    gen_id = reload_result.get("generation_id")
    if isinstance(gen_id, bool) or not isinstance(gen_id, int):
        try:
            if isinstance(gen_id, bool):
                raise TypeError("Boolean value is invalid generation_id")
            val = int(gen_id)
            if val <= 0:
                return False, f"Invalid generation_id: expected integer > 0, got {gen_id}"
        except (ValueError, TypeError):
            return False, f"Invalid generation_id: expected integer > 0, got {gen_id!r}"
    elif gen_id <= 0:
        return False, f"Invalid generation_id: expected integer > 0, got {gen_id}"

    # 6. subscribers_reached validation (numeric >= min_subscribers, reject booleans)
    subs = reload_result.get("subscribers_reached")
    if isinstance(subs, bool) or not isinstance(subs, int):
        try:
            if isinstance(subs, bool):
                raise TypeError("Boolean value is invalid subscribers_reached")
            subs_val = int(subs)
        except (ValueError, TypeError):
            return False, f"Invalid subscribers_reached: expected integer >= {min_subscribers}, got {subs!r}"
    else:
        subs_val = subs

    if subs_val < min_subscribers:
        return False, f"Strict subscribers_reached check failed: {subs_val} < required minimum {min_subscribers}"

    return True, (
        f"Strict reload API validation passed: status='reloaded', local='success', "
        f"cluster='published', broadcast=True, generation={gen_id}, subscribers={subs_val} >= {min_subscribers}."
    )


def inspect_docker_worker_inventory(
    container_name: str = "citylinc-staging-backend",
    expected_worker_count: int = 4
) -> Tuple[Optional[bool], str, List[int]]:
    """
    Independently inspects Docker container process inventory when Docker is available.
    Returns (status, message, detected_worker_pids):
    - (True, message, pids): Container running and exactly expected_worker_count workers confirmed.
    - (False, message, pids): Container running but worker count != expected_worker_count.
    - (None, message, []): Docker CLI not found or container not running (gracefully bypassed).
    """
    docker_bin = shutil.which("docker")
    if not docker_bin:
        return None, "Docker CLI executable not found on system PATH (skipping container process check).", []

    try:
        # Check container running state
        inspect_res = subprocess.run(
            [docker_bin, "inspect", "-f", "{{.State.Running}}", container_name],
            capture_output=True,
            text=True,
            timeout=5
        )
        if inspect_res.returncode != 0 or inspect_res.stdout.strip().lower() != "true":
            return None, f"Container '{container_name}' is not running (docker inspect returned: {inspect_res.stdout.strip() or inspect_res.stderr.strip()}).", []
    except Exception as e:
        return None, f"Unable to inspect container '{container_name}': {e}", []

    # Container is running, inspect processes via docker top
    try:
        top_res = subprocess.run(
            [docker_bin, "top", container_name],
            capture_output=True,
            text=True,
            timeout=5
        )
        if top_res.returncode != 0:
            return None, f"docker top failed on container '{container_name}': {top_res.stderr.strip()}", []

        lines = [line.strip() for line in top_res.stdout.splitlines() if line.strip()]
        if len(lines) <= 1:
            return False, f"Zero processes found in container '{container_name}'.", []

        # Parse header: UID PID PPID C STIME TTY TIME CMD
        header = lines[0].split()
        pid_col = header.index("PID") if "PID" in header else 1
        ppid_col = header.index("PPID") if "PPID" in header else 2
        cmd_col = header.index("CMD") if "CMD" in header else -1

        processes = []
        for line in lines[1:]:
            parts = line.split(None, len(header) - 1) if len(header) > 1 else line.split()
            if len(parts) > max(pid_col, ppid_col):
                try:
                    pid = int(parts[pid_col])
                    ppid = int(parts[ppid_col])
                    cmd = parts[cmd_col] if cmd_col < len(parts) else ""
                    processes.append((pid, ppid, cmd))
                except (ValueError, IndexError):
                    continue

        # In uvicorn with --workers 4, there is a master supervisor process and child workers
        uvicorn_procs = [
            p for p in processes 
            if ("uvicorn" in p[2].lower() or "python" in p[2].lower()) and "resource_tracker" not in p[2].lower()
        ]
        all_uv_pids = {p[0] for p in uvicorn_procs}
        child_workers = [p for p in uvicorn_procs if p[1] in all_uv_pids]
        detected_pids = [p[0] for p in child_workers] if child_workers else [p[0] for p in uvicorn_procs[1:]]

        if len(child_workers) == expected_worker_count:
            return True, f"Confirmed exactly {expected_worker_count} Uvicorn worker child processes in '{container_name}'.", detected_pids
        elif len(uvicorn_procs) == expected_worker_count + 1:
            return True, f"Confirmed exactly {expected_worker_count} Uvicorn workers (plus 1 master) in '{container_name}'.", detected_pids
        else:
            actual_count = len(child_workers) if child_workers else max(0, len(uvicorn_procs) - 1)
            return False, (
                f"Container '{container_name}' process inventory shows {actual_count} worker processes "
                f"(expected {expected_worker_count}). Total Python/Uvicorn procs: {len(uvicorn_procs)}."
            ), detected_pids
    except Exception as e:
        return None, f"Error inspecting Docker container process inventory: {e}", []


def verify_four_worker_convergence(
    worker_pid_map: Dict[int, int],
    target_generation: int,
    auth_redis_generation: int,
    expected_worker_count: int = 4,
    min_observations_per_pid: int = 2,
    max_allowed_failures: int = 0,
    docker_check: Optional[Tuple[Optional[bool], str, List[int]]] = None
) -> Tuple[bool, str]:
    """
    P1-C: Strict validation of multi-worker Uvicorn pool convergence:
    1. Rejects empty responses / unreachable pool.
    2. Rejects incomplete sampling or failed requests exceeding max_allowed_failures.
    3. Exactly `expected_worker_count` (4) distinct worker PIDs must be observed.
       Detects and rejects 3 workers, rejects 5th worker.
    4. Requires repeated observations per PID (>= min_observations_per_pid) if observation data available.
    5. Every observed worker must have generation == target_generation.
       Detects and rejects stale workers.
    6. auth_redis_generation must equal target_generation.
    7. Independently validates Docker container process inventory if docker_check provided.
    Returns (True, message) if all criteria met, or (False, error_reason).
    """
    if not worker_pid_map:
        return False, "Zero worker processes responded (worker pool unreachable)."

    # Track failed requests and sampling coverage if telemetry present
    failed_reqs = getattr(worker_pid_map, "failed_requests", 0)
    total_reqs = getattr(worker_pid_map, "total_requests", 0)
    if failed_reqs > max_allowed_failures:
        cov = getattr(worker_pid_map, "sampling_coverage", 0.0)
        return False, (
            f"Incomplete sampling: {failed_reqs} request(s) failed during sampling window "
            f"({failed_reqs}/{total_reqs} failed, coverage: {cov:.1%}, allowed: {max_allowed_failures})."
        )

    observed_pids = set(worker_pid_map.keys())
    if len(observed_pids) < expected_worker_count:
        return False, f"Observed only {len(observed_pids)} unique worker PIDs ({observed_pids}), strictly requires {expected_worker_count}."

    if len(observed_pids) > expected_worker_count:
        return False, f"Observed {len(observed_pids)} worker PIDs ({observed_pids}), expected exactly {expected_worker_count}."

    # Require repeated observations per PID
    pid_counts = getattr(worker_pid_map, "pid_counts", None)
    if pid_counts is not None and min_observations_per_pid > 1:
        under_sampled = {
            pid: pid_counts.get(pid, 0)
            for pid in observed_pids
            if pid_counts.get(pid, 0) < min_observations_per_pid
        }
        if under_sampled:
            return False, (
                f"Incomplete sampling: worker PID(s) {under_sampled} were observed fewer than "
                f"the required minimum {min_observations_per_pid} times."
            )

    if auth_redis_generation != target_generation:
        return False, f"Redis authoritative generation ({auth_redis_generation}) does not match target ({target_generation})."

    stale_workers = {pid: gen for pid, gen in worker_pid_map.items() if gen != target_generation}
    if stale_workers:
        return False, f"Stale workers detected: {stale_workers}. Expected generation {target_generation} across all workers."

    # Validate independent Docker process inventory if provided
    if docker_check is not None:
        d_ok, d_msg, d_pids = docker_check
        if d_ok is False:
            return False, f"Docker container process inventory validation failed: {d_msg}"

    obs_str = f" with observation counts {pid_counts}" if pid_counts else ""
    return True, f"All {expected_worker_count} Uvicorn workers (PIDs {observed_pids}){obs_str} converged on generation {target_generation}."


async def sample_live_workers_across_pool(
    fetch_fn,
    min_requests: int = 40,
    sampling_duration: float = 6.0,
    request_interval: float = 0.05,
    min_observations_per_pid: int = 2,
    max_sampling_duration: float = 18.0
) -> WorkerSampleResult:
    """
    P1-C: Samples /api/policies/status responses across the Uvicorn worker pool.
    CRITICAL:
    - Multi-sample verification across sampling window >= 6s and >= 40 requests.
    - Continues sampling across the full window/request count without early exit.
    - Uses concurrent batch requests so kernel socket backlog dispatches to all worker processes.
    - Tracks failed requests, sampling coverage, and per-PID observation counts.
    - Continues until each observed PID satisfies min_observations_per_pid or max_sampling_duration reached.
    - Returns WorkerSampleResult (subclass of dict {worker_pid: generation_id}).
    """
    worker_pid_map: Dict[int, int] = {}
    pid_counts: Dict[int, int] = {}
    gen_obs: Dict[int, List[int]] = {}
    failed_requests = 0
    successful_requests = 0
    failure_errors: List[str] = []

    loop = asyncio.get_event_loop()
    start_time = loop.time()
    req_count = 0
    batch_size = 4

    while True:
        now = loop.time()
        elapsed = now - start_time
        # Check termination condition:
        baseline_met = (elapsed >= sampling_duration) and (req_count >= min_requests)
        min_obs_met = (len(pid_counts) >= 4 and all(c >= min_observations_per_pid for c in pid_counts.values()))
        time_limit_reached = elapsed >= max_sampling_duration

        if time_limit_reached or (baseline_met and (min_obs_met or min_observations_per_pid <= 1)):
            break

        # Dispatch concurrent batch of requests to distribute connections across all 4 worker processes
        async def _call_one():
            if inspect.iscoroutinefunction(fetch_fn):
                return await fetch_fn()
            else:
                return await asyncio.to_thread(fetch_fn)

        batch_tasks = [_call_one() for _ in range(batch_size)]
        batch_results = await asyncio.gather(*batch_tasks, return_exceptions=True)

        for res in batch_results:
            req_count += 1
            if isinstance(res, Exception):
                failed_requests += 1
                failure_errors.append(str(res))
            elif isinstance(res, dict) and "worker_pid" in res and "generation_id" in res:
                w_pid = res.get("worker_pid")
                w_gen = res.get("generation_id")
                if w_pid is not None and w_gen is not None:
                    pid_int = int(w_pid)
                    gen_int = int(w_gen)
                    worker_pid_map[pid_int] = gen_int
                    pid_counts[pid_int] = pid_counts.get(pid_int, 0) + 1
                    gen_obs.setdefault(pid_int, []).append(gen_int)
                    successful_requests += 1
                else:
                    failed_requests += 1
                    failure_errors.append(f"Null PID or generation in response: {res}")
            else:
                failed_requests += 1
                failure_errors.append(f"Invalid status response format: {res}")

        await asyncio.sleep(request_interval)

    elapsed = loop.time() - start_time
    coverage = (successful_requests / req_count) if req_count > 0 else 0.0

    result = WorkerSampleResult(worker_pid_map)
    result.pid_counts = pid_counts
    result.total_requests = req_count
    result.successful_requests = successful_requests
    result.failed_requests = failed_requests
    result.failure_errors = failure_errors
    result.sampling_coverage = coverage
    result.sampling_duration = elapsed
    result.generation_observations = gen_obs
    return result


def _sanitize_url(url: str) -> str:
    """Masks credentials in URLs for secure console logging."""
    if "@" in url:
        return re.sub(r"://([^:@]*):([^@]+)@", r"://\1:***@", url)
    return url


async def run_live_diagnostics(
    redis_url: str = None,
    backend_url: str = None,
    admin_key: str = None,
    require_backend: bool = None,
    require_subscribers: bool = None,
    min_subscribers: int = 1,
    staging_certification: bool = None,
    sampling_duration: float = 6.0,
    min_requests: int = 40,
    min_observations_per_pid: int = 2,
    max_allowed_failures: int = 0
) -> bool:
    """
    Executes live cluster diagnostics with safe Redis isolation and strict pass/fail gates.
    Implements P1-E fail-closed credentials, P1-B strict reload validation, and P1-C 4-worker verification.
    """
    redis_url = redis_url or REDIS_URL
    backend_url = backend_url or BACKEND_URL

    # P1-E: Explicit admin key resolution (no hardcoded fallback)
    if admin_key is None:
        admin_key = os.getenv("POLICY_ADMIN_API_KEY", "")

    # Resolve staging certification mode
    if staging_certification is None:
        staging_certification = os.getenv("STAGING_CERTIFICATION", "false").lower() in ("true", "1", "yes")

    if staging_certification:
        if require_backend is None:
            require_backend = True
        if require_subscribers is None:
            require_subscribers = True

    if require_backend is None:
        require_backend = os.getenv("REQUIRE_BACKEND", "false").lower() in ("true", "1", "yes")
    if require_subscribers is None:
        require_subscribers = os.getenv("REQUIRE_SUBSCRIBERS", "false").lower() in ("true", "1", "yes")

    min_subscribers = int(os.getenv("MIN_SUBSCRIBERS", str(min_subscribers)))

    print("=" * 75)
    print("CityLinc Live Staging Cluster & Redis 7 Diagnostic Suite (Round 18)")
    print(f"Target Redis URL:             {_sanitize_url(redis_url)}")
    print(f"Target Backend URL:           {backend_url}")
    print(f"Staging Certification Mode:   {'ENABLED' if staging_certification else 'DISABLED'}")
    print(f"Require Backend Online:       {'YES (Mandatory)' if require_backend else 'NO (Optional)'}")
    print(f"Require Live Subscribers:     {'YES (>= ' + str(min_subscribers) + ')' if require_subscribers else 'NO'}")
    print(f"Admin API Key Configured:     {'YES' if bool(admin_key and admin_key.strip()) else 'NO (Missing)'}")
    print("=" * 75)

    # P1-E: Fail-closed credential validation in certification mode or when backend is required
    if (staging_certification or require_backend) and (not admin_key or not admin_key.strip()):
        print("\n[FAIL] POLICY_ADMIN_API_KEY is not configured.")
        print("       In certification mode or when backend verification is required,")
        print("       an administrative API key must be explicitly provided via the")
        print("       POLICY_ADMIN_API_KEY environment variable or --admin-key CLI option.")
        print("       Hardcoded fallbacks are strictly prohibited. Fail-closed security enforced.")
        return False

    is_client_mocked = hasattr(aioredis.from_url, "mock_calls") or hasattr(aioredis.from_url, "return_value")
    if not HAS_REDIS and not is_client_mocked:
        print("[FAIL] 'redis' package not installed. Run: pip install -r requirements-redis.txt")
        return False

    client = None
    diag_run_id = uuid.uuid4().hex[:8]
    temp_counter_key = f"citylinc:diag:{diag_run_id}:counter"
    temp_auth_key = f"citylinc:diag:{diag_run_id}:authoritative_generation"
    temp_channel = f"citylinc:diag:{diag_run_id}:reload"

    try:
        # 1. TCP Ping Test
        print("\n[Step 1] Probing Redis TCP socket connectivity...")
        try:
            client = aioredis.from_url(redis_url, decode_responses=True, socket_timeout=2.0)
            pong = await client.ping()
            print(f"  [PASS] Redis ping responded: {pong}")
        except Exception as e:
            print(f"  [FAIL] Cannot connect to Redis at {_sanitize_url(redis_url)}: {e}")
            print("  Hint: Ensure staging containers are running via:")
            print("        docker compose -f docker-compose.staging.yml up -d")
            return False

        # 2. Atomic Counter INCR Test (Safe isolated key)
        print("\n[Step 2] Testing atomic cluster generation INCR (using isolated diagnostic key)...")
        try:
            gen1 = await client.incr(temp_counter_key)
            gen2 = await client.incr(temp_counter_key)
            assert gen2 == gen1 + 1, f"Expected {gen1 + 1}, got {gen2}"
            print(f"  [PASS] Redis INCR successfully allocated monotonic generations: {gen1} -> {gen2}")
            print(f"         Canonical key '{PROD_COUNTER_KEY}' remains 100% untouched.")
        except Exception as e:
            print(f"  [FAIL] Redis INCR operation failed: {e}")
            return False

        # 3. Authoritative KV Set/Get Test (Safe isolated key)
        print("\n[Step 3] Testing Authoritative Generation KV persistence (using isolated diagnostic key)...")
        try:
            test_payload = json.dumps({"generation_id": gen2, "origin": "diagnostics_script", "diag_id": diag_run_id})
            await client.set(temp_auth_key, test_payload)
            retrieved = await client.get(temp_auth_key)
            assert retrieved == test_payload, "Retrieved payload does not match set payload."
            print("  [PASS] Authoritative generation key set and retrieved successfully.")
            print(f"         Canonical key '{PROD_AUTH_KEY}' remains 100% untouched.")
        except Exception as e:
            print(f"  [FAIL] KV store operation failed: {e}")
            return False

        # 4. Pub/Sub Channel Reach & Non-Intrusive Subscriber Inspection
        print(f"\n[Step 4] Testing Pub/Sub subsystem & inspecting active subscribers...")
        # 4a. Verify Pub/Sub mechanics on isolated test channel
        try:
            sub = client.pubsub()
            await sub.subscribe(temp_channel)
            published = await client.publish(temp_channel, "diag_ping")
            assert published >= 1, "Diagnostic test message was not received by subscriber."
            await sub.unsubscribe(temp_channel)
            await sub.aclose() if hasattr(sub, "aclose") else await sub.close()
            print(f"  [PASS] Pub/Sub message delivery verified on isolated test channel '{temp_channel}'.")
        except Exception as e:
            print(f"  [FAIL] Pub/Sub diagnostic test failed: {e}")
            return False

        # 4b. Non-intrusively inspect live subscribers on production reload channel via PUBSUB NUMSUB
        print(f"  [Step 4.1] Inspecting live subscriber count on production channel '{PROD_CHANNEL}' via PUBSUB NUMSUB...")
        try:
            numsub_res = await client.pubsub_numsub(PROD_CHANNEL)
            active_subscribers = 0
            if isinstance(numsub_res, (list, tuple)) and len(numsub_res) > 0:
                active_subscribers = int(numsub_res[0][1])
            elif isinstance(numsub_res, dict):
                active_subscribers = int(numsub_res.get(PROD_CHANNEL, 0))

            print(f"         Active subscribers detected: {active_subscribers}")

            if active_subscribers == 0:
                if require_subscribers:
                    print(f"  [FAIL] Zero active subscribers on '{PROD_CHANNEL}'. Live subscribers strictly required!")
                    return False
                else:
                    print(f"  [NOTE] 0 active subscribers detected on '{PROD_CHANNEL}' (not enforcing live subscribers).")
            else:
                if require_subscribers and active_subscribers < min_subscribers:
                    print(f"  [FAIL] Active subscribers ({active_subscribers}) < required minimum ({min_subscribers}).")
                    return False
                print(f"  [PASS] Verified {active_subscribers} active subscriber(s) listening on '{PROD_CHANNEL}'.")
        except Exception as e:
            print(f"  [FAIL] PUBSUB NUMSUB inspection failed: {e}")
            return False

        # 5. Staging Uvicorn Workers Live Convergence Diagnostics
        print("\n[Step 5] Testing Strict Four-Uvicorn-Worker Live Convergence...")
        headers = {"X-Admin-Key": admin_key or ""}
        status_url = f"{backend_url}/api/policies/status"
        reload_url = f"{backend_url}/api/policies/reload"
        backend_online = False
        backend_failure_reason = None

        try:
            req = urllib.request.Request(status_url, headers=headers)
            with urllib.request.urlopen(req, timeout=2.0) as resp:
                data = json.loads(resp.read().decode())
                backend_online = True
                print(f"  [PASS] Backend HTTP service reached at {backend_url}.")
                print(f"         Current Generation: {data.get('generation_id')}, Mode: {data.get('broadcast_mode')}")
        except urllib.error.HTTPError as http_err:
            backend_failure_reason = f"HTTP {http_err.code} ({http_err.reason})"
            if http_err.code in (401, 403):
                print(f"  [FAIL] Backend returned HTTP {http_err.code} (Unauthorized / Forbidden: check POLICY_ADMIN_API_KEY).")
            else:
                print(f"  [FAIL] Backend returned HTTP {http_err.code}: {http_err.reason}")
            return False
        except Exception as e:
            backend_failure_reason = str(e)
            print(f"  [NOTE] Backend HTTP server not reachable at {backend_url} ({e}).")

        if not backend_online:
            if require_backend:
                print(f"  [FAIL] Backend verification is MANDATORY (require_backend=True / staging_certification=True).")
                print(f"         Failure reason: {backend_failure_reason}")
                return False
            else:
                print("  [SKIPPED] Backend HTTP service is currently offline; live Uvicorn pool sampling skipped.")
                print("            (To verify 4 live Uvicorn workers, launch: docker compose -f docker-compose.staging.yml up -d)")
        else:
            # P1-B: Trigger policy reload and strictly validate response
            print("  [Step 5.1] Triggering policy reload via POST /api/policies/reload...")
            reload_req = urllib.request.Request(reload_url, headers=headers, data=b"{}", method="POST")
            try:
                with urllib.request.urlopen(reload_req, timeout=5.0) as resp:
                    resp_data = resp.read().decode()
                    try:
                        reload_result = json.loads(resp_data)
                    except json.JSONDecodeError as jde:
                        print(f"  [FAIL] Malformed JSON in reload response: {jde}")
                        return False

                    valid, v_msg = validate_reload_response(reload_result, min_subscribers=min_subscribers)
                    if not valid:
                        print(f"  [FAIL] Strict Reload API Response Validation FAILED: {v_msg}")
                        return False

                    allocated_gen = int(reload_result["generation_id"])
                    print(f"  [PASS] {v_msg}")
            except urllib.error.HTTPError as http_err:
                print(f"  [FAIL] Reload API returned HTTP {http_err.code}: {http_err.reason}")
                return False
            except Exception as e:
                print(f"  [FAIL] Live API reload test error: {e}")
                return False

            # P1-C: Sample worker pool across window >= 6s, >= 40 requests
            print(f"  [Step 5.2] Sampling /api/policies/status across worker pool...")
            print(f"             Config: window >= {sampling_duration}s, requests >= {min_requests}, min observations per PID >= {min_observations_per_pid}")
            print("             (CRITICAL: Continues full sampling without early exit on 4 PIDs to detect any 5th worker)")

            def fetch_status_sync():
                status_headers = dict(headers)
                status_headers["Connection"] = "close"
                s_req = urllib.request.Request(status_url, headers=status_headers)
                with urllib.request.urlopen(s_req, timeout=1.5) as resp:
                    return json.loads(resp.read().decode())

            worker_pid_map = await sample_live_workers_across_pool(
                fetch_status_sync,
                min_requests=min_requests,
                sampling_duration=sampling_duration,
                request_interval=0.05,
                min_observations_per_pid=min_observations_per_pid
            )

            # Independent Docker container process inventory inspection
            docker_check = inspect_docker_worker_inventory()
            if docker_check[0] is False:
                print(f"  [FAIL] Independent Docker Process Inventory FAILED: {docker_check[1]}")
                return False
            elif docker_check[0] is True:
                print(f"  [PASS] Independent Docker Process Inventory: {docker_check[1]} (PIDs: {docker_check[2]})")
            else:
                print(f"  [INFO] Independent Docker Process Inventory: {docker_check[1]}")

            raw_auth = await client.get(PROD_AUTH_KEY)
            auth_data = json.loads(raw_auth) if raw_auth else {}
            auth_gen = auth_data.get("generation_id", -1)

            ok, msg = verify_four_worker_convergence(
                worker_pid_map=worker_pid_map,
                target_generation=allocated_gen,
                auth_redis_generation=auth_gen,
                expected_worker_count=4,
                min_observations_per_pid=min_observations_per_pid,
                max_allowed_failures=max_allowed_failures,
                docker_check=docker_check
            )

            print(f"  [INFO] Sampled Worker PIDs and Generations: {dict(worker_pid_map)}")
            if getattr(worker_pid_map, "pid_counts", None):
                print(f"  [INFO] Observations per PID: {worker_pid_map.pid_counts}")
            print(f"  [INFO] Requests: total={getattr(worker_pid_map, 'total_requests', 0)}, successful={getattr(worker_pid_map, 'successful_requests', 0)}, failed={getattr(worker_pid_map, 'failed_requests', 0)}")

            if not ok:
                print(f"  [FAIL] Strict Four-Worker Convergence verification FAILED: {msg}")
                return False

            print(f"  [PASS] {msg}")

        print("\n" + "=" * 75)
        print("ALL REQUIRED LIVE REDIS 7 CLUSTER DIAGNOSTICS COMPLETED SUCCESSFULLY! [PASS]")
        print("=" * 75)
        return True

    finally:
        if client:
            try:
                # Clean up temporary diagnostic keys
                await client.delete(temp_counter_key, temp_auth_key)
            except Exception:
                pass
            try:
                await client.aclose() if hasattr(client, "aclose") else await client.close()
            except Exception:
                pass


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="CityLinc Staging Live Cluster Verification")
    parser.add_argument("--redis-url", default=REDIS_URL, help="Redis connection URL")
    parser.add_argument("--backend-url", default=BACKEND_URL, help="Backend HTTP service URL")
    parser.add_argument("--admin-key", default=None, help="Policy Admin API Key (or set POLICY_ADMIN_API_KEY)")
    parser.add_argument("--require-backend", action="store_true", help="Require backend HTTP service to be online")
    parser.add_argument("--require-subscribers", action="store_true", help="Require active subscribers on Redis channel")
    parser.add_argument("--min-subscribers", type=int, default=1, help="Minimum subscribers required (default: 1)")
    parser.add_argument("--staging-cert", action="store_true", help="Run in Staging Certification mode (requires backend & subscribers)")
    parser.add_argument("--sampling-duration", type=float, default=6.0, help="Minimum sampling window duration in seconds (default: 6.0)")
    parser.add_argument("--min-requests", type=int, default=40, help="Minimum requests to sample (default: 40)")
    parser.add_argument("--min-observations-per-pid", type=int, default=2, help="Minimum observations required per PID (default: 2)")
    parser.add_argument("--max-allowed-failures", type=int, default=0, help="Maximum allowed failed requests during sampling (default: 0)")
    args = parser.parse_args()

    success = asyncio.run(
        run_live_diagnostics(
            redis_url=args.redis_url,
            backend_url=args.backend_url,
            admin_key=args.admin_key,
            require_backend=args.require_backend if args.require_backend else None,
            require_subscribers=args.require_subscribers if args.require_subscribers else None,
            min_subscribers=args.min_subscribers,
            staging_certification=args.staging_cert if args.staging_cert else None,
            sampling_duration=args.sampling_duration,
            min_requests=args.min_requests,
            min_observations_per_pid=args.min_observations_per_pid,
            max_allowed_failures=args.max_allowed_failures
        )
    )
    sys.exit(0 if success else 1)
