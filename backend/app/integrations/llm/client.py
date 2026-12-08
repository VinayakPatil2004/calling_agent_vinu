"""
LLM Client for CityLinc AI Voice Agent.
Phase 6 Hybrid AI:
- Ultra-fast Groq LLaMA 3.3 70B Versatile as primary conversational engine (~200ms TTFT).
- OpenAI GPT-4o-mini as secondary fallback.
- Authoritative Transit Tool Calling (Function Calling) preventing hallucinations.
- Voice text sanitization (stripping markdown/emojis) for crisp TTS.
- Circuit breaker protection and 3.5s cascading budget.
- Local deterministic transit engine fallback (Tier 3).
"""
import json
import asyncio
import logging
from typing import List, Dict, Any, Optional
import httpx

from backend.app.core.config import settings
from backend.app.services.citylinc_knowledge import knowledge_service
from backend.app.services.circuit_breaker import groq_circuit_breaker, openai_circuit_breaker
from backend.app.services.transit_tools import (
    TRANSIT_TOOLS_SCHEMA,
    execute_transit_tool,
    clean_text_for_voice
)

logger = logging.getLogger("citylinc.llm")


class LLMClient:
    """Orchestrates hybrid multilingual completions with authoritative tool calling."""

    def __init__(self):
        self.groq_key = settings.GROQ_API_KEY
        self.openai_key = settings.OPENAI_API_KEY

    async def _execute_with_tools(
        self,
        client: httpx.AsyncClient,
        endpoint: str,
        headers: Dict[str, str],
        model: str,
        messages: List[Dict[str, Any]],
        temperature: float = 0.3,
        max_tokens: int = 150
    ) -> Optional[str]:
        """
        Sends chat completion request with transit tool schemas.
        If the model requests tool execution, executes tools against local database
        and obtains final conversational reply.
        """
        payload = {
            "model": model,
            "messages": messages,
            "tools": TRANSIT_TOOLS_SCHEMA,
            "tool_choice": "auto",
            "temperature": temperature,
            "max_tokens": max_tokens
        }

        resp = await client.post(endpoint, headers=headers, json=payload)
        if resp.status_code != 200:
            logger.warning(f"Provider {model} returned status {resp.status_code}: {resp.text[:150]}")
            return None

        data = resp.json()
        choice = data.get("choices", [{}])[0]
        msg = choice.get("message", {})

        # Check if model requested tool calls
        tool_calls = msg.get("tool_calls", [])
        if not tool_calls:
            content = msg.get("content", "")
            return clean_text_for_voice(content) if content else None

        logger.info(f"[LLM Tools] Model {model} invoked {len(tool_calls)} transit tools.")
        # Execute each requested tool
        conversation_payload = list(messages)
        conversation_payload.append(msg)

        for tc in tool_calls:
            call_id = tc.get("id")
            fn = tc.get("function", {})
            fn_name = fn.get("name")
            try:
                fn_args = json.loads(fn.get("arguments", "{}"))
            except Exception:
                fn_args = {}

            logger.info(f"[LLM Tool Call] Executing {fn_name} with args: {fn_args}")
            tool_result = await execute_transit_tool(fn_name, fn_args)

            conversation_payload.append({
                "role": "tool",
                "tool_call_id": call_id,
                "name": fn_name,
                "content": json.dumps(tool_result, ensure_ascii=False)
            })

        # Second completion to turn tool results into speakable response
        second_payload = {
            "model": model,
            "messages": conversation_payload,
            "temperature": temperature,
            "max_tokens": max_tokens
        }

        second_resp = await client.post(endpoint, headers=headers, json=second_payload)
        if second_resp.status_code == 200:
            final_data = second_resp.json()
            final_content = final_data.get("choices", [{}])[0].get("message", {}).get("content", "")
            return clean_text_for_voice(final_content) if final_content else None

        return None

    async def generate_response(
        self,
        messages: List[Dict[str, str]],
        language_code: str = "mr-IN",
        language: Optional[str] = None
    ) -> str:
        """
        Generates conversational response using 3-tier hybrid routing:
        Tier 1: Instant local exact knowledge check (0ms).
        Tier 2: Groq LLaMA 3.3 70B / OpenAI GPT-4o-mini with transit tool calling.
        Tier 3: Smart local semantic fallback guaranteeing zero dead-air.
        """
        effective_language = language or language_code or "mr-IN"
        sanitized_messages: List[Dict[str, str]] = []
        for m in messages or []:
            if not isinstance(m, dict):
                continue
            r = m.get("role")
            c = m.get("content")
            if isinstance(r, str) and isinstance(c, str) and c.strip():
                sanitized_messages.append({"role": r.strip(), "content": c.strip()})

        user_message = ""
        last_user_idx = -1
        for idx in range(len(sanitized_messages) - 1, -1, -1):
            if sanitized_messages[idx]["role"] in ("user", "caller"):
                user_message = sanitized_messages[idx]["content"]
                last_user_idx = idx
                break

        # Exclude the trailing current-turn user message when passing prior history to GeminiClient
        # so Gemini never receives the current question twice.
        if last_user_idx == len(sanitized_messages) - 1 and last_user_idx >= 0:
            prior_gemini_history = sanitized_messages[:-1]
        else:
            prior_gemini_history = list(sanitized_messages)

        # Check transit relevance: if user utterance is off-domain ambient chatter, return empty string
        # Never drop queries if active conversation history exists (e.g. conversational follow-ups, complaints, questions)
        has_history = len(prior_gemini_history) > 0 or any(
            m.get("role") in ("assistant", "model") for m in sanitized_messages
        )
        if not has_history:
            try:
                from backend.app.services.conversation_context import context_engine
                if user_message and not context_engine.is_transit_relevant(user_message):
                    logger.info(f"LLM generate_response: Silently dropping off-domain ambient chatter: '{user_message}'")
                    return ""
            except Exception as e:
                logger.debug(f"Relevance check in LLM generate_response bypassed: {e}")

        # 1. Tier 1: Local transit knowledge engine match (0ms)
        local_ans = knowledge_service.answer_query_locally(user_message, language=effective_language)
        if local_ans:
            logger.info(f"Local transit knowledge match for: '{user_message[:30]}...' -> '{local_ans[:30]}...'")
            return clean_text_for_voice(local_ans)

        # Build focused system prompt with tool calling instructions
        relevant_context = knowledge_service.retrieve_relevant_context(user_message)
        system_prompt = (
            f"{knowledge_service.get_system_prompt(effective_language, relevant_context=relevant_context)}\n"
            "IMPORTANT RULES FOR VOICE:\n"
            "1. You MUST use available tools (search_bus_route, get_bus_timetable, calculate_journey_fare, find_nearby_stops) "
            "for accurate bus route, fare, and timetable information. NEVER invent bus numbers or fares.\n"
            "2. Keep answers short and concise: maximum 2 to 3 sentences suitable for spoken audio.\n"
            "3. Do NOT use markdown asterisks (**bold**), headers (#), bullet points (-), or emojis."
        )

        full_messages = [{"role": "system", "content": system_prompt}] + sanitized_messages[-6:]

        # 2. Tier 2: Cascade cloud providers with tool calling inside 3.5s budget
        async def _cascade_providers() -> Optional[str]:
            # Priority 0: Google Gemini 3.5 Flash (Paid Ultra-Low-Latency Indic Voice Engine)
            if settings.GEMINI_API_KEY:
                try:
                    from backend.app.integrations.llm.gemini_client import gemini_client
                    gem_reply = await gemini_client.generate_response(
                        user_message=user_message,
                        transit_context=relevant_context,
                        language=effective_language,
                        conversation_history=prior_gemini_history
                    )
                    if gem_reply:
                        logger.info(f"[LLMClient] Gemini 3.5 Flash resolved answer: '{gem_reply}'")
                        return gem_reply
                except Exception as e:
                    logger.warning(f"Gemini LLM call failed: {e}")

            # Priority 1: Groq LLaMA 3.3 70B Versatile (~200ms TTFT)
            if self.groq_key and groq_circuit_breaker.can_execute():
                try:
                    async with httpx.AsyncClient(timeout=2.0) as client:
                        reply = await self._execute_with_tools(
                            client=client,
                            endpoint="https://api.groq.com/openai/v1/chat/completions",
                            headers={"Authorization": f"Bearer {self.groq_key}"},
                            model="llama-3.3-70b-versatile",
                            messages=full_messages,
                            temperature=0.3
                        )
                        if reply:
                            groq_circuit_breaker.record_success()
                            return reply
                        else:
                            groq_circuit_breaker.record_failure(status_code=502)
                except Exception as e:
                    logger.warning(f"Groq LLM call failed: {e}")
                    groq_circuit_breaker.record_failure(status_code=504)

            # Priority 2: OpenAI GPT-4o-mini (~400ms TTFT)
            if self.openai_key and openai_circuit_breaker.can_execute():
                try:
                    async with httpx.AsyncClient(timeout=2.5) as client:
                        reply = await self._execute_with_tools(
                            client=client,
                            endpoint="https://api.openai.com/v1/chat/completions",
                            headers={"Authorization": f"Bearer {self.openai_key}"},
                            model="gpt-4o-mini",
                            messages=full_messages,
                            temperature=0.4
                        )
                        if reply:
                            openai_circuit_breaker.record_success()
                            return reply
                        else:
                            openai_circuit_breaker.record_failure(status_code=502)
                except Exception as e:
                    logger.warning(f"OpenAI LLM call failed: {e}")
                    openai_circuit_breaker.record_failure(status_code=504)

            return None

        try:
            cloud_reply = await asyncio.wait_for(_cascade_providers(), timeout=3.5)
            if cloud_reply:
                return cloud_reply
        except asyncio.TimeoutError:
            logger.warning("LLM cascade hit 3.5s budget timeout. Engaging Tier 3 local semantic fallback.")
        except Exception as e:
            logger.error(f"Unexpected error during LLM generation: {e}")

        # 3. Tier 3: Smart Local Semantic Fallback (Zero Dead-Air Guarantee)
        return self._local_semantic_fallback(user_message, language_code)

    def _local_semantic_fallback(self, user_message: str, language_code: str = "mr-IN") -> str:
        """Tier 3: Smart Local Semantic Fallback (Zero Dead-Air Guarantee)."""
        msg_clean = (user_message or "").strip()

        # Check transit relevance: if off-domain ambient chatter reached fallback, stay silent
        try:
            from backend.app.services.conversation_context import context_engine
            if not context_engine.is_transit_relevant(msg_clean):
                logger.info(f"LLM fallback: Silently dropping off-domain ambient chatter: '{msg_clean}'")
                return ""
        except Exception as e:
            logger.debug(f"Relevance check in LLM fallback bypassed: {e}")

        words = msg_clean.split()

        # If user input is very short (<= 2 words or <= 8 chars) or generic
        if len(words) <= 2 or len(msg_clean) <= 8:
            if language_code == "mr-IN":
                return clean_text_for_voice(
                    "मी सिटीलिंक नाशिक बस सहाय्यक आहे. मी आपल्याला बस मार्ग, वेळापत्रक आणि तिकीट दरांची माहिती देऊ शकतो. आपल्याला कोठे जायचे आहे?"
                )
            elif language_code == "hi-IN":
                return clean_text_for_voice(
                    "मैं सिटीलिंक नाशिक बस सहायक हूँ। मैं आपको बस रूट, समय सारणी और किराए की जानकारी दे सकता हूँ। आपको कहाँ जाना है?"
                )
            else:
                return clean_text_for_voice(
                    "I am the CityLinc Nashik bus assistant. I can help you with bus routes, timetables, and fares. Where would you like to travel?"
                )

        if language_code == "mr-IN":
            return clean_text_for_voice(
                "मी सिटीलिंक नाशिक बस सहाय्यक आहे. आपल्याला कोणत्या थांब्यावरून कुठे जायचे आहे किंवा कोणत्या बसची माहिती हवी आहे ते कृपया सांगा."
            )
        elif language_code == "hi-IN":
            return clean_text_for_voice(
                "मैं सिटीलिंक नाशिक बस सहायक हूँ। कृपया बताएं कि आपको किस बस स्टॉप से कहाँ जाना है या कौन सी बस की जानकारी चाहिए।"
            )
        else:
            return clean_text_for_voice(
                "I am your CityLinc Nashik bus assistant. Please let me know your departure and arrival bus stops, or the bus route you need."
            )


# Global singleton
llm_client = LLMClient()
