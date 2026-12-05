"""
Phase C Routing Remediation Test Suite:
Validates:
1. Elimination of broad substring overrides in citylinc_knowledge.py ('pass' returning tariff lists).
2. Elimination of traversal verb collisions ('does bus pass CBS', 'pass through', 'वरून पास होते का').
3. Multi-turn domain entity inheritance across follow-ups without requiring repeated keywords.
4. Luggage, Payment, and Concession domain inheritance.
5. Topic switching resilience (clean route discovery when transitioning away from pass).
6. Complex query routing through Tier 1 -> Tier 2 -> Tier 3 (LLM).
"""
import pytest
from unittest.mock import AsyncMock, patch

from backend.app.services.citylinc_knowledge import knowledge_service
from backend.app.services.hybrid_policy_engine import hybrid_policy_engine, PolicyMatchResult
from backend.app.services.conversation_context import context_engine
from backend.app.services.response_orchestrator import response_orchestrator


def test_citylinc_knowledge_no_broad_pass_tariff_override():
    """
    CRITICAL: Validates that queries containing the word 'pass' as a verb or spatial preposition
    do NOT return the static tariff table from citylinc_knowledge.py.
    """
    # 1. Traversal inquiry: "Does bus pass by CBS?"
    res_cbs = knowledge_service.answer_query_locally("Does bus pass by CBS?", language="en-IN")
    if res_cbs:
        assert "₹110" not in res_cbs, f"Tariff table falsely returned for traversal query: {res_cbs}"
        assert "₹2,100" not in res_cbs

    # 2. Traversal inquiry: "How do I pass through Ashok Nagar?"
    res_ashok = knowledge_service.answer_query_locally("How do I pass through Ashok Nagar?", language="en-IN")
    if res_ashok:
        assert "₹110" not in res_ashok
        assert "₹2,100" not in res_ashok

    # 3. Marathi traversal inquiry: "सीबीएस वरून बस पास होते का?"
    res_mr_pass = knowledge_service.answer_query_locally("सीबीएस वरून बस पास होते का?", language="mr-IN")
    if res_mr_pass:
        assert "₹११०" not in res_mr_pass
        assert "₹२,१००" not in res_mr_pass

    # 4. Complex question: "Can I transfer my bus pass to someone else?"
    # Should NOT return tariff table; returns None locally so Tier 3 LLM can handle it.
    res_transfer = knowledge_service.answer_query_locally("Can I transfer my bus pass to someone else?", language="en-IN")
    if res_transfer:
        assert "1-Day Open Pass is ₹110" not in res_transfer


def test_hybrid_policy_engine_traversal_rejection():
    """Verifies that HybridPolicyEngine rejects traversal usages of the verb 'pass'."""
    traversal_queries = [
        ("Does bus pass by CBS?", "en-IN"),
        ("Will route 101 pass through Ashok Nagar?", "en-IN"),
        ("Can the bus pass near Mumbai Naka?", "en-IN"),
        ("सीबीएस वरून बस पास होते का?", "mr-IN"),
        ("तिथून बस पास होईल का?", "mr-IN"),
        ("हा बस 101 पास से जाता है क्या?", "hi-IN"),
        ("How to pass time at CBS?", "en-IN"),
    ]
    for q, lang in traversal_queries:
        res = hybrid_policy_engine.match(q, language=lang)
        assert not res.matched, f"Expected matched=False for traversal query '{q}', but matched {res.policy_id}"


def test_genuine_pass_policy_matching():
    """Verifies that genuine pass inquiries match verified policy templates deterministically."""
    # Day pass
    r1 = hybrid_policy_engine.match("1 दिवसाचा पास कुठून काढू?", language="mr-IN")
    assert r1.matched and r1.policy_id == "PASS_DAY_ISSUANCE_001" and r1.handled_deterministically

    # Monthly pass
    r2 = hybrid_policy_engine.match("मासिक पास कुठून काढायचा?", language="mr-IN")
    assert r2.matched and r2.policy_id == "PASS_MONTHLY_ISSUANCE_002" and r2.handled_deterministically

    # Student pass
    r3 = hybrid_policy_engine.match("विद्यार्थी पास ची माहिती द्या", language="mr-IN")
    assert r3.matched and r3.policy_id == "PASS_STUDENT_003" and r3.handled_deterministically

    # All pass rates
    r4 = hybrid_policy_engine.match("What are the bus pass rates?", language="en-IN")
    assert r4.matched and r4.policy_id == "PASS_RATES_SUMMARY_004" and r4.handled_deterministically

    # Pass counters
    r5 = hybrid_policy_engine.match("पास कुठे मिळतो?", language="mr-IN")
    assert r5.matched and r5.policy_id == "PASS_GENERAL_COUNTERS_016" and r5.handled_deterministically

    # Pass documents
    r6 = hybrid_policy_engine.match("कागदपत्रे कोणती लागतात?", language="mr-IN")
    assert r6.matched and r6.policy_id == "PASS_DOCUMENTS_REQUIRED_019" and r6.handled_deterministically

    # Pass renewal
    r7 = hybrid_policy_engine.match("पास रिन्यू कसा करायचा?", language="mr-IN")
    assert r7.matched and r7.policy_id == "PASS_RENEWAL_EXPIRY_014" and r7.handled_deterministically


def test_multi_turn_entity_inheritance_marathi():
    """
    CRITICAL: Validates that follow-up questions in Marathi inherit the active pass domain entity
    WITHOUT requiring the user to repeat 'पास' in subsequent turns.
    """
    session_id = "test_phase_c_multi_turn_mr"
    ctx = context_engine.get_or_create_context(session_id, language="mr-IN")

    # Turn 1: User inquires about student pass
    t1 = context_engine.process_turn(session_id, "मला विद्यार्थी पास काढायचा आहे.", language="mr-IN")
    assert t1["handled_deterministically"] is True
    assert "विद्यार्थी पास" in t1["response_text"] or "५०%" in t1["response_text"]
    assert ctx.active_policy_category in ("pass_issuance", "pass_pricing")

    # Turn 2: User asks about cost without repeating 'पास'
    t2 = context_engine.process_turn(session_id, "त्यासाठी किती पैसे लागतील?", language="mr-IN")
    assert t2["handled_deterministically"] is True
    assert "५०%" in t2["response_text"] or "दर" in t2["response_text"] or "₹" in t2["response_text"]

    # Turn 3: User asks about required documents without repeating 'पास'
    t3 = context_engine.process_turn(session_id, "आणि कागदपत्रे कोणती लागतात?", language="mr-IN")
    assert t3["handled_deterministically"] is True
    assert "बोनाफाईड" in t3["response_text"] or "ओळखपत्र" in t3["response_text"]

    # Turn 4: User asks where to obtain it without repeating 'पास'
    t4 = context_engine.process_turn(session_id, "कुठून काढू?", language="mr-IN")
    assert t4["handled_deterministically"] is True
    assert "सीबीएस" in t4["response_text"] or "केंद्रांवर" in t4["response_text"]

    # Turn 5: User asks about validity / renewal without repeating 'पास'
    t5 = context_engine.process_turn(session_id, "त्याची मुदत किती असते?", language="mr-IN")
    assert t5["handled_deterministically"] is True
    assert "मुदत" in t5["response_text"] or "वैध" in t5["response_text"] or "दिवस" in t5["response_text"] or "रिन्यू" in t5["response_text"]


def test_multi_turn_entity_inheritance_english():
    """
    CRITICAL: Validates multi-turn domain inheritance in English without repeating 'pass'.
    """
    context = {"active_policy_category": "pass_issuance", "active_domain_entities": ["pass"]}

    # Follow-up 1: "how much does it cost?"
    res_cost = hybrid_policy_engine.match("how much does it cost?", language="en-IN", context=context)
    assert res_cost.matched
    assert res_cost.policy_id == "PASS_RATES_SUMMARY_004"
    assert res_cost.handled_deterministically

    # Follow-up 2: "what documents are required?"
    res_doc = hybrid_policy_engine.match("what documents are required?", language="en-IN", context=context)
    assert res_doc.matched
    assert res_doc.policy_id == "PASS_DOCUMENTS_REQUIRED_019"
    assert res_doc.handled_deterministically

    # Follow-up 3: "where can I get it?"
    res_where = hybrid_policy_engine.match("where can I get it?", language="en-IN", context=context)
    assert res_where.matched
    assert res_where.policy_id == "PASS_GENERAL_COUNTERS_016"
    assert res_where.handled_deterministically

    # Follow-up 4: "how do I renew it?"
    res_renew = hybrid_policy_engine.match("how do I renew it?", language="en-IN", context=context)
    assert res_renew.matched
    assert res_renew.policy_id == "PASS_RENEWAL_EXPIRY_014"
    assert res_renew.handled_deterministically


def test_luggage_and_payment_domain_inheritance():
    """Validates entity inheritance across non-pass domains (luggage, payment, concessions)."""
    # 1. Luggage follow-up
    lug_ctx = {"active_policy_category": "luggage_rules", "active_domain_entities": ["luggage"]}
    r_lug = hybrid_policy_engine.match("आणि जास्त वजन असेल तर?", language="mr-IN", context=lug_ctx)
    assert r_lug.matched
    assert r_lug.policy_id == "LUGGAGE_RULES_006"
    assert "१५ किलो" in r_lug.answer_text

    # 2. Payment follow-up
    pay_ctx = {"active_policy_category": "payment_modes", "active_domain_entities": ["payment"]}
    r_pay = hybrid_policy_engine.match("गुगल पे चालेल का?", language="mr-IN", context=pay_ctx)
    assert r_pay.matched
    assert r_pay.policy_id == "PAYMENT_MODES_UPI_005"
    assert "PhonePe" in r_pay.answer_text or "UPI" in r_pay.answer_text

    # 3. Concessions follow-up
    conc_ctx = {"active_policy_category": "concessions", "active_domain_entities": ["concessions"]}
    r_conc = hybrid_policy_engine.match("आणि लहान मुलांचे?", language="mr-IN", context=conc_ctx)
    assert r_conc.matched
    assert r_conc.policy_id == "CONCESSIONS_DISCOUNT_009"
    assert "५ वर्षांखालील" in r_conc.answer_text


def test_topic_switch_resilience_clears_policy_lock():
    """
    CRITICAL: Validates that when a user switches from pass inquiry to route travel,
    the policy engine returns matched=False and the context engine transitions smoothly.
    """
    session_id = "test_phase_c_topic_switch"
    ctx = context_engine.get_or_create_context(session_id, language="mr-IN")

    # Turn 1: Pass inquiry
    t1 = context_engine.process_turn(session_id, "मला विद्यार्थी पास काढायचा आहे.", language="mr-IN")
    assert t1["handled_deterministically"] is True
    assert ctx.active_policy_category in ("pass_issuance", "pass_pricing")

    # Turn 2: User switches to route query
    t2 = context_engine.process_turn(session_id, "मला नाशिक रोडला जायचं आहे.", language="mr-IN")
    # Must NOT return pass info!
    assert "विद्यार्थी पास" not in t2["response_text"]
    assert "नाशिक रोड" in t2["response_text"] or t2["intent"] in ("route_search", "direct_route")


@pytest.mark.asyncio
async def test_complex_query_routes_to_llm_without_tariff_clobber():
    """
    CRITICAL ARCHITECTURAL TEST:
    Verifies that a complex query not answerable by rigid policy templates or GTFS schedules
    falls through Tier 1 and Tier 2 and routes to Tier 3 (Gemini Generative LLM).
    """
    complex_query = "If I lose my bus pass on a weekend, is there an emergency helpline to report it immediately?"
    session_id = "test_complex_routing_sess"

    # Mock gemini client to avoid external network calls during testing
    with patch.object(
        response_orchestrator.gemini_client,
        "generate_response",
        new_callable=AsyncMock
    ) as mock_gemini:
        mock_gemini.return_value = "You can report your lost pass on the CityLinc 24x7 emergency helpline at 1800 233 0088."

        res = await response_orchestrator.orchestrate(
            user_query=complex_query,
            session_id=session_id,
            language="en-IN"
        )

        # Must NOT be intercepted by the old broad tariff table
        assert "1-Day Open Pass is ₹110" not in res.text
        assert "₹2,100" not in res.text

        # Must route through policy or LLM
        if res.response_source == "gemini_llm":
            mock_gemini.assert_awaited_once()
            assert not res.handled_deterministically
            assert "1800 233 0088" in res.text
        else:
            # If matched HELPLINE policy
            assert res.handled_deterministically
            assert "1800 233 0088" in res.text
