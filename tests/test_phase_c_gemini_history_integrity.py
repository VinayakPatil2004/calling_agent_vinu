"""
Phase C — Gemini Conversation History, Multi-Turn Context & Final Response Persistence Tests.

Covers:
- Gemini history deduplication, ordering, bounds, malformed inputs, and immutability
- ContextEngine.record_assistant_response() atomic persistence and stale-turn guards
- Placeholder isolation (handled_deterministically=False never pollutes last_response_text/history)
- Multi-turn follow-up context across Orchestrator, VoiceLink, WebSocket, and WebRTC
- Returning-caller placeholder sanitization and language-lock preservation
- Verification that zero Gemini HTTP requests occur while a session lock is held
"""
from __future__ import annotations

import copy
import json
import threading
import time
import uuid
from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from backend.app.api import webrtc_routes
from backend.app.integrations.llm.client import LLMClient
from backend.app.integrations.llm.gemini_client import GeminiClient, build_gemini_contents
from backend.app.main import app
from backend.app.services.conversation_context import ContextEngine, SessionTransitContext
from backend.app.services.hybrid_policy_engine import PolicyMatchResult
from backend.app.services.response_orchestrator import response_orchestrator


# ==============================================================================
# C.1 — GEMINI HISTORY DEDUPLICATION, IMMUTABILITY & MODEL PRESERVATION
# ==============================================================================

@pytest.mark.asyncio
async def test_c1_gemini_deduplicates_trailing_user_preserves_prior_turns_and_model_config():
    captured_payloads: List[Dict[str, Any]] = []

    async def fake_post(url: str, json: Dict[str, Any], **kwargs):
        captured_payloads.append(json)
        return SimpleNamespace(
            status_code=200,
            json=lambda: {
                "candidates": [
                    {"content": {"parts": [{"text": "होय, बारा नंबरची बस पंधरा मिनिटांत सुटेल."}]}}
                ]
            },
            text="",
        )

    fake_http = SimpleNamespace(is_closed=False, post=AsyncMock(side_effect=fake_post))
    client = GeminiClient()
    client.api_key = "test_key_only"
    client._http_client = fake_http

    original_history = [
        {"role": "user", "content": "मला CBS वरून नाशिक रोडला जायचे आहे."},
        {"role": "assistant", "content": "CBS ते नाशिक रोडसाठी बस क्रमांक 202 उपलब्ध आहे."},
        # Caller (e.g. session.history or VoiceLink) already appended current query:
        {"role": "user", "content": "पुढची बस किती वाजता आहे?"},
    ]
    snapshot_before = copy.deepcopy(original_history)

    reply = await client.generate_response(
        user_message="पुढची बस किती वाजता आहे?",
        transit_context="Route 202 departs every 15 mins",
        language="mr-IN",
        conversation_history=original_history,
    )

    assert "बारा नंबरची बस" in reply
    # Original caller object MUST NOT be mutated
    assert original_history == snapshot_before

    assert len(captured_payloads) == 1
    payload = captured_payloads[0]
    assert payload["generationConfig"]["temperature"] == 0.2
    assert payload["generationConfig"]["maxOutputTokens"] == 180
    assert payload["generationConfig"]["thinkingConfig"] == {"thinkingBudget": 0}
    assert client.primary_model == "gemini-3.5-flash"
    assert client.fallback_model == "gemini-3.8-flash"

    contents = payload["contents"]
    assert [c["role"] for c in contents] == ["user", "model", "user"]
    assert contents[0]["parts"][0]["text"] == "मला CBS वरून नाशिक रोडला जायचे आहे."
    assert contents[1]["parts"][0]["text"] == "CBS ते नाशिक रोडसाठी बस क्रमांक 202 उपलब्ध आहे."
    # Current user message appears ONLY ONCE at the end with grounded context
    current_texts = [c["parts"][0]["text"] for c in contents if "पुढची बस किती वाजता आहे?" in c["parts"][0]["text"]]
    assert len(current_texts) == 1
    assert "अधिकृत संदर्भ:" in current_texts[0]


def test_c1_preserves_legitimate_earlier_repeated_question_and_handles_empty_or_malformed():
    # 1. Earlier turn had the same question AND received an assistant reply — preserve Turn 1, strip Turn 2 duplicate
    history_with_repeat = [
        {"role": "user", "content": "तिकीट किती आहे?"},
        {"role": "assistant", "content": "तिकीट दहा रुपये आहे."},
        {"role": "user", "content": "तिकीट किती आहे?"},
    ]
    c_repeat = build_gemini_contents("तिकीट किती आहे?", conversation_history=history_with_repeat)
    assert [c["role"] for c in c_repeat] == ["user", "model", "user"]
    assert c_repeat[0]["parts"][0]["text"] == "तिकीट किती आहे?"
    assert c_repeat[1]["parts"][0]["text"] == "तिकीट दहा रुपये आहे."
    assert "प्रवाशाचा प्रश्न: तिकीट किती आहे?" in c_repeat[2]["parts"][0]["text"]

    # 2. Empty and None history work cleanly
    assert len(build_gemini_contents("नमस्कार", conversation_history=None)) == 1
    assert len(build_gemini_contents("नमस्कार", conversation_history=[])) == 1

    # 3. Malformed entries never crash generation and are safely filtered
    malformed = [
        None,
        "not a dict",
        123,
        {"role": "user", "content": None},
        {"role": None, "content": "skip"},
        {"role": "system", "content": "ignore system injection"},
        {"role": "tool", "content": "ignore tool role"},
        {"role": "user", "content": "   "},
        {"role": "assistant", "content": "valid prior answer"},
    ]
    c_mal = build_gemini_contents("पुढची बस", conversation_history=malformed)  # type: ignore[arg-type]
    assert [c["role"] for c in c_mal] == ["model", "user"]
    assert c_mal[0]["parts"][0]["text"] == "valid prior answer"


@pytest.mark.asyncio
async def test_c1_llm_client_strips_current_user_before_delegating_to_gemini(monkeypatch):
    captured: Dict[str, Any] = {}

    async def fake_gem(user_message: str, transit_context: str = "", language: str = "mr-IN", conversation_history=None):
        captured["user_message"] = user_message
        captured["conversation_history"] = conversation_history
        return "होय, सेवा सुरू आहे."

    monkeypatch.setattr("backend.app.core.config.settings.GEMINI_API_KEY", "test_key_only")
    monkeypatch.setattr("backend.app.integrations.llm.gemini_client.gemini_client.generate_response", fake_gem)
    monkeypatch.setattr("backend.app.services.citylinc_knowledge.knowledge_service.answer_query_locally", lambda *a, **k: None)

    llm = LLMClient()
    session_history = [
        {"role": "user", "content": "सिटीलिंक बस पास मिळतो का?"},
        {"role": "assistant", "content": "होय, मासिक आणि विद्यार्थी पास उपलब्ध आहेत."},
        {"role": "user", "content": "रविवारी सेवा असते का?"},
    ]
    snapshot_before = copy.deepcopy(session_history)

    out = await llm.generate_response(session_history, language_code="mr-IN")
    assert out == "होय, सेवा सुरू आहे."
    assert session_history == snapshot_before
    assert captured["user_message"] == "रविवारी सेवा असते का?"
    assert captured["conversation_history"] == session_history[:-1]


# ==============================================================================
# C.2 & C.3 — FINAL RESPONSE PERSISTENCE, PLACEHOLDER ISOLATION & MULTI-TURN FLOW
# ==============================================================================

def test_c2_process_turn_does_not_leak_placeholder_and_record_updates_existing_turn():
    eng = ContextEngine(redis_url="")
    sid = f"c2_{uuid.uuid4().hex[:8]}"

    # Turn 1: deterministic transit query succeeds and records final answer
    t1 = eng.process_turn(sid, "मला सीबीएस ते नाशिक रोड जायचं आहे", language="mr-IN")
    assert t1["handled_deterministically"] is True
    ctx_after_t1 = eng.get_context(sid)
    assert ctx_after_t1 is not None
    prev_real_reply = ctx_after_t1.last_response_text
    assert prev_real_reply and len(ctx_after_t1.recent_turns) == 1

    # Turn 2: complex query falls through to handled_deterministically=False
    t2 = eng.process_turn(sid, "आज बसमध्ये वायफाय आणि एसी सोय असते का?", language="mr-IN")
    assert t2["handled_deterministically"] is False
    turn2_id = t2["turn_id"]

    ctx_pending = eng.get_context(sid)
    assert ctx_pending is not None
    # Deterministic placeholder MUST NOT overwrite last_response_text!
    assert ctx_pending.last_response_text == prev_real_reply
    # Existing recent_turns has 2 entries; Turn 2 is pending_llm and excluded from build_llm_history
    assert len(ctx_pending.recent_turns) == 2
    assert ctx_pending.recent_turns[-1]["response_source"] == "pending_llm"
    assert ctx_pending.recent_turns[-1]["user_text"] == "आज बसमध्ये वायफाय आणि एसी सोय असते का?"

    hist_before_gemini = eng.build_llm_history(sid, max_turns=3)
    assert [m["role"] for m in hist_before_gemini] == ["user", "assistant"]
    assert hist_before_gemini[1]["content"] == prev_real_reply
    assert t2["response_text"] not in str(hist_before_gemini)

    # Record actual final Gemini response for Turn 2
    ok = eng.record_assistant_response(
        sid,
        "सिटीलिंकच्या इलेक्ट्रिक एसी बसेसमध्ये प्रवाशांच्या सोयीसाठी वातानुकूलित यंत्रणा आहे.",
        expected_turn_id=turn2_id,
        intent="conversational_synthesis",
        response_source="gemini_llm",
    )
    assert ok is True

    ctx_final = eng.get_context(sid)
    assert ctx_final is not None
    # One entry per caller turn (no duplicate user turn created!)
    assert len(ctx_final.recent_turns) == 2
    assert ctx_final.last_response_text == "सिटीलिंकच्या इलेक्ट्रिक एसी बसेसमध्ये प्रवाशांच्या सोयीसाठी वातानुकूलित यंत्रणा आहे."
    assert ctx_final.recent_turns[-1]["response_text"] == ctx_final.last_response_text
    assert ctx_final.recent_turns[-1]["response_source"] == "gemini_llm"
    assert ctx_final.recent_turns[-1]["is_placeholder"] is False

    # Turn 3 follows: history now includes BOTH completed user/assistant turns cleanly
    hist_turn3 = eng.build_llm_history(sid, max_turns=3)
    assert [m["role"] for m in hist_turn3] == ["user", "assistant", "user", "assistant"]
    assert hist_turn3[2]["content"] == "आज बसमध्ये वायफाय आणि एसी सोय असते का?"
    assert hist_turn3[3]["content"] == "सिटीलिंकच्या इलेक्ट्रिक एसी बसेसमध्ये प्रवाशांच्या सोयीसाठी वातानुकूलित यंत्रणा आहे."


def test_c2_stale_turn_cannot_overwrite_newer_turn_and_invalid_responses_rejected():
    eng = ContextEngine(redis_url="")
    sid = f"c2_stale_{uuid.uuid4().hex[:8]}"

    t1 = eng.process_turn(sid, "मला पासबद्दल माहिती हवी आहे का?", language="mr-IN")
    old_turn_id = t1["turn_id"]

    # Newer Turn 2 arrives and completes cleanly
    t2 = eng.process_turn(sid, "मला सीबीएस ते नाशिक रोड जायचं आहे", language="mr-IN")
    new_reply = eng.get_context(sid).last_response_text
    assert t2["turn_id"] > old_turn_id

    # Delayed Turn 1 response arrives AFTER Turn 2 -> must be ignored cleanly!
    applied_stale = eng.record_assistant_response(
        sid,
        "जुने कालबाह्य उत्तर",
        expected_turn_id=old_turn_id,
    )
    assert applied_stale is False
    assert eng.get_context(sid).last_response_text == new_reply

    # None / whitespace / degraded recovery responses must NOT overwrite valid context
    assert eng.record_assistant_response(sid, None, expected_turn_id=t2["turn_id"]) is False
    assert eng.record_assistant_response(sid, "   ", expected_turn_id=t2["turn_id"]) is False
    assert eng.record_assistant_response(
        sid,
        "तांत्रिक अडचण",
        expected_turn_id=t2["turn_id"],
        response_source="degraded_recovery",
    ) is False
    assert eng.get_context(sid).last_response_text == new_reply


def test_c2_duplicate_utterance_detection_preserved_with_gemini_reply():
    eng = ContextEngine(redis_url="")
    sid = f"c2_dup_{uuid.uuid4().hex[:8]}"

    q = "बसमध्ये सीसीटीव्ही कॅमेरे असतात का?"
    t1 = eng.process_turn(sid, q, language="mr-IN")
    assert t1["handled_deterministically"] is False
    eng.record_assistant_response(sid, "होय, बसेसमध्ये सुरक्षा कॅमेरे बसवलेले आहेत.", expected_turn_id=t1["turn_id"])

    # Exact repeated query in Turn 2 should still trigger the existing duplicate-query loop breaker
    t2 = eng.process_turn(sid, q, language="mr-IN")
    assert t2["handled_deterministically"] is True
    assert "बसमध्ये सीसीटीव्ही कॅमेरे असतात का" not in t2["response_text"]
    assert eng.get_context(sid).recent_turns[-1]["norm_q"]


# ==============================================================================
# C.3 & C.6 (#11) — NO GEMINI NETWORK CALL WHILE SESSION LOCK HELD
# ==============================================================================

@pytest.mark.asyncio
async def test_c3_orchestrator_gemini_network_never_holds_session_lock(monkeypatch):
    from tests.test_session_lock_fail_closed import _MockLuaRedisServer, _make_worker_engine

    server = _MockLuaRedisServer()
    worker_a = _make_worker_engine(server)
    worker_b = _make_worker_engine(server)
    sid = f"c3_nolock_{uuid.uuid4().hex[:8]}"

    monkeypatch.setattr("backend.app.services.conversation_context.context_engine", worker_a)

    t1 = worker_a.process_turn(sid, "मला सीबीएस ते निमाणी जायचे आहे", language="mr-IN")
    assert t1["handled_deterministically"] is True
    t2 = worker_a.process_turn(sid, "बस सेवा दररोज किती प्रवासी वापरतात?", language="mr-IN")
    assert t2["handled_deterministically"] is False

    lock_acquired_by_b_during_gemini = False
    captured_history = None

    async def fake_gem(user_message: str, transit_context: str = "", language: str = "mr-IN", conversation_history=None):
        nonlocal lock_acquired_by_b_during_gemini, captured_history
        captured_history = copy.deepcopy(conversation_history)
        # Worker B MUST be able to acquire the distributed session lock immediately during Gemini I/O
        with worker_b.session_lock(sid, timeout=0.1) as lk:
            lock_acquired_by_b_during_gemini = lk.acquired_redis
        return "सिटीलिंक बसमधून दररोज हजारो प्रवासी प्रवास करतात."

    with patch.object(
        response_orchestrator.gemini_client, "generate_response", side_effect=fake_gem
    ), patch(
        "backend.app.services.response_orchestrator.hybrid_policy_engine.match",
        return_value=PolicyMatchResult(
            matched=False, policy_id=None, intent=None, category=None,
            confidence=0.0, retrieval_score=0.0, answer_text=None,
            context_snippet=None, handled_deterministically=False,
        ),
    ), patch(
        "backend.app.services.response_orchestrator.knowledge_service.answer_query_locally",
        return_value=None,
    ):
        history = worker_a.build_llm_history(sid, max_turns=3)
        res = await response_orchestrator.orchestrate(
            user_query="बस सेवा दररोज किती प्रवासी वापरतात?",
            session_id=sid,
            language="mr-IN",
            conversation_history=history,
        )

    assert lock_acquired_by_b_during_gemini is True
    assert res.text == "सिटीलिंक बसमधून दररोज हजारो प्रवासी प्रवास करतात."
    assert captured_history is not None
    # Verify Gemini received Turn 1 user+assistant without Turn 2's duplicate or placeholder
    assert [m["role"] for m in captured_history] == ["user", "assistant"]


# ==============================================================================
# C.4 — RETURNING CALLERS & LANGUAGE LOCK INVARIANTS
# ==============================================================================

def test_c4_returning_caller_sanitizes_placeholders_and_fresh_call_locks_language():
    eng = ContextEngine(redis_url="")
    phone = f"+9198765{uuid.uuid4().hex[:5]}"
    # Convert hex digits cleanly to numeric phone
    phone = "+919876543219"
    sid1 = f"c4_call1_{uuid.uuid4().hex[:8]}"
    sid2 = f"c4_call2_{uuid.uuid4().hex[:8]}"
    sid_fresh = f"c4_fresh_{uuid.uuid4().hex[:8]}"

    ctx1 = eng.get_or_create_context(sid1, language="mr-IN")
    ctx1.caller_phone = phone
    eng.process_turn(sid1, "मला सीबीएस ते नाशिक रोड जायचं आहे", language="mr-IN")
    # Simulate an interrupted/incomplete pending LLM turn on Call 1
    eng.process_turn(sid1, "ट्रॅफिक कसं असेल आज?", language="mr-IN")
    eng.save_caller_memory(phone, sid1)
    eng.clear_context(sid1)

    ret_ctx = eng.attach_returning_context(phone, sid2)
    assert ret_ctx is not None
    assert ret_ctx.origin and ret_ctx.destination
    # Returning context MUST NOT copy pending placeholders into immediate history
    assert all(t.get("response_source") != "pending_llm" and not t.get("is_placeholder") for t in ret_ctx.recent_turns)
    hist2 = eng.build_llm_history(sid2)
    assert all(m.get("content") for m in hist2)
    assert "ट्रॅफिक कसं असेल आज?" not in [m.get("content") for m in hist2]

    # Separate fresh call from new session starts unlocked and locks user selection
    fresh_ctx = eng.get_or_create_context(sid_fresh, language="mr-IN")
    assert fresh_ctx.awaiting_language_selection is True
    assert fresh_ctx.language_locked is False
    r_hi = eng.process_turn(sid_fresh, "हिंदी", language="hi-IN")
    assert r_hi["intent"] == "language_choice_hi"
    assert eng.get_context(sid_fresh).language == "hi-IN"
    assert eng.get_context(sid_fresh).language_locked is True
    r_switch = eng.process_turn(sid_fresh, "Speak in English please", language="en-IN")
    assert r_switch["intent"] == "language_locked_notice"
    assert eng.get_context(sid_fresh).language == "hi-IN"


# ==============================================================================
# C.5 — ALL CHANNEL PATHS (VOICELINK, WEBSOCKET, WEBRTC)
# ==============================================================================

def test_c5_voicelink_sends_genuine_history_and_persists_gemini_response(monkeypatch):
    from backend.app.services import response_orchestrator as ro_mod

    client = TestClient(app)
    call_sid = f"vl_c5_{uuid.uuid4().hex[:8]}"
    played_texts: List[str] = []
    seen_gemini_histories: List[Any] = []

    async def fake_tts(text: str, language_code: str = "mr-IN", **kwargs):
        played_texts.append(text)
        return {"audio_base64": ""}

    async def fake_stream(websocket, stream_sid, chunks, **kwargs):
        return None

    async def fake_gemini(user_message: str, transit_context: str = "", language: str = "mr-IN", conversation_history=None):
        seen_gemini_histories.append((user_message, copy.deepcopy(conversation_history)))
        return "आज मार्गावर सर्व बसेस वेळेवर धावत आहेत."

    monkeypatch.setattr("backend.app.core.config.settings.ENVIRONMENT", "development")
    monkeypatch.setattr("backend.app.core.config.settings.WEBHOOK_AUTH_REQUIRED", False)

    import base64 as _b64
    loud_pcm = _b64.b64encode((b"\xff\x3f\x01\xc0" * 80)).decode("ascii")
    silent_pcm = _b64.b64encode(b"\x00\x00" * 160).decode("ascii")

    # Turn 1: deterministic route query; Turn 2: Gemini follow-up query
    stt_turns = iter([
        {"transcript": "मला सीबीएस ते नाशिक रोड जायचं आहे", "language_code": "mr-IN"},
        {"transcript": "आज बसमध्ये वायफाय आणि एसी सोय असते का?", "language_code": "mr-IN"},
    ])

    with patch("backend.app.api.voicelink_routes.stt_client.transcribe", side_effect=lambda **kw: next(stt_turns)), \
         patch("backend.app.api.voicelink_routes.tts_client.synthesize", side_effect=fake_tts), \
         patch("backend.app.api.voicelink_routes.stream_telephony_chunks_with_jitter_buffer", side_effect=fake_stream), \
         patch.object(ro_mod.hybrid_policy_engine, "match", return_value=PolicyMatchResult(
             matched=False, policy_id=None, intent=None, category=None,
             confidence=0.0, retrieval_score=0.0, answer_text=None,
             context_snippet=None, handled_deterministically=False,
         )), \
         patch.object(ro_mod.knowledge_service, "answer_query_locally", return_value=None), \
         patch.object(ro_mod.response_orchestrator.gemini_client, "generate_response", side_effect=fake_gemini):
        with client.websocket_connect(f"/api/telephony/exotel/stream?call_sid={call_sid}") as ws:
            ws.send_json({"event": "connected"})
            ws.send_json({
                "event": "start",
                "stream_sid": "strm_c5_1",
                "start": {
                    "stream_sid": "strm_c5_1",
                    "call_sid": call_sid,
                    "from": "+919876543288",
                    "media_format": {"encoding": "audio/x-raw", "sample_rate": 8000},
                },
            })
            time.sleep(0.06)

            for turn_idx in range(2):
                for _ in range(8):
                    ws.send_json({"event": "media", "stream_sid": "strm_c5_1", "media": {"payload": loud_pcm}})
                for _ in range(25):
                    ws.send_json({"event": "media", "stream_sid": "strm_c5_1", "media": {"payload": silent_pcm}})
                deadline = time.monotonic() + 2.5
                while time.monotonic() < deadline:
                    if turn_idx == 1 and any("वेळेवर धावत" in t for t in played_texts):
                        break
                    if turn_idx == 0 and len(played_texts) >= 2:
                        break
                    time.sleep(0.04)

            from backend.app.services.conversation_context import context_engine
            final_ctx = context_engine.get_context(call_sid)
            assert final_ctx is not None
            assert final_ctx.last_response_text == "आज मार्गावर सर्व बसेस वेळेवर धावत आहेत."
            assert len(final_ctx.recent_turns) == 2

            ws.send_json({"event": "stop", "stream_sid": "strm_c5_1"})

    assert len(seen_gemini_histories) == 1
    user_q, passed_hist = seen_gemini_histories[0]
    assert user_q == "आज बसमध्ये वायफाय आणि एसी सोय असते का?"
    assert passed_hist is not None
    assert [m["role"] for m in passed_hist] == ["user", "assistant"]
    assert user_q not in [m["content"] for m in passed_hist]


def test_c5_websocket_text_persists_final_llm_reply_into_context_engine_without_duplicate(monkeypatch):
    from backend.app.integrations.llm.client import llm_client as global_llm_client
    from backend.app.services.conversation_context import context_engine

    seen_gemini_histories: List[Any] = []

    async def fake_gem(user_message: str, transit_context: str = "", language: str = "mr-IN", conversation_history=None):
        seen_gemini_histories.append((user_message, copy.deepcopy(conversation_history)))
        return "सिटीलिंक बसेसमध्ये वातानुकूलित सुविधा उपलब्ध आहे."

    real_llm = LLMClient()
    monkeypatch.setattr(global_llm_client, "generate_response", real_llm.generate_response)
    monkeypatch.setattr("backend.app.core.config.settings.GEMINI_API_KEY", "test_key_only")
    monkeypatch.setattr("backend.app.integrations.llm.gemini_client.gemini_client.generate_response", fake_gem)
    monkeypatch.setattr("backend.app.services.citylinc_knowledge.knowledge_service.answer_query_locally", lambda *a, **k: None)

    client = TestClient(app)
    with patch("backend.app.api.websocket_routes.tts_client.synthesize", new_callable=AsyncMock) as mock_tts:
        mock_tts.return_value = {"audio_base64": "AQID", "format": "audio/mpeg"}
        with client.websocket_connect("/ws/conversation") as ws:
            ready = ws.receive_json()
            ws_sid = ready["session_id"]

            # First turn deterministic to establish real transit reply
            ws.send_json({"type": "text", "text": "मला सीबीएस ते निमाणी जायचं आहे", "language": "mr-IN"})
            for _ in range(10):
                m = ws.receive_json()
                if m.get("type") == "audio":
                    break

            # Second turn triggers LLMClient -> Gemini
            ws.send_json({"type": "text", "text": "आज बसमध्ये वायफाय आणि एसी सोय असते का?", "language": "mr-IN"})
            replies = []
            for _ in range(10):
                m = ws.receive_json()
                replies.append(m)
                if m.get("type") == "audio":
                    break

            assert any(m.get("type") == "transcript" and "वातानुकूलित सुविधा" in m.get("text", "") for m in replies)
            ctx = context_engine.get_context(ws_sid)
            assert ctx is not None
            assert ctx.last_response_text == "सिटीलिंक बसेसमध्ये वातानुकूलित सुविधा उपलब्ध आहे."
            assert len(ctx.recent_turns) == 2

    assert len(seen_gemini_histories) == 1
    user_q, prior_hist = seen_gemini_histories[0]
    assert user_q == "आज बसमध्ये वायफाय आणि एसी सोय असते का?"
    assert all(m["content"] != user_q for m in prior_hist)
    assert [m["role"] for m in prior_hist] == ["user", "assistant"]


@pytest.mark.asyncio
async def test_c5_webrtc_persists_final_llm_reply_into_context_engine(monkeypatch):
    from backend.app.integrations.llm.client import llm_client as global_llm_client
    from backend.app.services.conversation_context import context_engine

    seen_gemini_histories: List[Any] = []

    async def fake_gem(user_message: str, transit_context: str = "", language: str = "mr-IN", conversation_history=None):
        seen_gemini_histories.append((user_message, copy.deepcopy(conversation_history)))
        return "हवामानानुसार बस थोडी उशिरा धावू शकते."

    real_llm = LLMClient()
    monkeypatch.setattr(global_llm_client, "generate_response", real_llm.generate_response)
    monkeypatch.setattr("backend.app.core.config.settings.GEMINI_API_KEY", "test_key_only")
    monkeypatch.setattr("backend.app.integrations.llm.gemini_client.gemini_client.generate_response", fake_gem)
    monkeypatch.setattr("backend.app.services.citylinc_knowledge.knowledge_service.answer_query_locally", lambda *a, **k: None)

    class _FakeDC:
        readyState = "open"
        label = "citylinc-events"

        def __init__(self) -> None:
            self._handlers: Dict[str, Any] = {}
            self.sent: List[Dict[str, Any]] = []

        def on(self, ev: str):
            return lambda fn: self._handlers.__setitem__(ev, fn) or fn

        def send(self, raw: str) -> None:
            self.sent.append(json.loads(raw))

    class _FakePC:
        def __init__(self, configuration=None):
            self._handlers: Dict[str, Any] = {}
            self.localDescription = SimpleNamespace(sdp="v=0\r\n", type="answer")
            self.iceGatheringState = "complete"
            self.connectionState = "connected"

        def on(self, ev: str):
            return lambda fn: self._handlers.__setitem__(ev, fn) or fn

        def addTrack(self, track) -> None:
            return None

        async def setRemoteDescription(self, desc) -> None:
            return None

        async def createAnswer(self):
            return SimpleNamespace(sdp="v=0\r\n", type="answer")

        async def setLocalDescription(self, desc) -> None:
            return None

        async def close(self) -> None:
            return None

    created: List[_FakePC] = []
    monkeypatch.setattr(webrtc_routes, "HAS_AIORTC", True)
    monkeypatch.setattr(webrtc_routes, "RTCConfiguration", lambda iceServers=None: SimpleNamespace(iceServers=iceServers))
    monkeypatch.setattr(webrtc_routes, "RTCIceServer", lambda urls=None: SimpleNamespace(urls=urls))
    monkeypatch.setattr(webrtc_routes, "RTCSessionDescription", lambda sdp, type: SimpleNamespace(sdp=sdp, type=type))
    monkeypatch.setattr(webrtc_routes, "RTCPeerConnection", lambda configuration=None: (created.append(_FakePC(configuration)) or created[-1]))
    monkeypatch.setattr(webrtc_routes, "_check_ip_rate_limit", lambda ip: True)

    sid = f"webrtc_c5_{uuid.uuid4().hex[:8]}"
    req = SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"))
    offer = webrtc_routes.WebRTCOfferRequest(sdp="v=0\r\n", type="offer", session_id=sid, language="mr-IN")

    try:
        with patch("backend.app.api.webrtc_routes.tts_client.synthesize", new_callable=AsyncMock) as mock_tts:
            mock_tts.return_value = {"audio_base64": "", "format": "audio/wav"}
            await webrtc_routes.handle_webrtc_offer(offer, req)
            dc = _FakeDC()
            created[0]._handlers["datachannel"](dc)
            meta = webrtc_routes._active_peer_connections[sid]

            await meta["process_query"]("मला सीबीएस ते नाशिक रोड जायचं आहे")
            await meta["process_query"]("बसमध्ये सीसीटीव्ही कॅमेरे असतात का?")

            ctx = context_engine.get_context(sid)
            assert ctx is not None
            assert ctx.last_response_text == "हवामानानुसार बस थोडी उशिरा धावू शकते."
            assert len(ctx.recent_turns) == 2
            assert ctx.recent_turns[-1]["response_source"] == "llm_client"
    finally:
        await webrtc_routes._cleanup_webrtc_session(sid)

    assert len(seen_gemini_histories) == 1
    user_q, prior_hist = seen_gemini_histories[0]
    assert user_q == "बसमध्ये सीसीटीव्ही कॅमेरे असतात का?"
    assert all(m["content"] != user_q for m in prior_hist)


@pytest.mark.asyncio
async def test_c3_three_turn_multiturn_followup_and_degraded_fallback_preserves_valid_context(monkeypatch):
    from backend.app.services import response_orchestrator as ro_mod

    eng = ContextEngine(redis_url="")
    monkeypatch.setattr("backend.app.services.conversation_context.context_engine", eng)
    sid = f"c3_multi_{uuid.uuid4().hex[:8]}"

    # Turn 1: deterministic transit query
    t1 = eng.process_turn(sid, "मला सीबीएस ते नाशिक रोड जायचं आहे", language="mr-IN")
    assert t1["handled_deterministically"] is True

    # Turn 2: Gemini generates final response, persisted via record_assistant_response
    t2 = eng.process_turn(sid, "आज बसमध्ये वायफाय आणि एसी सोय असते का?", language="mr-IN")
    assert t2["handled_deterministically"] is False

    seen_histories: List[Any] = []

    async def fake_gem(user_message: str, transit_context: str = "", language: str = "mr-IN", conversation_history=None):
        seen_histories.append((user_message, copy.deepcopy(conversation_history)))
        if "सीसीटीव्ही" in user_message or "कॅमेरे" in user_message:
            return "प्रवाशांच्या सुरक्षिततेसाठी सर्व बसेसमध्ये सीसीटीव्ही कॅमेरे बसवलेले आहेत."
        return "इलेक्ट्रिक बसेसमध्ये एसी सुविधा उपलब्ध आहे."

    with patch.object(
        ro_mod.hybrid_policy_engine, "match",
        return_value=PolicyMatchResult(
            matched=False, policy_id=None, intent=None, category=None,
            confidence=0.0, retrieval_score=0.0, answer_text=None,
            context_snippet=None, handled_deterministically=False,
        ),
    ), patch.object(
        ro_mod.knowledge_service, "answer_query_locally", return_value=None
    ), patch.object(
        ro_mod.response_orchestrator.gemini_client, "generate_response", side_effect=fake_gem
    ):
        r2 = await ro_mod.response_orchestrator.orchestrate(
            user_query="आज बसमध्ये वायफाय आणि एसी सोय असते का?",
            session_id=sid,
            language="mr-IN",
            conversation_history=eng.build_llm_history(sid, max_turns=3),
        )
        eng.record_assistant_response(sid, r2.text, expected_turn_id=t2["turn_id"], intent=r2.intent)

        # Turn 3: follow-up query receives Turn 1 + Turn 2 chronological real turns
        t3 = eng.process_turn(sid, "बसमध्ये सीसीटीव्ही कॅमेरे असतात का?", language="mr-IN")
        assert t3["handled_deterministically"] is False
        r3 = await ro_mod.response_orchestrator.orchestrate(
            user_query="बसमध्ये सीसीटीव्ही कॅमेरे असतात का?",
            session_id=sid,
            language="mr-IN",
            conversation_history=eng.build_llm_history(sid, max_turns=3),
        )
        eng.record_assistant_response(sid, r3.text, expected_turn_id=t3["turn_id"], intent=r3.intent)

    assert len(seen_histories) == 2
    # Turn 3 saw Turn 1 (user+assistant) + Turn 2 (user+Gemini assistant) in chronological order!
    t3_q, t3_hist = seen_histories[1]
    assert t3_q == "बसमध्ये सीसीटीव्ही कॅमेरे असतात का?"
    assert [m["role"] for m in t3_hist] == ["user", "assistant", "user", "assistant"]
    assert t3_hist[3]["content"] == "इलेक्ट्रिक बसेसमध्ये एसी सुविधा उपलब्ध आहे."

    # Turn 4: Gemini throws -> degraded recovery fallback MUST NOT clobber last valid reply
    t4 = eng.process_turn(sid, "बस सेवा दररोज किती प्रवासी वापरतात?", language="mr-IN")
    assert t4["handled_deterministically"] is False
    with patch.object(
        ro_mod.hybrid_policy_engine, "match",
        return_value=PolicyMatchResult(
            matched=False, policy_id=None, intent=None, category=None,
            confidence=0.0, retrieval_score=0.0, answer_text=None,
            context_snippet=None, handled_deterministically=False,
        ),
    ), patch.object(
        ro_mod.knowledge_service, "answer_query_locally", return_value=None
    ), patch.object(
        ro_mod.response_orchestrator.gemini_client, "generate_response", side_effect=RuntimeError("Gemini down")
    ):
        r4 = await ro_mod.response_orchestrator.orchestrate(
            user_query="बस सेवा दररोज किती प्रवासी वापरतात?",
            session_id=sid,
            language="mr-IN",
            conversation_history=eng.build_llm_history(sid, max_turns=3),
        )
    assert r4.response_source == "degraded_recovery"
    assert eng.record_assistant_response(
        sid, r4.text, expected_turn_id=t4["turn_id"], intent=r4.intent, response_source=r4.response_source
    ) is False
    # Valid Turn 3 Gemini response preserved!
    assert eng.get_context(sid).last_response_text == "प्रवाशांच्या सुरक्षिततेसाठी सर्व बसेसमध्ये सीसीटीव्ही कॅमेरे बसवलेले आहेत."


def test_c5_websocket_audio_persists_final_llm_reply_without_duplicate(monkeypatch):
    import base64
    from backend.app.integrations.llm.client import llm_client as global_llm_client
    from backend.app.services.conversation_context import context_engine

    seen_gemini: List[Any] = []

    async def fake_gem(user_message: str, transit_context: str = "", language: str = "mr-IN", conversation_history=None):
        seen_gemini.append((user_message, copy.deepcopy(conversation_history)))
        return "बसेसमध्ये सुरक्षा कॅमेरे बसवलेले आहेत."

    real_llm = LLMClient()
    monkeypatch.setattr(global_llm_client, "generate_response", real_llm.generate_response)
    monkeypatch.setattr("backend.app.core.config.settings.GEMINI_API_KEY", "test_key_only")
    monkeypatch.setattr("backend.app.integrations.llm.gemini_client.gemini_client.generate_response", fake_gem)
    monkeypatch.setattr("backend.app.services.citylinc_knowledge.knowledge_service.answer_query_locally", lambda *a, **k: None)

    fake_wav = base64.b64encode(b"RIFF" + b"\x00\x01\x00\x00" + b"WAVE" + b"\x00" * 300).decode("ascii")
    stt_seq = iter([
        {"transcript": "मला सीबीएस ते नाशिक रोड जायचं आहे", "language_code": "mr-IN"},
        {"transcript": "बसमध्ये सीसीटीव्ही कॅमेरे असतात का?", "language_code": "mr-IN"},
    ])

    client = TestClient(app)
    with patch("backend.app.api.websocket_routes.stt_client.transcribe", side_effect=lambda **kw: next(stt_seq)), \
         patch("backend.app.api.websocket_routes.tts_client.synthesize", new_callable=AsyncMock) as mock_tts:
        mock_tts.return_value = {"audio_base64": "AQID", "format": "audio/mpeg"}
        with client.websocket_connect("/ws/conversation") as ws:
            ready = ws.receive_json()
            ws_sid = ready["session_id"]

            for _ in range(2):
                ws.send_json({
                    "type": "audio",
                    "data": fake_wav,
                    "format": "audio/wav",
                    "duration_ms": 800,
                    "language": "mr-IN",
                })
                for _ in range(15):
                    msg = ws.receive_json()
                    if msg.get("type") == "audio":
                        break

            ctx = context_engine.get_context(ws_sid)
            assert ctx is not None
            assert ctx.last_response_text == "बसेसमध्ये सुरक्षा कॅमेरे बसवलेले आहेत."
            assert len(ctx.recent_turns) == 2

    assert len(seen_gemini) == 1
    assert seen_gemini[0][0] == "बसमध्ये सीसीटीव्ही कॅमेरे असतात का?"
    assert all(m["content"] != seen_gemini[0][0] for m in seen_gemini[0][1])
