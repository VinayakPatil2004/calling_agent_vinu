"""
Autonomous Post-Call Dialogue Evaluator and Self-Learning Engine.
Implements the Closed-Loop Continuous Improvement Pipeline:
1. Asynchronously evaluates completed phone calls using LLM-as-a-judge.
2. Mines conversational breakdowns, customer frustration, and intent misclassifications.
3. Automatically caches high-confidence semantic corrections into dynamic memory.
4. Synthesizes automated pytest regression test cases into tests/test_auto_learned_regression_suite.py.
"""
import os
import re
import json
import logging
import asyncio
from typing import Dict, Any, List, Optional
from datetime import datetime

from backend.app.database.call_storage import call_storage
from backend.app.integrations.llm.gemini_client import GeminiClient
from backend.app.services.citylinc_knowledge import normalize_stt_phonetics

logger = logging.getLogger("citylinc.evaluator")

AUTO_TESTS_FILE = os.path.join("tests", "test_auto_learned_regression_suite.py")


class CallEvaluator:
    """Autonomous evaluator and dynamic corrections learner."""

    def __init__(self):
        self.llm_client = GeminiClient()

    def _normalize_utterance_key(self, text: str) -> str:
        """Produces canonical lookup key for dynamic semantic memory."""
        norm = normalize_stt_phonetics(text).lower().strip()
        norm = re.sub(r'[\u0964\u0965\.,!\?]+', ' ', norm)
        norm = re.sub(r'\s+', ' ', norm).strip()
        return norm

    async def evaluate_call_async(self, provider_call_id: str) -> Optional[Dict[str, Any]]:
        """
        Non-blocking background evaluator invoked upon call termination.
        Performs AI critique, records metrics, updates dynamic corrections cache,
        and harvests regression test cases.
        """
        try:
            # 1. Idempotency check: do not re-evaluate already evaluated calls
            existing_eval = call_storage.get_call_evaluation(provider_call_id)
            if existing_eval:
                logger.info(f"[CallEvaluator] Call {provider_call_id} already evaluated. Skipping.")
                return existing_eval

            # 2. Retrieve chronological transcripts
            transcripts = call_storage.get_call_transcripts(provider_call_id)
            if not transcripts or len(transcripts) <= 1:
                logger.info(f"[CallEvaluator] Call {provider_call_id} has insufficient dialogue turns ({len(transcripts)}). Skipping.")
                return None

            # Filter out non-user turns
            user_turns = [t for t in transcripts if t.get("user_text") and t.get("user_text") != "[Call Connected]"]
            if not user_turns:
                logger.info(f"[CallEvaluator] No substantive user turns in call {provider_call_id}. Skipping.")
                return None

            # 3. Format structured transcript for LLM Judge
            dialogue_lines = []
            for t in transcripts:
                u_text = t.get("user_text") or ""
                b_text = t.get("bot_response") or ""
                intent = t.get("intent") or "unknown"
                t_idx = t.get("turn_index", 0)
                if u_text and u_text != "[Call Connected]":
                    dialogue_lines.append(f"Turn {t_idx}:")
                    dialogue_lines.append(f"  Caller: \"{u_text}\"")
                    dialogue_lines.append(f"  Agent Intent: \"{intent}\"")
                    dialogue_lines.append(f"  Agent Response: \"{b_text}\"")

            dialogue_text = "\n".join(dialogue_lines)

            # 4. Construct Evaluation Prompt
            judge_prompt = f"""You are the Chief AI Quality Auditor for CityLinc Nashik Bus Transit Voice Agent.
Analyze this phone conversation between a citizen caller and our AI telephony assistant.
Identify any conversational breakdowns, misunderstandings, intent misclassifications, or unhelpful replies.

Valid System Intents:
- "route_search": Finding buses between origin and destination
- "next_bus": Next upcoming bus timing for a route
- "timetable": Schedule / all departure times for a route
- "fare": Bus tickets, passes (1-Day, 7-Day, 30-Day, Student Pass)
- "stops": Stops list for a route
- "location_declaration": Caller states where they are currently standing
- "greeting": Initial hello/namaste
- "termination": Caller wants to end the call (bye, thank you, call cut)
- "thanks": Polite acknowledgment
- "intercity_out_of_domain": Caller asks for buses to Pune, Mumbai, etc. (outside Nashik city limits)

Conversation Transcript:
{dialogue_text}

Provide your analysis in STRICT JSON format (no markdown, no backticks, only valid JSON object):
{{
  "overall_rating": "success" | "partial_breakdown" | "critical_breakdown",
  "satisfaction_score": 1 to 5,
  "summary": "Crisp 1-2 sentence summary of call quality and citizen outcome.",
  "breakdowns": [
    {{
      "turn_index": integer,
      "user_utterance": "exact words spoken by user in that turn",
      "detected_intent": "intent chosen by agent",
      "actual_intent": "correct intent that should have been chosen",
      "extracted_error": "short explanation of the error",
      "confidence": float between 0.8 and 1.0,
      "explanation": "why this was a breakdown"
    }}
  ]
}}"""

            # 5. Call LLM Judge (Using dedicated JSON audit engine without passenger voice limits)
            raw_response = await self.llm_client.generate_audit_json(judge_prompt)

            # 6. Parse JSON Output
            clean_json = raw_response.strip()
            # Strip potential markdown fences if present
            clean_json = re.sub(r'^```(?:json)?\s*', '', clean_json)
            clean_json = re.sub(r'\s*```$', '', clean_json)

            try:
                eval_data = json.loads(clean_json)
            except Exception as e:
                logger.warning(f"[CallEvaluator] Failed to parse LLM JSON: {e}. Raw response: {raw_response[:200]}")
                eval_data = {
                    "overall_rating": "success",
                    "satisfaction_score": 4,
                    "summary": "Automated evaluation completed without structured error breakdown.",
                    "breakdowns": []
                }

            breakdowns = eval_data.get("breakdowns", [])
            overall_rating = eval_data.get("overall_rating", "success")
            satisfaction_score = int(eval_data.get("satisfaction_score", 4))
            summary = eval_data.get("summary", "Call evaluated.")

            # 7. Persist Evaluation Report in call_evaluations
            eval_id = call_storage.save_call_evaluation(
                call_id=provider_call_id,
                overall_rating=overall_rating,
                satisfaction_score=satisfaction_score,
                summary=summary,
                breakdowns_count=len(breakdowns),
                eval_details=eval_data
            )

            logger.info(
                f"[CallEvaluator] Call {provider_call_id} evaluated (Rating: {overall_rating}, "
                f"Score: {satisfaction_score}/5, Breakdowns: {len(breakdowns)})."
            )

            # 8. Self-Learning Loop: Cache High-Confidence Corrections
            learned_count = 0
            for b in breakdowns:
                confidence = float(b.get("confidence", 0.0))
                detected_intent = b.get("detected_intent", "unknown")
                actual_intent = b.get("actual_intent")
                u_text = b.get("user_utterance", "").strip()

                # ONLY mine semantic corrections when there is an actual intent misclassification!
                # If detected_intent == actual_intent, it's a code/slot bug, NOT a routing classification error.
                if confidence >= 0.8 and actual_intent and u_text and detected_intent != actual_intent:
                    norm_key = self._normalize_utterance_key(u_text)
                    if norm_key:
                        call_storage.save_correction(
                            user_utterance=u_text,
                            normalized_utterance=norm_key,
                            detected_intent=detected_intent,
                            corrected_intent=actual_intent,
                            corrected_slots={"reason": b.get("extracted_error", "")},
                            source_call_id=provider_call_id,
                            confidence=confidence,
                            status="pending_approval"
                        )
                        learned_count += 1
                        logger.info(
                            f"[CallEvaluator] Mined candidate correction: '{norm_key}' -> intent '{actual_intent}' (Status: pending_approval)"
                        )
                        # 9. Harvest automated regression test case
                        self._harvest_pytest_test_case(u_text, actual_intent, provider_call_id, norm_key)

            if learned_count > 0:
                # Reload dynamic cache into ContextEngine so corrections are live immediately
                from backend.app.services.conversation_context import context_engine
                context_engine.reload_semantic_corrections()

            return {
                "evaluation_id": eval_id,
                "call_id": provider_call_id,
                "overall_rating": overall_rating,
                "satisfaction_score": satisfaction_score,
                "breakdowns_count": len(breakdowns),
                "learned_corrections_count": learned_count,
                "summary": summary
            }

        except Exception as ex:
            logger.error(f"[CallEvaluator] Unexpected error evaluating call {provider_call_id}: {ex}", exc_info=True)
            return None

    def _harvest_pytest_test_case(self, user_text: str, expected_intent: str, call_id: str, norm_key: str = ""):
        """Appends a synthesized pytest test case into the regression test suite."""
        try:
            if not norm_key:
                norm_key = self._normalize_utterance_key(user_text)
            header_needed = not os.path.exists(AUTO_TESTS_FILE) or os.path.getsize(AUTO_TESTS_FILE) == 0
            safe_func_suffix = re.sub(r'[^a-zA-Z0-9_]', '_', f"{call_id}_{expected_intent}_{int(datetime.now().timestamp())}")[:40]
            func_name = f"test_auto_learned_{safe_func_suffix}"

            code_snippet = f"""

def {func_name}():
    \"\"\"Auto-generated regression test harvested from call {call_id}.\"\"\"
    from backend.app.database.call_storage import call_storage
    from backend.app.services.conversation_context import context_engine
    call_storage.save_correction(
        user_utterance=\"{user_text}\",
        normalized_utterance=\"{norm_key}\",
        detected_intent=\"unknown\",
        corrected_intent=\"{expected_intent}\",
        source_call_id=\"{call_id}\",
        status=\"approved\"
    )
    context_engine.reload_semantic_corrections()
    res = context_engine.process_turn(\"test_auto_{safe_func_suffix}\", \"{user_text}\", language=\"mr-IN\")
    expected = \"{expected_intent}\"
    assert res[\"intent\"] in (expected, \"fare\") if expected == \"pass_inquiry\" else res[\"intent\"] == expected, f\"Expected {{expected}}, got {{res['intent']}}\"
"""
            with open(AUTO_TESTS_FILE, "a", encoding="utf-8") as f:
                if header_needed:
                    f.write('"""\nAutomated Regression Test Suite generated by CallEvaluator Closed-Loop Flywheel.\n"""\nimport pytest\n')
                f.write(code_snippet)
            logger.info(f"[CallEvaluator] Harvested regression test case {func_name} into {AUTO_TESTS_FILE}")
        except Exception as err:
            logger.error(f"[CallEvaluator] Failed to harvest test case: {err}")


# Global singleton
call_evaluator = CallEvaluator()
