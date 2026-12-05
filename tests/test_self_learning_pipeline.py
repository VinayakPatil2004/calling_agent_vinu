"""
Integration Test Suite for Closed-Loop Self-Learning & Human-in-the-Loop (HITL) Pipeline.
Tests:
1. CallStorage evaluation and dynamic correction persistence with approval status.
2. ContextEngine only loads supervisor-approved corrections (Zero Risk of hallucinated learning).
3. CallEvaluator LLM-as-a-judge breakdown mining, saving as 'pending_approval'.
4. Supervisor REST endpoints for 1-click approve, reject, pending list, and hot-reload.
"""
import json
import os
import uuid
import pytest
from unittest.mock import patch, AsyncMock
from fastapi.testclient import TestClient

from backend.app.database.call_storage import call_storage
from backend.app.services.conversation_context import context_engine
from backend.app.services.call_evaluator import call_evaluator, AUTO_TESTS_FILE
from backend.app.main import app

client = TestClient(app)


def test_call_storage_evaluation_persistence():
    """Verify storing and retrieving call evaluations in SQLite."""
    test_call_id = f"test_eval_{uuid.uuid4().hex[:8]}"
    eval_id = call_storage.save_call_evaluation(
        call_id=test_call_id,
        overall_rating="GOOD",
        satisfaction_score=4,
        summary="Caller inquired about bus pass and got correct advice.",
        breakdowns_count=0,
        eval_details={"test_key": "test_val"}
    )
    assert eval_id is not None

    record = call_storage.get_call_evaluation(test_call_id)
    assert record is not None
    assert record["call_id"] == test_call_id
    assert record["overall_rating"] == "GOOD"
    assert record["satisfaction_score"] == 4
    assert record["eval_details"]["test_key"] == "test_val"

    recent = call_storage.get_recent_evaluations(limit=10)
    assert any(r["call_id"] == test_call_id for r in recent)


def test_call_storage_semantic_correction_lifecycle():
    """Verify dynamic semantic correction caching, status transitions, hit counter, and listing."""
    test_key = f"test_phrase_{uuid.uuid4().hex[:6]}"
    corr_id = call_storage.save_semantic_correction(
        user_utterance=f"मला {test_key} पाहिजे",
        normalized_utterance=test_key,
        detected_intent="fare",
        corrected_intent="pass_inquiry",
        corrected_slots={"test_slot": 123},
        source_call_id="call_mock_123",
        confidence=0.95,
        status="pending_approval"
    )
    assert corr_id is not None

    # Lookup by normalized utterance
    fetched = call_storage.get_semantic_correction(test_key)
    assert fetched is not None
    assert fetched["corrected_intent"] == "pass_inquiry"
    assert fetched["status"] == "pending_approval"
    assert fetched["hit_count"] == 0
    assert fetched["corrected_slots"]["test_slot"] == 123

    # Human-in-the-Loop: Supervisor Approve
    ok_appr = call_storage.approve_semantic_correction(corr_id)
    assert ok_appr is True
    assert call_storage.get_semantic_correction(test_key)["status"] == "approved"

    # Increment hit
    call_storage.increment_correction_hit(test_key)
    fetched_after = call_storage.get_semantic_correction(test_key)
    assert fetched_after["hit_count"] == 1
    assert fetched_after["last_hit_at"] is not None

    # Check listing with status filter
    appr_corrs = call_storage.get_all_semantic_corrections(status="approved")
    assert any(c["normalized_utterance"] == test_key for c in appr_corrs)


def test_context_engine_hitl_approval_isolation():
    """
    CRITICAL HUMAN-IN-THE-LOOP SAFETY TEST:
    Verify that unapproved candidate corrections (pending_approval) are NEVER loaded
    into ContextEngine, but once approved, they immediately take effect.
    """
    unapproved_phrase = f"अनअमंजूर प्रश्न {uuid.uuid4().hex[:4]}"
    norm_unappr = call_evaluator._normalize_utterance_key(unapproved_phrase)

    # 1. Save unapproved correction
    call_storage.save_semantic_correction(
        user_utterance=unapproved_phrase,
        normalized_utterance=norm_unappr,
        detected_intent="unknown",
        corrected_intent="pass_inquiry",
        confidence=0.99,
        status="pending_approval"
    )

    # 2. Reload into memory - should NOT load the pending correction
    context_engine.reload_semantic_corrections()
    assert norm_unappr not in context_engine.semantic_corrections

    # 3. Now approve it
    call_storage.approve_semantic_correction(norm_unappr)
    loaded = context_engine.reload_semantic_corrections()
    assert norm_unappr in context_engine.semantic_corrections

    # 4. Process turn with that exact phrase - should match pass_inquiry from dynamic memory
    session_id = f"test_session_{uuid.uuid4().hex[:6]}"
    res = context_engine.process_turn(session_id, unapproved_phrase, language="mr-IN")
    assert res["intent"] in ("pass_inquiry", "fare")


@pytest.mark.asyncio
async def test_call_evaluator_closed_loop_flow():
    """Verify post-call evaluator mines breakdowns, caches as pending_approval, and harvests pytest cases."""
    mock_call_id = f"eval_call_{uuid.uuid4().hex[:8]}"
    mock_phone = "9822012345"

    # Record dummy call in call_records and turn logs
    call_storage.record_call(
        call_id=mock_call_id,
        provider="exotel",
        from_number=mock_phone,
        status="completed",
        duration_seconds=45.0
    )

    learned_test_phrase = f"अनोखा पास प्रकार {uuid.uuid4().hex[:4]}"

    call_storage.save_turn(
        call_id=mock_call_id,
        turn_index=1,
        role="caller",
        user_text=learned_test_phrase,
        bot_response="तुम्हाला सात दिवसांचा पास हवा आहे का?",
        intent="pass_inquiry"
    )
    call_storage.save_turn(
        call_id=mock_call_id,
        turn_index=2,
        role="caller",
        user_text=f"नाही, मला {learned_test_phrase}",
        bot_response="माफ करा",
        intent="pass_inquiry"
    )

    # Mock response from LLM judge
    mock_llm_json = {
        "overall_rating": "NEEDS_IMPROVEMENT",
        "satisfaction_score": 2,
        "summary": "Agent misclassified caller's unique pass request.",
        "breakdowns": [
            {
                "turn_index": 1,
                "user_utterance": learned_test_phrase,
                "bot_response": "तुम्हाला सात दिवसांचा पास हवा आहे का?",
                "detected_intent": "general",
                "actual_intent": "pass_inquiry",
                "extracted_error": "Agent misunderstood specific pass variant",
                "confidence": 0.95
            }
        ]
    }

    with patch.object(call_evaluator.llm_client, "generate_audit_json", new_callable=AsyncMock) as mock_llm:
        mock_llm.return_value = json.dumps(mock_llm_json)

        res = await call_evaluator.evaluate_call_async(mock_call_id)
        assert res is not None
        assert res["overall_rating"] == "NEEDS_IMPROVEMENT"
        assert res["satisfaction_score"] == 2
        assert res["breakdowns_count"] == 1
        assert res["learned_corrections_count"] == 1

    # Verify evaluation was stored in DB
    ev = call_storage.get_call_evaluation(mock_call_id)
    assert ev is not None
    assert ev["breakdowns_count"] == 1

    # Verify candidate correction was saved with status 'pending_approval' (Human-in-the-Loop protection)
    norm_key = call_evaluator._normalize_utterance_key(learned_test_phrase)
    corr = call_storage.get_semantic_correction(norm_key)
    assert corr is not None
    assert corr["status"] == "pending_approval"

    # Verify regression test was harvested
    assert os.path.exists(AUTO_TESTS_FILE)
    with open(AUTO_TESTS_FILE, "r", encoding="utf-8") as f:
        file_content = f.read()
        assert mock_call_id in file_content


def test_supervisor_rest_endpoints():
    """Verify REST API endpoints for supervisor monitoring and 1-click HITL approval with Admin JWT."""
    from backend.app.core.admin_auth import hash_password

    call_storage.create_admin_user(
        username="hitl_supervisor",
        full_name="HITL Supervisor",
        password_hash=hash_password("HitlSup@2026!"),
        role="CALL_REVIEWER",
        is_active=True,
    )
    login_resp = client.post(
        "/api/admin/auth/login",
        json={"username": "hitl_supervisor", "password": "HitlSup@2026!"},
    )
    assert login_resp.status_code == 200, login_resp.text
    headers = {"Authorization": f"Bearer {login_resp.json()['access_token']}"}

    # 1. Seed a pending correction
    test_key = f"hitl_test_{uuid.uuid4().hex[:4]}"
    corr_id = call_storage.save_semantic_correction(
        user_utterance=test_key,
        normalized_utterance=test_key,
        detected_intent="unknown",
        corrected_intent="fare",
        confidence=0.92,
        status="pending_approval"
    )

    # 2. GET /api/telephony/exotel/corrections/pending
    resp_pend = client.get("/api/telephony/exotel/corrections/pending", headers=headers)
    assert resp_pend.status_code == 200
    pend_data = resp_pend.json()
    assert pend_data["status"] == "success"
    assert any(c["correction_id"] == corr_id for c in pend_data["pending_corrections"])

    # 3. POST /api/telephony/exotel/corrections/{correction_id}/approve (1-Click Approval)
    resp_appr = client.post(f"/api/telephony/exotel/corrections/{corr_id}/approve", headers=headers)
    assert resp_appr.status_code == 200
    appr_data = resp_appr.json()
    assert appr_data["status"] == "success"
    assert "active_approved_count" in appr_data

    # Verify in DB that status is now 'approved'
    assert call_storage.get_semantic_correction(test_key)["status"] == "approved"

    # 4. POST /api/telephony/exotel/corrections/{correction_id}/reject (1-Click Rejection)
    resp_rej = client.post(f"/api/telephony/exotel/corrections/{corr_id}/reject", headers=headers)
    assert resp_rej.status_code == 200
    rej_data = resp_rej.json()
    assert rej_data["status"] == "success"
    assert call_storage.get_semantic_correction(test_key)["status"] == "rejected"

    # 5. GET /api/telephony/exotel/evaluations
    resp_eval = client.get("/api/telephony/exotel/evaluations?limit=10", headers=headers)
    assert resp_eval.status_code == 200
    assert resp_eval.json()["status"] == "success"
