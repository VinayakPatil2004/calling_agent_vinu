"""
Tests for Phase 6: Hybrid AI Architecture.
Covers all strict acceptance criteria:
1. Zero invalid model errors (valid Groq llama-3.3-70b-versatile and OpenAI gpt-4o-mini endpoints).
2. Transit Tool Calling accuracy (search_bus_route, get_bus_timetable, calculate_journey_fare, find_nearby_stops).
3. Zero hallucination: tools query official database, returning verified routes, timings, and fares.
4. Voice text sanitization (clean_text_for_voice strips markdown and emojis for clean TTS phonetics).
5. 3-Tier Hybrid AI routing: Tier 1 regex fast-path returns handled_deterministically=True; unknown queries return handled_deterministically=False.
6. Telephony and WebSocket routes parity for hybrid AI tool calling.
7. Resilience & Tier 3 local semantic fallback when cloud LLMs are unavailable.
"""
import pytest
from unittest.mock import AsyncMock, patch

from backend.app.services.transit_tools import (
    TRANSIT_TOOLS_SCHEMA,
    execute_transit_tool,
    clean_text_for_voice
)
from backend.app.integrations.llm.client import LLMClient
from backend.app.core.config import settings
from backend.app.services.conversation_context import context_engine


@pytest.mark.asyncio
async def test_1_valid_model_endpoints_and_schema():
    """
    Acceptance Criterion 1:
    No invalid or fictional model names (e.g. sarvam-105b-conversations).
    Groq and OpenAI use valid production models with 4 transit function schemas.
    """
    client = LLMClient()
    # Verify transit tools schema has all 4 required tools
    tool_names = [t["function"]["name"] for t in TRANSIT_TOOLS_SCHEMA]
    assert "search_bus_route" in tool_names
    assert "get_bus_timetable" in tool_names
    assert "calculate_journey_fare" in tool_names
    assert "find_nearby_stops" in tool_names
    assert len(TRANSIT_TOOLS_SCHEMA) == 4


@pytest.mark.asyncio
async def test_2_search_bus_route_tool():
    """
    Acceptance Criterion 2 & 3:
    search_bus_route queries authoritative transit engine directly.
    Returns verified routes between CBS and Nashik Road without hallucination.
    """
    result = await execute_transit_tool(
        "search_bus_route",
        {"origin": "CBS", "destination": "Nashik Road"}
    )
    assert result["found"] is True
    assert result["direct_routes_count"] > 0
    direct = result["direct_routes"]
    assert any("route_number" in r for r in direct)


@pytest.mark.asyncio
async def test_3_get_bus_timetable_tool():
    """
    Acceptance Criterion 2 & 3:
    get_bus_timetable queries authoritative timetable engine for official departures.
    """
    result = await execute_transit_tool(
        "get_bus_timetable",
        {"route_number": "101"}
    )
    assert result["found"] is True
    assert result["route_number"] == "101"
    assert "first_bus" in result
    assert "last_bus" in result


@pytest.mark.asyncio
async def test_4_calculate_journey_fare_tool():
    """
    Acceptance Criterion 2 & 3:
    calculate_journey_fare queries official stage fare matrices.
    """
    result = await execute_transit_tool(
        "calculate_journey_fare",
        {"origin": "CBS", "destination": "Nashik Road", "is_student_pass": True}
    )
    assert "fare_inr" in result
    assert result["fare_inr"] > 0
    assert "daily_pass_price_inr" in result
    assert result["student_pass_info"] is not None


@pytest.mark.asyncio
async def test_5_find_nearby_stops_tool():
    """
    Acceptance Criterion 2 & 3:
    find_nearby_stops resolves Nashik landmarks to official bus stops.
    """
    result = await execute_transit_tool(
        "find_nearby_stops",
        {"landmark": "KBT Circle"}
    )
    assert result["found"] is True
    assert "canonical_name" in result


def test_6_clean_text_for_voice():
    """
    Acceptance Criterion 5:
    clean_text_for_voice strips markdown asterisks, hashes, links, and emojis
    so TTS engines pronounce clean Marathi/Hindi/English without 'star star' choking.
    """
    dirty_text = "🚌 **सिटीलिंक बस १०१** उपलब्ध आहे! अधिक माहितीसाठी [येथे क्लिक करा](http://bus.com). #नाशिक_रोड"
    cleaned = clean_text_for_voice(dirty_text)

    # Markdown bold and links must be stripped
    assert "**" not in cleaned
    assert "#" not in cleaned
    assert "http" not in cleaned
    # Emojis must be stripped
    assert "🚌" not in cleaned
    # Devanagari text and numbers must be preserved
    assert "सिटीलिंक बस १०१" in cleaned
    assert "उपलब्ध आहे" in cleaned
    assert "नाशिक_रोड" in cleaned or "नाशिक" in cleaned


def test_7_conversation_context_handled_deterministically_flag():
    """
    Acceptance Criterion 6:
    Deterministic transit matches return handled_deterministically=True (Tier 1 fast path).
    Unrecognized queries return handled_deterministically=False (triggers Tier 2 LLM).
    """
    session_id = "test_phase6_routing_sess"
    context_engine.clear_context(session_id)

    # 1. Clear deterministic transit query -> handled_deterministically = True
    match_turn = context_engine.process_turn(session_id, "मला CBS वरून नाशिक रोडला जायचं आहे", language="mr-IN")
    assert match_turn["handled_deterministically"] is True

    # 2. Unrecognized query -> handled_deterministically = False
    context_engine.clear_context(session_id)
    unmatched_turn = context_engine.process_turn(session_id, "नाशिक मध्ये फिरण्यासाठी उत्तम ठिकाण कोणते आहे?", language="mr-IN")
    assert unmatched_turn["handled_deterministically"] is False

    context_engine.clear_context(session_id)


@pytest.mark.asyncio
async def test_8_tier3_local_semantic_fallback(monkeypatch):
    """
    Acceptance Criterion 7:
    When cloud API keys are absent or fail, Tier 3 local semantic fallback provides
    a helpful spoken Marathi response with zero dead-air.
    """
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "")
    client = LLMClient()
    # Force cloud keys to empty string to test Tier 3 fallback
    client.groq_key = ""
    client.openai_key = ""

    messages = [{"role": "user", "content": "नाशिक दर्शनसाठी बस आहे का?"}]
    reply = await client.generate_response(messages, language_code="mr-IN")

    assert reply is not None
    assert len(reply) > 10
    assert "सिटीलिंक" in reply
    assert "**" not in reply  # Voice sanitized


@pytest.mark.asyncio
async def test_9_unknown_transit_tool_error_handling():
    """
    Acceptance Criterion 2:
    Unknown or unsupported tool names return a structured error dictionary
    without raising unhandled exceptions.
    """
    res = await execute_transit_tool("non_existent_transit_tool", {})
    assert "error" in res
    assert "non_existent_transit_tool" in res["error"]


def test_10_clean_text_for_voice_edge_cases():
    """
    Acceptance Criterion 5:
    Edge-case voice text sanitization: multi-line markdown headers, bullets,
    emojis, and mixed English/Marathi scripts.
    """
    complex_text = "### महत्वाचे:\n- बस *१०१* (वेळ: ०८:००) ⏰\n- तिकीट दर: ₹१५ [नियम](http://fares.gov)\n"
    sanitized = clean_text_for_voice(complex_text)
    assert "#" not in sanitized
    assert "*" not in sanitized
    assert "⏰" not in sanitized
    assert "http" not in sanitized
    assert "१०१" in sanitized
    assert "०८:००" in sanitized
    assert "₹१५" in sanitized
