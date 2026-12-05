"""
Automated Test Suite for Phase H3: Safe Degraded Mode & Anti-Hallucination Guardrails.
Covers:
1. Anaphoric follow-up missing context detection (never call LLM to guess/hallucinate).
2. Localized polite recovery prompts across Marathi (mr-IN), Hindi (hi-IN), and English (en-IN).
3. Active context preservation (anaphoric queries with valid context continue to resolve).
4. Generative LLM timeout/failure fallback to localized technical recovery prompt.
5. Telephony error boundary recovery prompt availability.
"""
import pytest
from unittest.mock import AsyncMock, patch

from backend.app.services.response_orchestrator import (
    response_orchestrator,
    is_anaphoric_follow_up,
    DEGRADED_CONTEXT_RECOVERY_PROMPTS,
    DEGRADED_TECHNICAL_ERROR_PROMPTS
)
from backend.app.services.conversation_context import context_engine


def test_is_anaphoric_follow_up_detection():
    """Verify anaphoric and context-dependent queries are detected across all 3 languages."""
    # Marathi anaphora
    assert is_anaphoric_follow_up("त्यासाठी काय कागदपत्रे लागतील?", "mr-IN") is True
    assert is_anaphoric_follow_up("तो कुठून काढू?", "mr-IN") is True
    assert is_anaphoric_follow_up("पुढची बस कधी येईल?", "mr-IN") is True
    assert is_anaphoric_follow_up("भाडे किती आहे?", "mr-IN") is True

    # Hindi anaphora
    assert is_anaphoric_follow_up("उसके लिए क्या चाहिए?", "hi-IN") is True
    assert is_anaphoric_follow_up("अगली बस कब आएगी?", "hi-IN") is True
    assert is_anaphoric_follow_up("किराया कितना है?", "hi-IN") is True

    # English anaphora
    assert is_anaphoric_follow_up("what documents are needed for that?", "en-IN") is True
    assert is_anaphoric_follow_up("when does it leave?", "en-IN") is True
    assert is_anaphoric_follow_up("how much is it?", "en-IN") is True

    # Self-contained direct queries should NOT be flagged as anaphoric follow-ups
    assert is_anaphoric_follow_up("सीबीएस ते नाशिक रोड", "mr-IN") is False
    assert is_anaphoric_follow_up("101 नंबर बस", "mr-IN") is False
    assert is_anaphoric_follow_up("bus from CBS to Nashik Road", "en-IN") is False


@pytest.mark.asyncio
async def test_anaphoric_query_without_context_enters_degraded_recovery_marathi():
    """Verify that follow-up query with missing context never invokes LLM and returns recovery prompt."""
    with patch.object(response_orchestrator.gemini_client, "generate_response", new_callable=AsyncMock) as mock_llm:
        sid = "test_degraded_anaphora_mr"
        res = await response_orchestrator.orchestrate(
            user_query="त्यासाठी काय करावे लागेल?",
            session_id=sid,
            language="mr-IN",
            conversation_history=[],
            context_data={}
        )

        # Invariant 1: Generative LLM must NEVER be called to guess missing context
        mock_llm.assert_not_called()

        # Invariant 2: Degraded recovery response must be returned
        assert res.response_source == "degraded_recovery"
        assert res.handled_deterministically is True
        assert res.intent == "degraded_context_recovery"
        assert "संदर्भ समजला नाही" in res.text
        assert "कोणत्या थांब्यावरून कुठे जायचे आहे" in res.text


@pytest.mark.asyncio
async def test_anaphoric_query_without_context_enters_degraded_recovery_hindi_and_english():
    """Verify degraded context recovery prompts in Hindi and English."""
    with patch.object(response_orchestrator.gemini_client, "generate_response", new_callable=AsyncMock) as mock_llm:
        # Hindi
        res_hi = await response_orchestrator.orchestrate(
            user_query="उसके लिए क्या करना होगा?",
            session_id="test_degraded_anaphora_hi",
            language="hi-IN",
            conversation_history=[],
            context_data={}
        )
        assert res_hi.response_source == "degraded_recovery"
        assert "पुराना संदर्भ उपलब्ध नहीं है" in res_hi.text

        # English
        res_en = await response_orchestrator.orchestrate(
            user_query="what should I do for that?",
            session_id="test_degraded_anaphora_en",
            language="en-IN",
            conversation_history=[],
            context_data={}
        )
        assert res_en.response_source == "degraded_recovery"
        assert "previous context is not available" in res_en.text
        mock_llm.assert_not_called()


@pytest.mark.asyncio
async def test_anaphoric_query_WITH_context_resolves_normally():
    """Verify that anaphoric queries WITH active context continue to resolve deterministically via Tier 1."""
    sid = "test_active_context_anaphora"
    ctx = context_engine.get_or_create_context(sid, language="mr-IN")
    ctx.active_policy_category = "pass_issuance"
    ctx.active_domain_entities = ["student_pass", "fare"]
    context_engine.save_context(ctx)

    res = await response_orchestrator.orchestrate(
        user_query="त्यासाठी काय कागदपत्रे लागतील?",
        session_id=sid,
        language="mr-IN"
    )

    # With active context, Tier 1 policy engine matches document rules
    assert res.response_source == "policy_template"
    assert res.handled_deterministically is True
    assert any(term in res.text for term in ["कागदपत्र", "बोनाफाईड", "आधार", "फोटो"])


@pytest.mark.asyncio
async def test_llm_failure_triggers_polite_technical_recovery_prompt():
    """Verify that LLM timeout or exception returns polite localized recovery prompt."""
    with patch.object(response_orchestrator.gemini_client, "generate_response", side_effect=Exception("Simulated Timeout")):
        res = await response_orchestrator.orchestrate(
            user_query="नाशिकमधील पर्यटन स्थळांबद्दल काही माहिती आहे का?",
            session_id="test_llm_fail_sess",
            language="mr-IN"
        )

        assert res.response_source == "degraded_recovery"
        assert res.intent == "degraded_llm_recovery"
        assert "तांत्रिक अडचणीमुळे" in res.text
        assert "कृपया तुमचा प्रश्न पुन्हा विचारा" in res.text


def test_localized_prompts_completeness():
    """Verify all 3 languages have complete degraded recovery templates."""
    for lang in ("mr-IN", "hi-IN", "en-IN"):
        assert lang in DEGRADED_CONTEXT_RECOVERY_PROMPTS
        assert len(DEGRADED_CONTEXT_RECOVERY_PROMPTS[lang]) > 30
        assert lang in DEGRADED_TECHNICAL_ERROR_PROMPTS
        assert len(DEGRADED_TECHNICAL_ERROR_PROMPTS[lang]) > 30
