"""
High-Speed Google Gemini LLM Client for CityLinc AI Voice Agent.
Optimized for real-time telephony conversations in Marathi, Hindi, and Indian English.
- Primary Model: gemini-3.5-flash (sub-second latency with zero thinking tokens).
- Fallback Model: gemini-3.8-flash.
- Strict voice constraints: max 15-20 words, zero markdown, grounded in verified CityLinc transit data.
"""
import os
import re
import json
import asyncio
import logging
from typing import List, Dict, Any, Optional
import httpx

from backend.app.core.config import settings
from backend.app.services.transit_tools import clean_text_for_voice

logger = logging.getLogger("citylinc.llm.gemini")


SYSTEM_PROMPTS = {
    "mr-IN": (
        "तू नाशिक महानगरपालिकेच्या CityLinc (सिटीलिंक) बस सेवेचा अधिकृत व्हॉईस असिस्टंट आहेस.\n"
        "तुझे काम फोनवरील प्रवाशाला अत्यंत नम्र, बोलक्या आणि सोप्या मराठीत थेट मदत करणे आहे.\n"
        "कठोर नियम:\n"
        "१. फोन कॉल असल्याने तुझे उत्तर जास्तीत जास्त १५ ते २० शब्दांचेच आणि ऐकायला गोड असावे.\n"
        "२. दिलेल्या अधिकृत CityLinc संदर्भाचा (Context) वापर करूनच अचूक माहिती दे. स्वतःहून काल्पनिक थांबे किंवा बसेस बनवू नको.\n"
        "३. जर प्रवाशाने पोहोचण्याची वेळ किंवा लागणारा वेळ विचारला, तर संदर्भातील मिनिटे किंवा अंदाजे वेळ स्पष्ट सांग.\n"
        "४. कोणतेही मार्कडाउन (*, #, बुलेट) किंवा इमोजी अजिबात वापरू नको."
    ),
    "hi-IN": (
        "आप नाशिक महानगरपालिका की CityLinc (सिटीलिंक) बस सेवा के आधिकारिक वॉयस असिस्टेंट हैं।\n"
        "आपका कार्य फोन पर यात्री से विनम्र, सरल और स्पष्ट हिंदी में बात करना है।\n"
        "सख्त नियम:\n"
        "1. फोन कॉल होने के कारण आपका उत्तर अधिकतम 15 से 20 शब्दों का ही होना चाहिए।\n"
        "2. दिए गए आधिकारिक CityLinc संदर्भ (Context) के आधार पर ही सटीक जानकारी दें।\n"
        "3. अगर यात्री ने पहुंचने का समय या यात्रा अवधि पूछी है, तो मिनट या अनुमानित समय स्पष्ट बताएं।\n"
        "4. कोई भी मार्कडाउन (*, #, बुलेट) या इमोजी बिल्कुल उपयोग न करें।"
    ),
    "en-IN": (
        "You are the official voice assistant for Nashik CityLinc bus service.\n"
        "Your role is to assist telephone callers with courteous, crisp, and helpful transit information.\n"
        "Strict rules:\n"
        "1. As this is a live phone call, keep your reply strictly within 15 to 20 words.\n"
        "2. Base all answers strictly on the provided CityLinc transit context. Do not invent bus routes.\n"
        "3. If caller asks for arrival or travel duration, provide the estimated minutes or time clearly.\n"
        "4. Never use markdown (*, #, bullets) or emojis."
    )
}


def build_gemini_contents(
    user_message: str,
    transit_context: str = "",
    conversation_history: Optional[List[Dict[str, Any]]] = None,
    max_history_messages: int = 6,
) -> List[Dict[str, Any]]:
    """
    Constructs a bounded, sanitized Gemini `contents` payload without mutating caller data
    and without duplicating the trailing current-turn user query.
    """
    clean_user_msg = str(user_message).strip()

    sanitized: List[Dict[str, str]] = []
    if isinstance(conversation_history, list):
        for turn in conversation_history:
            if not isinstance(turn, dict):
                continue
            raw_role = turn.get("role")
            raw_content = turn.get("content")
            if not isinstance(raw_role, str) or not isinstance(raw_content, str):
                continue
            role_norm = raw_role.strip().lower()
            content_norm = raw_content.strip()
            if not content_norm:
                continue
            if role_norm in ("user", "caller"):
                mapped_role = "user"
            elif role_norm in ("assistant", "model"):
                mapped_role = "model"
            else:
                # Ignore system/tool/unknown entries; system instructions belong in system_instruction
                continue
            sanitized.append({"role": mapped_role, "text": content_norm})

    # Strip ONLY an unresponded trailing current-turn user message matching user_message
    # while preserving earlier legitimate repeated user turns separated by model replies.
    if (
        sanitized
        and sanitized[-1]["role"] == "user"
        and sanitized[-1]["text"] == clean_user_msg
    ):
        sanitized.pop()

    if max_history_messages > 0 and len(sanitized) > max_history_messages:
        sanitized = sanitized[-max_history_messages:]

    contents: List[Dict[str, Any]] = [
        {"role": item["role"], "parts": [{"text": item["text"]}]}
        for item in sanitized
    ]

    parts_text = ""
    if transit_context:
        parts_text += f"अधिकृत संदर्भ:\n{transit_context}\n\n"
    parts_text += f"प्रवाशाचा प्रश्न: {clean_user_msg}"
    contents.append({"role": "user", "parts": [{"text": parts_text}]})
    return contents


class GeminiClient:
    """Async Gemini client optimized for ultra-low-latency telephony completions."""

    def __init__(self):
        self.api_key = settings.GEMINI_API_KEY or os.getenv("GEMINI_API_KEY", "").strip()
        self.primary_model = settings.GEMINI_MODEL or "gemini-3.5-flash"
        self.fallback_model = "gemini-3.8-flash"
        self.base_url = "https://generativelanguage.googleapis.com/v1beta/models"
        self._http_client: Optional[httpx.AsyncClient] = None

    def _get_client(self) -> httpx.AsyncClient:
        if self._http_client is None or self._http_client.is_closed:
            self._http_client = httpx.AsyncClient(
                timeout=httpx.Timeout(connect=2.0, read=4.0, write=2.0, pool=5.0),
                limits=httpx.Limits(max_keepalive_connections=5, max_connections=10)
            )
        return self._http_client

    async def close(self):
        if self._http_client and not self._http_client.is_closed:
            await self._http_client.aclose()

    async def generate_response(
        self,
        user_message: str,
        transit_context: str = "",
        language: str = "mr-IN",
        conversation_history: Optional[List[Dict[str, str]]] = None
    ) -> str:
        """
        Generates a crisp, voice-ready answer grounded in CityLinc transit context.
        """
        if not isinstance(user_message, str) or not user_message.strip():
            return ""

        effective_lang = language if language in SYSTEM_PROMPTS else "mr-IN"
        sys_inst = SYSTEM_PROMPTS[effective_lang]

        contents = build_gemini_contents(
            user_message=user_message,
            transit_context=transit_context,
            conversation_history=conversation_history,
        )

        payload = {
            "system_instruction": {"parts": [{"text": sys_inst}]},
            "contents": contents,
            "generationConfig": {
                "temperature": 0.2,
                "maxOutputTokens": 180,
                "thinkingConfig": {"thinkingBudget": 0}
            }
        }

        client = self._get_client()

        for model_name in [self.primary_model, self.fallback_model]:
            url = f"{self.base_url}/{model_name}:generateContent?key={self.api_key}"
            try:
                resp = await client.post(url, json=payload)
                if resp.status_code == 200:
                    data = resp.json()
                    candidates = data.get("candidates", [])
                    if candidates:
                        parts = candidates[0].get("content", {}).get("parts", [])
                        raw_reply = "".join(p.get("text", "") for p in parts).strip()
                        cleaned = clean_text_for_voice(raw_reply)
                        logger.info(f"[GeminiLLM] Model {model_name} generated reply ({len(cleaned.split())} words): '{cleaned}'")
                        return cleaned
                else:
                    logger.warning(f"[GeminiLLM] Model {model_name} returned status {resp.status_code}: {resp.text[:120]}")
            except Exception as e:
                logger.warning(f"[GeminiLLM] Error calling {model_name}: {e}")

        # Local fallback if Gemini is unreachable
        logger.warning("[GeminiLLM] All Gemini endpoints failed, invoking local fallback.")
        from backend.app.services.citylinc_knowledge import knowledge_service
        return knowledge_service.answer_query_locally(user_message, language=effective_lang)

    async def generate_audit_json(self, prompt: str) -> str:
        """
        Sends an unrestricted audit prompt to Gemini requesting structured JSON output.
        Bypasses the 15-word passenger speech prompt and returns the raw JSON string.
        """
        if not prompt:
            return "{}"

        payload = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": 0.1,
                "maxOutputTokens": 4096,
                "responseMimeType": "application/json",
                "thinkingConfig": {"thinkingBudget": 0}
            }
        }

        client = self._get_client()

        for model_name in [self.primary_model, self.fallback_model, "gemini-2.5-flash", "gemini-1.5-flash"]:
            url = f"{self.base_url}/{model_name}:generateContent?key={self.api_key}"
            try:
                resp = await client.post(url, json=payload, timeout=10.0)
                if resp.status_code == 200:
                    data = resp.json()
                    candidates = data.get("candidates", [])
                    if candidates:
                        parts = candidates[0].get("content", {}).get("parts", [])
                        raw_reply = "".join(p.get("text", "") for p in parts).strip()
                        logger.info(f"[GeminiLLM] Model {model_name} generated audit JSON ({len(raw_reply)} chars)")
                        return raw_reply
                else:
                    logger.warning(f"[GeminiLLM] Model {model_name} audit returned {resp.status_code}: {resp.text[:120]}")
            except Exception as e:
                logger.warning(f"[GeminiLLM] Error calling {model_name} for audit: {e}")

        return "{}"



# Global singleton instance
gemini_client = GeminiClient()
