"""
Phase F: Real-Call Conversational Acceptance & Routing Failure-Injection Suite (F01-F08)
Author: Agent Router (@router)
Date: November 29, 2026

Validates:
  F01: Marathi route search (CBS to Nimani)
  F02: Pass fare inquiry (1-day pass rate)
  F03: Pass documents required (student pass bonafide / ID)
  F04: Multi-turn follow-ups (1-day pass -> where to buy conductor inheritance)
  F05: Multi-turn ambiguous inquiry (student pass -> pricing follow-up)
  F06: Context switching (monthly pass -> Nashik Road to Trimbakeshwar route search)
  F07: Context switching (route search -> verified hospital count)
  F08: Mid-conversation negation & correction (Satpur -> Indira Nagar)
"""

import time
import pytest
from typing import Dict, Any, List

from backend.app.services.conversation_context import context_engine


def test_f01_marathi_route_search():
    """F01: Conversational Acceptance - Marathi route search."""
    session_id = "test_phase_f_f01_route"
    query = "मला सीबीएस वरून निमाणीला जायचं आहे, कोणती बस आहे?"
    
    t0 = time.perf_counter()
    res = context_engine.process_turn(session_id, query, language="mr-IN")
    latency_ms = (time.perf_counter() - t0) * 1000.0
    
    ctx = context_engine.get_or_create_context(session_id)
    
    assert res["intent"] == "route_search"
    assert res["handled_deterministically"] is True
    assert "सीबीएस" in res["response_text"] or "CBS" in res["response_text"]
    assert "निमाणी" in res["response_text"] or "Nimani" in res["response_text"]
    assert ctx.origin is not None
    assert ctx.destination is not None
    assert latency_ms < 250.0  # Tier 2 GTFS route search SLA < 250ms


def test_f02_pass_fare_inquiry():
    """F02: Conversational Acceptance - Pass fare inquiry."""
    session_id = "test_phase_f_f02_pass_fare"
    query = "१ दिवसाचा पास कितीचा आहे?"
    
    t0 = time.perf_counter()
    res = context_engine.process_turn(session_id, query, language="mr-IN")
    latency_ms = (time.perf_counter() - t0) * 1000.0
    
    ctx = context_engine.get_or_create_context(session_id)
    
    assert res["intent"] == "fare"
    assert res["handled_deterministically"] is True
    assert "११०" in res["response_text"] or "110" in res["response_text"]
    assert ctx.active_policy_category in ("pass_issuance", "pass_pricing")
    assert latency_ms < 50.0  # Tier 1 policy SLA < 50ms (typically < 3ms)


def test_f03_pass_documents_required():
    """F03: Conversational Acceptance - Pass documents inquiry."""
    session_id = "test_phase_f_f03_docs"
    query = "विद्यार्थी पाससाठी काय कागदपत्रे लागतात?"
    
    t0 = time.perf_counter()
    res = context_engine.process_turn(session_id, query, language="mr-IN")
    latency_ms = (time.perf_counter() - t0) * 1000.0
    
    ctx = context_engine.get_or_create_context(session_id)
    
    assert res["intent"] == "fare"
    assert res["handled_deterministically"] is True
    assert "कागदपत्र" in res["response_text"] or "बोनाफाईड" in res["response_text"] or "ओळखपत्र" in res["response_text"]
    assert "student" in ctx.active_domain_entities or "pass_issuance" in ctx.active_domain_entities
    assert latency_ms < 50.0


def test_f04_multi_turn_followup_inheritance():
    """F04: Conversational Acceptance - Multi-turn follow-up with domain entity inheritance."""
    session_id = "test_phase_f_f04_inheritance"
    
    # Turn 1: Establish 1-day pass domain
    res1 = context_engine.process_turn(session_id, "मला १ दिवसाचा पास काढायचा आहे.", language="mr-IN")
    assert "११०" in res1["response_text"] or "110" in res1["response_text"]
    
    # Turn 2: Follow-up without repeating 'पास'
    t0 = time.perf_counter()
    res2 = context_engine.process_turn(session_id, "तो कुठून काढू?", language="mr-IN")
    latency_ms = (time.perf_counter() - t0) * 1000.0
    
    ctx = context_engine.get_or_create_context(session_id)
    
    assert res2["intent"] == "fare"
    assert res2["handled_deterministically"] is True
    assert "वाहक" in res2["response_text"] or "कंडक्टर" in res2["response_text"] or "काउंटर" in res2["response_text"]
    assert any(e in ctx.active_domain_entities for e in ("day_pass", "day_pass_issuance", "1_day"))
    assert latency_ms < 50.0


def test_f05_multi_turn_ambiguity_followup():
    """F05: Conversational Acceptance - Multi-turn ambiguous follow-up."""
    session_id = "test_phase_f_f05_ambiguity"
    
    # Turn 1: Establish student pass context
    res1 = context_engine.process_turn(session_id, "कॉलेजसाठी विद्यार्थी पास कसा मिळेल?", language="mr-IN")
    assert "विद्यार्थी" in res1["response_text"] or "५०%" in res1["response_text"]
    
    # Turn 2: Ambiguous pricing follow-up ("How much money for that?")
    t0 = time.perf_counter()
    res2 = context_engine.process_turn(session_id, "आणि त्यासाठी किती पैसे लागतील?", language="mr-IN")
    latency_ms = (time.perf_counter() - t0) * 1000.0
    
    ctx = context_engine.get_or_create_context(session_id)
    
    assert res2["intent"] == "fare"
    assert res2["handled_deterministically"] is True
    # Resolves student discount or rates
    assert "५०%" in res2["response_text"] or "सवलत" in res2["response_text"] or "विद्यार्थी" in res2["response_text"]
    assert "student" in ctx.active_domain_entities
    assert latency_ms < 50.0


def test_f06_context_switching_pass_to_route():
    """F06: Conversational Acceptance - Context switching from pass to route search."""
    session_id = "test_phase_f_f06_switch_pass_route"
    
    # Turn 1: Monthly pass context
    res1 = context_engine.process_turn(session_id, "मासिक पास कसा काढायचा?", language="mr-IN")
    assert res1["intent"] == "fare"
    
    # Turn 2: Switch to route search
    t0 = time.perf_counter()
    res2 = context_engine.process_turn(
        session_id,
        "ठीक आहे, मला नाशिक रोड ते त्र्यंबकेश्वर बस कधी आहे ते सांगा.",
        language="mr-IN"
    )
    latency_ms = (time.perf_counter() - t0) * 1000.0
    
    ctx = context_engine.get_or_create_context(session_id)
    
    assert res2["intent"] == "route_search"
    assert res2["handled_deterministically"] is True
    assert "नाशिक रोड" in res2["response_text"] or "Nashik Road" in res2["response_text"]
    assert "त्र्यंबकेश्वर" in res2["response_text"] or "Trambkeshwar" in res2["response_text"]
    assert latency_ms < 250.0


def test_f07_context_switching_route_to_hospital():
    """F07: Conversational Acceptance - Context switching from route search to hospital count."""
    session_id = "test_phase_f_f07_switch_route_hospital"
    
    # Turn 1: Route search
    res1 = context_engine.process_turn(session_id, "सीबीएस ते निमाणी बस सांगा.", language="mr-IN")
    assert res1["intent"] == "route_search"
    
    # Turn 2: Switch to general knowledge / hospital count
    t0 = time.perf_counter()
    res2 = context_engine.process_turn(
        session_id,
        "नाशिकमध्ये सिटीलिंक बसशी जोडलेली किती हॉस्पिटल्स आहेत?",
        language="mr-IN"
    )
    latency_ms = (time.perf_counter() - t0) * 1000.0
    
    ctx = context_engine.get_or_create_context(session_id)
    
    assert res2["intent"] == "hospital_count"
    assert res2["handled_deterministically"] is True
    assert "रुग्णालये" in res2["response_text"] or "hospital" in res2["response_text"].lower()
    assert latency_ms < 50.0


def test_f08_mid_turn_negation_and_correction():
    """F08: Conversational Acceptance - Mid-turn negation and destination correction."""
    session_id = "test_phase_f_f08_negation"
    
    # Turn 1: Initial destination
    res1 = context_engine.process_turn(session_id, "मला सातपूरला जायचं आहे.", language="mr-IN")
    assert "सातपूर" in res1["response_text"] or "Satpur" in res1["response_text"]
    
    # Turn 2: Negate and update destination
    t0 = time.perf_counter()
    res2 = context_engine.process_turn(
        session_id,
        "नाही सातपूर नको, मला इंदिरानगरला जायचं आहे.",
        language="mr-IN"
    )
    latency_ms = (time.perf_counter() - t0) * 1000.0
    
    ctx = context_engine.get_or_create_context(session_id)
    
    assert res2["intent"] == "route_search"
    assert res2["handled_deterministically"] is True
    assert "इंदिरानगर" in res2["response_text"] or "Indira Nagar" in res2["response_text"]
    assert "इंदिरानगर" in ctx.destination or "Indira Nagar" in str(ctx.destination_display)
    assert latency_ms < 100.0


def run_phase_f_benchmarks() -> List[Dict[str, Any]]:
    """Runs all F01-F08 test scenarios, capturing latencies, routing decisions, and context states."""
    scenarios = [
        {
            "id": "F01",
            "name": "Marathi Route Search",
            "turns": [
                ("मला सीबीएस वरून निमाणीला जायचं आहे, कोणती बस आहे?", "mr-IN")
            ],
            "expected_intent": "route_search",
            "tier": "Tier 2 (GTFS Route Engine)"
        },
        {
            "id": "F02",
            "name": "Pass Fare Inquiry",
            "turns": [
                ("१ दिवसाचा पास कितीचा आहे?", "mr-IN")
            ],
            "expected_intent": "fare",
            "tier": "Tier 1 (HybridPolicyEngine)"
        },
        {
            "id": "F03",
            "name": "Pass Documents Required",
            "turns": [
                ("विद्यार्थी पाससाठी काय कागदपत्रे लागतात?", "mr-IN")
            ],
            "expected_intent": "fare",
            "tier": "Tier 1 (HybridPolicyEngine)"
        },
        {
            "id": "F04",
            "name": "Multi-Turn Entity Inheritance",
            "turns": [
                ("मला १ दिवसाचा पास काढायचा आहे.", "mr-IN"),
                ("तो कुठून काढू?", "mr-IN")
            ],
            "expected_intent": "fare",
            "tier": "Tier 1 (HybridPolicyEngine - Multi-Turn)"
        },
        {
            "id": "F05",
            "name": "Multi-Turn Ambiguous Follow-Up",
            "turns": [
                ("कॉलेजसाठी विद्यार्थी पास कसा मिळेल?", "mr-IN"),
                ("आणि त्यासाठी किती पैसे लागतील?", "mr-IN")
            ],
            "expected_intent": "fare",
            "tier": "Tier 1 (HybridPolicyEngine - Concession Boost)"
        },
        {
            "id": "F06",
            "name": "Context Switching: Pass -> Route",
            "turns": [
                ("मासिक पास कसा काढायचा?", "mr-IN"),
                ("ठीक आहे, मला नाशिक रोड ते त्र्यंबकेश्वर बस कधी आहे ते सांगा.", "mr-IN")
            ],
            "expected_intent": "route_search",
            "tier": "Tier 2 (GTFS Route Engine - Switch)"
        },
        {
            "id": "F07",
            "name": "Context Switching: Route -> Hospital",
            "turns": [
                ("सीबीएस ते निमाणी बस सांगा.", "mr-IN"),
                ("नाशिकमध्ये सिटीलिंक बसशी जोडलेली किती हॉस्पिटल्स आहेत?", "mr-IN")
            ],
            "expected_intent": "hospital_count",
            "tier": "Tier 2 (Location Intelligence)"
        },
        {
            "id": "F08",
            "name": "Mid-Conversation Correction / Negation",
            "turns": [
                ("मला सातपूरला जायचं आहे.", "mr-IN"),
                ("नाही सातपूर नको, मला इंदिरानगरला जायचं आहे.", "mr-IN")
            ],
            "expected_intent": "route_search",
            "tier": "Tier 2 (Correction & GTFS Search)"
        }
    ]
    
    results = []
    for sc in scenarios:
        sid = f"bench_{sc['id'].lower()}"
        last_res = None
        last_latency = 0.0
        
        for q, l in sc["turns"]:
            t0 = time.perf_counter()
            last_res = context_engine.process_turn(sid, q, language=l)
            last_latency = (time.perf_counter() - t0) * 1000.0
            
        ctx = context_engine.get_or_create_context(sid)
        is_pass = (last_res.get("intent") == sc["expected_intent"]) and last_res.get("handled_deterministically", False)
        
        results.append({
            "test_id": sc["id"],
            "name": sc["name"],
            "query": sc["turns"][-1][0],
            "latency_ms": round(last_latency, 2),
            "tier": sc["tier"],
            "intent": last_res.get("intent"),
            "handled_deterministically": last_res.get("handled_deterministically"),
            "active_category": ctx.active_policy_category,
            "active_entities": ctx.active_domain_entities,
            "origin": ctx.origin,
            "destination": ctx.destination,
            "status": "PASS" if is_pass else "FAIL",
            "snippet": last_res.get("response_text", "")[:75]
        })
    return results


if __name__ == "__main__":
    benchmark_data = run_phase_f_benchmarks()
    print("\n=== Phase F Execution Tracker (F01-F08) ===")
    print(f"{'ID':<5} | {'Scenario Name':<32} | {'Latency':<9} | {'Intent':<15} | {'Tier':<35} | {'Status'}")
    print("-" * 115)
    for r in benchmark_data:
        print(f"{r['test_id']:<5} | {r['name']:<32} | {r['latency_ms']:>6.2f} ms | {r['intent']:<15} | {r['tier']:<35} | {r['status']}")
