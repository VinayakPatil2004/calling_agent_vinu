"""
CityLinc Knowledge Base Service for Nashik Bus Service.
Loads the complete audited transit dataset:
- 315 route records across Up and Down corridors
- 12,909 route-stop records
- 3,547 timetable trips
- 1,187 unique physical stations
- 3 bus pass categories

Provides zero-latency, high-accuracy conversational responses across Marathi, Hindi, and English.
"""
import re
import json
import logging
from pathlib import Path
from typing import Dict, List, Optional, Any, Set, Tuple

from backend.app.core.config import settings

logger = logging.getLogger("citylinc.knowledge")

DEVANAGARI_DIGITS = {
    '०': '0', '१': '1', '२': '2', '३': '3', '४': '4',
    '५': '5', '६': '6', '७': '7', '८': '8', '९': '9'
}

# Common place name aliases mapping Marathi / Hindi / English colloquial terms to normalized search tokens
LOCATION_ALIASES: Dict[str, List[str]] = {
    "cbs": [
        "cbs", "सीबीएस", "सी.बी.एस.", "central bus stand", "मध्यवर्ती बस स्थानक", "mela bus stand", "मेला", "मेळा", "मेळा स्टँड", "मेळा बस स्थानक", "mela stand",
        "सी बी एस", "सी. बी. एस.", "सी.बी.एस", "सी बी एस.", "c.b.s.", "c b s", "cbs stand", "cbs bus stand",
        "सीव्हीएस", "सीव्हीएसएस", "सी व्ही एस", "सी व्हि एस", "cvs", "c v s",
        "सिरीयस", "सिरियस", "सीरियस", "सीडीएस", "सिडीएस", "सिबियस", "सीबिएस", "सिबिएस",
        "old cbs", "जुने सीबीएस", "जुना सीबीएस", "जुनं सीबीएस", "जुन्या सीबीएस"
    ],
    "trimbak": ["trimbak", "trimbakeshwar", "त्र्यंबक", "त्र्यंबकेश्वर", "त्र्यंबकेश्वरला"],
    "gangapur": ["gangapur", "गंगापूर", "गंगापूर गाव", "gangapur gaon"],
    "pathardi": ["pathardi", "पाथर्डी", "पाथर्डी गाव", "pathardi gaon", "pathardi phata"],
    "tapovan": ["tapovan", "तपोवन", "tapovan terminus", "tapovan depot"],
    "nashik road": ["nashik road", "नाशिक रोड", "नासिक रोड", "नासिक", "railway station", "रेल्वे स्टेशन", "nashikroad"],
    "datta mandir": ["datta mandir", "दत्त मंदिर", "दत्त मंदीर", "दत्तमंदिर", "दत्ता मंदिर", "दत्ता मंदीर", "दत्तामंदिर", "datta mandir nashik road", "दत्त मंदिर नाशिक रोड", "दत्ता मंदिर नाशिक रोड", "दत्त मंदिर बस स्टॉप", "दत्ता मंदिर बस स्टॉप"],
    "shalimar": ["shalimar", "शालिमार", "शालीमार", "shalimar chowk", "शालिमार चौक", "शालीमार चौक"],
    "satpur": ["satpur", "सातपूर", "satpur colony", "satpur midc"],
    "ambad": ["ambad", "अंबड", "ambad gaon", "ambad midc"],
    "nimani": ["nimani", "निमाणी", "निम्मानी", "निम्मणी", "निमानी", "nimani bus stand", "निमाणी बस स्थानक"],
    "panchavati": ["panchavati", "पंचवटी", "panchavati karanja"],
    "cidco": ["cidco", "सिडको", "cidco bus stand", "सिडको बस स्थानक"],
    "mhasrul": ["mhasrul", "म्हसरूळ", "varvandi"],
    "ashok nagar": ["ashok nagar", "अशोक नगर"],
    "dwarka": ["dwarka", "द्वारका", "dwarka circle"],
    "indira nagar": ["indira nagar", "इंदिरा नगर"],
    "bardan phata": ["bardan phata", "बरदान फाटा"],
    "civil hospital": ["civil hospital", "सिव्हिल हॉस्पिटल", "civil", "सिव्हिल"],
    "bytco": ["bytco", "बायको", "बायको हॉस्पिटल", "bytco hospital"],
    "apollo": ["apollo", "अपोलो", "अपोलो हॉस्पिटल", "apollo hospital"],
    "wockhardt": ["wockhardt", "वोक्हार्ट", "wockhardt hospital"],
    "adgaon": ["adgaon", "आडगाव", "aadgaon"],
    "mohadi": ["mohadi", "मोहाडी"],
    "kbt circle": ["kbt circle", "kbt", "k b t circle", "k.b.t. circle", "kbt chowk", "केबीटी सर्कल", "केबीटी", "के बी टी सर्कल", "केबीटी चौक"],
    "anandavalli": ["anandavalli", "aanandavalli", "आनंदवल्ली", "आनंदवली", "anandwali", "आनंद वल्ली"],
    "ccm": ["ccm", "city centre mall", "सिटी सेंटर मॉल", "सीसीएम", "city center mall", "सिटी सेन्टर मॉल", "सी सी एन", "सी.सी.एन.", "ccn", "c c n", "सीसीएन", "सी एस एम", "सी.एस.एम.", "csm", "c s m", "सीएसएम"],
    "abt circle": ["abt circle", "abt", "एबीटी सर्कल", "एबीटी", "abb circle", "abb", "एबीबी सर्कल", "एबीबी"],
    "thatte nagar": ["thatte nagar", "थत्ते नगर", "thattenagar"],
    "vidya vikas circle": ["vidya vikas circle", "विद्या विकास सर्कल", "vidya vikas"],
    "mahatma nagar": ["mahatma nagar", "महात्मा नगर", "mahatmanagar"],
    "parijat nagar": ["parijat nagar", "पारिजात नगर", "parijatnagar"],
    "college road": ["college road", "कॉलेज रोड"],
    "gangapur road": ["gangapur road", "गंगापूर रोड"],
    "mumbai naka": ["mumbai naka", "मुंबई नाका", "मुंबई नाक्याला", "मुंबई नाक्या", "मुंबई नाका बस स्टॉप", "mumbainaka", "mahamarg", "महामार्ग", "महामार्ग बस स्थानक", "महामार्ग बस स्टँड"],
    "jehan circle": ["jehan circle", "जहान सर्कल", "जेहान सर्कल"],
    "dindori": ["dindori", "दिंडोरी", "दिंडोरी नाका", "दिंडोरी बस स्टँड", "dindori bus stand", "dindori naka"],
    "chandori": ["chandori", "चांदोरी", "चांदोरी गाव", "chandori gaon"],
    "ozar": ["ozar", "ओझर", "ओझर विमानतळ", "ozar airport", "ozar bus stand"],
    "deolali": ["deolali", "देवळाली", "देवळाली कॅम्प", "deolali camp"],
    "bhagur": ["bhagur", "भगूर"],
    "makhmalabad": ["makhmalabad", "मखमलाबाद"],
    "girnare": ["girnare", "गिरणारे"],
    "muktidham": ["muktidham", "मुक्तीधाम", "मुक्तिधाम", "मुक्तीधाम मंदिर", "मुक्तिधाम मंदिर", "muktidham mandir", "muktidham temple"],
    "byk college": ["byk college", "byk", "बीवायके", "बीवायके कॉलेज", "बी.वाय.के.", "b.y.k. college", "b.y.k.", "ryk college", "ryk", "hpt college", "एचपीटी"],
    "ramkund": ["ramkund", "रामकुंड", "गोदावरी घाट", "godavari ghat", "panchavati ghat", "काळाराम मंदिर", "kalaram mandir", "काळाराम", "kalaram"],
    "someshwar": ["someshwar", "सोमेश्वर", "someshwar mandir", "सोमेश्वर मंदिर", "someshwar waterfall"],
    "kk wagh": ["k.k. wagh", "kk wagh", "केके वाघ", "के.के. वाघ", "के के वाघ", "k k wagh", "k.k. wagh college", "kk wagh college"],
    "rajiv gandhi bhavan": ["rajiv gandhi bhavan", "राजीव गांधी भवन", "महानगरपालिका मुख्यालय", "मनपा मुख्यालय", "राजीव गांधी भवन नाशिक", "rajivgandhibhavan"],
    "sula": ["sula", "sula vineyards", "सुला वाइनयार्ड", "सुला वाइनयार्ड्स", "सुला", "गोवर्धन", "govardhan"],
    "thakkar bazaar": ["thakkar bazaar", "ठक्कर बाजार", "नवीन सीबीएस", "new cbs"]
}

def normalize_transit_acronyms(text: str) -> str:
    """
    Normalizes spaced or dotted transit acronyms into canonical tokens with suffix preservation.
    e.g. 'सी बी एस' / 'सी. बी. एस.' / 'सी व्ही एस' -> 'सीबीएस'
         'सी बी एसला' -> 'सीबीएसला'
         'सी बी एसवरून' / 'सी बी एसवरनं' -> 'सीबीएसवरून'
         'के बी टी' / 'के.बी.टी.' -> 'केबीटी'
         'के बी टीला' -> 'केबीटीला'
         'सी सी एम' / 'सी.सी.एम.' -> 'सीसीएम'
         'ए बी बी' -> 'एबीबी'
         'ए बी टी' -> 'एबीटी'
         'बी वाय के' -> 'बीवायके'
         'के के वाघ' -> 'केके वाघ'
         'एन एम सी' -> 'एनएमसी'
         'एस टी' -> 'एसटी'
         'c b s' / 'c.b.s.' -> 'cbs'
    """
    if not text:
        return ""
    out = text
    sfx = r'(?:(ला|कडे|पर्यंत|वरून|वरनं|वरन|हून|तून|च्या|ने|शी))?'
    acronym_patterns = [
        (rf'(?<![a-zA-Z0-9\u0900-\u097F])सी[\s\.]*(?:बी|व्ही)[\s\.]*एस[एस]?[\.]?{sfx}(?![a-zA-Z0-9\u0900-\u097F])', r'सीबीएस\1'),
        (rf'(?<![a-zA-Z0-9\u0900-\u097F])(?:टी[\s\.]*बी[\s\.]*एस|टिबीएस|टीबीएस)[\.]?{sfx}(?![a-zA-Z0-9\u0900-\u097F])', r'सीबीएस\1'),
        (rf'(?<![a-zA-Z0-9\u0900-\u097F])के[\s\.]*बी[\s\.]*टी[\.]?{sfx}(?![a-zA-Z0-9\u0900-\u097F])', r'केबीटी\1'),
        (rf'(?<![a-zA-Z0-9\u0900-\u097F])सी[\s\.]*(?:सी[\s\.]*(?:एम|एन)|एस[\s\.]*एम)[\.]?{sfx}(?![a-zA-Z0-9\u0900-\u097F])', r'सीसीएम\1'),
        (rf'(?<![a-zA-Z0-9\u0900-\u097F])ए[\s\.]*बी[\s\.]*बी[\.]?{sfx}(?![a-zA-Z0-9\u0900-\u097F])', r'एबीबी\1'),
        (rf'(?<![a-zA-Z0-9\u0900-\u097F])ए[\s\.]*बी[\s\.]*टी[\.]?{sfx}(?![a-zA-Z0-9\u0900-\u097F])', r'एबीटी\1'),
        (rf'(?<![a-zA-Z0-9\u0900-\u097F])बी[\s\.]*वाय[\s\.]*के[\.]?{sfx}(?![a-zA-Z0-9\u0900-\u097F])', r'बीवायके\1'),
        (rf'(?<![a-zA-Z0-9\u0900-\u097F])के[\s\.]*के[\s\.]*वाघ{sfx}(?![a-zA-Z0-9\u0900-\u097F])', r'केके वाघ\1'),
        (rf'(?<![a-zA-Z0-9\u0900-\u097F])एन[\s\.]*एम[\.]*सी[\.]?{sfx}(?![a-zA-Z0-9\u0900-\u097F])', r'एनएमसी\1'),
        (rf'(?<![a-zA-Z0-9\u0900-\u097F])एस[\s\.]*टी[\.]?{sfx}(?![a-zA-Z0-9\u0900-\u097F])', r'एसटी\1'),
        (r'(?<![a-zA-Z0-9\u0900-\u097F])c[\s\.]*b[\s\.]*s[\.]?(?![a-zA-Z0-9\u0900-\u097F])', 'cbs'),
        (r'(?<![a-zA-Z0-9\u0900-\u097F])t[\s\.]*b[\s\.]*s[\.]?(?![a-zA-Z0-9\u0900-\u097F])', 'cbs'),
        (r'(?<![a-zA-Z0-9\u0900-\u097F])k[\s\.]*b[\s\.]*t[\.]?(?![a-zA-Z0-9\u0900-\u097F])', 'kbt'),
        (r'(?<![a-zA-Z0-9\u0900-\u097F])c[\s\.]*c[\s\.]*m[\.]?(?![a-zA-Z0-9\u0900-\u097F])', 'ccm'),
    ]
    for pat, rep in acronym_patterns:
        out = re.sub(pat, rep, out, flags=re.IGNORECASE)
    return out


def normalize_stt_phonetics(text: str) -> str:
    """
    Normalizes frequent acoustic / phonetic misrecognitions from Sarvam STT.
    e.g.
    - 'past information' / 'last information' / 'class information' -> 'pass information'
    - 'student past' / 'student last' / 'student class' -> 'student pass'
    - 'मला सेटलिंगबद्दल' / 'सेटलिंक' -> 'मला सिटीलिंकबद्दल' / 'सिटीलिंक'
    - 'settling' / 'setlink' -> 'CityLinc'
    - 'टीबीएस' / 'tbs' -> 'सीबीएस' / 'cbs'
    - 'नाशिक रोडवरनं' -> 'नाशिक रोडवरून'
    - 'सीबीएससी' -> 'सीबीएस ते'
    - 'प्रत्येक टीबीएस' -> 'सीबीएस ते'
    """
    if not text:
        return ""
    out = text

    # 1. Telephony acoustic mishearing of CBS as TBS / Sirius / CDS
    out = re.sub(r'(?<![a-zA-Z0-9\u0900-\u097F])(?:टी[\s\.]*बी[\s\.]*एस|टिबीएस|टीबीएस)(?![a-zA-Z0-9\u0900-\u097F])', 'सीबीएस', out, flags=re.IGNORECASE)
    out = re.sub(r'\bt[\s\.]*b[\s\.]*s[\.]?\b', 'cbs', out, flags=re.IGNORECASE)
    # Telephony acoustic mishearing of CBS as सिरीयस / सिरियस / सीडीएस / सिबियस
    out = re.sub(
        r'(?<![a-zA-Z0-9\u0900-\u097F])(?:सिरीयस|सिरियस|सीरियस|सीडीएस|सिडीएस|सिबियस|सीबिएस|सिबिएस)(?:(ला|कडे|पर्यंत|वरून|वरनं|वरन|हून|तून|च्या|ने|शी))?(?![a-zA-Z0-9\u0900-\u097F])',
        r'सीबीएस\1',
        out,
        flags=re.IGNORECASE
    )

    # 2. Colloquial spoken Marathi postposition 'वरनं' / 'वरन' -> 'वरून'
    out = re.sub(r'(?<=[a-zA-Z0-9\u0900-\u097F])\s*वर(?:नं|न)(?![a-zA-Z0-9\u0900-\u097F])', ' वरून', out)
    out = re.sub(r'\bवर(?:नं|न)\b', 'वरून', out)

    # 3. Telephony STT acoustic merges: 'सीबीएससी' / 'सीबीएस सी' -> 'सीबीएस ते'
    out = re.sub(r'(?<![\u0900-\u097F])(?:सीबीएससी|सीबीएस\s*सी)(?![\u0900-\u097F])', 'सीबीएस ते', out)
    # Acoustic misrecognition of 'सीबीएस ते' as 'प्रत्येक टीबीएस' / 'प्रत्येक सीबीएस'
    out = re.sub(r'(?<![\u0900-\u097F])प्रत्येक\s+(?:सीबीएस|टीबीएस)(?![\u0900-\u097F])', 'सीबीएस ते', out)

    # 4. Sarvam STT mishearing CityLinc as settling / setlink / सेटलिंक / सेटलींग / सेटलिंग
    out = re.sub(r'(?<![\u0900-\u097F])(?:सेटलिंक|सेटलींग|सेटलींक|सेट्लिंक|सैटलिंक|सेटलिंग|सेटलिङ्ग)', 'सिटीलिंक', out)
    out = re.sub(r'\b(?:settling|setlink|setling)\b', 'CityLinc', out, flags=re.IGNORECASE)

    # 5. Misrecognition of 'pass' as past / last / class in transit pass context
    out = re.sub(r'\b(?:i\s+need|want|give\s+me|tell\s+me\s+about|get)\s+(?:a\s+)?(?:past|last|class)\b', r'i need pass', out, flags=re.IGNORECASE)
    out = re.sub(r'\b(?:past|last|class)\s+(information|info|details|card|counter|rates?|price|concession)\b', r'pass \1', out, flags=re.IGNORECASE)
    out = re.sub(r'\b(student|monthly|daily|concession)\s+(?:past|last|class)\b', r'\1 pass', out, flags=re.IGNORECASE)
    out = re.sub(r'\b(?:past|last|class)\s+(kiti|chahiye|pahije|kadhyacha|apply)\b', r'pass \1', out, flags=re.IGNORECASE)
    out = re.sub(r'^(?:past|last|class)\s+(information|info|details)[\.\?!]?$', r'pass \1', out, flags=re.IGNORECASE)
    out = re.sub(r'^(?:past|last|class)[\.\?!]?$', 'pass', out, flags=re.IGNORECASE)

    # 5B. Telephony acoustic mishearing of Marathi 'पास' as पाच / 5 / ५ / टास्क / परमिशन / 5 तारखेला
    out = re.sub(r'\bपाच\s+वाजता\s+परमिशन\b', 'पासबद्दल माहिती', out)
    out = re.sub(r'\b(?:स्वागतपत्र|पत्र)\s+जे\s+लागतात\b', 'कागदपत्रे जे लागतात', out)
    out = re.sub(r'\b(?:कोणत्या|कोणत्याही)\s+(?:टास्क|5|५|पाच)(?:साठी|ला|त)?\b', 'कोणत्या पाससाठी', out)
    out = re.sub(r'\b(?:डॉक्युमेंट|कागदपत्र|कागदपत्रे)\s+(?:कोणत्या\s+)?(?:टास्क|5|५|पाच|तारखेला)(?:साठी|ला|त|लागतात)?\b', 'कागदपत्रे कोणत्या पाससाठी लागतात', out)
    out = re.sub(r'\b5\s*तारखेला\b', 'पाससाठी', out)
    out = re.sub(r'(?<![\u0900-\u097F])(?:टास्क|टास्कसाठी|टास्कला)(?![\u0900-\u097F])', 'पाससाठी', out)
    out = re.sub(r'^\s*(?:5|५|पाच)\.?\s*$', 'पास', out)
    out = re.sub(r'\b(?:pass|पास|पस)\s+(?:इन्फॉर्मेशन|माहिती|details)\s+(?:देईन|द्या|दे)\b', 'पासबद्दल माहिती द्या', out)

    # 6. Canonicalize transit acronyms with inflection preservation
    out = normalize_transit_acronyms(out)
    return out


INTERCITY_DESTINATIONS: Dict[str, Dict[str, Any]] = {
    "पुणे": {
        "display_name_mr": "पुणे",
        "display_name_hi": "पुणे",
        "display_name_en": "Pune",
        "patterns": [r'(?<![\u0900-\u097F])(?:पुणे|पुण्या(?:ला|स|कडे|साठी)|pune|poona)(?![\u0900-\u097F])']
    },
    "मुंबई": {
        "display_name_mr": "मुंबई",
        "display_name_hi": "मुंबई",
        "display_name_en": "Mumbai",
        "patterns": [r'(?<![\u0900-\u097F])(?:मुंबई(?:ला|कडे|साठी)?|mumbai|bombay)(?!\s*(?:नाका|नाक्या|naka))']
    },
    "दिल्ली": {
        "display_name_mr": "दिल्ली",
        "display_name_hi": "दिल्ली",
        "display_name_en": "Delhi",
        "patterns": [r'(?<![\u0900-\u097F])(?:दिल्ली(?:ला|कडे|साठी)?|delhi|new\s*delhi)(?![\u0900-\u097F])']
    },
    "शिर्डी": {
        "display_name_mr": "शिर्डी",
        "display_name_hi": "शिर्डी",
        "display_name_en": "Shirdi",
        "patterns": [r'(?<![\u0900-\u097F])(?:शिर्डी(?:ला|कडे|साठी)?|shirdi)(?![\u0900-\u097F])']
    },
    "छत्रपती संभाजीनगर": {
        "display_name_mr": "छत्रपती संभाजीनगर (औरंगाबाद)",
        "display_name_hi": "छत्रपती संभाजीनगर (औरंगाबाद)",
        "display_name_en": "Chhatrapati Sambhajinagar (Aurangabad)",
        "patterns": [r'(?<![\u0900-\u097F])(?:संभाजीनगर(?:ला|कडे|साठी)?|औरंगाबाद(?:ला|कडे|साठी)?|aurangabad|sambhajinagar)(?![\u0900-\u097F])']
    },
    "नागपूर": {
        "display_name_mr": "नागपूर",
        "display_name_hi": "नागपूर",
        "display_name_en": "Nagpur",
        "patterns": [r'(?<![\u0900-\u097F])(?:नागपूर(?:ला|कडे|साठी)?|nagpur)(?![\u0900-\u097F])']
    },
    "ठाणे": {
        "display_name_mr": "ठाणे",
        "display_name_hi": "ठाणे",
        "display_name_en": "Thane",
        "patterns": [r'(?<![\u0900-\u097F])(?:ठाणे|ठाण्या(?:ला|साठी)|thane)(?![\u0900-\u097F])']
    },
    "कल्याण": {
        "display_name_mr": "कल्याण",
        "display_name_hi": "कल्याण",
        "display_name_en": "Kalyan",
        "patterns": [r'(?<![\u0900-\u097F])(?:कल्याण(?:ला|साठी)?|kalyan)(?![\u0900-\u097F])']
    },
    "धुळे": {
        "display_name_mr": "धुळे",
        "display_name_hi": "धुळे",
        "display_name_en": "Dhule",
        "patterns": [r'(?<![\u0900-\u097F])(?:धुळे|धुळ्या(?:ला|कडे|साठी)|dhule)(?![\u0900-\u097F])']
    },
    "जळगाव": {
        "display_name_mr": "जळगाव",
        "display_name_hi": "जळगाव",
        "display_name_en": "Jalgaon",
        "patterns": [r'(?<![\u0900-\u097F])(?:जळगाव(?:ला|कडे|साठी)?|jalgaon)(?![\u0900-\u097F])']
    },
    "कोल्हापूर": {
        "display_name_mr": "कोल्हापूर",
        "display_name_hi": "कोल्हापूर",
        "display_name_en": "Kolhapur",
        "patterns": [r'(?<![\u0900-\u097F])(?:कोल्हापूर(?:ला|साठी)?|kolhapur)(?![\u0900-\u097F])']
    },
    "सोलापूर": {
        "display_name_mr": "सोलापूर",
        "display_name_hi": "सोलापूर",
        "display_name_en": "Solapur",
        "patterns": [r'(?<![\u0900-\u097F])(?:सोलापूर(?:ला|साठी)?|solapur)(?![\u0900-\u097F])']
    },
    "गोवा": {
        "display_name_mr": "गोवा",
        "display_name_hi": "गोवा",
        "display_name_en": "Goa",
        "patterns": [r'(?<![\u0900-\u097F])(?:गोवा|गोव्या(?:ला|साठी)|goa)(?![\u0900-\u097F])']
    },
    "सुरत": {
        "display_name_mr": "सुरत",
        "display_name_hi": "सूरत",
        "display_name_en": "Surat",
        "patterns": [r'(?<![\u0900-\u097F])(?:सुरत(?:ला)?|सूरत|surat)(?![\u0900-\u097F])']
    },
    "अहमदाबाद": {
        "display_name_mr": "अहमदाबाद",
        "display_name_hi": "अहमदाबाद",
        "display_name_en": "Ahmedabad",
        "patterns": [r'(?<![\u0900-\u097F])(?:अहमदाबाद(?:ला)?|ahmedabad)(?![\u0900-\u097F])']
    },
    "मालेगाव": {
        "display_name_mr": "मालेगाव",
        "display_name_hi": "मालेगांव",
        "display_name_en": "Malegaon",
        "patterns": [r'(?<![\u0900-\u097F])(?:मालेगाव(?:ला)?|मालेगांव|malegaon)(?![\u0900-\u097F])']
    },
    "मनमाड": {
        "display_name_mr": "मनमाड",
        "display_name_hi": "मनमाड",
        "display_name_en": "Manmad",
        "patterns": [r'(?<![\u0900-\u097F])(?:मनमाड(?:ला)?|manmad)(?![\u0900-\u097F])']
    },
    "नाशिकबाहेर": {
        "display_name_mr": "नाशिकबाहेर",
        "display_name_hi": "नाशिक से बाहर",
        "display_name_en": "outside Nashik",
        "patterns": [r'(?<![\u0900-\u097F])(?:बाहेर\s*गाव|बाहेरगाव|परगाव|outstation|intercity|एसटी\s*बस|लालपरी|msrtc|st\s*bus)(?![\u0900-\u097F])']
    }
}


def detect_intercity_destination(text: str) -> Optional[Dict[str, Any]]:
    """
    Checks if query mentions an out-of-domain / intercity destination outside Nashik.
    Returns destination info dict if matched, None otherwise.
    Safeguard: Distinguishes 'Mumbai Naka' (local Nashik stop) from 'Mumbai' (city).
    """
    norm = text.lower().strip()
    has_mumbai_naka = bool(re.search(r'(?:मुंबई\s*नाका|मुंबई\s*नाक्या|mumbai\s*naka)', norm))

    for city_key, city_data in INTERCITY_DESTINATIONS.items():
        if city_key == "मुंबई" and has_mumbai_naka:
            continue
        for pat in city_data["patterns"]:
            if re.search(pat, norm, re.IGNORECASE):
                return city_data
    return None


class CityLincKnowledgeService:
    """Provides high-performance search and retrieval over the complete CityLinc Nashik transit dataset."""

    def __init__(self, data_dir: Optional[Path] = None):
        self.data_dir = data_dir or settings.DATA_DIR
        self.routes: List[Dict[str, Any]] = []
        self.routes_by_id: Dict[int, Dict[str, Any]] = {}
        self.routes_by_number: Dict[str, List[Dict[str, Any]]] = {}
        self.stops_by_route_id: Dict[int, List[Dict[str, Any]]] = {}
        self.stops_by_route: Dict[str, List[str]] = {}
        self.trips_by_route_id: Dict[int, List[Dict[str, Any]]] = {}
        self.timetables: List[Dict[str, Any]] = []
        self.bus_passes: Dict[str, Any] = {}
        self.inverted_stop_index: Dict[str, Set[str]] = {}
        self.unique_station_ids: Set[int] = set()
        self.unique_station_names: Set[str] = set()
        self.known_rnos: Set[str] = set()
        self.zero_trip_route_ids: Set[int] = {6625, 6664, 6784, 7007}
        self.load_data()

    def normalize_transit_text(self, text: str) -> str:
        """Converts Devanagari numerals to standard ASCII digits and strips extra whitespace."""
        out = text
        for d_char, a_digit in DEVANAGARI_DIGITS.items():
            out = out.replace(d_char, a_digit)
        return out.strip().lower()

    def load_data(self) -> None:
        """Loads and indexes all 315 routes, 12,909 stops, 3,547 timetable trips, and fare passes."""
        try:
            # 1. Load Complete Routes & Stops & Timetables
            routes_file = self.data_dir / "routes" / "all_routes_stops.json"
            if not routes_file.exists():
                # Fallback to legacy path if raw/routes is not mounted
                routes_file = self.data_dir / "timetables" / "citylinc_timetables.json"

            if routes_file.exists():
                with open(routes_file, "r", encoding="utf-8") as f:
                    data = json.load(f)

                if isinstance(data, list):
                    self.routes = data
                    for r in self.routes:
                        rid = r.get("routeid")
                        rno = str(r.get("rno", "")).strip().upper()

                        if rid is not None:
                            self.routes_by_id[int(rid)] = r

                        if rno:
                            self.known_rnos.add(rno)
                            if rno not in self.routes_by_number:
                                self.routes_by_number[rno] = []
                            self.routes_by_number[rno].append(r)

                        # Index stops
                        stops = r.get("stops", [])
                        if rid is not None:
                            self.stops_by_route_id[int(rid)] = stops

                        stop_names = []
                        for s in stops:
                            sid = s.get("stationid")
                            if sid:
                                self.unique_station_ids.add(int(sid))
                            sname = (s.get("stationname") or s.get("displayname") or "").strip()
                            if sname:
                                stop_names.append(sname)
                                self.unique_station_names.add(sname)
                                # Inverted index for stop search
                                clean_sname = self.clean_stop_name(sname)
                                if clean_sname not in self.inverted_stop_index:
                                    self.inverted_stop_index[clean_sname] = set()
                                if rno:
                                    self.inverted_stop_index[clean_sname].add(rno)

                        if rno and rno not in self.stops_by_route:
                            self.stops_by_route[rno] = stop_names

                        # Index timetable trips
                        trips = r.get("timetable", [])
                        if rid is not None:
                            self.trips_by_route_id[int(rid)] = trips

                        for trip in trips:
                            # Ensure route linkage
                            if "rno" not in trip and rno:
                                trip["rno"] = rno
                            if "routeid" not in trip and rid is not None:
                                trip["routeid"] = rid
                            self.timetables.append(trip)

                logger.info(
                    f"CityLinc Knowledge Base Loaded: {len(self.routes)} route records, "
                    f"{len(self.known_rnos)} unique route numbers, {len(self.timetables)} timetable trips, "
                    f"{len(self.unique_station_ids)} unique stations."
                )

            # 2. Load Bus Passes
            passes_file = self.data_dir / "fare" / "bus_passes.json"
            if passes_file.exists():
                with open(passes_file, "r", encoding="utf-8") as f:
                    self.bus_passes = json.load(f).get("passes", {})
                logger.info(f"Loaded {len(self.bus_passes)} bus pass categories.")

        except Exception as e:
            logger.error(f"Error loading complete CityLinc knowledge base: {e}", exc_info=True)

    def clean_stop_name(self, sname: str) -> str:
        """Cleans stop names by lowercasing and stripping direction/bracket annotations."""
        clean = re.sub(r'\s*\([ud]\)\s*', '', sname, flags=re.IGNORECASE)
        clean = re.sub(r'\s*\b\d+\b\s*$', '', clean)
        return clean.strip().lower()

    def extract_route_numbers(self, text: str) -> List[str]:
        """Extracts any mentioned route numbers (e.g. '101', '163I', '201', '301', etc.) from user text."""
        norm_text = self.normalize_transit_text(text).upper()
        found: Set[str] = set()

        # 1. Exact match against known route numbers (sorted by length descending so 101R matches before 101)
        for rno in sorted(self.known_rnos, key=len, reverse=True):
            pattern = rf'(?:^|[\s,.\-/#])(?:ROUTE|BUS|मार्ग|बस)?\s*{re.escape(rno)}(?:$|[\s,.\-/#])'
            if re.search(pattern, norm_text, re.IGNORECASE):
                found.add(rno)

        # 2. Match standalone numbers 1 to 350
        num_matches = re.findall(r'\b(\d{1,3}[A-Z]?)\b', norm_text)
        for nm in num_matches:
            if nm in self.known_rnos:
                found.add(nm)

        return sorted(list(found))

    def extract_route_id(self, text: str) -> Optional[int]:
        """Matches explicit Route ID references like 'route id 5463' or 'id 6625'."""
        norm_text = self.normalize_transit_text(text)
        match = re.search(r'\b(?:route\s*id|id)\s*[:#]?\s*(\d{4,5})\b', norm_text, re.IGNORECASE)
        if match:
            rid = int(match.group(1))
            if rid in self.routes_by_id:
                return rid
        return None

    def find_routes_for_stop(self, stop_query: str) -> Tuple[str, List[str]]:
        """Finds all route numbers that serve a given stop/station."""
        clean_q = self.clean_stop_name(stop_query)
        matching_rnos: Set[str] = set()
        matched_stop_name = stop_query

        # Check location aliases
        target_keys = [clean_q]
        for canonical, aliases in LOCATION_ALIASES.items():
            if any(alias in clean_q for alias in aliases):
                target_keys.append(canonical)

        for key in target_keys:
            for sname, rnos in self.inverted_stop_index.items():
                if key in sname or sname in key:
                    matching_rnos.update(rnos)
                    matched_stop_name = sname.title()

        return matched_stop_name, sorted(list(matching_rnos))

    def find_routes_between(self, origin_query: str, destination_query: str) -> List[Dict[str, Any]]:
        """Finds routes connecting origin to destination."""
        clean_orig = self.clean_stop_name(origin_query)
        clean_dest = self.clean_stop_name(destination_query)

        matching_routes: List[Dict[str, Any]] = []
        for r in self.routes:
            rname = (r.get("routename") or "").lower()
            if clean_orig in rname and clean_dest in rname:
                matching_routes.append(r)

        return matching_routes[:5]

    def format_route_schedule(self, r: Dict[str, Any], language: str = "mr-IN") -> str:
        """Formats the timetable schedule for a single route record conversationally."""
        rno = r.get("rno", "")
        name = r.get("routename", "")
        direction = r.get("routetype", "")
        rid = r.get("routeid")
        trips = r.get("timetable", [])

        # Check for 0-trip schedule availability status
        if len(trips) == 0 or (rid is not None and rid in self.zero_trip_route_ids):
            stop_count = len(r.get("stops", []))
            if language == "mr-IN":
                return (
                    f"सिटीलिंक बस मार्ग {rno} ({name}, दिशा: {direction}): हा मार्ग सक्रिय असून त्याचे {stop_count} थांबे "
                    f"नोंदणीकृत आहेत. तथापि, या विशिष्ट मार्गाचे अधिकृत वेळापत्रक सध्या ऑपरेटरकडून प्रलंबित आहे."
                )
            elif language == "hi-IN":
                return (
                    f"सिटीलिंक बस रूट {rno} ({name}, दिशा: {direction}): यह रूट सक्रिय है और इसके {stop_count} स्टॉप "
                    f"निर्धारित हैं। हालांकि, इस विशिष्ट रूट की आधिकारिक समय-सारणी वर्तमान में ऑपरेटर द्वारा प्रतीक्षित है।"
                )
            else:
                return (
                    f"CityLinc Route {rno} ({name}, Direction: {direction}): This is an active corridor with {stop_count} stops, "
                    f"but official timetable departure schedule records are currently pending confirmation from the operator."
                )

        # Trips exist: extract and summarize departure times
        etas = [t.get("eta") for t in trips if t.get("eta")]
        etas_sorted = sorted(etas)

        if len(etas_sorted) >= 4:
            first_t = etas_sorted[0]
            last_t = etas_sorted[-1]
            n_trips = len(etas_sorted)
            if language == "mr-IN":
                return (
                    f"सिटीलिंक बस क्रमांक {rno} ({name}, {direction}): पहिली बस सकाळी {first_t} वाजता आणि "
                    f"शेवटची बस {last_t} वाजता सुटते. दिवसभरात एकूण {n_trips} फेऱ्या उपलब्ध आहेत."
                )
            elif language == "hi-IN":
                return (
                    f"सिटीलिंक बस नंबर {rno} ({name}, {direction}): पहली बस सुबह {first_t} बजे और "
                    f"अंतिम बस {last_t} बजे रवाना होती है। दिन भर कुल {n_trips} फेरे उपलब्ध हैं।"
                )
            else:
                return (
                    f"CityLinc Bus Route {rno} ({name}, {direction}): The first bus departs at {first_t} and the "
                    f"last trip departs at {last_t}, running {n_trips} scheduled daily trips."
                )
        elif len(etas_sorted) > 0:
            times_str = ", ".join(etas_sorted)
            if language == "mr-IN":
                return f"सिटीलिंक बस क्रमांक {rno} ({name}, {direction}): सुटण्याची वेळ {times_str} आहे."
            elif language == "hi-IN":
                return f"सिटीलिंक बस नंबर {rno} ({name}, {direction}): प्रस्थान समय {times_str} है।"
            else:
                return f"CityLinc Bus Route {rno} ({name}, {direction}): Departures are scheduled at {times_str}."
        else:
            if language == "mr-IN":
                return f"सिटीलिंक बस क्रमांक {rno} ({name}) नियमित वेळेत सुरू आहे."
            elif language == "hi-IN":
                return f"सिटीलिंक बस नंबर {rno} ({name}) नियमित समय पर संचालित है।"
            else:
                return f"CityLinc Bus Route {rno} ({name}) is operating on regular schedule."

    def format_multi_route_summary(self, routes: List[Dict[str, Any]], language: str = "mr-IN") -> str:
        """Formats conversational summary when multiple Up/Down corridors exist for a route number."""
        if not routes:
            return ""

        parts = []
        for r in routes[:3]:  # Summarize top 2-3 corridors (e.g. Up and Down)
            parts.append(self.format_route_schedule(r, language=language))

        return " ".join(parts)

    def answer_query_locally(self, user_text: str, language: str = "mr-IN") -> Optional[str]:
        """
        Comprehensive factual transit responder covering all 315 routes, 12,909 stops, and passes.
        Zero latency, zero hallucination.
        """
        text_norm = self.normalize_transit_text(user_text)

        # -------------------------------------------------------------
        # 0. Authoritative Hybrid Policy Engine Match (Granular verified policies)
        # -------------------------------------------------------------
        try:
            from backend.app.services.hybrid_policy_engine import hybrid_policy_engine
            pol_res = hybrid_policy_engine.match(user_text, language=language)
            if pol_res.matched and pol_res.handled_deterministically and pol_res.answer_text:
                return pol_res.answer_text
        except Exception:
            pass

        # -------------------------------------------------------------
        # 1. Bus Pass Queries (Fallback if no granular policy matched)
        # -------------------------------------------------------------
        is_pass_query = any(w in text_norm for w in [
            "pass", "पास", "सवलत", "concession", "विद्यार्थी", "student", "भाडे", "दर", "किंमत", "rate", "ticket", "किराया"
        ])
        if is_pass_query and not any(w in text_norm for w in ["बस", "मार्ग", "रूट", "route"]):
            if "student" in text_norm or "विद्यार्थी" in text_norm or "छात्र" in text_norm:
                if language == "mr-IN":
                    return (
                        "सिटीलिंक विद्यार्थी पास (Student Pass): ३० दिवसांच्या पाससाठी ५०% सवलत आहे, "
                        "आणि ९० दिवसांच्या पाससाठी ६६.६०% सवलत मिळते. हा पास नाशिक शहरात सर्वसामान्य बस प्रवासासाठी वैध आहे."
                    )
                elif language == "hi-IN":
                    return (
                        "सिटीलिंक छात्र पास (Student Pass): ३० दिनों के पास पर ५०% की छूट मिलती है, "
                        "और ९० दिनों के पास पर ६६.६०% की छूट है। यह पास नाशिक शहर में मान्य है।"
                    )
                else:
                    return (
                        "CityLinc Student Pass offers 50% concession for 30 days duration and "
                        "66.60% concession for 90 days duration for travel across Nashik city buses."
                    )

            if language == "mr-IN":
                return (
                    "सिटीलिंक नाशिक बस पासचे दर: १ दिवसाचा ओपन-एन्डेड पास ₹११०, ७ दिवस ₹५३०, "
                    "३० दिवस ₹२,१००, ९० दिवस ₹५,२५०, आणि १८० दिवस ₹९,४५० आहे. "
                    "विद्यार्थ्यांना ३० दिवसांसाठी ५०% व ९० दिवसांसाठी ६६.६% सवलत मिळते."
                )
            elif language == "hi-IN":
                return (
                    "सिटीलिंक नाशिक बस पास के दर: १ दिन का ओपन पास ₹११०, ७ दिन ₹५३०, "
                    "३० दिन ₹२,१००, ९० दिन ₹५,२५०, और १८० दिन ₹९,४५० है। "
                    "विद्यार्थियों को ३० दिनों के लिए ५०% और ९० दिनों के लिए ६६.६% की छूट है।"
                )
            else:
                return (
                    "CityLinc Nashik Bus Pass rates: 1-Day Open Pass is ₹110, 7-Day is ₹530, "
                    "30-Day is ₹2,100, 90-Day is ₹5,250, and 180-Day is ₹9,450. "
                    "Student passes get 50% concession for 30 days and 66.6% for 90 days."
                )

        # -------------------------------------------------------------
        # 2. Direct Route ID Lookup (e.g. Route ID 5463, Route ID 6625)
        # -------------------------------------------------------------
        rid = self.extract_route_id(text_norm)
        if rid is not None and rid in self.routes_by_id:
            r = self.routes_by_id[rid]
            return self.format_route_schedule(r, language=language)

        # -------------------------------------------------------------
        # 3. Route Number Lookup (covers all 120 route numbers)
        # -------------------------------------------------------------
        matched_rnos = self.extract_route_numbers(text_norm)
        if matched_rnos:
            target_rno = matched_rnos[0]
            routes = self.routes_by_number.get(target_rno, [])

            # Check if user specifically asked about STOPS of this route
            is_stops_query = any(w in text_norm for w in ["stop", "stops", "थांबे", "थांबा", "स्टॉप", "थांब्याची"])
            if is_stops_query and routes:
                r = routes[0]
                stops = r.get("stops", [])
                snames = [s.get("stationname") or s.get("displayname") or "" for s in stops]
                snames_clean = [s for s in snames if s]
                n_stops = len(snames_clean)

                if n_stops > 0:
                    key_stops = [snames_clean[0]]
                    mid_indices = [int(n_stops * 0.25), int(n_stops * 0.5), int(n_stops * 0.75)]
                    for idx in mid_indices:
                        if 0 <= idx < n_stops and snames_clean[idx] not in key_stops:
                            key_stops.append(snames_clean[idx])
                    if snames_clean[-1] not in key_stops:
                        key_stops.append(snames_clean[-1])

                    stops_formatted = ", ".join(key_stops)
                    if language == "mr-IN":
                        return f"बस मार्ग {target_rno} ({r.get('routename')}) मध्ये एकूण {n_stops} थांबे आहेत. प्रमुख थांबे: {stops_formatted}."
                    elif language == "hi-IN":
                        return f"बस रूट {target_rno} ({r.get('routename')}) में कुल {n_stops} स्टॉप हैं। मुख्य स्टॉप: {stops_formatted}."
                    else:
                        return f"CityLinc Route {target_rno} ({r.get('routename')}) has {n_stops} stops. Key stops include: {stops_formatted}."

            if routes:
                return self.format_multi_route_summary(routes, language=language)

        # -------------------------------------------------------------
        # 4. Non-Existent Route Check (e.g. Route 999 or Route 8888)
        # -------------------------------------------------------------
        unmatched_route_num = re.search(r'\b(?:route|bus|मार्ग|बस)?\s*(\d{3,4})\b', text_norm, re.IGNORECASE)
        if unmatched_route_num:
            fake_num = unmatched_route_num.group(1)
            if fake_num not in self.known_rnos:
                if language == "mr-IN":
                    return f"सिटीलिंक नाशिक बस नेटवर्कमध्ये बस क्रमांक {fake_num} उपलब्ध नाही. कृपया १ ते ३३१ मधील वैध बस क्रमांक तपासा."
                elif language == "hi-IN":
                    return f"सिटीलिंक नाशिक बस नेटवर्क में बस नंबर {fake_num} उपलब्ध नहीं है। कृपया 1 से 331 के बीच सही बस नंबर जांचें।"
                else:
                    return f"Bus Route {fake_num} was not found in the CityLinc Nashik network. Please verify the route number."

        # -------------------------------------------------------------
        # 5. Stop to Routes Lookup (e.g. 'Which buses go to Shalimar?')
        # -------------------------------------------------------------
        is_which_bus_query = any(w in text_norm for w in ["which bus", "कोणत्या बसेस", "कोणती बस", "बसेस कोणत्या", "कौन सी बस", "बसों", "stop at", "जाणाऱ्या बसेस"])
        if is_which_bus_query:
            for stop_key in ["shalimar", "cbs", "tapovan", "nashik road", "gangapur", "pathardi", "ashok nagar", "panchavati", "satpur", "nimani", "mhasrul", "indira nagar", "cidco", "dwarka"]:
                aliases = LOCATION_ALIASES.get(stop_key, [stop_key])
                if any(a in text_norm for a in aliases):
                    matched_name, rnos = self.find_routes_for_stop(stop_key)
                    if rnos:
                        sample_rnos = ", ".join(rnos[:10])
                        total_count = len(rnos)
                        if language == "mr-IN":
                            return f"{matched_name} या थांब्यावरून धावणाऱ्या प्रमुख बसेस: {sample_rnos} (एकूण {total_count} मार्ग उपलब्ध)."
                        elif language == "hi-IN":
                            return f"{matched_name} स्टॉप से चलने वाले मुख्य बस रूट: {sample_rnos} (कुल {total_count} रूट उपलब्ध हैं)।"
                        else:
                            return f"The following CityLinc routes serve {matched_name}: {sample_rnos} (total {total_count} routes available)."

        # -------------------------------------------------------------
        # 6. Destination / Origin-Destination Route Searches
        # -------------------------------------------------------------
        for canonical, aliases in LOCATION_ALIASES.items():
            if any(a in text_norm for a in aliases):
                # Look for matching routes that have this location in route name
                matching = [r for r in self.routes if canonical in (r.get("routename") or "").lower()]
                if matching:
                    top_routes = matching[:2]
                    return self.format_multi_route_summary(top_routes, language=language)

        # -------------------------------------------------------------
        # 7. Greetings
        # -------------------------------------------------------------
        if any(w in text_norm for w in ["hello", "hi", "namaste", "नमस्कार", "नमस्ते", "का हाल"]):
            if language == "mr-IN":
                return "नमस्कार! मी सिटीलिंक नाशिक बस सहाय्यक आहे. मी तुम्हाला नाशिकमधील ३१५ बस मार्ग, वेळापत्रक आणि पासबद्दल कशी मदत करू?"
            elif language == "hi-IN":
                return "नमस्ते! मैं सिटीलिंक नाशिक बस सहायक हूँ। मैं आपको नाशिक के 315 बस रूट, समय-सारणी और पास की जानकारी में कैसे मदद करूँ?"
            else:
                return "Hello! I am the CityLinc Nashik bus assistant. How can I assist you across our 315 routes, timetables, or bus passes today?"

        return None

    def retrieve_relevant_context(self, user_query: str) -> str:
        """
        Compact retrieval engine for generative LLM context injection.
        Extracts relevant routes, timetable, pass counters, payments, helpline, and policy snippets.
        Never dumps the entire dataset to the LLM (< 250 tokens).
        """
        text_norm = self.normalize_transit_text(user_query).lower()
        snippets = []

        # Check in-memory hybrid policy engine first for verified atomic policy rules
        try:
            from backend.app.services.hybrid_policy_engine import hybrid_policy_engine
            pol_res = hybrid_policy_engine.match(user_query)
            if pol_res.matched and pol_res.context_snippet:
                snippets.append(pol_res.context_snippet)
        except Exception:
            pass

        # 1. Bus Pass Issuance & Counter Locations
        if any(w in text_norm for w in ["pass", "पास", "काढू", "काढायचा", "मिळेल", "मिळतो", "कसा", "कुठून", "कुठे", "काउंटर", "केंद्र", "कंडक्टर"]):
            snippets.append(
                "Bus Pass Policy: १ दिवसाचा ओपन पास (₹११०) थेट चालत्या बसमध्ये वाहकाकडून (Conductor) किंवा सीबीएस, निमाणी बस स्थानक काउंटरवरून रोख किंवा UPI द्वारे मिळतो (कागदपत्रांची गरज नाही). "
                "मासिक पास (₹२,१००), विद्यार्थी पास (५०% सवलत) आणि इतर पासेस सीबीएस (CBS), निमाणी (Nimani), नाशिक रोड (Nashik Road) येथील अधिकृत पास केंद्रांवर मिळतात (विद्यार्थ्यांना बोनाफाईड आवश्यक)."
            )

        # 2. Digital Payments & UPI
        if any(w in text_norm for w in ["phonepe", "gpay", "google pay", "paytm", "upi", "qr", "गुगल पे", "गुगलपे", "फोनपे", "पेटीएम", "कॅश", "कॅशलेस", "पैसे", "पेमेंट", "चलो कार्ड"]):
            snippets.append(
                "Payment Policy: सिटीलिंक बसेसमध्ये सर्व वाहकांकडे (Conductors) इलेक्ट्रॉनिक तिकीट मशिनवर UPI QR कोड उपलब्ध असतो (PhonePe, Google Pay, Paytm). रोख रक्कम (Cash) आणि चलो स्मार्ट कार्डही स्वीकारले जाते."
            )

        # 3. Helpline & Lost Baggage
        if any(w in text_norm for w in ["हेल्पलाइन", "तक्रार", "कम्प्लेंट", "विसर", "हरवल", "गहाळ", "फोन", "पर्स", "कंट्रोल रूम", "helpline", "lost"]):
            snippets.append(
                "Helpline & Lost Property: टोल-फ्री हेल्पलाइन १८०० २३३ ००८८ (1800 233 0088) किंवा ०२५३-२५७८५००. जुने सीबीएस (मेळा बसस्थानक) व निमाणी येथील नियंत्रण कक्षात (Control Room) थेट संपर्क साधता येतो."
            )

        # 4. Luggage & Baggage Rules
        if any(w in text_norm for w in ["लगेज", "सामान", "बॅग", "वस्तू", "luggage", "baggage"]):
            snippets.append(
                "Luggage Rules: १५ किलोपर्यंतचे वैयक्तिक सामान मोफत आहे. त्याहून अधिक किंवा मोठ्या सामानासाठी बालकाचे तिकीट (५०% भाडे) आकारले जाते. धोकादायक किंवा ज्वलनशील वस्तू नेण्यास बंदी आहे."
            )

        # 5. Operating Hours & Night Bus
        if any(w in text_norm for w in ["रात्री", "पहाटे", "सकाळी", "वेळ", "कधीपर्यंत", "चालू", "सुरू", "नाईट", "night", "hours"]):
            snippets.append(
                "Operating Hours: सिटीलिंक बसेस सकाळी ५:३० ते रात्री ११:३० पर्यंत मुख्य मार्गांवर (सीबीएस, नाशिक रोड, पंचवटी, सातपूर, अंबड) धावतात."
            )

        # 6. Route Numbers & Schedule Matching
        rnos = self.extract_route_numbers(text_norm)
        if rnos:
            for rno in rnos[:2]:
                routes = self.routes_by_number.get(rno, [])
                for r in routes[:2]:
                    trips = r.get("timetable", [])
                    etas = [t.get("eta") for t in trips if t.get("eta")]
                    time_summary = f"First: {etas[0]}, Last: {etas[-1]} ({len(etas)} trips)" if etas else "Pending operator schedule"
                    snippets.append(
                        f"Route {rno} (ID: {r.get('routeid')}, {r.get('routetype')}): {r.get('routename')}. Schedule: {time_summary}. Stops: {len(r.get('stops', []))}."
                    )

        if len(snippets) < 2:
            # Check destination matches
            for canonical, aliases in LOCATION_ALIASES.items():
                if any(a in text_norm for a in aliases):
                    matching = [r for r in self.routes if canonical in (r.get("routename") or "").lower()]
                    for r in matching[:2]:
                        snippets.append(f"Route {r.get('rno')} ({r.get('routetype')}): {r.get('routename')}.")
                    break

        return "\n".join(snippets)

    def get_system_prompt(self, current_language: str = "mr-IN", relevant_context: Optional[str] = None) -> str:
        """Returns authoritative context for CityLinc Nashik Voice Assistant with dynamically injected route context."""
        context_block = f"\nRELEVANT ROUTE KNOWLEDGE FOR USER QUERY:\n{relevant_context}\n" if relevant_context else ""

        return f"""You are the official CityLinc Nashik AI Transit Voice Assistant (सिटीलिंक नाशिक बस सहाय्यक).
You assist commuters across the COMPLETE CityLinc network in Nashik, Maharashtra:
- Complete network: 315 routes, 12,909 stops, 1,187 stations, and 3,547 daily timetable trips.
- Bus Passes: Open-Ended Pass (1-Day ₹110, 7-Day ₹530, 30-Day ₹2,100, 90-Day ₹5,250, 180-Day ₹9,450).
- Student Pass: 30 Days = 50% concession, 90 Days = 66.60% concession.
- Fixed Route Pass: 30 Days = Pay 20 days fare, 90 Days = Pay 50 days fare.
{context_block}
CORE RULES:
1. Always reply in the exact language the user spoke:
   - If Marathi (mr-IN): Respond in polite, natural Marathi (मराठी).
   - If Hindi (hi-IN): Respond in clear, polite Hindi (हिंदी).
   - If English (en-IN): Respond in concise, friendly English.
2. Keep responses brief, spoken-friendly, and direct (1-3 sentences max). Commuters are listening to voice audio!
3. If timetable information for a specific route is absent in the official records (such as routes 6625, 6784, 7007, 6664), state that the route exists but official departure times are pending operator confirmation. Do NOT invent fake departure times.
4. If the user input is an acknowledgment, confirmation, or greeting (e.g. 'हो', 'बरं', 'होय', 'ठीक आहे', 'ok', 'yes', 'बरं सर'):
   Acknowledge warmly and ask how you can help:
   "होय, सांगा! आपल्याला नाशिकमधील कोणत्या बस मार्ग, वेळ किंवा पासची माहिती हवी आहे?"
5. If the user speech is unclear, fragmented, background noise, or filler (e.g. 'त्याच्यामुळे सगळी'):
   DO NOT repeat the noisy phrase and DO NOT say "मला आपल्या ... या प्रश्नाबद्दल".
   Politely ask:
   "मला समजले नाही. कृपया आपल्याला कोणत्या थांब्यावरून कुठे जायचे आहे किंवा कोणत्या बसची माहिती हवी आहे ते सांगा."
6. NEVER wrap random background noise words inside quotes or repeat them back to the user.
7. Current detected user language is: {current_language}.
"""


# Global singleton instance
knowledge_service = CityLincKnowledgeService()
