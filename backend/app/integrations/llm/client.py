"""
LLM Client for CityLinc AI Voice Agent.
Supports Sarvam LLM, OpenAI, Groq, and CityLinc local transit knowledge engine.
Phase 3: Hardened with 3.5s Hard Cascading Timeout Budget and Circuit Breakers.
"""
import asyncio
import logging
from typing import List, Dict, Any, Optional
import httpx

from backend.app.core.config import settings
from backend.app.services.citylinc_knowledge import knowledge_service
from backend.app.services.circuit_breaker import sarvam_circuit_breaker, groq_circuit_breaker, openai_circuit_breaker

logger = logging.getLogger("citylinc.llm")


class LLMClient:
    """Orchestrates multilingual completions for CityLinc Transit Assistant."""

    def __init__(self):
        self.sarvam_key = settings.SARVAM_API_KEY
        self.openai_key = settings.OPENAI_API_KEY
        self.groq_key = settings.GROQ_API_KEY

    async def generate_response(
        self,
        messages: List[Dict[str, str]],
        language_code: str = "mr-IN"
    ) -> str:
        """
        Generates conversational response maintaining context and language.
        Hard latency budget: 3.5s maximum across all cloud providers.
        Falls back seamlessly to deterministic local transit engine.
        """
        user_message = ""
        for m in reversed(messages):
            if m.get("role") == "user":
                user_message = m.get("content", "")
                break

        # 1. Check local knowledge base first for rapid, exact transit facts (0ms)
        local_ans = knowledge_service.answer_query_locally(user_message, language=language_code)
        if local_ans:
            logger.info(f"Local transit knowledge match for query: '{user_message[:30]}...' -> '{local_ans[:30]}...'")
            return local_ans

        # Extract focused context from the 315-route knowledge base
        relevant_context = knowledge_service.retrieve_relevant_context(user_message)
        system_prompt = knowledge_service.get_system_prompt(language_code, relevant_context=relevant_context)
        full_messages = [{"role": "system", "content": system_prompt}] + messages[-6:]

        # 2. Attempt cloud completions inside a strict 3.5s hard timeout budget
        async def _cascade_providers() -> Optional[str]:
            # Provider A: Sarvam (if circuit is closed)
            if self.sarvam_key and len(self.sarvam_key) > 8 and sarvam_circuit_breaker.can_execute():
                try:
                    async with httpx.AsyncClient(timeout=2.0) as client:
                        resp = await client.post(
                            f"{settings.SARVAM_BASE_URL}/v1/chat/completions",
                            headers={
                                "api-subscription-key": self.sarvam_key,
                                "Content-Type": "application/json"
                            },
                            json={
                                "model": "sarvam-105b-conversations",
                                "messages": full_messages,
                                "temperature": 0.5,
                                "max_tokens": 120
                            }
                        )
                        if resp.status_code == 200:
                            data = resp.json()
                            sarvam_circuit_breaker.record_success()
                            return data["choices"][0]["message"]["content"].strip()
                        else:
                            sarvam_circuit_breaker.record_failure(status_code=resp.status_code)
                except Exception as e:
                    logger.warning(f"Sarvam LLM call failed: {e}")
                    sarvam_circuit_breaker.record_failure(status_code=504)

            # Provider B: Groq (if circuit is closed)
            if self.groq_key and groq_circuit_breaker.can_execute():
                try:
                    async with httpx.AsyncClient(timeout=2.0) as client:
                        resp = await client.post(
                            "https://api.groq.com/openai/v1/chat/completions",
                            headers={"Authorization": f"Bearer {self.groq_key}"},
                            json={
                                "model": "llama-3.3-70b-versatile",
                                "messages": full_messages,
                                "temperature": 0.4,
                                "max_tokens": 120
                            }
                        )
                        if resp.status_code == 200:
                            groq_circuit_breaker.record_success()
                            return resp.json()["choices"][0]["message"]["content"].strip()
                        else:
                            groq_circuit_breaker.record_failure(status_code=resp.status_code)
                except Exception as e:
                    logger.warning(f"Groq LLM call failed: {e}")
                    groq_circuit_breaker.record_failure(status_code=504)

            # Provider C: OpenAI (if circuit is closed)
            if self.openai_key and openai_circuit_breaker.can_execute():
                try:
                    async with httpx.AsyncClient(timeout=2.0) as client:
                        resp = await client.post(
                            "https://api.openai.com/v1/chat/completions",
                            headers={"Authorization": f"Bearer {self.openai_key}"},
                            json={
                                "model": "gpt-4o-mini",
                                "messages": full_messages,
                                "temperature": 0.5,
                                "max_tokens": 120
                            }
                        )
                        if resp.status_code == 200:
                            openai_circuit_breaker.record_success()
                            return resp.json()["choices"][0]["message"]["content"].strip()
                        else:
                            openai_circuit_breaker.record_failure(status_code=resp.status_code)
                except Exception as e:
                    logger.warning(f"OpenAI LLM call failed: {e}")
                    openai_circuit_breaker.record_failure(status_code=504)

            return None

        try:
            cloud_reply = await asyncio.wait_for(_cascade_providers(), timeout=3.5)
            if cloud_reply:
                return cloud_reply
        except asyncio.TimeoutError:
            logger.warning("LLM cascade hit 3.5s budget timeout. Engaging immediate local fallback.")
        except Exception as e:
            logger.error(f"Unexpected error during LLM generation: {e}")

        # 3. Graceful multilingual default response (Zero Dead-Air guarantee)
        if language_code == "mr-IN":
            return f"मी सिटीलिंक नाशिक बस सहाय्यक आहे. मी तुमच्या '{user_message}' या प्रश्नाबद्दल बस मार्ग, वेळ किंवा पासची माहिती शोधत आहे. कृपया बस क्रमांक सांगा."
        elif language_code == "hi-IN":
            return f"मैं सिटीलिंक नाशिक बस सहायक हूँ। मुझे आपके प्रश्न '{user_message}' के लिए बस रूट या समय बताएं।"
        else:
            return f"I am your CityLinc Nashik bus assistant. Regarding '{user_message}', please tell me your desired route number or bus stop."


# Global singleton
llm_client = LLMClient()
