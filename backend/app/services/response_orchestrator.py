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

DEGRADED_CONTEXT_RECOVERY_PROMPTS = {
    "mr-IN": "संपर्क खंडित झाल्यामुळे किंवा माहिती अद्ययावत नसल्यामुळे तुमचा आधीचा संदर्भ समजला नाही. कृपया तुम्हाला कोणत्या थांब्यावरून कुठे जायचे आहे किंवा कोणत्या पासबद्दल माहिती हवी आहे ते सांगा.",
    "hi-IN": "संपर्क में रुकावट के कारण पुराना संदर्भ उपलब्ध नहीं है। कृपया बताएँ कि आपको किस स्टॉप से कहाँ जाना है, या किस बस पास की जानकारी चाहिए।",
    "en-IN": "Due to a brief connection interruption, your previous context is not available. Please tell me your origin and destination, or which bus pass you are inquiring about."
}

DEGRADED_TECHNICAL_ERROR_PROMPTS = {
    "mr-IN": "माफ करा, तांत्रिक अडचणीमुळे मी माहिती शोधू शकलो नाही. कृपया तुमचा प्रश्न पुन्हा विचारा, जसे की 'सीबीएस ते नाशिक रोड बस कधी आहे?' किंवा 'बस पास कसा काढायचा?'.",
    "hi-IN": "माफ़ कीजिए, तकनीकी समस्या के कारण मैं यह जानकारी तुरंत नहीं ढूंढ सका। कृपया अपना प्रश्न दोबारा पूछें, जैसे 'सीबीएस से नाशिक रोड बस कब है?' या 'बस पास कैसे बनवाएं?'।",
    "en-IN": "I apologize, but I could not retrieve that information due to a technical issue. Please ask your query again, such as 'bus from CBS to Nashik Road' or 'how to apply for a bus pass'."
}

ANAPHORIC_FOLLOW_UP_PATTERNS = {
    "mr-IN": [
        r'त्यासाठी', r'त्याचा', r'त्याची', r'त्याचे', r'त्यांना', r'त्यात',
        r'तो\s+(?:कुठून|कसा|कधी)', r'ती\s+(?:कुठून|कशी|कधी)', r'ते\s+(?:कुठून|कसे|कधी)',
        r'कधी\s+(?:सुटेल|येईल|निघेल|जाईल)', r'पुढची\s+(?:कधी|बस)', r'पहिली\s+(?:कधी|बस)',
        r'भाडे\s+किती', r'पैसे\s+किती', r'तिकीट\s+किती', r'कुठून\s+काढू', r'कसा\s+काढू',
        r'कागदपत्रे\s+(?:काय|कोणती)', r'स्वागतपत्र'
    ],
    "hi-IN": [
        r'उसके\s+लिए', r'उसका', r'उसकी', r'उसके',
        r'कब\s+(?:छूटेगी|आएगी|निकलेगी|जाएगी)', r'अगली\s+(?:कब|बस)', r'पहली\s+(?:कब|बस)',
        r'किराया\s+कितना', r'पैसे\s+कितने', r'कहाँ\s+से\s+लूँ', r'कैसे\s+लूँ',
        r'दस्तावेज\s+क्या'
    ],
    "en-IN": [
        r'for\s+that', r'for\s+this', r'when\s+(?:will|does)\s+it\s+(?:leave|depart|arrive)',
        r'next\s+(?:bus|one)', r'first\s+(?:bus|one)', r'how\s+much\s+(?:is\s+it|does\s+it\s+cost)',
        r'where\s+(?:can\s+i|to)\s+get\s+it', r'what\s+documents'
    ]
}


def is_anaphoric_follow_up(query: str, language: str = "mr-IN") -> bool:
    """Checks if the query is an anaphoric follow-up that depends on prior conversational context."""
    import re
    clean = query.strip()
    patterns = ANAPHORIC_FOLLOW_UP_PATTERNS.get(language, ANAPHORIC_FOLLOW_UP_PATTERNS["mr-IN"])
    return any(re.search(pat, clean, re.IGNORECASE) for pat in patterns)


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
        # Supports active domain entity and multi-turn category inheritance
        # -------------------------------------------------------------
        active_cat = None
        active_ents = []
        if context_data:
            active_cat = context_data.get("active_policy_category") or context_data.get("active_category")
            active_ents = context_data.get("active_domain_entities") or []

        if not active_cat and session_id:
            try:
                from backend.app.services.conversation_context import context_engine
                s_ctx = context_engine.get_context(session_id)
                if s_ctx:
                    active_cat = getattr(s_ctx, "active_policy_category", None)
                    active_ents = getattr(s_ctx, "active_domain_entities", [])
            except Exception:
                pass

        t_policy_start = time.perf_counter()
        policy_res: PolicyMatchResult = hybrid_policy_engine.match(
            clean_query,
            language=language,
            active_domain_entities=active_ents,
            active_category=active_cat
        )
        policy_ms = round((time.perf_counter() - t_policy_start) * 1000, 2)

        if policy_res.matched and policy_res.handled_deterministically and policy_res.answer_text:
            if session_id:
                try:
                    from backend.app.services.conversation_context import (
                        SessionLockAcquisitionError,
                        context_engine,
                    )
                    context_engine.update_policy_metadata(
                        session_id=session_id,
                        active_policy_category=policy_res.category,
                        active_domain_entities=[policy_res.category, policy_res.intent or ""],
                    )
                except SessionLockAcquisitionError as lock_err:
                    logger.warning(
                        f"[Orchestrator] Skipped policy metadata persistence for session {session_id}: {lock_err}"
                    )
                except Exception as meta_err:
                    logger.warning(
                        f"[Orchestrator] Failed updating policy metadata for session {session_id}: {meta_err}"
                    )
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
        #
        # FAIL-SAFE DEGRADED MODE: If the user query is an anaphoric follow-up
        # (e.g. 'त्यासाठी काय लागेल?', 'कधी सुटेल?'), but conversational context
        # is missing (e.g. cross-worker hop, Redis drop, or lost session state),
        # NEVER call the generative LLM to guess or hallucinate missing facts!
        # Instead, return a deterministic localized context recovery prompt.
        # -------------------------------------------------------------
        has_prior_context = bool(
            active_cat or active_ents or
            (conversation_history and len(conversation_history) > 0)
        )
        effective_history = list(conversation_history) if isinstance(conversation_history, list) else None
        if effective_history is None and session_id:
            try:
                from backend.app.services.conversation_context import context_engine
                effective_history = context_engine.build_llm_history(session_id, max_turns=3)
                if effective_history:
                    has_prior_context = True
            except Exception:
                effective_history = None

        if not has_prior_context and session_id:
            try:
                from backend.app.services.conversation_context import context_engine
                s_ctx = context_engine.get_context(session_id)
                if s_ctx and (s_ctx.origin or s_ctx.destination or s_ctx.selected_rno or s_ctx.active_policy_category):
                    has_prior_context = True
            except Exception:
                pass

        if not has_prior_context and is_anaphoric_follow_up(clean_query, language=language):
            logger.warning(
                f"[Orchestrator] Anaphoric query '{clean_query}' received without active context "
                f"(session={session_id}). Entering fail-safe degraded recovery mode (never hallucinate)."
            )
            rec_text = DEGRADED_CONTEXT_RECOVERY_PROMPTS.get(language, DEGRADED_CONTEXT_RECOVERY_PROMPTS["mr-IN"])
            from backend.app.services.number_formatter import format_text_for_speech
            speech = format_text_for_speech(rec_text, lang=language)
            return OrchestratedResponse(
                text=rec_text,
                speech_text=speech,
                response_source="degraded_recovery",
                handled_deterministically=True,
                intent="degraded_context_recovery",
                latency_ms=round((time.perf_counter() - t_start) * 1000, 2),
                telemetry={
                    "is_degraded": True,
                    "reason": "missing_context_anaphora_prevention",
                    "source": "fail_safe_degraded_orchestrator"
                }
            )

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
                conversation_history=effective_history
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
            fallback_text = DEGRADED_TECHNICAL_ERROR_PROMPTS.get(language, DEGRADED_TECHNICAL_ERROR_PROMPTS["mr-IN"])
            from backend.app.services.number_formatter import format_text_for_speech
            speech = format_text_for_speech(fallback_text, lang=language)
            return OrchestratedResponse(
                text=fallback_text,
                speech_text=speech,
                response_source="degraded_recovery",
                handled_deterministically=True,
                intent="degraded_llm_recovery",
                latency_ms=round((time.perf_counter() - t_start) * 1000, 2),
                telemetry={
                    "is_degraded": True,
                    "reason": "llm_invocation_failure",
                    "error": str(e)
                }
            )


# Global singleton
response_orchestrator = ResponseOrchestrator()
