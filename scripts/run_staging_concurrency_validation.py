#!/usr/bin/env python3
"""
CityLinc Phase I3: Controlled Staging Concurrency & Telephony Load Harness
Author: Agent Router (@router) - Session & Routing Engineer
Date: November 29, 2026

Executes gradual real-time telephony concurrency across 4 tiers:
  - Tier 1: 1 call   (Baseline single-call latency profile)
  - Tier 2: 2 calls  (Dual concurrent streaming sessions)
  - Tier 3: 5 calls  (Multi-worker distribution across 4 Uvicorn processes)
  - Tier 4: 10 calls (Peak stress exceeding worker count: queueing & event loop test)

Validates:
  1. CallSid continuity & pre-warming from /incoming through WebSocket /stream.
  2. Latency percentiles (TTFB webhook, WS handshake, greeting TTFA, full lifecycle).
  3. Bounded Redis connection pool stability and zero rejected connections.
  4. Docker container CPU / RAM utilization under live streaming load.
  5. 100% session success rate without crash, hangup, or dropped state.
"""

import os
import sys
import time
import json
import base64
import random
import asyncio
import subprocess
from typing import Dict, List, Any, Optional
import httpx
import websockets

BACKEND_HTTP_URL = os.getenv("BACKEND_URL", "http://localhost:8000")
BACKEND_WS_URL = os.getenv("BACKEND_WS_URL", "ws://localhost:8000")
REDIS_CONTAINER = os.getenv("REDIS_CONTAINER", "citylinc-staging-redis")
BACKEND_CONTAINER = os.getenv("BACKEND_CONTAINER", "citylinc-staging-backend")
REDIS_AUTH = os.getenv("REDIS_PASSWORD", "citylinc_nashik_red_auth_9x8q7w6e5r4t")


def get_docker_stats(container: str) -> Dict[str, Any]:
    """Retrieves live CPU and RAM usage via docker stats."""
    try:
        cmd = ["docker", "stats", container, "--no-stream", "--format", "{{json .}}"]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
        if res.returncode == 0 and res.stdout.strip():
            data = json.loads(res.stdout.strip())
            return {
                "cpu_perc": data.get("CPUPerc", "N/A"),
                "mem_usage": data.get("MemUsage", "N/A"),
                "mem_perc": data.get("MemPerc", "N/A"),
                "net_io": data.get("NetIO", "N/A"),
                "pids": data.get("PIDs", "N/A")
            }
    except Exception as e:
        return {"error": str(e)}
    return {"status": "unavailable"}


def get_redis_stats() -> Dict[str, Any]:
    """Retrieves Redis operational stats via redis-cli."""
    try:
        cmd = [
            "docker", "exec", REDIS_CONTAINER, "redis-cli",
            "-a", REDIS_AUTH, "INFO"
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
        stats = {}
        for line in res.stdout.splitlines():
            if ":" in line and not line.startswith("#"):
                k, v = line.strip().split(":", 1)
                stats[k] = v
        return {
            "connected_clients": int(stats.get("connected_clients", 0)),
            "blocked_clients": int(stats.get("blocked_clients", 0)),
            "used_memory_human": stats.get("used_memory_human", "N/A"),
            "total_connections_received": int(stats.get("total_connections_received", 0)),
            "total_commands_processed": int(stats.get("total_commands_processed", 0)),
            "rejected_connections": int(stats.get("rejected_connections", 0))
        }
    except Exception as e:
        return {"error": str(e)}


def calculate_percentiles(values: List[float]) -> Dict[str, float]:
    """Computes min, mean, p50, p90, p95, p99, and max from a list of durations."""
    if not values:
        return {"min": 0.0, "mean": 0.0, "p50": 0.0, "p90": 0.0, "p95": 0.0, "p99": 0.0, "max": 0.0}
    s = sorted(values)
    n = len(s)
    def p(pct: float) -> float:
        k = (n - 1) * (pct / 100.0)
        f = int(k)
        c = min(f + 1, n - 1)
        return s[f] + (s[c] - s[f]) * (k - f)

    return {
        "min": round(s[0], 2),
        "mean": round(sum(s) / n, 2),
        "p50": round(p(50), 2),
        "p90": round(p(90), 2),
        "p95": round(p(95), 2),
        "p99": round(p(99), 2),
        "max": round(s[-1], 2)
    }


async def execute_simulated_call(call_idx: int, tier: int) -> Dict[str, Any]:
    """
    Executes a complete full-duplex telephony call:
    1. POST /api/telephony/exotel/incoming (pre-warming & routing)
    2. WebSocket connect to /api/telephony/exotel/stream with inherited parameters
    3. Send 'start' event
    4. Receive greeting 'media' event
    5. Exchange 2 audio media frames
    6. Send 'stop' event and gracefully close
    """
    uid = random.randint(10000000, 99999999)
    caller = f"+9198{uid}"
    call_sid = f"stg_call_t{tier}_{call_idx}_{uid}"
    stream_sid = f"stg_stream_t{tier}_{call_idx}_{uid}"

    t_start = time.perf_counter()
    metrics = {
        "call_idx": call_idx,
        "caller": caller,
        "call_sid": call_sid,
        "webhook_ms": 0.0,
        "ws_handshake_ms": 0.0,
        "greeting_ttfa_ms": 0.0,
        "total_call_ms": 0.0,
        "success": False,
        "error": None
    }

    try:
        # Step 1: Inbound Webhook
        t0 = time.perf_counter()
        async with httpx.AsyncClient(timeout=10.0) as client:
            webhook_resp = await client.post(
                f"{BACKEND_HTTP_URL}/api/telephony/exotel/incoming",
                json={"From": caller, "CallSid": call_sid}
            )
        metrics["webhook_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
        if webhook_resp.status_code != 200:
            metrics["error"] = f"Webhook failed: HTTP {webhook_resp.status_code}"
            return metrics

        # Parse stream URL from either JSON or XML response
        raw_stream_url = ""
        content_type = webhook_resp.headers.get("content-type", "")
        if "application/json" in content_type:
            try:
                webhook_data = webhook_resp.json()
                raw_stream_url = webhook_data.get("stream_url", "")
            except Exception:
                pass
        
        if not raw_stream_url:
            import xml.etree.ElementTree as ET
            try:
                root = ET.fromstring(webhook_resp.text)
                for stream_elem in root.iter("Stream"):
                    raw_stream_url = stream_elem.get("url", "")
                    if raw_stream_url:
                        break
            except Exception:
                pass

        if not raw_stream_url:
            raw_stream_url = f"/api/telephony/exotel/stream?call_sid={call_sid}&caller={caller}"

        # Normalize stream url to local target
        if "://" in raw_stream_url:
            path_part = raw_stream_url.split("://", 1)[1]
            if "/" in path_part:
                path_and_query = "/" + path_part.split("/", 1)[1]
            else:
                path_and_query = "/api/telephony/exotel/stream"
        else:
            path_and_query = raw_stream_url or "/api/telephony/exotel/stream"

        ws_url = f"{BACKEND_WS_URL}{path_and_query}"

        # Step 2: Streaming WebSocket Handshake
        t1 = time.perf_counter()
        async with websockets.connect(ws_url, open_timeout=10.0) as ws:
            metrics["ws_handshake_ms"] = round((time.perf_counter() - t1) * 1000.0, 2)

            # Step 3: Send 'start' event
            t2 = time.perf_counter()
            start_event = {
                "event": "start",
                "start": {
                    "stream_sid": stream_sid,
                    "call_sid": call_sid,
                    "from": caller,
                    "media_format": {"encoding": "audio/x-raw", "sample_rate": 8000}
                }
            }
            await ws.send(json.dumps(start_event))

            # Step 4: Await greeting media chunk
            greeting_msg = await asyncio.wait_for(ws.recv(), timeout=10.0)
            metrics["greeting_ttfa_ms"] = round((time.perf_counter() - t2) * 1000.0, 2)
            greeting_data = json.loads(greeting_msg)
            if greeting_data.get("event") != "media":
                metrics["error"] = f"Expected greeting media, received: {greeting_data.get('event')}"
                return metrics

            # Step 5: Send 2 simulated audio frames (160 bytes of silence)
            dummy_pcm = base64.b64encode(b"\x00" * 320).decode("ascii")
            for _ in range(2):
                await ws.send(json.dumps({
                    "event": "media",
                    "stream_sid": stream_sid,
                    "media": {"payload": dummy_pcm}
                }))
                await asyncio.sleep(0.02)

            # Step 6: Graceful termination
            await ws.send(json.dumps({"event": "stop", "stream_sid": stream_sid}))
            await asyncio.sleep(0.05)

        metrics["total_call_ms"] = round((time.perf_counter() - t_start) * 1000.0, 2)
        metrics["success"] = True

    except Exception as exc:
        metrics["total_call_ms"] = round((time.perf_counter() - t_start) * 1000.0, 2)
        metrics["error"] = str(exc)

    return metrics


async def run_concurrency_tier(tier_level: int, concurrency: int) -> Dict[str, Any]:
    """Runs a batch of concurrent calls for a specific tier level and collects stats."""
    print(f"\n================================================================================")
    print(f" [TIER {tier_level}] RUNNING CONCURRENCY = {concurrency} CONCURRENT CALL(S)")
    print(f"================================================================================")

    backend_stats_pre = get_docker_stats(BACKEND_CONTAINER)
    redis_stats_pre = get_redis_stats()

    t_tier_start = time.perf_counter()
    tasks = [execute_simulated_call(i + 1, tier_level) for i in range(concurrency)]
    results = await asyncio.gather(*tasks)
    tier_duration_s = round(time.perf_counter() - t_tier_start, 2)

    backend_stats_post = get_docker_stats(BACKEND_CONTAINER)
    redis_stats_post = get_redis_stats()

    successes = [r for r in results if r["success"]]
    failures = [r for r in results if not r["success"]]

    webhook_latencies = [r["webhook_ms"] for r in successes]
    ws_handshake_latencies = [r["ws_handshake_ms"] for r in successes]
    greeting_latencies = [r["greeting_ttfa_ms"] for r in successes]
    total_latencies = [r["total_call_ms"] for r in successes]

    summary = {
        "tier_level": tier_level,
        "concurrency": concurrency,
        "total_calls": concurrency,
        "success_count": len(successes),
        "failure_count": len(failures),
        "success_rate_pct": round((len(successes) / concurrency) * 100.0, 1),
        "tier_duration_seconds": tier_duration_s,
        "metrics": {
            "webhook_latency_ms": calculate_percentiles(webhook_latencies),
            "ws_handshake_latency_ms": calculate_percentiles(ws_handshake_latencies),
            "greeting_ttfa_ms": calculate_percentiles(greeting_latencies),
            "total_call_duration_ms": calculate_percentiles(total_latencies)
        },
        "docker_stats": {
            "backend_cpu_post": backend_stats_post.get("cpu_perc", "N/A"),
            "backend_mem_post": backend_stats_post.get("mem_usage", "N/A"),
            "backend_mem_perc_post": backend_stats_post.get("mem_perc", "N/A"),
            "redis_mem_post": redis_stats_post.get("used_memory_human", "N/A"),
            "redis_connected_clients": redis_stats_post.get("connected_clients", "N/A"),
            "redis_rejected_connections": redis_stats_post.get("rejected_connections", "N/A")
        },
        "failures": [f"{r['call_sid']}: {r['error']}" for r in failures]
    }

    # Print summary table
    print(f" -> Completed in {tier_duration_s}s | Success: {summary['success_count']}/{concurrency} ({summary['success_rate_pct']}%)")
    print(f" -> Webhook TTFB:      p50={summary['metrics']['webhook_latency_ms']['p50']}ms | p95={summary['metrics']['webhook_latency_ms']['p95']}ms | max={summary['metrics']['webhook_latency_ms']['max']}ms")
    print(f" -> WS Handshake:      p50={summary['metrics']['ws_handshake_latency_ms']['p50']}ms | p95={summary['metrics']['ws_handshake_latency_ms']['p95']}ms | max={summary['metrics']['ws_handshake_latency_ms']['max']}ms")
    print(f" -> Greeting TTFA:     p50={summary['metrics']['greeting_ttfa_ms']['p50']}ms | p95={summary['metrics']['greeting_ttfa_ms']['p95']}ms | max={summary['metrics']['greeting_ttfa_ms']['max']}ms")
    print(f" -> Total Call Lat:    p50={summary['metrics']['total_call_duration_ms']['p50']}ms | p95={summary['metrics']['total_call_duration_ms']['p95']}ms | max={summary['metrics']['total_call_duration_ms']['max']}ms")
    print(f" -> Backend CPU: {summary['docker_stats']['backend_cpu_post']} | RAM: {summary['docker_stats']['backend_mem_post']}")
    print(f" -> Redis Clients: {summary['docker_stats']['redis_connected_clients']} (Rejected: {summary['docker_stats']['redis_rejected_connections']})")

    return summary


async def main():
    print("="*80)
    print(" CITYLINC STAGING OPERATIONAL CONCURRENCY HARNESS")
    print(f" Target: {BACKEND_HTTP_URL} / {BACKEND_WS_URL}")
    print(f" Backend Container: {BACKEND_CONTAINER} | Redis: {REDIS_CONTAINER}")
    print("="*80)

    # Warmup ping
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.get(f"{BACKEND_HTTP_URL}/health", timeout=5.0)
            print(f" Staging Health Check: HTTP {resp.status_code} -> {resp.json().get('status')}")
    except Exception as e:
        print(f" Health check failed: {e}")
        sys.exit(1)

    tier_configs = [
        (1, 1),
        (2, 2),
        (3, 5),
        (4, 10)
    ]

    tier_results = []
    for tier_level, concurrency in tier_configs:
        res = await run_concurrency_tier(tier_level, concurrency)
        tier_results.append(res)
        await asyncio.sleep(1.0)  # Inter-tier stabilization pause

    output_path = os.path.join("scripts", "benchmarks", "staging_concurrency_results.json")
    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(tier_results, f, indent=2)

    print("\n" + "="*80)
    print(f" Concurrency validation complete. Results written to: {output_path}")
    print("="*80)


if __name__ == "__main__":
    asyncio.run(main())
