"""
Phase 2: Voice-Based Bus Pass Appointment Booking State Machine & Service Hook.

Mirrors the deterministic `voice_complaints.py` + `ContextEngine` pattern:
- Conversation turns are processed deterministically under `SessionDistributedLock`.
- Zero invented centers, dates, timings, capacities, or waitlist promises:
  all availability queries and commits use `BusPassBookingService`.
- Final booking commits execute ONLY after explicit citizen confirmation and ONLY
  through authenticated/telephony phone identity contracts (`phone_verified=False`).
- Never logs or persists raw mobile numbers in logs, drafts, transcripts, or audit details.
"""
from __future__ import annotations

import logging
import re
import unicodedata
import uuid
from datetime import date, datetime, timedelta
from typing import Any, Callable, Dict, List, Optional, Tuple

from backend.app.core.admin_auth import mask_pii_text, record_admin_audit_log
from backend.app.services.pass_booking_service import (
    BookingDomainError,
    BusPassBookingService,
    CenterInactiveError,
    DuplicateBookingError,
    InvalidBookingInputError,
    MAX_SLOT_GENERATION_DAYS,
    PASS_CATEGORIES,
    PassBookingDisabledError,
    SlotBlockedError,
    SlotExpiredError,
    SlotFullError,
    _is_slot_start_future_ist,
    pass_booking_service,
)
from backend.app.services.phone_normalizer import mask_phone_number, normalize_mobile_number
from backend.app.services.timezone_utils import IST, get_ist_now

logger = logging.getLogger("citylinc.voice_bookings")

BOOKING_SEARCH_HORIZON_DAYS = min(21, MAX_SLOT_GENERATION_DAYS)

_DEVANAGARI_DIGITS = str.maketrans("०१२३४५६७८९", "0123456789")

_CATEGORY_LABELS: Dict[str, Dict[str, str]] = {
    "student_pass": {
        "mr-IN": "विद्यार्थी पास",
        "hi-IN": "विद्यार्थी पास",
        "en-IN": "Student Pass",
    },
    "open_ended_pass": {
        "mr-IN": "ओपन एंडेड मासिक पास",
        "hi-IN": "ओपन एंडेड मासिक पास",
        "en-IN": "Open Ended Pass",
    },
    "fixed_route_pass": {
        "mr-IN": "ठराविक मार्ग पास",
        "hi-IN": "निश्चित रूट पास",
        "en-IN": "Fixed Route Pass",
    },
    "senior_pass": {
        "mr-IN": "ज्येष्ठ नागरिक पास",
        "hi-IN": "वरिष्ठ नागरिक पास",
        "en-IN": "Senior Citizen Pass",
    },
    "divyang_pass": {
        "mr-IN": "दिव्यांग पास",
        "hi-IN": "दिव्यांग पास",
        "en-IN": "Divyang Pass",
    },
}

_MONTH_NAMES_MR = {
    1: "जानेवारी", 2: "फेब्रुवारी", 3: "मार्च", 4: "एप्रिल",
    5: "मे", 6: "जून", 7: "जुलै", 8: "ऑगस्ट",
    9: "सप्टेंबर", 10: "ऑक्टोबर", 11: "नोव्हेंबर", 12: "डिसेंबर",
}
_MONTH_NAMES_HI = {
    1: "जनवरी", 2: "फ़रवरी", 3: "मार्च", 4: "अप्रैल",
    5: "मई", 6: "जून", 7: "जुलाई", 8: "अगस्त",
    9: "सितंबर", 10: "अक्टूबर", 11: "नवंबर", 12: "दिसंबर",
}
_MONTH_NAMES_EN = {
    1: "January", 2: "February", 3: "March", 4: "April",
    5: "May", 6: "June", 7: "July", 8: "August",
    9: "September", 10: "October", 11: "November", 12: "December",
}

_MONTH_PARSE_MAP: Dict[str, int] = {
    "jan": 1, "january": 1, "जानेवारी": 1, "जनवरी": 1,
    "feb": 2, "february": 2, "फेब्रुवारी": 2, "फरवरी": 2, "फ़रवरी": 2,
    "mar": 3, "march": 3, "मार्च": 3,
    "apr": 4, "april": 4, "एप्रिल": 4, "अप्रैल": 4,
    "may": 5, "मे": 5, "मई": 5,
    "jun": 6, "june": 6, "जून": 6,
    "jul": 7, "july": 7, "जुलै": 7, "जुलाई": 7,
    "aug": 8, "august": 8, "ऑगस्ट": 8, "अगस्त": 8,
    "sep": 9, "sept": 9, "september": 9, "सप्टेंबर": 9, "सितंबर": 9,
    "oct": 10, "october": 10, "ऑक्टोबर": 10, "अक्टूबर": 10,
    "nov": 11, "november": 11, "नोव्हेंबर": 11, "नवंबर": 11,
    "dec": 12, "december": 12, "डिसेंबर": 12, "दिसंबर": 12,
}

_WEEKDAY_PARSE_MAP: Dict[str, int] = {
    "सोमवार": 0, "सोम": 0, "monday": 0, "mon": 0,
    "मंगळवार": 1, "मंगलवार": 1, "tuesday": 1, "tue": 1,
    "बुधवार": 2, "wednesday": 2, "wed": 2,
    "गुरुवार": 3, "गुरूवार": 3, "thursday": 3, "thu": 3,
    "शुक्रवार": 4, "friday": 4, "fri": 4,
    "शनिवार": 5, "saturday": 5, "sat": 5,
    "रविवार": 6, "sunday": 6, "sun": 6,
}

_CENTER_ALIASES: Dict[str, Tuple[str, ...]] = {
    "nashik road": ("नाशिक रोड", "नाशिकरोड", "nashikroad", "nashik road"),
    "cbs": ("सीबीएस", "cbs", "central bus stand", "सेंट्रल बस स्टँड", "मध्यवर्ती"),
    "nimani": ("निमाणी", "nimani", "पंचावटी", "panchavati"),
    "local demo": ("लोकल डेमो", "लोकर डेमो", "local demo", "demo", "डेमो"),
    "satpur": ("सातपूर", "satpur"),
    "ambad": ("अंबड", "ambad"),
}

_SPOKEN_NUM_WORDS: Dict[str, int] = {
    "एक": 1, "one": 1, "first": 1, "पहिला": 1, "पहिली": 1, "पहिलं": 1, "पहला": 1, "पहली": 1,
    "दोन": 2, "दो": 2, "two": 2, "second": 2, "दुसरा": 2, "दुसरी": 2, "दूसरा": 2, "दूसरी": 2,
    "तीन": 3, "three": 3, "third": 3, "तिसरा": 3, "तिसरी": 3, "तीसरा": 3, "तीसरी": 3,
    "चार": 4, "four": 4, "fourth": 4, "चौथा": 4, "चौथी": 4,
    "पाच": 5, "पाँच": 5, "पांच": 5, "five": 5,
    "सहा": 6, "छह": 6, "six": 6,
    "सात": 7, "seven": 7,
    "आठ": 8, "eight": 8,
    "नऊ": 9, "नौ": 9, "nine": 9,
    "दहा": 10, "दस": 10, "ten": 10,
    "अकरा": 11, "ग्यारह": 11, "eleven": 11,
    "बारा": 12, "बारह": 12, "twelve": 12,
    "तेरा": 13, "तेरह": 13, "thirteen": 13,
    "चौदा": 14, "चौदह": 14, "fourteen": 14,
    "पंधरा": 15, "पंद्रह": 15, "fifteen": 15,
    "सोळा": 16, "सोलह": 16, "sixteen": 16,
    "सतरा": 17, "सत्रह": 17, "seventeen": 17,
    "अठरा": 18, "अठारह": 18, "eighteen": 18,
}

_AFFIRMATIVE_PATTERNS = [
    r"(?:^|\s)(?:हो|होय|बरोबर|नक्की|ठीक\s*आहे|ओके|ओकेय|बुक\s*करा|कन्फर्म(?:\s*करा)?|चालेल)(?:\s|$)",
    r"(?:^|\s)(?:हाँ|हां|हाँ\s*जी|जी\s*हाँ|ठीक\s*है|बिल्कुल|कन्फर्म\s*(?:कीजिए|कर\s*दो|करो|करें)|बुक\s*(?:कीजिए|कर\s*दो|करो|करें)|सही\s*है)(?:\s|$)",
    r"\b(?:yes|yeah|yep|yup|sure|ok|okay|confirm|confirmed|please\s+confirm|book\s+it|go\s+ahead|proceed|sounds\s+good)\b",
]

_REJECTION_PATTERNS = [
    r"(?:^|\s)(?:नाही|नको|नाहीच|रद्द(?:\s*करा)?|कॅन्सल(?:\s*करा)?|बंद\s*करा|राहू\s*द्या|नको\s*आहे)(?:\s|$)",
    r"(?:^|\s)(?:नहीं|ना|मत\s*करो|रद्द\s*(?:करो|कीजिए|करें)|कैंसल(?:\s*(?:करो|कीजिए|करें))?|नहीं\s*चाहिए)(?:\s|$)",
    r"\b(?:no|nope|nah|cancel|don'?t\s+book|do\s+not\s+book|stop\s+booking|abort|never\s+mind)\b",
]


_AFFIRM_CAVEAT_PATTERNS = [
    r"(?:^|\s)(?:पण|परंतु|किंतु|लेकिन|पर|मगर|थांबा|थांब|रुकिए|रुको|बदलायच[ंय]|बदल|दुसरा|दुसरी|दूसरा|दूसरी|वेगळा|वेगळी|मागे|नंतर)(?:\s|$)",
    r"\b(?:but|however|wait|hold\s*on|change|different|another|instead|except|later|maybe|perhaps|unsure)\b",
]


def _norm_text(text: str) -> str:
    clean = unicodedata.normalize("NFC", str(text or "")).translate(_DEVANAGARI_DIGITS).lower()
    # Strip Devanagari danda/double danda, quotes, and clause punctuation; preserve time/decimal ':' and '.' between digits (e.g. 10:00, 10.30)
    clean = re.sub(r"[\u0964\u0965\u2026,।॥!?;\"'\u201c\u201d\u2018\u2019`()]+", " ", clean)
    clean = re.sub(r"(?<!\d)[:.]|[:.](?!\d)", " ", clean)
    return re.sub(r"\s+", " ", clean).strip()


def format_category_label(category: str, lang: str = "mr-IN") -> str:
    labels = _CATEGORY_LABELS.get(str(category or "").strip().lower())
    if not labels:
        return str(category or "")
    return labels.get(lang) or labels.get("mr-IN") or str(category)


def format_date_natural(iso_date: str, lang: str = "mr-IN") -> str:
    try:
        d = date.fromisoformat(str(iso_date).strip())
    except Exception:
        return str(iso_date or "")
    if lang.startswith("mr"):
        return f"{d.day} {_MONTH_NAMES_MR.get(d.month, str(d.month))}"
    if lang.startswith("hi"):
        return f"{d.day} {_MONTH_NAMES_HI.get(d.month, str(d.month))}"
    return f"{d.day} {_MONTH_NAMES_EN.get(d.month, str(d.month))}"


def format_booking_ref_for_speech(booking_ref: str, lang: str = "mr-IN") -> str:
    """
    Formats PAS-YYYYMMDD-XXXXXX so Sarvam TTS reads alphanumeric reference groups cleanly
    instead of speaking 8-digit numbers as crores/lakhs.
    """
    clean = str(booking_ref or "").strip().upper()
    parts = clean.split("-")
    if len(parts) == 3:
        prefix, ymd, suffix = parts
        spaced_prefix = " ".join(prefix)
        spaced_ymd = " ".join(ymd)
        spaced_suffix = " ".join(suffix)
        return f"{spaced_prefix}, {spaced_ymd}, {spaced_suffix}"
    return " ".join(clean)


def is_booking_request(text: str, ctx: Optional[Any] = None) -> bool:
    """
    Detects genuine bus pass appointment booking requests while preserving
    static pass FAQs (e.g. fees, documents, counter info, 'मला स्टुडंट पास काढायचा आहे').
    """
    norm = _norm_text(text)
    if not norm:
        return False

    explicit_booking_patterns = [
        r"(?:अपॉइंटमेंट|अप्वाइंटमेंट|अपॉईंटमेंट|अपोइंटमेंट|अपाइंटमेंट)",
        r"\bappointments?\b",
        r"(?:बुक\s*(?:करा|करायच|करणी|करनी|करो|कीजिए|करून|कर|होईल)?|बुकिंग|आरक्षित|नोंदवायच|नोंदणी\s*करायच)",
        r"\b(?:book|booking|schedule|reserve)\b",
        r"(?:स्लॉट|स्लॉट्स)",
        r"\bslots?\b",
    ]
    has_explicit_booking = any(re.search(pat, norm, re.IGNORECASE) for pat in explicit_booking_patterns)

    # Guard complaint/lost-property statements unless explicit booking words exist
    if not has_explicit_booking:
        # Handle pass/appointment time availability phrasing like "उद्याची वेळ मिळेल का?"
        has_time_avail = bool(
            re.search(r"(?:वेळ|टाईम|टाइम|time)\s*(?:मिळेल|आहे\s*का|खाली\s*आहे|उपलब्ध)", norm, re.IGNORECASE)
        )
        has_pass_context = bool(
            re.search(r"(?:पास|pass)", norm, re.IGNORECASE)
            or (
                ctx is not None
                and getattr(ctx, "active_policy_category", None) in ("pass_issuance", "pass_lifecycle", "pass_pricing")
            )
        )
        # Ensure pure timetable queries like "पुढची बसची वेळ काय" do NOT trigger pass booking
        mentions_bus_timetable = bool(
            re.search(r"(?:बसची|बसेस|रूट|route|गाडी|timetable|वेळापत्रक|कुठे\s*जाते|किती\s*ला\s*सुटते)", norm, re.IGNORECASE)
        )
        if has_time_avail and (has_pass_context or re.search(r"(?:उद्याची|आजची|कल\s*की|tomorrow)", norm)) and not mentions_bus_timetable:
            return True
        return False

    # Reject fare-only static questions if user literally asks how much a ticket/pass costs without booking intent
    if re.search(r"\b(?:appointment|slot|slots|book|booking|schedule|reserve)\b", norm, re.IGNORECASE):
        return True
    if re.search(r"(?:अपॉइंटमेंट|अप्वाइंटमेंट|अपॉईंटमेंट|अपोइंटमेंट|स्लॉट|बुक|बुकिंग|वेळ\s*आरक्षित)", norm):
        return True
    return True


def has_active_booking_draft(ctx: Optional[Any]) -> bool:
    if ctx is None:
        return False
    draft = getattr(ctx, "booking_draft", None)
    if draft is None:
        return False
    state = getattr(draft, "state", "IDLE")
    return state not in ("IDLE", "BOOKING_CONFIRMED", "BOOKING_CANCELLED", "BOOKING_FAILED")


def is_booking_turn(text: str, ctx: Optional[Any] = None) -> bool:
    if has_active_booking_draft(ctx):
        return True
    return is_booking_request(text, ctx=ctx)


def is_booking_affirmative(text: str) -> bool:
    raw = str(text or "").strip()
    if not raw:
        return False
    # Trailing ellipsis ("हो, पण...", "yes...") signals hesitation or an incomplete thought
    if re.search(r"(?:\.{2,}|…)\s*$", raw):
        return False
    norm = _norm_text(raw)
    if not norm:
        return False
    if is_booking_rejection(raw):
        return False
    if any(re.search(pat, norm, re.IGNORECASE) for pat in _AFFIRM_CAVEAT_PATTERNS):
        return False
    return any(re.search(pat, norm, re.IGNORECASE) for pat in _AFFIRMATIVE_PATTERNS)


def is_booking_rejection(text: str) -> bool:
    norm = _norm_text(text)
    if not norm:
        return False
    return any(re.search(pat, norm, re.IGNORECASE) for pat in _REJECTION_PATTERNS)


def extract_pass_category(text: str) -> Optional[str]:
    norm = _norm_text(text)
    if not norm:
        return None
    if any(k in norm for k in ("विद्यार्थी", "स्टुडंट", "स्टूडेंट", "student", "college", "कॉलेज", "school", "शाळा", "शालेय")):
        return "student_pass"
    if any(k in norm for k in ("ज्येष्ठ", "वरिष्ठ", "सीनियर", "सिनियर", "वृद्ध", "senior")):
        return "senior_pass"
    if any(k in norm for k in ("दिव्यांग", "अपंग", "विकलांग", "divyang", "handicap", "disabled")):
        return "divyang_pass"
    if any(k in norm for k in ("फिक्स्ड", "ठराविक", "निश्चित रूट", "fixed route", "fixed")):
        return "fixed_route_pass"
    if any(k in norm for k in ("मासिक", "ओपन एंडेड", "ओपन", "सर्वसाधारण", "सामान्य", "नियमित", "monthly", "open ended", "open", "general", "regular", "masik")):
        return "open_ended_pass"
    return None


def match_active_center(text: str, centers: List[Dict[str, Any]], *, allow_ordinal: bool = False) -> Optional[Dict[str, Any]]:
    if not centers:
        return None
    norm = _norm_text(text)
    if not norm:
        return None

    # 1. Exact numeric or ordinal selection only when prompting for a center choice
    if allow_ordinal:
        idx_match = re.fullmatch(r"(\d{1,2})", norm)
        if idx_match:
            idx = int(idx_match.group(1)) - 1
            if 0 <= idx < len(centers):
                return centers[idx]
        for tok in norm.split():
            if tok in _SPOKEN_NUM_WORDS and 1 <= _SPOKEN_NUM_WORDS[tok] <= len(centers):
                if _SPOKEN_NUM_WORDS[tok] <= min(len(centers), 5) and "वाजता" not in norm and "बजे" not in norm and ":" not in norm:
                    return centers[_SPOKEN_NUM_WORDS[tok] - 1]

    compact_input = re.sub(r"[^a-z0-9\u0900-\u097F]", "", norm)

    best_center = None
    best_score = 0
    for c in centers:
        score = 0
        code_low = str(c.get("code") or "").lower().strip()
        name_low = str(c.get("name") or "").lower().strip()
        addr_low = str(c.get("address") or "").lower().strip()

        if code_low and (code_low in norm or code_low.replace("-", " ") in norm):
            score += 10
        if name_low and name_low in norm:
            score += 10
        compact_name = re.sub(r"[^a-z0-9\u0900-\u097F]", "", name_low)
        compact_code = re.sub(r"[^a-z0-9\u0900-\u097F]", "", code_low)
        if compact_code and compact_code in compact_input:
            score += 8
        if compact_name and len(compact_name) >= 3 and compact_name in compact_input:
            score += 8

        # Token overlap across name/address words (len >= 3)
        for token in re.findall(r"[a-z0-9]{3,}", f"{code_low} {name_low} {addr_low}"):
            if token in {"pass", "center", "centre", "counter", "stand", "bus", "only", "testing"}:
                continue
            if token in norm:
                score += 4

        # Check Devanagari/transliterated aliases against center code/name/address
        combined_center = f"{code_low} {name_low} {addr_low}"
        for canonical, aliases in _CENTER_ALIASES.items():
            if canonical in combined_center or canonical.replace(" ", "") in compact_name or canonical.replace(" ", "") in compact_code:
                for al in aliases:
                    if al in norm:
                        score += 6
                        break

        if score > best_score:
            best_score = score
            best_center = c

    return best_center if best_score >= 4 else None


def extract_ist_date(text: str, now_ist: Optional[datetime] = None) -> Tuple[str, Optional[str]]:
    """
    Extracts an appointment date in Asia/Kolkata from Marathi/Hindi/English text.
    Returns (status, iso_date) where status in {"ok", "past_date", "none"}.
    """
    eff_now = now_ist if now_ist is not None else get_ist_now()
    today = eff_now.date()
    norm = _norm_text(text)
    if not norm:
        return "none", None

    parsed: Optional[date] = None

    # Explicit past reference
    if re.search(r"(?:^|\s)(?:yesterday|काल\b|बीते\s*कल)(?:\s|$)", norm) and "उद्या" not in norm:
        return "past_date", (today - timedelta(days=1)).isoformat()

    if any(k in norm for k in ("day after tomorrow", "परवा", "परसों", "parson")):
        parsed = today + timedelta(days=2)
    elif re.search(r"\b(?:tomorrow|udya)\b|(?:^|\s)(?:उद्या|उद्याची|उद्याचा|उद्याचे|कल)(?:\s|$)", norm, re.IGNORECASE):
        parsed = today + timedelta(days=1)
    elif re.search(r"\b(?:today|aaj)\b|(?:^|\s)(?:आज|आजची|आजचा|आजचे|आजच)(?:\s|$)", norm):
        parsed = today

    if parsed is None:
        iso_m = re.search(r"\b(20\d{2})-(\d{1,2})-(\d{1,2})\b", norm)
        if iso_m:
            try:
                parsed = date(int(iso_m.group(1)), int(iso_m.group(2)), int(iso_m.group(3)))
            except ValueError:
                return "none", None

    if parsed is None:
        dmy_m = re.search(r"\b(\d{1,2})[/-](\d{1,2})(?:[/-](20\d{2}|\d{2}))?\b", norm)
        if dmy_m:
            d_num = int(dmy_m.group(1))
            m_num = int(dmy_m.group(2))
            if dmy_m.group(3):
                yr_raw = int(dmy_m.group(3))
                yr = yr_raw + 2000 if yr_raw < 100 else yr_raw
            else:
                yr = today.year
                try:
                    candidate = date(yr, m_num, d_num)
                    if candidate < today:
                        yr += 1
                except ValueError:
                    return "none", None
            try:
                parsed = date(yr, m_num, d_num)
            except ValueError:
                return "none", None

    if parsed is None:
        # "11 डिसेंबर" / "11 december" / "december 11"
        month_keys = "|".join(sorted((re.escape(k) for k in _MONTH_PARSE_MAP), key=len, reverse=True))
        m1 = re.search(rf"(?:\b|(?<=^))(\d{{1,2}})\s*(?:तारखेला|तारीख|th|st|nd|rd)?\s*(?:of\s+)?({month_keys})(?:\s+(20\d{{2}}))?", norm, re.IGNORECASE)
        m2 = re.search(rf"({month_keys})\s+(\d{{1,2}})(?:st|nd|rd|th)?(?:\s*,?\s*(20\d{{2}}))?", norm, re.IGNORECASE)
        m_hit = m1 or m2
        if m_hit:
            if m1:
                d_num = int(m1.group(1))
                m_num = _MONTH_PARSE_MAP.get(m1.group(2).lower(), 0)
                yr_str = m1.group(3)
            else:
                m_num = _MONTH_PARSE_MAP.get(m2.group(1).lower(), 0)
                d_num = int(m2.group(2))
                yr_str = m2.group(3)
            if m_num:
                yr = int(yr_str) if yr_str else today.year
                try:
                    cand = date(yr, m_num, d_num)
                    if not yr_str and cand < today:
                        cand = date(yr + 1, m_num, d_num)
                    parsed = cand
                except ValueError:
                    return "none", None

    if parsed is None:
        # Weekday names ("बुधवार", "wednesday")
        for wd_name, wd_idx in _WEEKDAY_PARSE_MAP.items():
            if re.search(rf"(?:^|\s){re.escape(wd_name)}(?:\s|$)", norm, re.IGNORECASE):
                delta = (wd_idx - today.weekday()) % 7
                if delta == 0 and any(w in norm for w in ("पुढच्या", "अगले", "next")):
                    delta = 7
                parsed = today + timedelta(days=delta)
                break

    if parsed is None:
        # Explicit day-of-month ("11 तारखेला", "11 तारीख", "on 11th")
        dm = re.search(r"(?:^|\s)(\d{1,2})\s*(?:तारखेला|तारीख|तारखेची|tarikh|st|nd|rd|th)(?:\s|$)", norm, re.IGNORECASE)
        if dm:
            day_num = int(dm.group(1))
            for m_offset in (0, 1):
                yr = today.year + ((today.month - 1 + m_offset) // 12)
                mo = ((today.month - 1 + m_offset) % 12) + 1
                try:
                    cand = date(yr, mo, day_num)
                except ValueError:
                    continue
                if cand >= today:
                    parsed = cand
                    break

    if parsed is None:
        return "none", None
    if parsed < today:
        return "past_date", parsed.isoformat()
    return "ok", parsed.isoformat()


def extract_requested_hhmm(text: str) -> Optional[str]:
    norm = _norm_text(text)
    if not norm:
        return None

    is_pm_hint = any(k in norm for k in ("दुपार", "दोपहर", "सायंकाळ", "संध्याकाळ", "शाम", "afternoon", "evening", "pm"))
    is_am_hint = any(k in norm for k in ("सकाळ", "सुबह", "morning", "am"))

    def _adjust_hour(h: int) -> int:
        if is_pm_hint and 1 <= h <= 7:
            return h + 12
        if not is_am_hint and not is_pm_hint and 1 <= h <= 6:
            return h + 12
        return h

    # HH:MM or HH.MM
    m_hm = re.search(r"\b(\d{1,2})[:.](\d{2})\b", norm)
    if m_hm:
        h = _adjust_hour(int(m_hm.group(1)))
        mn = int(m_hm.group(2))
        if 0 <= h <= 23 and 0 <= mn <= 59:
            return f"{h:02d}:{mn:02d}"

    # "साडे दहा" / "साढ़े दस" / "half past ten"
    hour_words_pat = "|".join(sorted((re.escape(k) for k in _SPOKEN_NUM_WORDS if _SPOKEN_NUM_WORDS[k] <= 12), key=len, reverse=True))
    m_half = re.search(rf"(?:साडे|साढ़े|half\s*past)\s*(\d{{1,2}}|{hour_words_pat})", norm, re.IGNORECASE)
    if m_half:
        raw_h = m_half.group(1)
        h_val = int(raw_h) if raw_h.isdigit() else _SPOKEN_NUM_WORDS.get(raw_h, 0)
        if 1 <= h_val <= 12:
            return f"{_adjust_hour(h_val):02d}:30"

    # "10 वाजता" / "दहा वाजता" / "10 बजे" / "10 am" / "at 10"
    m_hr = re.search(
        rf"(?:^|\s)(\d{{1,2}}|{hour_words_pat})\s*(?:वाजता|वाजताचा|वाजेचा|बजे|बजे\s*का|o'?clock|am|pm)(?:\s|$)"
        rf"|(?:^|\s)(?:at|सकाळी|सुबह|दुपारी|दोपहर)\s+(\d{{1,2}}|{hour_words_pat})(?:\s|$)",
        norm,
        re.IGNORECASE,
    )
    if m_hr:
        raw_h = m_hr.group(1) or m_hr.group(2)
        h_val = int(raw_h) if raw_h.isdigit() else _SPOKEN_NUM_WORDS.get(raw_h, 0)
        if 1 <= h_val <= 23:
            return f"{_adjust_hour(h_val):02d}:00"

    return None


def match_slot_selection(text: str, offered_slots: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not offered_slots:
        return None
    norm = _norm_text(text)
    if not norm:
        return None

    # 1. Ordinal or explicit slot number (1..N)
    if len(offered_slots) == 1 and is_booking_affirmative(text):
        return offered_slots[0]

    for tok in norm.split():
        if tok.isdigit() and "वाजता" not in norm and "बजे" not in norm and ":" not in norm:
            idx = int(tok) - 1
            if 0 <= idx < len(offered_slots):
                return offered_slots[idx]
        if tok in _SPOKEN_NUM_WORDS and tok in {"पहिला", "पहिली", "पहिलं", "पहला", "पहली", "first", "दुसरा", "दुसरी", "दूसरा", "दूसरी", "second", "तिसरा", "तिसरी", "तीसरा", "तीसरी", "third", "चौथा", "चौथी", "fourth"}:
            idx = _SPOKEN_NUM_WORDS[tok] - 1
            if 0 <= idx < len(offered_slots):
                return offered_slots[idx]

    # 2. Match explicit HH:MM
    req_hhmm = extract_requested_hhmm(text)
    if req_hhmm:
        for sl in offered_slots:
            if sl.get("start_time") == req_hhmm:
                return sl
        # Match hour prefix if unique when minute wasn't specified like 10:00 vs 10:30
        if req_hhmm.endswith(":00"):
            hh_prefix = req_hhmm[:3]
            same_hr = [sl for sl in offered_slots if str(sl.get("start_time", "")).startswith(hh_prefix)]
            if len(same_hr) == 1:
                return same_hr[0]
    return None


def extract_applicant_name(text: str) -> Optional[str]:
    raw = str(text or "").strip()
    if not raw:
        return None
    cleaned = mask_pii_text(raw)
    patterns = [
        r"^(?:माझं\s+नाव|माझे\s+नाव|माझा\s+नाव|माझं\s+पूर्ण\s+नाव|अर्जदाराचे\s+नाव)\s+(.+?)(?:\s+(?:आहे|आहेत))?$",
        r"^(?:मेरा\s+नाम|मेरा\s+पूरा\s+नाम|आवेदक\s+का\s+नाम)\s+(.+?)(?:\s+(?:है|हैं|हूँ))?$",
        r"^(?:my\s+(?:full\s+)?name\s+is|i\s+am|i'm|this\s+is|applicant\s+name\s+is)\s+(.+)$",
    ]
    candidate = cleaned
    for pat in patterns:
        m = re.match(pat, cleaned, re.IGNORECASE)
        if m:
            candidate = m.group(1).strip()
            break

    candidate = re.sub(r"[\u0964\u0965\.!,।?]+$", "", candidate).strip()
    candidate = re.sub(r"\s+(?:आहे|है|हूँ|सर|मॅडम|sir|madam|please)$", "", candidate, flags=re.IGNORECASE).strip()

    if len(candidate) < 2 or len(candidate) > 120:
        return None
    if re.fullmatch(r"[\d\W_]+", candidate):
        return None
    # Reject bare conversational affirm/neg/cancel phrases as names
    if is_booking_affirmative(candidate) or is_booking_rejection(candidate):
        return None
    # Reject obvious phone strings or masked tokens
    if "XXXXXX" in candidate or re.search(r"\d{6,}", candidate):
        return None
    return candidate


def _slot_summary(sl: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "slot_id": sl["slot_id"],
        "slot_date": sl["slot_date"],
        "start_time": sl["start_time"],
        "end_time": sl["end_time"],
        "available_count": int(sl.get("available_count", 0)),
    }


def discover_slots_and_alternatives(
    booking_service: BusPassBookingService,
    *,
    center: Dict[str, Any],
    requested_date: str,
    requested_time: Optional[str],
    all_active_centers: List[Dict[str, Any]],
    now_ist: Optional[datetime] = None,
) -> Dict[str, Any]:
    """
    Implements Section 7 Slot Discovery Policy strictly from `BusPassBookingService`:
    - Priority 1: Requested center & date (exact time match or same-day open slots).
    - Priority 2: Next available future date at the SAME center.
    - Priority 3: Open future slot at another active center.
    - Never fabricates centers, slots, capacity, or waitlists.
    """
    eff_now = now_ist if now_ist is not None else get_ist_now()
    today_str = eff_now.date().isoformat()
    horizon_end = (eff_now.date() + timedelta(days=BOOKING_SEARCH_HORIZON_DAYS)).isoformat()
    center_id = center["center_id"]

    # Priority 1: Same center, requested date
    day_res = booking_service.list_slots(
        center_id=center_id,
        date_from=requested_date,
        date_to=requested_date,
        only_available=True,
        include_blocked=False,
        limit=100,
    )
    day_slots = [
        sl
        for sl in day_res.get("items", [])
        if (
            not sl.get("is_blocked")
            and not sl.get("is_expired")
            and int(sl.get("available_count", 0)) > 0
            and _is_slot_start_future_ist(sl["slot_date"], sl["start_time"], now_ist=eff_now)
        )
    ]

    if day_slots:
        if requested_time:
            exact = next((s for s in day_slots if s["start_time"] == requested_time), None)
            if exact is not None:
                return {"status": "matched", "slot": _slot_summary(exact), "slots": [_slot_summary(s) for s in day_slots[:5]]}
            # Closest same-day slot
            return {
                "status": "alternative",
                "offer": {
                    "kind": "same_day_other_slot",
                    "center_id": center_id,
                    "center_code": center["code"],
                    "center_name": center["name"],
                    "slot_date": requested_date,
                    "slot": _slot_summary(day_slots[0]),
                    "offered_slots": [_slot_summary(s) for s in day_slots[:5]],
                },
            }
        return {"status": "slots_available", "slots": [_slot_summary(s) for s in day_slots[:5]]}

    # Priority 2: Next available date at same center
    search_from = max(today_str, requested_date)
    same_center_future = booking_service.list_slots(
        center_id=center_id,
        date_from=search_from,
        date_to=horizon_end,
        only_available=True,
        include_blocked=False,
        limit=100,
    ).get("items", [])
    future_same_center_slots = [
        sl
        for sl in same_center_future
        if (
            sl["slot_date"] != requested_date
            and not sl.get("is_blocked")
            and not sl.get("is_expired")
            and int(sl.get("available_count", 0)) > 0
            and _is_slot_start_future_ist(sl["slot_date"], sl["start_time"], now_ist=eff_now)
        )
    ]
    if future_same_center_slots:
        first_alt = future_same_center_slots[0]
        alt_date = first_alt["slot_date"]
        alt_day_slots = [_slot_summary(s) for s in future_same_center_slots if s["slot_date"] == alt_date][:5]
        return {
            "status": "alternative",
            "offer": {
                "kind": "same_center_next_date",
                "center_id": center_id,
                "center_code": center["code"],
                "center_name": center["name"],
                "slot_date": alt_date,
                "slot": _slot_summary(first_alt),
                "offered_slots": alt_day_slots,
            },
        }

    # Priority 3: Other active centers (requested date first, then upcoming horizon)
    for other in all_active_centers:
        if other["center_id"] == center_id:
            continue
        other_items = booking_service.list_slots(
            center_id=other["center_id"],
            date_from=today_str,
            date_to=horizon_end,
            only_available=True,
            include_blocked=False,
            limit=100,
        ).get("items", [])
        valid_other = [
            sl
            for sl in other_items
            if (
                not sl.get("is_blocked")
                and not sl.get("is_expired")
                and int(sl.get("available_count", 0)) > 0
                and _is_slot_start_future_ist(sl["slot_date"], sl["start_time"], now_ist=eff_now)
            )
        ]
        if valid_other:
            same_day_other = [s for s in valid_other if s["slot_date"] == requested_date]
            chosen = same_day_other[0] if same_day_other else valid_other[0]
            alt_date = chosen["slot_date"]
            alt_day_slots = [_slot_summary(s) for s in valid_other if s["slot_date"] == alt_date][:5]
            return {
                "status": "alternative",
                "offer": {
                    "kind": "other_center_slot",
                    "center_id": other["center_id"],
                    "center_code": other["code"],
                    "center_name": other["name"],
                    "slot_date": alt_date,
                    "slot": _slot_summary(chosen),
                    "offered_slots": alt_day_slots,
                },
            }

    return {"status": "none_available"}


def _localized_category_prompt(lang: str) -> str:
    return {
        "mr-IN": "नक्की! तुम्हाला कोणत्या प्रकारच्या बस पाससाठी अपॉइंटमेंट हवी आहे? जसे की विद्यार्थी पास, मासिक ओपन एंडेड पास, ठराविक मार्ग पास, ज्येष्ठ नागरिक पास किंवा दिव्यांग पास?",
        "hi-IN": "ज़रूर! आपको किस प्रकार के बस पास के लिए अपॉइंटमेंट चाहिए? जैसे विद्यार्थी पास, मासिक ओपन एंडेड पास, निश्चित रूट पास, वरिष्ठ नागरिक पास या दिव्यांग पास?",
        "en-IN": "Certainly! Which bus pass category do you need an appointment for: Student Pass, Open Ended Monthly Pass, Fixed Route Pass, Senior Citizen Pass, or Divyang Pass?",
    }.get(lang, "Which bus pass category do you need?")


def _localized_center_prompt(lang: str, centers: List[Dict[str, Any]], *, prefix: str = "") -> str:
    names = ", ".join(c["name"] for c in centers[:5])
    body = {
        "mr-IN": f"तुम्हाला कोणत्या पास सेंटरवर अपॉइंटमेंट हवी आहे? उपलब्ध केंद्रे आहेत: {names}.",
        "hi-IN": f"आपको किस पास सेंटर पर अपॉइंटमेंट चाहिए? उपलब्ध केंद्र हैं: {names}।",
        "en-IN": f"Which active pass center would you prefer? Available centers are: {names}.",
    }.get(lang, f"Available pass centers: {names}.")
    return f"{prefix} {body}".strip() if prefix else body


def _localized_date_prompt(lang: str, center_name: str, *, prefix: str = "") -> str:
    body = {
        "mr-IN": f"{center_name} केंद्रावर कोणत्या दिवशी अपॉइंटमेंट हवी आहे? जसे की आज, उद्या किंवा तारीख सांगा.",
        "hi-IN": f"{center_name} केंद्र पर किस तारीख को अपॉइंटमेंट चाहिए? जैसे आज, कल या कोई तारीख बताएं।",
        "en-IN": f"What date would you like the appointment at {center_name}? You can say today, tomorrow, or a specific date.",
    }.get(lang, f"Which date would you like at {center_name}?")
    return f"{prefix} {body}".strip() if prefix else body


def _localized_slots_prompt(lang: str, center_name: str, slot_date: str, slots: List[Dict[str, Any]]) -> str:
    d_label = format_date_natural(slot_date, lang)
    slot_phrases = [f"{s['start_time']} ते {s['end_time']}" if lang.startswith("mr") else (f"{s['start_time']} से {s['end_time']}" if lang.startswith("hi") else f"{s['start_time']} to {s['end_time']}") for s in slots[:4]]
    joined = ", ".join(slot_phrases)
    return {
        "mr-IN": f"{center_name} येथे {d_label} रोजी उपलब्ध वेळा आहेत: {joined}. यापैकी कोणती वेळ निवडायची?",
        "hi-IN": f"{center_name} में {d_label} को उपलब्ध स्लॉट हैं: {joined}। इनमें से कौन सा समय चुनना है?",
        "en-IN": f"Available slots at {center_name} on {d_label} are: {joined}. Which time slot would you like?",
    }.get(lang, f"Available slots on {d_label}: {joined}.")


def _localized_alternative_prompt(lang: str, offer: Dict[str, Any]) -> str:
    d_label = format_date_natural(offer["slot_date"], lang)
    start_time = offer["slot"]["start_time"]
    center_name = offer["center_name"]
    kind = offer["kind"]
    if kind == "same_day_other_slot":
        return {
            "mr-IN": f"माफ करा, तुम्ही विचारलेला स्लॉट उपलब्ध नाही. त्याच दिवशी {center_name} येथे {start_time} वाजता स्लॉट उपलब्ध आहे. ती वेळ निवडू का?",
            "hi-IN": f"क्षमा करें, आपका मांगा गया स्लॉट उपलब्ध नहीं है। उसी दिन {center_name} पर {start_time} बजे स्लॉट उपलब्ध है। क्या मैं वह समय चुनूँ?",
            "en-IN": f"Sorry, that time is unavailable. Another slot is open at {center_name} on {d_label} at {start_time}. Should I select that?",
        }.get(lang, f"Available at {center_name} on {d_label} at {start_time}. Select it?")
    if kind == "same_center_next_date":
        return {
            "mr-IN": f"तुम्ही मागितलेल्या तारखेला {center_name} येथे स्लॉट उपलब्ध नाही. त्याच सेंटरवर {d_label} रोजी {start_time} वाजता जागा उपलब्ध आहे. ती निवडू का?",
            "hi-IN": f"उस तारीख को {center_name} पर कोई स्लॉट उपलब्ध नहीं है। इसी सेंटर पर {d_label} को {start_time} बजे जगह उपलब्ध है। क्या यह चुनूँ?",
            "en-IN": f"No slots are available at {center_name} on that date. The next available opening at {center_name} is on {d_label} at {start_time}. Would you like to book that?",
        }.get(lang, f"Next available at {center_name} is {d_label} at {start_time}. Proceed?")
    return {
        "mr-IN": f"त्या सेंटरवर स्लॉट उपलब्ध नाही. दुसरे केंद्र {center_name} येथे {d_label} रोजी {start_time} वाजता स्लॉट उपलब्ध आहे. तो निवडू का?",
        "hi-IN": f"उस सेंटर पर स्लॉट उपलब्ध नहीं है। दूसरे केंद्र {center_name} पर {d_label} को {start_time} बजे स्लॉट उपलब्ध है। क्या यह चुनूँ?",
        "en-IN": f"No openings at that center. Another active center {center_name} has a slot on {d_label} at {start_time}. Should I select that instead?",
    }.get(lang, f"Open at {center_name} on {d_label} at {start_time}. Proceed?")


def _localized_name_prompt(lang: str) -> str:
    return {
        "mr-IN": "ठीक आहे. कृपया पास अर्जदाराचे पूर्ण नाव सांगा.",
        "hi-IN": "ठीक है। कृपया पास आवेदक का पूरा नाम बताएं।",
        "en-IN": "Got it. Please tell me the applicant's full name.",
    }.get(lang, "Please tell me the applicant's full name.")


def _localized_final_confirmation_prompt(ctx: Any, draft: Any, lang: str) -> str:
    d_label = format_date_natural(draft.slot_date, lang)
    cat_label = format_category_label(draft.pass_category, lang)
    masked_phone = mask_phone_number(getattr(ctx, "caller_phone", None)) if getattr(ctx, "caller_phone", None) else ""
    if masked_phone and masked_phone not in ("<anonymous>", "<invalid_phone>"):
        phone_note_mr = f" संपर्क क्रमांक {masked_phone}."
        phone_note_hi = f" संपर्क नंबर {masked_phone}."
        phone_note_en = f" Contact {masked_phone}."
    else:
        phone_note_mr = phone_note_hi = phone_note_en = ""

    return {
        "mr-IN": f"कृपया तपशील तपासा: {draft.applicant_name} यांच्या नावाने {cat_label}साठी {draft.center_name} केंद्रावर {d_label} रोजी {draft.start_time} ते {draft.end_time} या वेळेत अपॉइंटमेंट.{phone_note_mr} ही अपॉइंटमेंट बुक करू का? कृपया हो किंवा नाही सांगा.",
        "hi-IN": f"कृपया विवरण जांचें: {draft.applicant_name} के नाम से {cat_label} के लिए {draft.center_name} केंद्र पर {d_label} को {draft.start_time} से {draft.end_time} का स्लॉट।{phone_note_hi} क्या मैं यह अपॉइंटमेंट पक्की कर दूँ? कृपया हाँ या नहीं बोलें।",
        "en-IN": f"Please confirm your details: appointment for {draft.applicant_name} ({cat_label}) at {draft.center_name} on {d_label} from {draft.start_time} to {draft.end_time}.{phone_note_en} Should I confirm this booking? Please say yes or no.",
    }.get(lang, f"Confirm booking for {draft.applicant_name} on {d_label} at {draft.start_time}?")


def _build_turn_reply(
    reply: str,
    *,
    intent: str = "pass_booking",
    lang: str = "mr-IN",
    speech_text: Optional[str] = None,
) -> Dict[str, Any]:
    return {
        "handled_deterministically": True,
        "response_text": reply,
        "speech_text": speech_text if speech_text is not None else reply,
        "intent": intent,
    }


def process_booking_turn(
    *,
    ctx: Any,
    user_text: str,
    lang: str = "mr-IN",
    booking_service: BusPassBookingService = pass_booking_service,
    now_ist: Optional[datetime] = None,
) -> Dict[str, Any]:
    """
    Deterministic multi-turn conversational booking engine executed inside
    `ContextEngine._process_turn_internal` under `SessionDistributedLock`.
    Never writes booking records directly; transitions to COMMIT_BOOKING with
    `ctx.metadata["pending_booking_commit"] = True` for post-turn atomic commit.
    """
    from backend.app.services.conversation_context import BookingDraftState

    eff_now = now_ist if now_ist is not None else get_ist_now()

    if not booking_service.is_booking_enabled():
        ctx.booking_draft = None
        ctx.metadata.pop("pending_booking_commit", None)
        msg = {
            "mr-IN": "सध्या नवीन बस पास अपॉइंटमेंट बुकिंग सेवा तात्पुरती बंद आहे. कृपया नंतर प्रयत्न करा किंवा इतर बस माहितीसाठी विचारा.",
            "hi-IN": "फिलहाल नई बस पास अपॉइंटमेंट बुकिंग सेवा अस्थायी रूप से बंद है। कृपया बाद में प्रयास करें या किसी अन्य बस जानकारी के लिए पूछें।",
            "en-IN": "New bus pass appointment booking is currently disabled. Please try again later or ask for any other bus information.",
        }.get(lang, "New bus pass appointment booking is currently disabled.")
        return _build_turn_reply(msg, intent="pass_booking_disabled", lang=lang)

    draft: Optional[BookingDraftState] = getattr(ctx, "booking_draft", None)
    if draft is None or draft.state in ("IDLE", "BOOKING_CONFIRMED", "BOOKING_CANCELLED", "BOOKING_FAILED"):
        draft = BookingDraftState(
            state="COLLECT_PASS_CATEGORY",
            attempt_id=uuid.uuid4().hex[:12],
        )
        ctx.booking_draft = draft

    ctx.metadata.pop("pending_booking_commit", None)
    draft.updated_at = eff_now.timestamp()

    # Check explicit global cancel/abort while in an active flow
    if is_booking_rejection(user_text) and draft.state not in ("CONFIRM_ALTERNATIVE", "AWAIT_FINAL_CONFIRMATION"):
        ctx.booking_draft = None
        msg = {
            "mr-IN": "ठीक आहे, मी पास अपॉइंटमेंट बुकिंग प्रक्रिया रद्द केली आहे. आणखी कोणती मदत हवी आहे का?",
            "hi-IN": "ठीक है, मैंने पास अपॉइंटमेंट बुकिंग प्रक्रिया रद्द कर दी है। क्या आपको कोई और सहायता चाहिए?",
            "en-IN": "Alright, I have cancelled the bus pass appointment booking. How else can I assist you?",
        }.get(lang, "Booking cancelled.")
        return _build_turn_reply(msg, intent="pass_booking_cancelled", lang=lang)

    active_centers = booking_service.list_centers(is_active=True)
    if not active_centers:
        ctx.booking_draft = None
        msg = {
            "mr-IN": "क्षमस्व, सध्या कोणतेही सक्रिय बस पास केंद्र उपलब्ध नाही. कृपया नंतर प्रयत्न करा.",
            "hi-IN": "क्षमा करें, अभी कोई सक्रिय बस पास केंद्र उपलब्ध नहीं है। कृपया बाद में प्रयास करें।",
            "en-IN": "Sorry, there are currently no active pass centers configured for booking. Please try again later.",
        }.get(lang, "No active pass centers available.")
        return _build_turn_reply(msg, intent="pass_booking_unavailable", lang=lang)

    # 1. Handle AWAIT_FINAL_CONFIRMATION state strictly
    if draft.state == "AWAIT_FINAL_CONFIRMATION":
        if is_booking_affirmative(user_text):
            draft.state = "COMMIT_BOOKING"
            ctx.metadata["pending_booking_commit"] = True
            pending_msg = {
                "mr-IN": "तुमची अपॉइंटमेंट नोंदवत आहे...",
                "hi-IN": "आपकी अपॉइंटमेंट दर्ज की जा रही है...",
                "en-IN": "Confirming your appointment...",
            }.get(lang, "Confirming your appointment...")
            return _build_turn_reply(pending_msg, intent="pass_booking_commit", lang=lang)
        if is_booking_rejection(user_text):
            ctx.booking_draft = None
            msg = {
                "mr-IN": "ठीक आहे, अपॉइंटमेंट बुक केलेली नाही. दुसरी वेळ निवडायची असल्यास किंवा इतर मदतीसाठी सांगा.",
                "hi-IN": "ठीक है, अपॉइंटमेंट बुक नहीं की गई है। यदि आपको कोई और समय चुनना हो या सहायता चाहिए तो बताएं।",
                "en-IN": "Okay, I have not booked the appointment. Let me know if you want to choose another slot or need anything else.",
            }.get(lang, "Booking not confirmed.")
            return _build_turn_reply(msg, intent="pass_booking_cancelled", lang=lang)
        # Ambiguous speech NEVER confirms booking
        reprompt = {
            "mr-IN": "मला स्पष्ट होकार किंवा नकार समजला नाही. ही अपॉइंटमेंट पक्की करू का? कृपया हो, बुक करा किंवा नाही असे सांगा.",
            "hi-IN": "मुझे स्पष्ट सहमति समझ नहीं आई। क्या मैं यह अपॉइंटमेंट पक्की करूँ? कृपया हाँ, कन्फर्म कीजिए या नहीं बोलें।",
            "en-IN": "I did not hear a clear confirmation. Should I confirm this appointment? Please say yes, confirm or no, cancel.",
        }.get(lang, "Please say yes or no to confirm.")
        return _build_turn_reply(reprompt, intent="pass_booking", lang=lang)

    # 2. Handle CONFIRM_ALTERNATIVE state strictly with citizen consent
    if draft.state == "CONFIRM_ALTERNATIVE" and draft.alternative_offer:
        offer = draft.alternative_offer
        if is_booking_affirmative(user_text):
            draft.center_id = offer["center_id"]
            draft.center_code = offer["center_code"]
            draft.center_name = offer["center_name"]
            draft.slot_date = offer["slot_date"]
            draft.slot_id = offer["slot"]["slot_id"]
            draft.start_time = offer["slot"]["start_time"]
            draft.end_time = offer["slot"]["end_time"]
            draft.offered_slots = list(offer.get("offered_slots", []))
            draft.alternative_offer = None
            if draft.applicant_name:
                draft.state = "AWAIT_FINAL_CONFIRMATION"
                return _build_turn_reply(_localized_final_confirmation_prompt(ctx, draft, lang), intent="pass_booking", lang=lang)
            draft.state = "COLLECT_APPLICANT_NAME"
            return _build_turn_reply(_localized_name_prompt(lang), intent="pass_booking", lang=lang)

        if is_booking_rejection(user_text):
            draft.alternative_offer = None
            draft.slot_date = None
            draft.slot_id = None
            draft.start_time = None
            draft.end_time = None
            draft.offered_slots = []
            draft.state = "COLLECT_DATE"
            reject_alt = {
                "mr-IN": "ठीक आहे. मग तुम्हाला कोणती दुसरी तारीख किंवा दुसरे केंद्र निवडायचे आहे?",
                "hi-IN": "ठीक है। तो फिर आप कौन सी दूसरी तारीख या दूसरा केंद्र चुनना चाहेंगे?",
                "en-IN": "No problem. Which other date or pass center would you prefer instead?",
            }.get(lang, "Which other date or center would you prefer?")
            return _build_turn_reply(reject_alt, intent="pass_booking", lang=lang)

    # 3. Extract entities opportunistically from current utterance
    # Wait: when specifically waiting for applicant name, inspect name FIRST unless user clearly changes center/date/time
    if draft.state == "COLLECT_APPLICANT_NAME":
        maybe_name = extract_applicant_name(user_text)
        if maybe_name:
            draft.applicant_name = maybe_name
            draft.state = "AWAIT_FINAL_CONFIRMATION"
            return _build_turn_reply(_localized_final_confirmation_prompt(ctx, draft, lang), intent="pass_booking", lang=lang)
        reask = {
            "mr-IN": "कृपया अर्जदाराचे पूर्ण नाव स्पष्टपणे सांगा.",
            "hi-IN": "कृपया आवेदक का पूरा नाम स्पष्ट रूप से बताएं।",
            "en-IN": "Please provide the applicant's full name clearly.",
        }.get(lang, "Please provide full name.")
        return _build_turn_reply(reask, intent="pass_booking", lang=lang)

    # Slot selection if slots were already offered on active draft (check BEFORE opportunistic center change)
    if draft.state == "COLLECT_SLOT_SELECTION" and draft.offered_slots:
        chosen = match_slot_selection(user_text, draft.offered_slots)
        if chosen is not None:
            draft.slot_id = chosen["slot_id"]
            draft.start_time = chosen["start_time"]
            draft.end_time = chosen["end_time"]
            draft.state = "COLLECT_APPLICANT_NAME" if not draft.applicant_name else "AWAIT_FINAL_CONFIRMATION"
            if draft.state == "AWAIT_FINAL_CONFIRMATION":
                return _build_turn_reply(_localized_final_confirmation_prompt(ctx, draft, lang), intent="pass_booking", lang=lang)
            return _build_turn_reply(_localized_name_prompt(lang), intent="pass_booking", lang=lang)

    found_cat = extract_pass_category(user_text)
    if found_cat:
        draft.pass_category = found_cat

    found_center = match_active_center(
        user_text,
        active_centers,
        allow_ordinal=(draft.state == "COLLECT_PASS_CENTER"),
    )
    if found_center:
        if draft.center_id != found_center["center_id"]:
            draft.slot_id = None
            draft.start_time = None
            draft.end_time = None
            draft.offered_slots = []
            draft.alternative_offer = None
        draft.center_id = found_center["center_id"]
        draft.center_code = found_center["code"]
        draft.center_name = found_center["name"]

    date_status, found_date = extract_ist_date(user_text, now_ist=eff_now)
    if date_status == "past_date":
        past_msg = {
            "mr-IN": "माफ करा, मागील तारखेची अपॉइंटमेंट बुक करता येत नाही. कृपया आजची किंवा पुढील तारीख सांगा.",
            "hi-IN": "क्षमा करें, बीती हुई तारीख के लिए अपॉइंटमेंट बुक नहीं की जा सकती। कृपया आज या आने वाली तारीख बताएं।",
            "en-IN": "Sorry, appointments cannot be booked for a past date. Please choose today or an upcoming date.",
        }.get(lang, "Please choose today or an upcoming date.")
        return _build_turn_reply(past_msg, intent="pass_booking", lang=lang)
    if date_status == "ok" and found_date:
        if draft.slot_date != found_date:
            draft.slot_id = None
            draft.start_time = None
            draft.end_time = None
            draft.offered_slots = []
            draft.alternative_offer = None
        draft.slot_date = found_date

    requested_hhmm = extract_requested_hhmm(user_text)

    # 4. Determine next required field in exact order:
    # Pass Category -> Pass Center -> Appointment Date -> Available Slot -> Applicant Name
    if not draft.pass_category:
        draft.state = "COLLECT_PASS_CATEGORY"
        return _build_turn_reply(_localized_category_prompt(lang), intent="pass_booking", lang=lang)

    if not draft.center_id:
        draft.state = "COLLECT_PASS_CENTER"
        return _build_turn_reply(_localized_center_prompt(lang, active_centers), intent="pass_booking", lang=lang)

    center_obj = next((c for c in active_centers if c["center_id"] == draft.center_id), None)
    if center_obj is None:
        draft.center_id = None
        draft.center_code = None
        draft.center_name = None
        draft.state = "COLLECT_PASS_CENTER"
        return _build_turn_reply(_localized_center_prompt(lang, active_centers), intent="pass_booking", lang=lang)

    if not draft.slot_date:
        draft.state = "COLLECT_DATE"
        return _build_turn_reply(_localized_date_prompt(lang, center_obj["name"]), intent="pass_booking", lang=lang)

    if not draft.slot_id:
        discovery = discover_slots_and_alternatives(
            booking_service,
            center=center_obj,
            requested_date=draft.slot_date,
            requested_time=requested_hhmm,
            all_active_centers=active_centers,
            now_ist=eff_now,
        )
        d_status = discovery["status"]
        if d_status == "matched":
            sl = discovery["slot"]
            draft.slot_id = sl["slot_id"]
            draft.start_time = sl["start_time"]
            draft.end_time = sl["end_time"]
            draft.offered_slots = discovery.get("slots", [sl])
            draft.state = "COLLECT_APPLICANT_NAME" if not draft.applicant_name else "AWAIT_FINAL_CONFIRMATION"
            if draft.state == "AWAIT_FINAL_CONFIRMATION":
                return _build_turn_reply(_localized_final_confirmation_prompt(ctx, draft, lang), intent="pass_booking", lang=lang)
            return _build_turn_reply(_localized_name_prompt(lang), intent="pass_booking", lang=lang)

        if d_status == "slots_available":
            draft.offered_slots = discovery["slots"]
            draft.state = "COLLECT_SLOT_SELECTION"
            return _build_turn_reply(
                _localized_slots_prompt(lang, center_obj["name"], draft.slot_date, draft.offered_slots),
                intent="pass_booking",
                lang=lang,
            )

        if d_status == "alternative":
            offer = discovery["offer"]
            draft.alternative_offer = offer
            draft.offered_slots = list(offer.get("offered_slots", []))
            draft.state = "CONFIRM_ALTERNATIVE"
            return _build_turn_reply(_localized_alternative_prompt(lang, offer), intent="pass_booking", lang=lang)

        # No availability anywhere
        draft.slot_date = None
        draft.offered_slots = []
        draft.alternative_offer = None
        draft.state = "COLLECT_DATE"
        none_msg = {
            "mr-IN": f"सध्या निवडलेल्या {center_obj['name']} केंद्रावर किंवा इतर केंद्रांवर उपलब्ध अपॉइंटमेंट स्लॉट नाही. कृपया दुसरी तारीख किंवा केंद्र निवडा.",
            "hi-IN": f"फिलहाल {center_obj['name']} या किसी अन्य केंद्र पर कोई अपॉइंटमेंट स्लॉट उपलब्ध नहीं है। कृपया कोई अन्य तारीख या केंद्र चुनें।",
            "en-IN": f"There are currently no available appointment slots at {center_obj['name']} or other active centers. Please try another date or center.",
        }.get(lang, "No appointment slots are currently available.")
        return _build_turn_reply(none_msg, intent="pass_booking_unavailable", lang=lang)

    if not draft.applicant_name:
        draft.state = "COLLECT_APPLICANT_NAME"
        return _build_turn_reply(_localized_name_prompt(lang), intent="pass_booking", lang=lang)

    draft.state = "AWAIT_FINAL_CONFIRMATION"
    return _build_turn_reply(_localized_final_confirmation_prompt(ctx, draft, lang), intent="pass_booking", lang=lang)


def maybe_commit_voice_booking(
    *,
    call_id: Optional[str],
    ctx_session: Optional[Any],
    caller_phone: Optional[str] = None,
    language: str = "mr-IN",
    channel: str = "telephony_exotel",
    booking_service: Optional[BusPassBookingService] = None,
) -> Optional[Dict[str, Any]]:
    """
    Deterministic post-turn booking commit hook (mirrors `maybe_create_voice_complaint`).
    Acquires `context_engine.session_lock` to guard against duplicate commits across
    repeated invocations or retries. Never exposes raw phone numbers in logs or outputs.
    """
    if not ctx_session or not getattr(ctx_session, "session_id", None):
        return None
    draft = getattr(ctx_session, "booking_draft", None)
    pending = bool(ctx_session.metadata.get("pending_booking_commit")) if isinstance(getattr(ctx_session, "metadata", None), dict) else False
    if not pending and (draft is None or getattr(draft, "state", None) != "COMMIT_BOOKING"):
        return None

    from backend.app.services.conversation_context import context_engine

    eff_booking_service = booking_service or getattr(context_engine, "booking_service", None) or pass_booking_service
    session_id = ctx_session.session_id
    with context_engine.session_lock(session_id):
        ctx = context_engine.get_context(session_id) or ctx_session
        draft = getattr(ctx, "booking_draft", None)
        pending = bool(ctx.metadata.get("pending_booking_commit"))
        if not pending or draft is None or draft.state != "COMMIT_BOOKING":
            return None

        eff_lang = ctx.language or language or "mr-IN"
        if not eff_booking_service.is_booking_enabled():
            ctx.metadata.pop("pending_booking_commit", None)
            ctx.booking_draft = None
            context_engine.save_context(ctx)
            disabled_msg = {
                "mr-IN": "सध्या नवीन बस पास अपॉइंटमेंट बुकिंग सेवा तात्पुरती बंद आहे. कृपया नंतर प्रयत्न करा.",
                "hi-IN": "फिलहाल नई बस पास अपॉइंटमेंट बुकिंग सेवा अस्थायी रूप से बंद है। कृपया बाद में प्रयास करें।",
                "en-IN": "New bus pass appointment booking is currently disabled. Please try again later.",
            }.get(eff_lang, "New bus pass appointment booking is currently disabled.")
            return {"committed": False, "reason": "PASS_BOOKING_DISABLED", "recovery_text": disabled_msg}

        attempt_id = draft.attempt_id or uuid.uuid4().hex[:12]
        if ctx.metadata.get("last_committed_attempt_id") == attempt_id:
            ctx.metadata.pop("pending_booking_commit", None)
            ctx.booking_draft = None
            context_engine.save_context(ctx)
            return None

        # Enforce phone identity policy: anonymous WebSocket/WebRTC without verified caller phone
        # must NEVER bypass phone identity or invent fake numbers.
        is_valid_phone, norm_phone, _ = normalize_mobile_number(caller_phone)
        if channel != "telephony_exotel" or not is_valid_phone or not norm_phone:
            ctx.metadata.pop("pending_booking_commit", None)
            ctx.booking_draft = None
            context_engine.save_context(ctx)
            logger.info(
                "[VoiceBookings] Deferred commit on session=%s channel=%s due to missing phone identity.",
                session_id,
                channel,
            )
            return {"committed": False, "reason": "phone_identity_required"}

        # Ensure required draft fields are all present before commit
        if not (draft.center_id and draft.slot_id and draft.applicant_name and draft.pass_category):
            ctx.metadata.pop("pending_booking_commit", None)
            draft.state = "COLLECT_PASS_CATEGORY"
            context_engine.save_context(ctx)
            return {"committed": False, "reason": "incomplete_draft"}

        eff_call_id = str(call_id or session_id)
        idem_key = f"vb-{eff_call_id}-{attempt_id}"[:128]
        eff_lang = ctx.language or language or "mr-IN"

        try:
            created = eff_booking_service.create_booking(
                center_id=draft.center_id,
                slot_id=draft.slot_id,
                applicant_name=draft.applicant_name,
                applicant_phone=norm_phone,
                pass_category=draft.pass_category,
                idempotency_key=idem_key,
                call_id=eff_call_id,
                source_channel="telephony_exotel",
                phone_verified=False,  # Caller ID is never claimed as OTP-verified
                language=eff_lang,
                notes=f"Booked via CityLinc Voice Agent call {eff_call_id}",
                actor_type="voice_agent",
                actor_username="voice_agent",
            )
        except (SlotFullError, SlotExpiredError, SlotBlockedError, CenterInactiveError) as domain_err:
            # Section 9: Re-query fresh live availability and ask citizen to select/reconfirm
            logger.info(
                "[VoiceBookings] Slot conflict during commit on session=%s code=%s",
                session_id,
                domain_err.code,
            )
            ctx.metadata.pop("pending_booking_commit", None)
            active_centers = eff_booking_service.list_centers(is_active=True)
            center_obj = next((c for c in active_centers if c["center_id"] == draft.center_id), None)
            draft.slot_id = None
            draft.start_time = None
            draft.end_time = None
            draft.attempt_id = uuid.uuid4().hex[:12]

            if center_obj and draft.slot_date:
                discovery = discover_slots_and_alternatives(
                    eff_booking_service,
                    center=center_obj,
                    requested_date=draft.slot_date,
                    requested_time=None,
                    all_active_centers=active_centers,
                )
                if discovery["status"] == "slots_available":
                    draft.offered_slots = discovery["slots"]
                    draft.state = "COLLECT_SLOT_SELECTION"
                    msg = _localized_slots_prompt(eff_lang, center_obj["name"], draft.slot_date, draft.offered_slots)
                    prefix = {
                        "mr-IN": "माफ करा, तुम्ही निवडलेला स्लॉट आत्ताच भरला किंवा कालबाह्य झाला.",
                        "hi-IN": "क्षमा करें, आपका चुना हुआ स्लॉट अभी भर गया या समाप्त हो गया।",
                        "en-IN": "Sorry, the slot you selected just filled up or expired.",
                    }.get(eff_lang, "Sorry, that slot is no longer available.")
                    context_engine.save_context(ctx)
                    return {"committed": False, "reason": domain_err.code, "recovery_text": f"{prefix} {msg}"}
                if discovery["status"] == "alternative":
                    offer = discovery["offer"]
                    draft.alternative_offer = offer
                    draft.offered_slots = list(offer.get("offered_slots", []))
                    draft.state = "CONFIRM_ALTERNATIVE"
                    context_engine.save_context(ctx)
                    return {
                        "committed": False,
                        "reason": domain_err.code,
                        "recovery_text": _localized_alternative_prompt(eff_lang, offer),
                    }

            draft.slot_date = None
            draft.offered_slots = []
            draft.alternative_offer = None
            draft.state = "COLLECT_DATE"
            context_engine.save_context(ctx)
            no_slot_msg = {
                "mr-IN": "माफ करा, तो स्लॉट आत्ताच भरला आणि सध्या इतर मोकळा स्लॉट उपलब्ध नाही. कृपया दुसरी तारीख किंवा केंद्र निवडा.",
                "hi-IN": "क्षमा करें, वह स्लॉट अभी भर गया और फिलहाल कोई अन्य स्लॉट खाली नहीं है। कृपया दूसरी तारीख या केंद्र चुनें।",
                "en-IN": "Sorry, that slot just filled up and no immediate alternatives are open. Please try another date or center.",
            }.get(eff_lang, "Slot unavailable; please choose another date.")
            return {"committed": False, "reason": domain_err.code, "recovery_text": no_slot_msg}

        except DuplicateBookingError:
            ctx.metadata.pop("pending_booking_commit", None)
            ctx.booking_draft = None
            context_engine.save_context(ctx)
            dup_msg = {
                "mr-IN": "या मोबाईल क्रमांकावर याच वेळेत आधीच सक्रिय अपॉइंटमेंट नोंदलेली आहे.",
                "hi-IN": "इस मोबाइल नंबर पर इसी समय के लिए पहले से एक सक्रिय अपॉइंटमेंट दर्ज है।",
                "en-IN": "There is already an active appointment registered for this mobile number in that slot.",
            }.get(eff_lang, "An active appointment already exists for this slot.")
            return {"committed": False, "reason": "DUPLICATE_BOOKING", "recovery_text": dup_msg}

        except PassBookingDisabledError:
            ctx.metadata.pop("pending_booking_commit", None)
            ctx.booking_draft = None
            context_engine.save_context(ctx)
            disabled_msg = {
                "mr-IN": "सध्या नवीन बस पास अपॉइंटमेंट बुकिंग सेवा तात्पुरती बंद आहे. कृपया नंतर प्रयत्न करा.",
                "hi-IN": "फिलहाल नई बस पास अपॉइंटमेंट बुकिंग सेवा अस्थायी रूप से बंद है। कृपया बाद में प्रयास करें।",
                "en-IN": "New bus pass appointment booking is currently disabled. Please try again later.",
            }.get(eff_lang, "New bus pass appointment booking is currently disabled.")
            return {"committed": False, "reason": "PASS_BOOKING_DISABLED", "recovery_text": disabled_msg}

        except (BookingDomainError, InvalidBookingInputError) as err:
            ctx.metadata.pop("pending_booking_commit", None)
            draft.state = "COLLECT_DATE"
            draft.slot_id = None
            draft.attempt_id = uuid.uuid4().hex[:12]
            context_engine.save_context(ctx)
            logger.warning("[VoiceBookings] Booking commit rejected on session=%s: %s", session_id, err.code)
            err_msg = {
                "mr-IN": "माफ करा, अपॉइंटमेंट पूर्ण करताना तांत्रिक अडचण आली. कृपया माहिती पुन्हा तपासून प्रयत्न करा.",
                "hi-IN": "क्षमा करें, अपॉइंटमेंट दर्ज करते समय समस्या आई। कृपया विवरण दोबारा जांचें।",
                "en-IN": "Sorry, we could not complete the booking. Please check your details and try again.",
            }.get(eff_lang, "Could not complete booking.")
            return {"committed": False, "reason": err.code, "recovery_text": err_msg}

        # Clear booking draft and record idempotency completion marker safely
        ctx.metadata.pop("pending_booking_commit", None)
        ctx.metadata["last_committed_attempt_id"] = attempt_id
        ctx.booking_draft = None
        context_engine.save_context(ctx)

        logger.info(
            "[VoiceBookings] Committed call booking ref=%s caller=%s slot=%s",
            created.get("booking_ref"),
            mask_phone_number(norm_phone),
            created.get("slot_id"),
        )
        try:
            record_admin_audit_log(
                action="VOICE_PASS_BOOKING_CREATED",
                resource_type="pass_booking",
                resource_id=created["booking_id"],
                status_code=201,
                actor={"user_id": None, "username": "voice_agent", "role": "VOICE_AGENT"},
                details={
                    "booking_ref": created["booking_ref"],
                    "call_id": eff_call_id,
                    "source_channel": created.get("source_channel"),
                    "phone_masked": created.get("phone_masked"),
                    "center_code": created.get("center_code"),
                    "slot_date": created.get("slot_date"),
                    "start_time": created.get("start_time"),
                },
            )
        except Exception:
            pass

        return {"committed": True, "booking": created}


def apply_voice_booking_result(
    reply_text: str,
    speech_text: str,
    booking_res: Optional[Dict[str, Any]],
    lang: str = "mr-IN",
    format_fn: Optional[Callable[..., str]] = None,
) -> Tuple[str, str]:
    """
    Renders final confirmed booking reference + appointment details (display + natural TTS)
    or controlled failure/recovery prompts.
    """
    if not booking_res:
        return reply_text, speech_text

    if booking_res.get("committed") and booking_res.get("booking"):
        b = booking_res["booking"]
        ref = str(b["booking_ref"])
        spoken_ref = format_booking_ref_for_speech(ref, lang)
        d_label = format_date_natural(b["slot_date"], lang)
        c_name = str(b.get("center_name") or "")
        s_time = str(b.get("start_time") or "")
        e_time = str(b.get("end_time") or "")
        cat_label = format_category_label(b.get("pass_category", ""), lang)

        display_msg = {
            "mr-IN": f"तुमची अपॉइंटमेंट निश्चित झाली आहे! तुमचा बुकिंग क्रमांक {ref} आहे. केंद्र: {c_name}, पास प्रकार: {cat_label}, तारीख: {d_label}, वेळ: {s_time} ते {e_time}. कृपया वेळेत पास केंद्रावर उपस्थित राहा.",
            "hi-IN": f"आपकी अपॉइंटमेंट पक्की हो गई है! आपका बुकिंग नंबर {ref} है। केंद्र: {c_name}, पास प्रकार: {cat_label}, तारीख: {d_label}, समय: {s_time} से {e_time}। कृपया समय पर केंद्र पर पहुँचें।",
            "en-IN": f"Your bus pass appointment is confirmed! Your booking reference is {ref}. Center: {c_name}, Category: {cat_label}, Date: {d_label}, Time: {s_time} to {e_time}. Please arrive on time at the pass center.",
        }.get(lang, f"Booking confirmed: {ref} at {c_name} on {d_label} {s_time}-{e_time}.")

        spoken_raw = {
            "mr-IN": f"तुमची अपॉइंटमेंट निश्चित झाली आहे. तुमचा बुकिंग क्रमांक {spoken_ref} आहे. {c_name} केंद्रावर {d_label} रोजी {s_time} ते {e_time} या वेळेत तुमची अपॉइंटमेंट आहे.",
            "hi-IN": f"आपकी अपॉइंटमेंट पक्की हो गई है। आपका बुकिंग नंबर {spoken_ref} है। {c_name} केंद्र पर {d_label} को {s_time} से {e_time} बजे आपकी अपॉइंटमेंट है।",
            "en-IN": f"Your appointment is confirmed. Your booking reference is {spoken_ref}, at {c_name} on {d_label} from {s_time} to {e_time}.",
        }.get(lang, f"Your appointment is confirmed. Booking reference {spoken_ref}.")

        spoken_final = format_fn(spoken_raw, lang=lang) if format_fn is not None else spoken_raw
        return display_msg, spoken_final

    if booking_res.get("reason") == "phone_identity_required":
        msg = {
            "mr-IN": "क्षमस्व, मोबाईल नंबर पडताळणीशिवाय वेब सत्रावरून अपॉइंटमेंट पक्की करता येत नाही. कृपया आमच्या हेल्पलाईनवर फोन करून अपॉइंटमेंट बुक करा.",
            "hi-IN": "क्षमा करें, फोन पहचान के बिना वेब सत्र से अपॉइंटमेंट पक्की नहीं की जा सकती। कृपया हमारी हेल्पलाइन पर कॉल करके अपॉइंटमेंट बुक करें।",
            "en-IN": "Sorry, a confirmed appointment cannot be created without a valid phone caller identity. Please call our CityLinc helpline to complete your booking.",
        }.get(lang, "Valid phone caller identity is required to confirm a booking.")
        spoken_final = format_fn(msg, lang=lang) if format_fn is not None else msg
        return msg, spoken_final

    recovery = booking_res.get("recovery_text")
    if recovery:
        spoken_final = format_fn(recovery, lang=lang) if format_fn is not None else recovery
        return recovery, spoken_final

    return reply_text, speech_text


def clear_incomplete_booking_state(ctx: Optional[Any], *, booking_service: BusPassBookingService = pass_booking_service) -> None:
    """
    Safely clears incomplete booking drafts on disconnect/termination so a new call
    never inherits stale booking progress, and cancels any held reservation if present.
    """
    if ctx is None:
        return
    draft = getattr(ctx, "booking_draft", None)
    hold_id = getattr(draft, "hold_booking_id", None) if draft is not None else None
    if hold_id:
        try:
            booking_service.cancel_booking(
                hold_id,
                reason="Voice call ended before confirmation.",
                actor_type="voice_agent",
                actor_username="voice_agent",
            )
        except Exception:
            pass
    ctx.booking_draft = None
    if isinstance(getattr(ctx, "metadata", None), dict):
        ctx.metadata.pop("pending_booking_commit", None)
