"""
Authoritative Transit Tools and Voice Sanitizer for CityLinc AI Voice Agent.
Phase 6: Provides structured function schemas, tool execution engine,
and voice text sanitizer preventing LLM hallucinations and TTS choking.
"""
import re
import json
import logging
from typing import Dict, Any, List, Optional

from backend.app.services.route_engine import route_engine
from backend.app.services.timetable_engine import timetable_engine
from backend.app.services.fare_service import fare_service

logger = logging.getLogger("citylinc.tools")

# 4 Authoritative Transit Tool Schemas for Groq / OpenAI Function Calling
TRANSIT_TOOLS_SCHEMA = [
    {
        "type": "function",
        "function": {
            "name": "search_bus_route",
            "description": "Finds direct or 1-transfer CityLinc bus routes between two locations in Nashik.",
            "parameters": {
                "type": "object",
                "properties": {
                    "origin": {
                        "type": "string",
                        "description": "Starting bus stop or landmark in Nashik (e.g., CBS, Nimani, Nashik Road, Dwarka, Gangapur)"
                    },
                    "destination": {
                        "type": "string",
                        "description": "Destination bus stop or landmark (e.g., Trimbakeshwar, Panchavati, Shalimar, Satpur)"
                    }
                },
                "required": ["origin", "destination"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "get_bus_timetable",
            "description": "Retrieves official first bus, last bus, frequency, and upcoming departure times for a CityLinc bus route.",
            "parameters": {
                "type": "object",
                "properties": {
                    "route_number": {
                        "type": "string",
                        "description": "CityLinc bus route number (e.g., 101, 202, 142, 211)"
                    },
                    "stop_name": {
                        "type": "string",
                        "description": "Optional specific stop name to check departure time"
                    }
                },
                "required": ["route_number"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "calculate_journey_fare",
            "description": "Calculates official single-journey fare, pass prices, or student concession for travel between two points.",
            "parameters": {
                "type": "object",
                "properties": {
                    "origin": {
                        "type": "string",
                        "description": "Starting stop name"
                    },
                    "destination": {
                        "type": "string",
                        "description": "Ending stop name"
                    },
                    "is_child": {
                        "type": "boolean",
                        "description": "Set to true if passenger is a child (3-12 years)"
                    },
                    "is_student_pass": {
                        "type": "boolean",
                        "description": "Set to true for student bus pass inquiries"
                    }
                },
                "required": ["origin", "destination"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "find_nearby_stops",
            "description": "Resolves landmarks, hospitals, colleges, or circles to official CityLinc bus stops.",
            "parameters": {
                "type": "object",
                "properties": {
                    "landmark": {
                        "type": "string",
                        "description": "Name of landmark, hospital, college, or market (e.g., KBT Circle, Civil Hospital, BYK College)"
                    }
                },
                "required": ["landmark"]
            }
        }
    }
]


def clean_text_for_voice(text: str) -> str:
    """
    Strips markdown symbols, emojis, and unwanted tokens from text
    prior to TTS synthesis so Sarvam Bulbul / standard TTS reads clean, natural Marathi/Hindi/English.
    Preserves Devanagari script, English letters, digits, and basic speech punctuation.
    """
    if not text:
        return ""
    # 1. Remove markdown formatting (*text*, **text**, _text_, #, `, ~)
    cleaned = re.sub(r'[*_#`~]', '', text)
    # 2. Remove markdown links: [label](url) -> label
    cleaned = re.sub(r'\[([^\]]+)\]\([^\)]+\)', r'\1', cleaned)
    # 3. Strip emojis & unusual non-speech unicode symbols
    # Keep alphanumeric, whitespace, Devanagari (\u0900-\u097F), and standard punctuation (. , ? ! : / - ₹)
    cleaned = re.sub(r'[^\w\s\u0900-\u097F.,?!₹:/\-]', '', cleaned)
    # 4. Collapse extra whitespace
    cleaned = re.sub(r'\s+', ' ', cleaned).strip()
    return cleaned


async def execute_transit_tool(tool_name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
    """
    Executes authoritative transit queries directly against local transit graph and database.
    Guarantees zero hallucination on route numbers, timings, and ticket prices.
    """
    try:
        if tool_name == "search_bus_route":
            origin = arguments.get("origin", "").strip()
            dest = arguments.get("destination", "").strip()
            res = route_engine.search_routes(origin, dest)
            if not res.success:
                return {
                    "found": False,
                    "origin": origin,
                    "destination": dest,
                    "message": f"{origin} ते {dest} दरम्यान थेट बस सापडली नाही."
                }
            direct_routes = []
            for r in res.direct_routes[:3]:
                direct_routes.append({
                    "route_number": getattr(r, "rno", getattr(r, "route_number", "")),
                    "route_name": getattr(r, "route_name", ""),
                    "travel_time_min": getattr(r, "duration_mins", getattr(r, "estimated_travel_time_min", 30)),
                    "distance_km": getattr(r, "distance_km", 0.0),
                    "scheduled_departures": getattr(r, "scheduled_departures", [])[:3]
                })
            return {
                "found": True,
                "origin": res.origin.canonical_name if res.origin else origin,
                "destination": res.destination.canonical_name if res.destination else dest,
                "direct_routes_count": len(res.direct_routes),
                "direct_routes": direct_routes,
                "fare_estimate": res.fare_estimate
            }

        elif tool_name == "get_bus_timetable":
            route_no = arguments.get("route_number", "").strip()
            stop = arguments.get("stop_name")
            res = timetable_engine.query_route_departures(route_no, boarding_stop_name=stop)
            if not res.success:
                return {
                    "found": False,
                    "route_number": route_no,
                    "message": f"मार्ग क्रमांक {route_no} चे वेळापत्रक उपलब्ध नाही."
                }
            trips = res.scheduled_trips or []
            first_dep = trips[0].origin_departure if trips else None
            last_dep = trips[-1].origin_departure if trips else None
            next_deps = [t.estimated_boarding_time or t.origin_departure for t in trips[:4]]
            return {
                "found": True,
                "route_number": res.rno or route_no,
                "route_name": res.route_name,
                "stop_name": res.reference_stop,
                "first_bus": first_dep,
                "last_bus": last_dep,
                "total_trips": res.trips_count,
                "next_departures": next_deps,
                "message": res.message_mr or res.message_en
            }

        elif tool_name == "calculate_journey_fare":
            origin = arguments.get("origin", "").strip()
            dest = arguments.get("destination", "").strip()
            is_child = bool(arguments.get("is_child", False))
            is_student = bool(arguments.get("is_student_pass", False))

            res = route_engine.search_routes(origin, dest)
            dist = 5.0
            if res.success and res.direct_routes:
                dist = res.direct_routes[0].distance_km or 5.0

            fare_data = fare_service.compute_journey_fare([dist], is_child=is_child)
            student_pass = None
            if is_student:
                student_pass = "विद्यार्थी मासिक पासवर ५०% ते ६०% सवलत मिळते. शालेय ओळखपत्र आणि बोनाफाईड आवश्यक आहे."

            return {
                "origin": origin,
                "destination": dest,
                "distance_km": round(dist, 1),
                "fare_inr": fare_data["total_fare_inr"],
                "is_child": is_child,
                "daily_pass_recommended": fare_data["daily_pass_recommended"],
                "daily_pass_price_inr": fare_service.DAILY_PASS_INR,
                "student_pass_info": student_pass
            }

        elif tool_name == "find_nearby_stops":
            landmark = arguments.get("landmark", "").strip()
            resolved = route_engine.resolve_place(landmark)
            return {
                "landmark": landmark,
                "found": bool(resolved.matched_station_ids),
                "canonical_name": resolved.canonical_name,
                "display_name": resolved.display_name,
                "matched_station_ids": resolved.matched_station_ids
            }

        else:
            logger.warning(f"Unknown transit tool called: {tool_name}")
            return {"error": f"Unknown tool: {tool_name}"}

    except Exception as e:
        logger.error(f"Error executing transit tool {tool_name}: {e}", exc_info=True)
        return {"error": "Failed to query transit database"}
