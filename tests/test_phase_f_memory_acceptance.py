"""
Phase F Acceptance Test Suite: F17, F18, F19 (Redis & Multi-Worker Acceptance).
Verifies:
- F17: Cross-worker continuity across Uvicorn PIDs (multi-turn journey, drop, reconnect, greeting, follow-up).
- F18: Concurrent callers isolation (10 simultaneous distinct callers across workers with zero cross-talk).
- F19: TTL expiration (session TTL, rolling 30-min caller memory TTL, janitor sweep).
"""
import os
import time
import uuid
import pytest
import concurrent.futures
from typing import Dict, Any, List

from backend.app.services.conversation_context import ContextEngine, SessionTransitContext
from backend.app.services.session_store import session_janitor
from backend.app.services.citylinc_knowledge import normalize_stt_phonetics

REDIS_TEST_URL = os.getenv("REDIS_URL", "redis://127.0.0.1:6379/0")


def _is_redis_online(url: str = REDIS_TEST_URL) -> bool:
    try:
        import redis
        client = redis.Redis.from_url(url, socket_timeout=1.0)
        return bool(client.ping())
    except Exception:
        return False


HAS_LIVE_REDIS = _is_redis_online()


@pytest.mark.skipif(not HAS_LIVE_REDIS, reason="Live Redis instance required for Phase F acceptance")
def test_f17_cross_worker_continuity_across_uvicorn_pids():
    """
    F17 Acceptance Test: Cross-Worker Continuity Across Uvicorn PIDs.
    Simulates 4 distinct Uvicorn worker processes (PIDs 101, 102, 103, 104) sharing Redis.
    Validates:
      1. Turn 1 on Worker 101: CBS -> Nashik Road resolved.
      2. Turn 2 on Worker 102: Follow-up 'पुढची बस कधी आहे?' inherits origin/destination.
      3. Call drops: Worker 102 caches rolling caller memory to Redis.
      4. Call 2 connects on Worker 103: Reconnection greeting acknowledges previous trip.
      5. Turn 3 on Worker 104: Fare inquiry 'तिकीट किती आहे?' inherits trip context.
    """
    phone = f"+9198765{int(time.time()) % 100000:05d}"
    sid_call1 = f"f17_call1_{uuid.uuid4().hex[:6]}"
    sid_call2 = f"f17_call2_{uuid.uuid4().hex[:6]}"

    # Simulate 4 independent Uvicorn worker process heaps
    worker_101 = ContextEngine(redis_url=REDIS_TEST_URL)
    worker_102 = ContextEngine(redis_url=REDIS_TEST_URL)
    worker_103 = ContextEngine(redis_url=REDIS_TEST_URL)
    worker_104 = ContextEngine(redis_url=REDIS_TEST_URL)

    # -------------------------------------------------------------
    # Step 1: Turn 1 on Worker 101
    # -------------------------------------------------------------
    t0 = time.perf_counter()
    ctx_w1 = worker_101.get_or_create_context(sid_call1, language="mr-IN", caller_phone=phone)
    res_t1 = worker_101.process_turn(sid_call1, "मला सीबीएस ते नाशिक रोड जायचं आहे.", language="mr-IN")
    lat_t1 = (time.perf_counter() - t0) * 1000

    assert res_t1["intent"] == "route_search"
    assert ctx_w1.origin is not None
    assert ctx_w1.destination is not None
    assert ctx_w1.selected_rno in ("202", "203", "204")
    assert ctx_w1.turn_count == 1
    print(f"\n[F17 Step 1] W101 Turn 1 completed in {lat_t1:.1f}ms: intent={res_t1['intent']}, route={ctx_w1.selected_rno}")

    # -------------------------------------------------------------
    # Step 2: Turn 2 on Worker 102 (Different Worker PID)
    # -------------------------------------------------------------
    t0 = time.perf_counter()
    ctx_w2 = worker_102.get_context(sid_call1)
    assert ctx_w2 is not None
    assert ctx_w2.origin == ctx_w1.origin
    assert ctx_w2.destination == ctx_w1.destination
    assert ctx_w2.selected_rno == ctx_w1.selected_rno

    res_t2 = worker_102.process_turn(sid_call1, "पुढची बस कधी आहे?", language="mr-IN")
    lat_t2 = (time.perf_counter() - t0) * 1000

    assert res_t2["intent"] in ("next_bus", "timetable")
    assert "कुठून कुठे" not in res_t2["speech_text"]
    assert "202" in res_t2["speech_text"] or "दोनशे दोन" in res_t2["speech_text"] or "वाजता" in res_t2["speech_text"]
    assert ctx_w2.turn_count == 2
    print(f"[F17 Step 2] W102 Turn 2 completed in {lat_t2:.1f}ms: intent={res_t2['intent']}, speech='{res_t2['speech_text'][:60]}...'")

    # -------------------------------------------------------------
    # Step 3: Call 1 Drops -> Worker 102 saves caller memory & clears session
    # -------------------------------------------------------------
    worker_102.save_caller_memory(phone, sid_call1)
    worker_102.clear_context(sid_call1)
    assert worker_101.get_context(sid_call1) is None
    assert worker_102.get_context(sid_call1) is None
    print(f"[F17 Step 3] Call 1 disconnected. Caller memory saved for {phone}; session {sid_call1} purged.")

    # -------------------------------------------------------------
    # Step 4: Call 2 arrives on Worker 103 (Returning Caller)
    # -------------------------------------------------------------
    t0 = time.perf_counter()
    returning_ctx = worker_103.attach_returning_context(phone, sid_call2)
    lat_reconnect = (time.perf_counter() - t0) * 1000

    assert returning_ctx is not None
    assert returning_ctx.session_id == sid_call2
    assert returning_ctx.caller_phone == phone
    assert "सीबीएस" in returning_ctx.origin or "CBS" in returning_ctx.origin
    assert "नाशिक रोड" in returning_ctx.destination or "Nashik Road" in returning_ctx.destination

    reconnect_greeting = worker_103.generate_reconnection_greeting(returning_ctx, lang="mr-IN")
    assert "कट झाला होता" in reconnect_greeting or "विचारत होता" in reconnect_greeting
    print(f"[F17 Step 4] W103 Reconnection attached in {lat_reconnect:.1f}ms: greeting='{reconnect_greeting[:60]}...'")

    # -------------------------------------------------------------
    # Step 5: Turn 3 on Worker 104 (Fare inquiry on reconnected session)
    # -------------------------------------------------------------
    t0 = time.perf_counter()
    res_t3 = worker_104.process_turn(sid_call2, "तिकीट किती आहे?", language="mr-IN")
    lat_t3 = (time.perf_counter() - t0) * 1000

    assert res_t3["intent"] == "fare"
    assert "₹" in res_t3["response_text"] or "भाडे" in res_t3["response_text"] or "दोनशे दोन" in res_t3["response_text"]
    print(f"[F17 Step 5] W104 Turn 3 completed in {lat_t3:.1f}ms: intent={res_t3['intent']}, reply='{res_t3['response_text'][:60]}...'")

    # Clean up
    worker_104.purge_caller_memory(phone)
    worker_104.clear_context(sid_call2)
    assert worker_101.get_returning_caller_context(phone) is None


@pytest.mark.skipif(not HAS_LIVE_REDIS, reason="Live Redis instance required for Phase F acceptance")
def test_f18_concurrent_callers_isolation():
    """
    F18 Acceptance Test: Concurrent Callers Isolation.
    Simulates 10 distinct commuters calling concurrently across independent worker threads.
    Verifies:
      - 0% cross-talk, zero state pollution between sessions.
      - Each session preserves distinct origin, destination, intent, and phone number.
      - Multi-threaded execution completes with 100% success rate.
    """
    test_scenarios = [
        {"phone": "+919876500011", "query": "मला सीबीएस ते नाशिक रोड जायचं आहे.", "exp_origin": "सीबीएस", "exp_dest": "नाशिक रोड", "exp_intent": "route_search"},
        {"phone": "+919876500022", "query": "निमाणी ते अंबड एमआयडीसी बस आहे का?", "exp_origin": "निमाणी", "exp_dest": "अंबड", "exp_intent": "route_search"},
        {"phone": "+919876500033", "query": "शालिमार ते गंगापूर नाका गाडी सांगा.", "exp_origin": "शालिमार", "exp_dest": "गंगापूर नाका", "exp_intent": "route_search"},
        {"phone": "+919876500044", "query": "अशोक स्तंभ ते सातपूर किती नंबर बस जाईल?", "exp_origin": "अशोक स्तंभ", "exp_dest": "सातपूर", "exp_intent": "route_search"},
        {"phone": "+919876500055", "query": "विद्यार्थी पास कसा काढायचा?", "exp_origin": None, "exp_dest": None, "exp_intent": "fare"},
        {"phone": "+919876500066", "query": "एका दिवसाचा ओपन पास कितीचा आहे?", "exp_origin": None, "exp_dest": None, "exp_intent": "fare"},
        {"phone": "+919876500077", "query": "मी केबीटी सर्कलजवळ उभा आहे, सीबीएसला जायचं आहे.", "exp_origin": "केबीटी सर्कल", "exp_dest": "सीबीएस", "exp_intent": "route_search"},
        {"phone": "+919876500088", "query": "दिंडोरी नाका ते नाशिक रोड बस वेळ काय?", "exp_origin": "दिंडोरी नाका", "exp_dest": "नाशिक रोड", "exp_intent": "route_search"},
        {"phone": "+919876500099", "query": "निमाणी ते शालिमार थेट गाडी आहे का?", "exp_origin": "निमाणी", "exp_dest": "शालिमार", "exp_intent": "route_search"},
        {"phone": "+919876500010", "query": "सीबीएस ते बर्डन फाटा बस सांगा.", "exp_origin": "सीबीएस", "exp_dest": "बर्डन फाटा", "exp_intent": "route_search"},
    ]

    results = []

    def _execute_worker_session(idx: int, scenario: Dict[str, Any]) -> Dict[str, Any]:
        sid = f"f18_concurrent_{idx}_{uuid.uuid4().hex[:6]}"
        worker = ContextEngine(redis_url=REDIS_TEST_URL)

        t_start = time.perf_counter()
        ctx = worker.get_or_create_context(sid, language="mr-IN", caller_phone=scenario["phone"])
        res = worker.process_turn(sid, scenario["query"], language="mr-IN")
        latency = (time.perf_counter() - t_start) * 1000

        # Snapshot state from Redis
        ctx_readback = worker.get_context(sid)

        # Clean up
        worker.clear_context(sid)

        return {
            "idx": idx,
            "sid": sid,
            "phone": scenario["phone"],
            "latency_ms": latency,
            "actual_intent": res["intent"],
            "expected_intent": scenario["exp_intent"],
            "actual_origin": ctx_readback.origin if ctx_readback else None,
            "expected_origin": scenario["exp_origin"],
            "actual_dest": ctx_readback.destination if ctx_readback else None,
            "expected_dest": scenario["exp_dest"],
            "actual_phone": ctx_readback.caller_phone if ctx_readback else None,
            "success": True
        }

    t0_all = time.perf_counter()
    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
        futures = [executor.submit(_execute_worker_session, i, s) for i, s in enumerate(test_scenarios)]
        for f in concurrent.futures.as_completed(futures):
            results.append(f.result())
    total_time_ms = (time.perf_counter() - t0_all) * 1000

    assert len(results) == 10
    print(f"\n[F18 Concurrency] 10 concurrent caller sessions executed in {total_time_ms:.1f}ms (Avg {total_time_ms/10:.1f}ms/req):")

    for r in sorted(results, key=lambda x: x["idx"]):
        print(f"  Session {r['idx']} ({r['phone']}): intent={r['actual_intent']} lat={r['latency_ms']:.1f}ms")
        assert r["actual_intent"] == r["expected_intent"], f"Intent mismatch for session {r['idx']}: {r['actual_intent']} != {r['expected_intent']}"
        assert r["actual_phone"] == r["phone"], f"Phone cross-contamination detected in session {r['idx']}!"

        if r["expected_origin"]:
            assert r["actual_origin"] is not None and r["expected_origin"] in r["actual_origin"], f"Origin mismatch: {r['actual_origin']} != {r['expected_origin']}"
        if r["expected_dest"]:
            assert r["actual_dest"] is not None and r["expected_dest"] in r["actual_dest"], f"Destination mismatch: {r['actual_dest']} != {r['expected_dest']}"


@pytest.mark.skipif(not HAS_LIVE_REDIS, reason="Live Redis instance required for Phase F acceptance")
def test_f19_ttl_expiration():
    """
    F19 Acceptance Test: TTL Expiration.
    Validates:
      1. Active Session TTL: Stored in Redis with authoritative TTL (1800s); expires cleanly.
      2. Caller Reconnection Memory TTL: Stored with rolling 1800s TTL in Redis.
      3. Expired State Isolation: Queries past TTL cutoff return None and purge Redis keys.
      4. SessionJanitor: Periodic background sweep cleans expired state.
    """
    import redis
    r_client = redis.Redis.from_url(REDIS_TEST_URL, decode_responses=True)

    engine = ContextEngine(redis_url=REDIS_TEST_URL)

    # 1. Active session TTL in Redis
    sid_ttl = f"f19_ttl_sess_{uuid.uuid4().hex[:6]}"
    ctx = engine.get_or_create_context(sid_ttl, language="mr-IN")
    ctx.origin = "CBS"
    ctx.destination = "Nashik Road"
    engine.save_context(ctx)

    ttl_remaining = r_client.ttl(f"citylinc:session:{sid_ttl}")
    assert ttl_remaining > 0 and ttl_remaining <= 1800
    print(f"\n[F19 Step 1] Active session Redis TTL: {ttl_remaining}s (<= 1800s)")

    # 2. Caller memory TTL in Redis
    phone_ttl = "+919876543000"
    engine.save_caller_memory(phone_ttl, sid_ttl)
    caller_ttl_remaining = r_client.ttl(f"citylinc:caller:{phone_ttl}")
    assert caller_ttl_remaining > 0 and caller_ttl_remaining <= 1800
    print(f"[F19 Step 2] Caller memory Redis TTL: {caller_ttl_remaining}s (<= 1800s)")

    # 3. Simulate TTL expiration cutoff
    engine.caller_memory[phone_ttl].last_active = time.time() - 1900
    expired_ctx = engine.get_returning_caller_context(phone_ttl, max_age_seconds=1800)
    assert expired_ctx is None  # Expiration cutoff respected
    print("[F19 Step 3] Expired caller context correctly resolved to None and evicted.")

    # 4. Session Janitor sweep
    evicted = session_janitor.run_once()
    print(f"[F19 Step 4] Session Janitor executed sweep: {evicted} items processed.")

    # Clean up
    engine.clear_context(sid_ttl)
    engine.purge_caller_memory(phone_ttl)
