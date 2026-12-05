"""
Intent-driven automatic complaint ticket registration from live voice/chat turns.
Creates durable, PII-masked complaint tickets in call_storage for lost property
and service grievances detected by ConversationContext ('helpline_complaint').
"""
from __future__ import annotations

import logging
import re
from typing import Any, Callable, Dict, Optional, Tuple

from backend.app.core.admin_auth import mask_pii_text, record_admin_audit_log
from backend.app.database.call_storage import call_storage
from backend.app.services.phone_normalizer import mask_phone_number

logger = logging.getLogger("citylinc.voice_complaints")

_LOST_ITEM_NOUNS = (
    "मोबाईल", "मोबाइल", "फोन", "बॅग", "पिशवी", "पर्स", "पाकीट", "पाकिट",
    "सामान", "लगेज", "वस्तू", "वस्तु", "लॅपटॉप", "चावी",
    "mobile", "phone", "bag", "wallet", "purse", "luggage", "item", "belonging",
)
_LOST_ACTION_WORDS = (
    "हरवल", "विसर", "गहाळ", "राहिल", "चोरी", "छूट", "रह गय", "रह गई",
    "lost", "forgot", "left", "missing", "stolen",
    "haravl", "visarl", "rahil", "kho gay",
)
_COMPLAINT_TRIGGERS = (
    "तक्रार", "कम्प्लेंट", "complaint", "उशीर", "आली नाही", "थांबली नाही",
    "गैरवर्तन", "delay", "late", "rude", "misbehav", "overcharg",
    "didn't stop", "not arrived", "missed bus", "अस्वच्छ", "dirty",
    "परमिशन नाही", "परवानगी नाही", "बदलता येत नाही", "अलाऊड नाही",
    "पैसे कट", "पैसे कापले", "जास्त पैसे", "not allowed", "permission nahi",
    "takrar", "shikayat",
)
_NUMBER_INQUIRY_WORDS = ("नंबर", "क्रमांक", "number")


def classify_voice_complaint(intent: Optional[str], user_text: str) -> Optional[Tuple[str, str, str]]:
    """
    Determines whether a detected 'helpline_complaint' turn should create a complaint ticket.
    Pure helpline phone-number lookups return None so they never spam the Complaints queue.
    Returns (category, priority, title_prefix) or None.
    """
    if intent != "helpline_complaint":
        return None
    norm = (user_text or "").strip().lower()
    if not norm:
        return None

    has_lost_action = any(w in norm for w in _LOST_ACTION_WORDS)
    # Guard against "हेल्पलाइन फोन नंबर काय आहे?" matching "फोन"
    asking_phone_number = any(nw in norm for nw in _NUMBER_INQUIRY_WORDS) and not has_lost_action
    has_lost_noun = any(n in norm for n in _LOST_ITEM_NOUNS) and not asking_phone_number

    if has_lost_noun and has_lost_action:
        return ("lost_property", "HIGH", "Lost Property Report")
    if "lost and found" in norm or (has_lost_action and not asking_phone_number):
        return ("lost_property", "HIGH", "Lost Property Report")

    if any(w in norm for w in _COMPLAINT_TRIGGERS):
        if any(w in norm for w in ("आली नाही", "not arrived", "missed bus", "थांबली नाही")):
            return ("bus_not_arrived", "HIGH", "Missed / Unarrived Bus Complaint")
        if any(w in norm for w in ("उशीर", "delay", "late")):
            return ("bus_delay", "MEDIUM", "Bus Delay Complaint")
        if any(w in norm for w in ("ड्रायव्हर", "चालक", "driver")):
            return ("driver_complaint", "HIGH", "Driver Conduct Complaint")
        if any(w in norm for w in ("कंडक्टर", "वाहक", "conductor")):
            return ("conductor_behavior", "HIGH", "Conductor Behavior Complaint")
        if any(w in norm for w in ("तिकीट", "भाडे", "जास्त पैसे", "overcharg", "fare")):
            return ("fare", "MEDIUM", "Fare Dispute Complaint")
        if any(w in norm for w in ("सुरक्षा", "चोरी", "अपघात", "safety")):
            return ("safety", "CRITICAL", "Passenger Safety Complaint")
        return ("other", "MEDIUM", "Citizen Service Complaint")

    return None


def maybe_create_voice_complaint(
    *,
    call_id: Optional[str],
    intent: Optional[str],
    user_text: str,
    caller_phone: Optional[str] = None,
    language: str = "mr-IN",
    channel: str = "voice_call",
    ctx_session: Optional[Any] = None,
) -> Optional[Dict[str, Any]]:
    """
    Auto-registers (or appends to) a Complaints ticket when an actionable complaint
    or lost-property intent is recognized during a voice or chat session.
    """
    if call_id and ctx_session is not None and getattr(ctx_session, "metadata", None):
        followup_bus = ctx_session.metadata.pop("complaint_bus_followup", None)
        if followup_bus and intent == "helpline_complaint":
            try:
                existing = call_storage.get_latest_complaint_by_call_id(call_id)
                if existing:
                    safe_utt = mask_pii_text((user_text or "").strip())
                    call_storage.update_complaint_route_number(
                        existing["complaint_id"],
                        str(followup_bus),
                        note=f"Caller specified bus number {followup_bus} ({channel}, {language}): {safe_utt}",
                        actor_username="voice_agent",
                    )
                    updated_detail = call_storage.get_complaint_detail(existing["complaint_id"]) or existing
                    return {
                        "created": False,
                        "updated_bus_number": str(followup_bus),
                        "ticket_number": existing["ticket_number"],
                        "complaint": updated_detail,
                    }
            except Exception as err:
                logger.warning("[VoiceComplaints] Failed updating bus number for call_id=%s: %s", call_id, err)

    classified = classify_voice_complaint(intent, user_text)
    if not classified:
        return None

    category, priority, title_prefix = classified
    safe_utterance = mask_pii_text((user_text or "").strip())
    if not safe_utterance:
        return None

    explicit_rno_match = re.search(r'(?:बस|रूट|मार्ग|route|bus)?\s*\b([0-9]{1,4}[a-zA-Z]?)\b', safe_utterance, re.IGNORECASE)
    route_number = explicit_rno_match.group(1).upper() if explicit_rno_match else None
    # Do not inherit stale selected_rno from an earlier unrelated route query onto a new complaint;
    # wait for the explicit bus number from the complaint itself or from the follow-up turn.
    stop_name = None
    if ctx_session:
        stop_name = (
            getattr(ctx_session, "origin_display", None)
            or getattr(ctx_session, "origin", None)
            or getattr(ctx_session, "current_location_display", None)
            or getattr(ctx_session, "current_location", None)
        )

    masked_caller = mask_phone_number(caller_phone) if caller_phone else None

    try:
        if call_id:
            existing = call_storage.get_latest_complaint_by_call_id(call_id)
            if existing:
                call_storage.add_complaint_comment(
                    existing["complaint_id"],
                    f"Caller follow-up ({channel}, {language}): {safe_utterance}"
                    + (f" | Route: {route_number}" if route_number else ""),
                    actor_username="voice_agent",
                )
                return {
                    "created": False,
                    "ticket_number": existing["ticket_number"],
                    "complaint": existing,
                }

        snippet = safe_utterance[:140] + ("…" if len(safe_utterance) > 140 else "")
        title = f"{title_prefix}: {snippet}"
        desc_parts = [
            f"Automatically logged from {channel} ({language}).",
            f"Citizen report: {safe_utterance}",
        ]
        if route_number:
            desc_parts.append(f"Route mentioned: {route_number}")
        if stop_name:
            desc_parts.append(f"Location/Stop context: {stop_name}")
        description = "\n".join(desc_parts)

        created = call_storage.create_complaint(
            category=category,
            priority=priority,
            title=title,
            description=description,
            call_id=call_id,
            caller_masked=masked_caller,
            route_number=route_number,
            stop_name=stop_name,
            created_by_user_id=None,
            created_by_username="voice_agent",
        )
        record_admin_audit_log(
            action="VOICE_COMPLAINT_CREATED",
            resource_type="complaint",
            status_code=201,
            method="INTERNAL",
            path=f"/voice/{channel}",
            resource_id=created["complaint_id"],
            details={
                "ticket_number": created["ticket_number"],
                "category": category,
                "priority": priority,
                "call_id": call_id,
                "channel": channel,
            },
        )
        logger.info(
            "[VoiceComplaints] Auto-registered %s (%s/%s) for call_id=%s",
            created["ticket_number"],
            category,
            priority,
            call_id,
        )
        return {
            "created": True,
            "ticket_number": created["ticket_number"],
            "complaint": created,
        }
    except Exception as err:
        logger.warning("[VoiceComplaints] Failed auto-creating complaint for call_id=%s: %s", call_id, err)
        return None


def append_ticket_confirmation(
    reply_text: str,
    speech_text: str,
    ticket_number: str,
    lang: str,
    format_fn: Optional[Callable[..., str]] = None,
) -> Tuple[str, str]:
    """
    Appends full ticket reference to display/transcript text while keeping spoken TTS short
    (avoids spelling out long alphanumeric ticket IDs over phone audio).
    """
    confirm_display = {
        "mr-IN": f"तुमची तक्रार तिकीट क्रमांक {ticket_number} वर नोंदवली आहे. बस क्रमांक किंवा वेळ सांगितल्यास ती माहितीही जोडता येईल.",
        "hi-IN": f"आपकी शिकायत टिकट नंबर {ticket_number} पर दर्ज की गई है। बस नंबर या समय बताने पर वह भी जोड़ दिया जाएगा।",
        "en-IN": f"Your complaint is logged under ticket {ticket_number}. Share the bus number or time if you have it.",
    }.get(lang, f"Ticket {ticket_number} registered.")

    confirm_spoken = {
        "mr-IN": "तुमची तक्रार नोंदवली आहे, कृपया बस क्रमांक सांगा.",
        "hi-IN": "आपकी शिकायत दर्ज कर ली गई है, कृपया बस नंबर बताएं।",
        "en-IN": "Your complaint has been logged. Please share the bus number.",
    }.get(lang, "Your complaint has been logged.")

    new_reply = f"{reply_text.rstrip()} {confirm_display}".strip()
    spoken_suffix = format_fn(confirm_spoken, lang=lang) if format_fn is not None else confirm_spoken
    new_speech = f"{speech_text.rstrip()} {spoken_suffix}".strip()
    return new_reply, new_speech


def apply_voice_complaint_result(
    reply_text: str,
    speech_text: str,
    cmp_res: Optional[Dict[str, Any]],
    lang: str,
    format_fn: Optional[Callable[..., str]] = None,
) -> Tuple[str, str]:
    """
    Updates reply & speech_text cleanly after maybe_create_voice_complaint:
    - Newly created ticket: keeps crisp reply & concise spoken confirmation.
    - Existing ticket on same call: replaces repetitive helpline block with concise follow-up ack.
    """
    if not cmp_res or not cmp_res.get("ticket_number"):
        return reply_text, speech_text

    ticket_number = str(cmp_res["ticket_number"])
    updated_bus = cmp_res.get("updated_bus_number")
    if updated_bus:
        bus_display = {
            "mr-IN": f"ठीक आहे, बस क्रमांक {updated_bus} तुमच्या तक्रारीत (तिकीट क्रमांक {ticket_number}) नोंदवला आहे.",
            "hi-IN": f"ठीक है, बस नंबर {updated_bus} आपकी शिकायत (टिकट नंबर {ticket_number}) में दर्ज कर दिया गया है।",
            "en-IN": f"Got it, bus number {updated_bus} has been added to your complaint ticket {ticket_number}.",
        }.get(lang, f"Bus number {updated_bus} updated on ticket {ticket_number}.")
        bus_spoken = {
            "mr-IN": f"ठीक आहे, बस क्रमांक {updated_bus} तुमच्या तक्रारीत नोंदवला आहे.",
            "hi-IN": f"ठीक है, बस नंबर {updated_bus} आपकी शिकायत में दर्ज कर दिया गया है।",
            "en-IN": f"Got it, bus number {updated_bus} has been added to your complaint.",
        }.get(lang, f"Bus number {updated_bus} added to your complaint.")
        new_speech = format_fn(bus_spoken, lang=lang) if format_fn is not None else bus_spoken
        return bus_display, new_speech

    if cmp_res.get("created"):
        return append_ticket_confirmation(reply_text, speech_text, ticket_number, lang, format_fn)

    followup_display = {
        "mr-IN": f"तुमची तक्रार आधीच तिकीट क्रमांक {ticket_number} वर नोंदवली आहे आणि ही माहिती त्यात जोडली आहे.",
        "hi-IN": f"आपकी शिकायत पहले से टिकट नंबर {ticket_number} पर दर्ज है और यह जानकारी उसमें जोड़ दी गई है।",
        "en-IN": f"Your report is already logged under ticket {ticket_number} and this update has been added.",
    }.get(lang, f"Already logged under ticket {ticket_number}.")

    followup_spoken = {
        "mr-IN": "तुमची तक्रार आधीच नोंदवली आहे आणि ही माहिती त्यात जोडली आहे.",
        "hi-IN": "आपकी शिकायत पहले से दर्ज है और यह जानकारी जोड़ दी गई है।",
        "en-IN": "Your report is already logged and this update has been added.",
    }.get(lang, "Your report is already logged and updated.")

    new_speech = format_fn(followup_spoken, lang=lang) if format_fn is not None else followup_spoken
    return followup_display, new_speech
