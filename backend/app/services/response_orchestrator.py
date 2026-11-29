"""
Response Orchestrator for CityLinc AI Voice Agent.
Implements the core production principle:
"A Voice Agent should not use an LLM to retrieve facts that a deterministic system can provide accurately."

3-Tier Architecture Pipeline:
1. Tier 1: In-Memory Hybrid Policy Engine (Passes, Payments, Luggage, Concessions, Grievance Routing via Curated JSON) -> Deterministic (0ms LLM)
2. Tier 2: GTFS Transit Engine (Routes, Timetables, Stops, Direct Transit Facts via GTFS & Dijkstra Graph) -> Deterministic (0ms LLM)
3. Tier 3: Guarded Generative LLM (Gemini 3.5 Flash) -> Fallback ONLY for complex conversational synthesis / out-of-domain assistance.
"""
import time
import logging
from typing import Dict, Any, Optional, List, NamedTuple
from dataclasses import dataclass

from backend.app.services.hybrid_policy_engine import hybrid_policy_engine, PolicyMatchResult
from backend.app.services.citylinc_knowledge import knowledge_service
from backend.app.integrations.llm.gemini_client import GeminiClient

logger = logging.getLogger("citylinc.orchestrator")


@dataclass
class OrchestratedResponse:
    text: str
    speech_text: str
    response_source: str  # "gtfs_transit_engine" | "policy_template" | "gemini_llm" | "fallback"
    handled_deterministically: bool
    intent: Optional[str] = None
    policy_id: Optional[str] = None
    latency_ms: float = 0.0
    telemetry: Optional[Dict[str, Any]] = None


class ResponseOrchestrator:
    """Central decision orchestrator between deterministic engines and Gemini LLM."""

    def __init__(self):
        self.gemini_client = GeminiClient()

    async def orchestrate(
        self,
        user_query: str,
        session_id: str,
        language: str = "mr-IN",
        conversation_history: Optional[List[Dict[str, str]]] = None,
        context_data: Optional[Dict[str, Any]] = None
    ) -> OrchestratedResponse:
        """
        Orchestrates user query to find the fastest, most accurate answer.
        Follows strictly: Tier 1 (Policy RAG) -> Tier 2 (GTFS Transit) -> Tier 3 (Gemini LLM).
        """
        t_start = time.perf_counter()
        clean_query = user_query.strip()
        if not clean_query:
            return OrchestratedResponse(
                text="",
                speech_text="",
                response_source="fallback",
                handled_deterministically=True,
                latency_ms=0.0
            )

        # -------------------------------------------------------------
        # TIER 1: Check Deterministic Policy Engine (Passes, Payments, Luggage, Rules)
        # In-memory verified atomic policy records with 0ms LLM latency
        # -------------------------------------------------------------
        t_policy_start = time.perf_counter()
        policy_res: PolicyMatchResult = hybrid_policy_engine.match(clean_query, language=language)
        policy_ms = round((time.perf_counter() - t_policy_start) * 1000, 2)

        if policy_res.matched and policy_res.handled_deterministically and policy_res.answer_text:
            total_ms = round((time.perf_counter() - t_start) * 1000, 2)
            logger.info(
                f"[Orchestrator] Tier-1 Policy Template MATCHED: {policy_res.policy_id} "
                f"(score={policy_res.retrieval_score}) in {total_ms}ms. Skipping LLM."
            )
            from backend.app.services.number_formatter import format_text_for_speech
            speech = format_text_for_speech(policy_res.answer_text, lang=language)
            return OrchestratedResponse(
                text=policy_res.answer_text,
                speech_text=speech,
                response_source="policy_template",
                handled_deterministically=True,
                intent=policy_res.intent,
                policy_id=policy_res.policy_id,
                latency_ms=total_ms,
                telemetry={
                    "retrieval_ms": policy_ms,
                    "llm_ms": 0.0,
                    "confidence": policy_res.confidence,
                    "retrieval_score": policy_res.retrieval_score,
                    "source": "in_memory_policy_engine"
                }
            )

        # -------------------------------------------------------------
        # TIER 2: Check Deterministic Transit Engine (Routes, Timetables, Stops, Corridors)
        # GTFS / SQL / Graph based route schedules and stops
        # -------------------------------------------------------------
        t_transit_start = time.perf_counter()
        local_ans = knowledge_service.answer_query_locally(clean_query, language=language)
        transit_ms = round((time.perf_counter() - t_transit_start) * 1000, 2)

        if local_ans:
            total_ms = round((time.perf_counter() - t_start) * 1000, 2)
            logger.info(f"[Orchestrator] Tier-2 Transit Engine MATCHED in {total_ms}ms. Skipping LLM.")
            from backend.app.services.number_formatter import format_text_for_speech
            speech = format_text_for_speech(local_ans, lang=language)
            return OrchestratedResponse(
                text=local_ans,
                speech_text=speech,
                response_source="gtfs_transit_engine",
                handled_deterministically=True,
                intent="transit_direct_fact",
                latency_ms=total_ms,
                telemetry={
                    "retrieval_ms": transit_ms,
                    "llm_ms": 0.0,
                    "source": "gtfs_knowledge_service"
                }
            )

        # -------------------------------------------------------------
        # TIER 3: Call Generative LLM (Gemini 3.5 Flash)
        # STRICT ARCHITECTURAL RULE: NEVER inject low-confidence, negative, or ambiguous
        # policy matches as authoritative context to prevent LLM hallucination!
        # -------------------------------------------------------------
        context_snippet = ""
        if policy_res.matched and policy_res.retrieval_score >= 0.70 and not policy_res.is_ambiguous and not policy_res.is_negative_intent and not policy_res.is_negative_preference:
            context_snippet = policy_res.context_snippet or ""
        elif not policy_res.matched:
            # Transit factual context lookup only
            transit_ctx = knowledge_service.retrieve_relevant_context(clean_query)
            # Only inject if transit context is relevant
            if transit_ctx and any(w in clean_query.lower() for w in ["बस", "मार्ग", "रूट", "थांबा", "स्टॉप", "वेळ", "टाइम", "तिकीट"]):
                context_snippet = transit_ctx

        logger.info(f"[Orchestrator] Tier-3 Invoking Gemini 3.5 Flash with safe context: '{context_snippet[:60]}...'")

        t_llm_start = time.perf_counter()
        try:
            llm_reply = await self.gemini_client.generate_response(
                user_message=clean_query,
                transit_context=context_snippet,
                language=language,
                conversation_history=conversation_history
            )
            llm_ms = round((time.perf_counter() - t_llm_start) * 1000, 2)
            total_ms = round((time.perf_counter() - t_start) * 1000, 2)

            from backend.app.services.number_formatter import format_text_for_speech
            speech = format_text_for_speech(llm_reply, lang=language)

            return OrchestratedResponse(
                text=llm_reply,
                speech_text=speech,
                response_source="gemini_llm",
                handled_deterministically=False,
                intent=policy_res.intent or "conversational_synthesis",
                policy_id=policy_res.policy_id,
                latency_ms=total_ms,
                telemetry={
                    "transit_ms": transit_ms,
                    "policy_ms": policy_ms,
                    "llm_ms": llm_ms,
                    "source": "gemini-3.5-flash"
                }
            )
        except Exception as e:
            logger.error(f"[Orchestrator] Gemini LLM invocation failed: {e}", exc_info=True)
            fallback_text = "मी सिटीलिंक नाशिक बस सहाय्यक आहे. मी तुमच्या प्रवासाबद्दल कशी मदत करू?" if language == "mr-IN" else (
                "मैं सिटीलिंक नाशिक बस सहायक हूँ। मैं आपकी कैसे मदद करूँ?" if language == "hi-IN" else
                "I am your CityLinc bus assistant. How can I assist with your journey?"
            )
            return OrchestratedResponse(
                text=fallback_text,
                speech_text=fallback_text,
                response_source="fallback",
                handled_deterministically=True,
                latency_ms=round((time.perf_counter() - t_start) * 1000, 2)
            )


# Global singleton
response_orchestrator = ResponseOrchestrator()
