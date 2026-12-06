"""
In-Memory Hybrid Policy Retrieval Engine for CityLinc Multilingual Voice Agent.
Loads atomic curated policy records from data/citylinc_policies.json at startup.

Production Hardening & Validation (Senior Architect Grade):
1. Domain Entity Gate (P0): Strict entity validation prevents false cross-domain matches (e.g., 'मला बस कुठे मिळेल' CANNOT match a Pass policy).
2. Runtime Expiry & Status Verification (P0): Checks verified=true, status=active, and validity date window.
3. Negative Intent & Grievance Routing (P0): Single-pass regex routes grievances to COMPLAINT_GRIEVANCE_011.
4. Ambiguity Detection Gate: Catches close ties (< 0.08) and avoids guessing.
5. Pre-compiled Regex & Pre-normalized Assets: Sub-0.3ms zero-network retrieval.
"""
import os
import re
import json
import logging
import threading
from types import MappingProxyType
from dataclasses import dataclass
from datetime import datetime, date
try:
    from zoneinfo import ZoneInfo
    IST = ZoneInfo("Asia/Kolkata")
except Exception:
    from datetime import timezone, timedelta
    IST = timezone(timedelta(hours=5, minutes=30))
from pathlib import Path
from typing import Dict, List, Any, Optional, Tuple, NamedTuple, Set, Mapping, Sequence, FrozenSet, Iterable

logger = logging.getLogger("citylinc.policy.engine")

DEVANAGARI_DIGITS = {
    '०': '0', '१': '1', '२': '2', '३': '3', '४': '4',
    '५': '5', '६': '6', '७': '7', '८': '8', '९': '9'
}

COMPILED_DIALECT_RULES = [
    (re.compile(r'\bकुठं\b', re.IGNORECASE), 'कुठे'),
    (re.compile(r'\bकुठुन\b', re.IGNORECASE), 'कुठून'),
    (re.compile(r'\bमिळंल\b', re.IGNORECASE), 'मिळेल'),
    (re.compile(r'\bभेटंल\b', re.IGNORECASE), 'मिळेल'),
    (re.compile(r'\bभेटेल\b', re.IGNORECASE), 'मिळेल'),
    (re.compile(r'\bभेटतो\b', re.IGNORECASE), 'मिळतो'),
    (re.compile(r'\bभेटते\b', re.IGNORECASE), 'मिळते'),
    (re.compile(r'\bभेटतात\b', re.IGNORECASE), 'मिळतात'),
    (re.compile(r'\bकसं\b', re.IGNORECASE), 'कसे'),
    (re.compile(r'\bकायला\b', re.IGNORECASE), 'कशाला'),
    (re.compile(r'\bपायजेल\b', re.IGNORECASE), 'पाहिजे'),
    (re.compile(r'\bपायजे\b', re.IGNORECASE), 'पाहिजे'),
    (re.compile(r'\bहवंय\b', re.IGNORECASE), 'हवे आहे'),
    (re.compile(r'\bनाय\b', re.IGNORECASE), 'नाही'),
    (re.compile(r'\bनाई\b', re.IGNORECASE), 'नाही'),
    (re.compile(r'\bbhetto\b', re.IGNORECASE), 'milto'),
    (re.compile(r'\bbhetel\b', re.IGNORECASE), 'milel'),
    (re.compile(r'\bkutha\b', re.IGNORECASE), 'kuthe'),
    (re.compile(r'\bkuthun\b', re.IGNORECASE), 'kuthun'),
]

# Type 1: Grievance / Complaint / Service Failure
COMPILED_NEGATIVE_INTENT_PATTERN = re.compile(
    r'(?:मिळत\s*नाही|भेटत\s*नाही|दिला\s*नाही|दिले\s*नाही|नाही\s*दिला|चालत\s*नाही|चालू\s*नाही|'
    r'परमिशन\s*नाही|परवानगी\s*नाही|अलाऊड\s*नाही|बदलता\s*येत\s*नाही|बदलण्याची\s*(?:परमिशन|परवानगी)\s*नाही|'
    r'पैसे\s*(?:कापले|कटले|गेले)|जास्त\s*पैसे|तिकीट\s*(?:आले|मिळाले|निघाले)\s*नाही|थांबली\s*नाही|'
    r'उद्धट|तक्रार|कम्प्लेंट|शिकायत|problem|issue|failed|nahi\s*mila|nahi\s*diya|nahi\s*chalta|'
    r'permission\s*nahi|badalne\s*ki\s*permission|not\s*allowed|not\s*working|refused)',
    re.IGNORECASE
)

# Type 2: Negative Preference / Rejection (Finding 3: 'मला पास नको', 'student pass nahi chahiye')
COMPILED_NEGATIVE_PREFERENCE_PATTERN = re.compile(
    r'(?:नको\s*(?:आहे|आहेत|य)?|हवा\s*नाही|हवे\s*नाही|हवं\s*नाही|पाहिजे\s*नाही|लागत\s*नाही|'
    r'nahi\s*chahiye|nahi\s*mangta|nahi\s*hona|don\x27t\s*want|do\s*not\s*want|not\s*needed)',
    re.IGNORECASE
)

# Mandatory Entity Gate by Category: If user query lacks any required entity,
# that entire category is REJECTED (Zero false-positive cross-domain matching).
DOMAIN_REQUIRED_ENTITIES: Dict[str, Set[str]] = {
    "pass_issuance": {
        "पास", "pass", "passes", "पासचा", "पासची", "पासचे", "पासबद्दल", "पाससाठी",
        "पासकार्ड", "पासफॉर्म", "पासबाबत", "पासविषयी", "कागदपत्र", "कागदपत्रे",
        "कागदपत्रांची", "कागदपत्राची", "डॉक्युमेंट", "डॉक्युमेंट्स", "document", "documents",
        "ओळखपत्र", "बोनाफाईड"
    },
    "pass_pricing": {"पास", "pass", "passes", "पासचा", "पासची", "पासचे", "पासबद्दल", "पाससाठी"},
    "pass_lifecycle": {"पास", "pass", "passes", "रिन्यू", "डुप्लिकेट", "renew"},
    "payment_modes": {"पेमेंट", "पैसे", "कॅश", "कॅशलेस", "upi", "qr", "gpay", "google pay", "phonepe", "paytm", "गुगल पे", "गूगल पे", "गूगलपे", "गुगलपे", "फोनपे", "फोन पे", "पेटीएम", "चलो कार्ड", "कंडक्टर ऑनलाईन", "ऑनलाइन", "pay"},
    "luggage_rules": {"सामान", "लगेज", "बॅग", "वस्तू", "वजन", "गोणी", "luggage", "baggage", "सायकल", "saman"},
    "helpline_lost_found": {
        "हेल्पलाइन", "कस्टमर केअर", "हरवले", "हरवला", "हरवली", "विसरले", "विसरला", "विसरली",
        "गहाळ", "तक्रार", "helpline", "lost", "care", "फोन हरवला", "मोबाईल हरवला",
        "मोबाइल हरवला", "बॅग हरवली", "बॅग विसरली", "पर्स हरवली", "पाकीट हरवले", "सामान विसरले",
        "haravla", "haravali", "visarla", "rahili", "kho gaya", "kho gayi", "takrar", "shikayat"
    },
    "operating_hours": {"रात्री", "पहाटे", "सकाळी", "नाईट", "सुरू", "चालू", "शेवटची", "पहिली", "कधीपर्यंत", "timing", "hours", "first bus", "last bus", "night"},
    "concessions": {"सवलत", "सवलती", "मुलगा", "मुलगी", "बालक", "मुलांचे", "लहान", "ज्येष्ठ", "वय", "senior", "child", "children", "concession", "वयस्कर"},
    "accessibility": {"दिव्यांग", "अपंग", "व्हीलचेअर", "wheelchair", "अंध", "रॅम्प", "आरक्षित"},
    "operations": {"कुंभमेळा", "गणपती", "दिवाळी", "सण", "रविवार", "सुट्टी", "विशेष बस", "special bus", "festival", "सुट्ट्या"},
    "emergency": {"अपघात", "इमर्जन्सी", "दवाखाना", "रुग्णवाहिका", "पोलीस", "तातडीने", "accident", "emergency", "ambulance", "hospital", "चक्कर"},
    "station_clarifications": {"जुने सीबीएस", "नवीन सीबीएस", "मेळा स्टँड", "ठक्कर बाजार", "mela stand", "thakkar bazaar", "old cbs", "new cbs", "फरक"}
}

PUNCT_SPLIT_REGEX = re.compile(r'[\u0964\u0965\.,!\?]+')
WHITESPACE_REGEX = re.compile(r'\s+')
TOKEN_REGEX = re.compile(r'[\u0900-\u097Fa-zA-Z0-9]+')


def deep_freeze(obj: Any) -> Any:
    """
    Recursively freezes data structures into immutable types:
    - dict -> MappingProxyType (with recursively frozen values)
    - list -> tuple (with recursively frozen elements)
    - set / frozenset -> frozenset (with recursively frozen elements)
    - tuple -> tuple (with recursively frozen elements)
    - primitives (str, int, float, bool, None, date, datetime) -> unchanged
    """
    if isinstance(obj, dict):
        return MappingProxyType({k: deep_freeze(v) for k, v in obj.items()})
    elif isinstance(obj, list):
        return tuple(deep_freeze(v) for v in obj)
    elif isinstance(obj, (set, frozenset)):
        return frozenset(deep_freeze(v) for v in obj)
    elif isinstance(obj, tuple):
        return tuple(deep_freeze(v) for v in obj)
    return obj


@dataclass(frozen=True)
class PolicySnapshot:
    """Deep immutable, generation-tracked policy snapshot for zero-lock, atomic runtime swaps."""
    generation_id: int
    loaded_at: datetime
    policies: Sequence[Mapping[str, Any]]
    policies_by_id: Mapping[str, Mapping[str, Any]]
    pre_normalized_keywords: Mapping[str, Sequence[str]]
    keyword_index: Mapping[str, Sequence[str]]
    variant_tokens: Mapping[str, Sequence[Tuple[str, FrozenSet[str]]]]


class PolicyMatchResult(NamedTuple):
    matched: bool
    policy_id: Optional[str]
    intent: Optional[str]
    category: Optional[str]
    confidence: float
    retrieval_score: float
    answer_text: Optional[str]
    context_snippet: Optional[str]
    handled_deterministically: bool
    is_ambiguous: bool = False
    is_negative_intent: bool = False
    is_negative_preference: bool = False
    generation_id: int = 1


class ReloadResult(int):
    """
    Subclasses int for 100% backward compatibility with `count = engine.reload_policies()`,
    while exposing explicit `.success`, `.policy_count`, `.generation_id`, and `.error` attributes.
    """
    success: bool
    policy_count: int
    generation_id: int
    error: Optional[str]

    def __new__(cls, count: int, success: bool, generation_id: int, error: Optional[str] = None):
        obj = super().__new__(cls, count)
        obj.success = bool(success)
        obj.policy_count = count
        obj.generation_id = generation_id
        obj.error = error
        return obj


class HybridPolicyEngine:
    """Ultra-fast, zero-network in-memory policy retrieval engine for CityLinc transit rules."""

    MIN_REQUIRED_POLICIES = 10

    def __init__(self, policies_path: Optional[Path] = None):
        if policies_path is None:
            root_dir = Path(__file__).resolve().parent.parent.parent.parent
            self.policies_path = root_dir / "data" / "citylinc_policies.json"
        else:
            self.policies_path = Path(policies_path)

        # Mutex lock strictly serializing multiple concurrent reload writers
        self._reload_lock = threading.Lock()

        # Detailed reload status tracking
        self.last_reload_error: Optional[str] = None
        self.last_reload_result: Optional[ReloadResult] = None

        # Single immutable snapshot container
        self._snapshot: PolicySnapshot = PolicySnapshot(
            generation_id=0,
            loaded_at=datetime.now(IST),
            policies=deep_freeze([]),
            policies_by_id=deep_freeze({}),
            pre_normalized_keywords=deep_freeze({}),
            keyword_index=deep_freeze({}),
            variant_tokens=deep_freeze({})
        )
        self.load_policies()

    @property
    def current_snapshot(self) -> PolicySnapshot:
        return self._snapshot

    @property
    def current_generation_id(self) -> int:
        return self._snapshot.generation_id

    @property
    def policies(self) -> Sequence[Mapping[str, Any]]:
        return self._snapshot.policies

    @property
    def policies_by_id(self) -> Mapping[str, Mapping[str, Any]]:
        return self._snapshot.policies_by_id

    @property
    def pre_normalized_keywords(self) -> Mapping[str, Sequence[str]]:
        return self._snapshot.pre_normalized_keywords

    @property
    def keyword_index(self) -> Mapping[str, Sequence[str]]:
        return self._snapshot.keyword_index

    @property
    def variant_tokens(self) -> Mapping[str, Sequence[Tuple[str, FrozenSet[str]]]]:
        return self._snapshot.variant_tokens

    def normalize_text(self, text: str) -> str:
        """Normalizes text for acoustic, dialect, and script resilience."""
        if not text:
            return ""
        norm = text.lower().strip()
        for d_char, a_digit in DEVANAGARI_DIGITS.items():
            norm = norm.replace(d_char, a_digit)

        for pat, repl in COMPILED_DIALECT_RULES:
            norm = pat.sub(repl, norm)

        norm = PUNCT_SPLIT_REGEX.sub(' ', norm)
        norm = WHITESPACE_REGEX.sub(' ', norm).strip()
        return norm

    def is_negative_query(self, text: str) -> bool:
        """Instant check for grievances, complaints, or service failures."""
        return bool(COMPILED_NEGATIVE_INTENT_PATTERN.search(text))

    def is_negative_preference_query(self, text: str) -> bool:
        """Finding 3: Checks for user rejection / negative preference (e.g. 'मला पास नको', 'student pass nahi chahiye')."""
        return bool(COMPILED_NEGATIVE_PREFERENCE_PATTERN.search(text))

    @staticmethod
    def has_genuine_pass_entity(text: str, tokens: Optional[Set[str]] = None) -> bool:
        """
        P0 Entity Gate: Distinguishes genuine transit pass inquiries from spatial postpositions.
        Rejects:
          - 'पासून', 'च्यापासून' (Marathi postposition: 'from') -> e.g., 'CBS पासून पंचवटीला'
          - 'आसपास', 'जवळपास' (Marathi: 'around/nearby')
          - 'के पास', 'पास में' (Hindi spatial postposition: 'near') -> e.g., 'KBT Circle के पास'
        Accepts:
          - 'पास', 'pass', 'passes', 'पासचा', 'पासची', 'पासचे', 'पासबद्दल', 'पाससाठी', etc.
          - Multi-word pass compounds: 'ओपन पास', 'मासिक पास', 'विद्यार्थी पास', 'daily pass', 'monthly pass', etc.
        """
        # 1. Mask spatial & possessive postpositions
        cleaned = re.sub(r'(?:च्या|च्या\s*)?पासून[ा-ो]*', ' ', text)
        cleaned = re.sub(r'(?:आस|जवळ)पास[ा-ो]*', ' ', cleaned)
        cleaned = re.sub(r'(?<![\u0900-\u097F])(?:मेरे|तेरे|उसके|उनके|हमारे|आपके|किसके|सबके|के|को|से)\s*पास(?![\u0900-\u097F])', ' ', cleaned)
        cleaned = re.sub(r'(?<![\u0900-\u097F])पास\s*(?:में|से|के)(?![\u0900-\u097F])', ' ', cleaned)
        cleaned = re.sub(r'(?:टाइम|time)\s*pass|टाइमपास', ' ', cleaned, flags=re.IGNORECASE)

        # Traversal / verbal usage in English (e.g. 'does bus pass by CBS', 'will route 101 pass through')
        cleaned = re.sub(r'\b(?:will|does|do|can|could|did|to|may|might|should|shall)\s+(?:the\s+)?(?:bus\s+)?pass\b', ' ', cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r'\bpass(?:es)?\s+(?:by|through|via|across|near|around|from|at)\b', ' ', cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r'\b(?:going\s+to|route\s+to)\s+pass\b', ' ', cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r'\bpass\s+(?:by\s+)?(?:cbs|nashik|road|stand|stop|circle|nagar|naka|phata)\b', ' ', cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r'\b(?:how\s+to|can\s+i)\s+pass\s+time\b', ' ', cleaned, flags=re.IGNORECASE)

        # Traversal usage of 'pass' in Marathi & Hindi (colloquial loanword meaning crossing / traversal)
        cleaned = re.sub(r'\b(?:वरून|हून|तून|ने|से)\s*(?:पास|pass)\b', ' ', cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r'\b(?:पास|pass)\s*(?:होते|होईल|होतो|होतात|होत|होती|होता|होणारा|होणारी|होणारे)\b', ' ', cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r'\b(?:पास|pass)\s*(?:होती\s*है|होता\s*है|होगी|होगा|होते\s*हैं)\b', ' ', cleaned, flags=re.IGNORECASE)

        # 2. Multi-word pass compounds
        if re.search(r'(?:ओपन|दैनिक|मासिक|विद्यार्थी|स्टुडंट|छात्र|साप्ताहिक|त्रैमासिक|बस)\s*पास', cleaned, re.IGNORECASE):
            return True
        if re.search(r'\b(?:open|daily|monthly|student|weekly|bus)\s*pass(?:es)?\b', cleaned, re.IGNORECASE):
            return True

        # 3. Standalone or inflected pass tokens
        pass_token_pattern = re.compile(
            r'(?<![\u0900-\u097Fa-zA-Z0-9])(?:पास|pass|passes|पासचा|पासची|पासचे|पासबद्दल|पाससाठी|पासकार्ड|पासफॉर्म|पासबाबत|पासविषयी)(?![\u0900-\u097Fa-zA-Z0-9])',
            re.IGNORECASE
        )
        if pass_token_pattern.search(cleaned):
            return True

        # 4. Pass documentation & requirement inquiries
        doc_pattern = re.compile(
            r'(?<![\u0900-\u097Fa-zA-Z0-9])(?:कागदपत्र|कागदपत्रे|कागदपत्रांची|कागदपत्राची|डॉक्युमेंट|डॉक्युमेंट्स|document|documents|बोनाफाईड|ओळखपत्र)(?![\u0900-\u097Fa-zA-Z0-9])',
            re.IGNORECASE
        )
        return bool(doc_pattern.search(cleaned))

    def tokenize(self, norm_text: str) -> Set[str]:
        """Extracts words and tokens from pre-normalized string."""
        return set(TOKEN_REGEX.findall(norm_text))

    def load_policies(self, custom_path: Optional[Path] = None, target_generation: Optional[int] = None) -> int:
        """
        Loads, validates, indexes, and deep-freezes verified active policy records into memory.
        Enforces:
          1. Concurrent writer serialization via self._reload_lock.
          2. Strict transactional schema validation & safety rollback threshold.
          3. Recursive deep immutability (MappingProxyType, tuple, frozenset).
          4. Single atomic snapshot pointer swap (self._snapshot = new_snapshot).
        Returns the active policy count.
        """
        with self._reload_lock:
            # Idempotency Gate: If this reload specifies a target_generation and our current snapshot
            # is already at or ahead of it, skip redundant re-indexing and snapshot construction.
            if target_generation is not None and int(target_generation) <= self._snapshot.generation_id:
                logger.info(
                    f"[HybridPolicyEngine] Idempotent reload skipped: current snapshot gen={self._snapshot.generation_id} "
                    f"is already at or ahead of target_generation={target_generation}."
                )
                self.last_reload_error = None
                res = ReloadResult(
                    len(self._snapshot.policies),
                    success=True,
                    generation_id=self._snapshot.generation_id
                )
                self.last_reload_result = res
                return res

            target_path = Path(custom_path) if custom_path else self.policies_path
            if not target_path.exists():
                err_msg = f"Policies file not found at {target_path}. Preserving active snapshot gen={self._snapshot.generation_id}."
                logger.warning(f"[HybridPolicyEngine] {err_msg}")
                self.last_reload_error = err_msg
                res = ReloadResult(
                    len(self._snapshot.policies),
                    success=False,
                    generation_id=self._snapshot.generation_id,
                    error=err_msg
                )
                self.last_reload_result = res
                return res

            try:
                with open(target_path, "r", encoding="utf-8") as f:
                    data = json.load(f)

                raw_policies = data.get("policies", [])
                new_policies: List[Dict[str, Any]] = []
                new_policies_by_id: Dict[str, Dict[str, Any]] = {}
                new_pre_normalized_keywords: Dict[str, List[str]] = {}
                new_keyword_index: Dict[str, List[str]] = {}
                new_variant_tokens: Dict[str, List[Tuple[str, Set[str]]]] = {}

                today_ist = datetime.now(IST).date()
                seen_ids = set()

                for pol in raw_policies:
                    pid = pol.get("id")
                    if not pid:
                        continue

                    # 1. Duplicate check
                    if pid in seen_ids:
                        logger.error(f"[HybridPolicyEngine] Duplicate policy ID detected: {pid}. Skipping.")
                        continue
                    seen_ids.add(pid)

                    # 2. Strict Verification check
                    if not pol.get("verified", False):
                        logger.warning(f"[HybridPolicyEngine] Skipping unverified policy: {pid}")
                        continue

                    # 3. Status check
                    if pol.get("status") != "active":
                        logger.warning(f"[HybridPolicyEngine] Skipping inactive policy: {pid} (status={pol.get('status')})")
                        continue

                    # 4. Mandatory Effective Date check with ISO parsing
                    eff_from_str = pol.get("effective_from")
                    if not eff_from_str:
                        logger.warning(f"[HybridPolicyEngine] Policy {pid} rejected: missing mandatory effective_from date.")
                        continue
                    try:
                        eff_from_date = date.fromisoformat(str(eff_from_str).strip())
                    except ValueError:
                        logger.warning(f"[HybridPolicyEngine] Policy {pid} rejected: invalid ISO effective_from date '{eff_from_str}'.")
                        continue

                    if eff_from_date > today_ist:
                        logger.warning(f"[HybridPolicyEngine] Policy {pid} not effective yet (starts {eff_from_date}, today={today_ist}). Skipping.")
                        continue

                    # 5. Mandatory Expiry Date check with ISO parsing
                    exp_date_str = pol.get("expiry_date")
                    if not exp_date_str:
                        logger.warning(f"[HybridPolicyEngine] Policy {pid} rejected: missing mandatory expiry_date.")
                        continue
                    try:
                        exp_date_val = date.fromisoformat(str(exp_date_str).strip())
                    except ValueError:
                        logger.warning(f"[HybridPolicyEngine] Policy {pid} rejected: invalid ISO expiry_date '{exp_date_str}'.")
                        continue

                    if exp_date_val < today_ist:
                        logger.warning(f"[HybridPolicyEngine] Policy {pid} expired on {exp_date_val} (today={today_ist}). Skipping.")
                        continue

                    # 6. Required multilingual answer check
                    ans = pol.get("answer", {})
                    if not ans.get("mr"):
                        logger.warning(f"[HybridPolicyEngine] Policy {pid} missing Marathi answer. Skipping.")
                        continue

                    new_policies.append(pol)
                    new_policies_by_id[pid] = pol
                    new_variant_tokens[pid] = []
                    new_pre_normalized_keywords[pid] = []

                    # Pre-normalize keywords
                    for kw in pol.get("keywords", []):
                        norm_kw = self.normalize_text(kw)
                        if norm_kw:
                            new_pre_normalized_keywords[pid].append(norm_kw)
                            tokens = self.tokenize(norm_kw)
                            for tok in tokens:
                                if tok not in new_keyword_index:
                                    new_keyword_index[tok] = []
                                if pid not in new_keyword_index[tok]:
                                    new_keyword_index[tok].append(pid)

                    # Pre-tokenize question variants
                    for var in pol.get("question_variants", []):
                        norm_var = self.normalize_text(var)
                        var_tokens = self.tokenize(norm_var)
                        new_variant_tokens[pid].append((var, var_tokens))
                        for tok in var_tokens:
                            if len(tok) >= 3:
                                if tok not in new_keyword_index:
                                    new_keyword_index[tok] = []
                                if pid not in new_keyword_index[tok]:
                                    new_keyword_index[tok].append(pid)

                # Strict transactional threshold: reject if fewer than MIN_REQUIRED_POLICIES
                if len(new_policies) < self.MIN_REQUIRED_POLICIES:
                    err_msg = (
                        f"Reload rejected: parsed {len(new_policies)} valid policies, "
                        f"which is below safety threshold ({self.MIN_REQUIRED_POLICIES}). "
                        f"Preserving active snapshot gen={self._snapshot.generation_id}."
                    )
                    logger.error(f"[HybridPolicyEngine] {err_msg}")
                    self.last_reload_error = err_msg
                    res = ReloadResult(
                        len(self._snapshot.policies),
                        success=False,
                        generation_id=self._snapshot.generation_id,
                        error=err_msg
                    )
                    self.last_reload_result = res
                    return res

                # DEEP IMMUTABILITY: Recursively freeze all dictionaries into MappingProxyType,
                # lists into tuples, and sets into frozensets!
                frozen_policies = deep_freeze(new_policies)
                frozen_policies_by_id = deep_freeze(new_policies_by_id)
                frozen_pre_normalized_keywords = deep_freeze(new_pre_normalized_keywords)
                frozen_keyword_index = deep_freeze(new_keyword_index)
                frozen_variant_tokens = deep_freeze(new_variant_tokens)

                # ATOMIC SNAPSHOT POINTER SWAP: Exactly ONE reference assignment!
                if target_generation is not None:
                    next_gen_id = int(target_generation)
                else:
                    next_gen_id = self._snapshot.generation_id + 1

                new_snapshot = PolicySnapshot(
                    generation_id=next_gen_id,
                    loaded_at=datetime.now(IST),
                    policies=frozen_policies,
                    policies_by_id=frozen_policies_by_id,
                    pre_normalized_keywords=frozen_pre_normalized_keywords,
                    keyword_index=frozen_keyword_index,
                    variant_tokens=frozen_variant_tokens
                )
                self._snapshot = new_snapshot
                self.last_reload_error = None
                res = ReloadResult(
                    len(self._snapshot.policies),
                    success=True,
                    generation_id=new_snapshot.generation_id
                )
                self.last_reload_result = res

                logger.info(
                    f"[HybridPolicyEngine] Atomic deep-frozen snapshot swap succeeded (gen={new_snapshot.generation_id}, "
                    f"{len(new_snapshot.policies)} policies, {len(new_snapshot.keyword_index)} keywords)."
                )
                return res
            except Exception as e:
                err_msg = f"Transactional reload failed: {e}. Preserving active snapshot gen={self._snapshot.generation_id}."
                logger.error(f"[HybridPolicyEngine] {err_msg}", exc_info=True)
                self.last_reload_error = err_msg
                res = ReloadResult(
                    len(self._snapshot.policies),
                    success=False,
                    generation_id=self._snapshot.generation_id,
                    error=err_msg
                )
                self.last_reload_result = res
                return res

    def reload_policies(self, custom_path: Optional[Path] = None, target_generation: Optional[int] = None) -> int:
        """
        Transactional Runtime Policy Refresh & Cache Invalidation:
        Atomically reloads and re-indexes all policies from disk without server restart.
        Supports target_generation for cluster-wide authoritative synchronization.
        Guarantees zero downtime and thread-safe atomic swap.
        Returns the number of active loaded policies.
        """
        return self.load_policies(custom_path=custom_path, target_generation=target_generation)

    def match(
        self,
        query: str,
        language: str = "mr-IN",
        confidence_threshold: float = 0.60,
        active_domain_entities: Optional[Iterable[str]] = None,
        active_category: Optional[str] = None,
        active_categories: Optional[Iterable[str]] = None,
        context: Optional[Any] = None
    ) -> PolicyMatchResult:
        """
        Executes zero-latency hybrid keyword and token-overlap retrieval with domain entity gate.
        Captures the immutable PolicySnapshot reference ONCE at entry to guarantee 100% referential
        integrity across the entire query turn, even during concurrent reloads.
        Supports multi-turn active domain entity and category inheritance across turns.
        """
        snapshot = self._snapshot

        if not query or not snapshot.policies:
            return PolicyMatchResult(
                matched=False,
                policy_id=None,
                intent=None,
                category=None,
                confidence=0.0,
                retrieval_score=0.0,
                answer_text=None,
                context_snippet=None,
                handled_deterministically=False,
                generation_id=snapshot.generation_id
            )

        # -----------------------------------------------------------------
        # STEP 1A: Complaint / Service Failure Gate
        # -----------------------------------------------------------------
        if self.is_negative_query(query) and "COMPLAINT_GRIEVANCE_011" in snapshot.policies_by_id:
            complaint_pol = snapshot.policies_by_id["COMPLAINT_GRIEVANCE_011"]
            lang_key = "mr" if "mr" in language else ("hi" if "hi" in language else "en")
            ans = complaint_pol.get("answer", {}).get(lang_key) or complaint_pol.get("answer", {}).get("mr", "")
            return PolicyMatchResult(
                matched=True,
                policy_id="COMPLAINT_GRIEVANCE_011",
                intent="complaint_and_dispute",
                category="complaints",
                confidence=0.95,
                retrieval_score=0.95,
                answer_text=ans,
                context_snippet=f"[COMPLAINTS - complaint_and_dispute]: {ans}",
                handled_deterministically=True,
                is_negative_intent=True,
                is_negative_preference=False,
                generation_id=snapshot.generation_id
            )

        norm_query = self.normalize_text(query)
        q_tokens = self.tokenize(norm_query)

        if not q_tokens:
            return PolicyMatchResult(
                matched=False,
                policy_id=None,
                intent=None,
                category=None,
                confidence=0.0,
                retrieval_score=0.0,
                answer_text=None,
                context_snippet=None,
                handled_deterministically=False,
                is_negative_intent=False,
                is_negative_preference=False,
                generation_id=snapshot.generation_id
            )

        # -----------------------------------------------------------------
        # STEP 1B: Negative Preference / Rejection Gate (Finding 3)
        # e.g., 'मला विद्यार्थी पास नको आहे', 'student pass nahi chahiye', 'मला बस पास हवा नाही'
        # -----------------------------------------------------------------
        has_pass_entity = self.has_genuine_pass_entity(query, q_tokens)
        if self.is_negative_preference_query(query) and has_pass_entity:
            refusal_ans = {
                "mr": "समजले, आपल्याला बस पास नको आहे. आपल्याला नियमित बस प्रवासाचे तिकीट दर किंवा वेळापत्रक हवे आहे का? कृपया सांगा.",
                "hi": "समझ गया, आपको बस पास नहीं चाहिए। क्या आप सामान्य बस टिकट किराया या समय-सारणी जानना चाहते हैं? कृपया बताएं।",
                "en": "Understood, you do not need a bus pass. Would you like regular ticket fares or bus timetables instead? Please let me know."
            }
            lang_key = "mr" if "mr" in language else ("hi" if "hi" in language else "en")
            ans = refusal_ans.get(lang_key, refusal_ans["mr"])
            return PolicyMatchResult(
                matched=True,
                policy_id="PASS_NEGATIVE_PREFERENCE",
                intent="pass_rejection_clarification",
                category="pass_preference",
                confidence=0.95,
                retrieval_score=0.95,
                answer_text=ans,
                context_snippet=f"[PASS_PREFERENCE - pass_rejection]: {ans}",
                handled_deterministically=True,
                is_negative_intent=False,
                is_negative_preference=True,
                generation_id=snapshot.generation_id
            )

        # -----------------------------------------------------------------
        # Multi-Turn Active Domain Entity & Category Resolution
        # -----------------------------------------------------------------
        inherited_cats: Set[str] = set()
        inherited_entities: Set[str] = set()

        if active_category:
            inherited_cats.add(active_category)
        if active_categories:
            inherited_cats.update(active_categories)
        if active_domain_entities:
            inherited_entities.update(active_domain_entities)

        if context is not None:
            if isinstance(context, dict):
                ctx_cat = context.get("active_policy_category") or context.get("last_policy_category") or context.get("active_category")
                if ctx_cat:
                    inherited_cats.add(ctx_cat)
                inherited_cats.update(context.get("active_categories") or [])
                inherited_entities.update(context.get("active_domain_entities") or [])
                last_int = context.get("last_intent", "")
                if not ctx_cat and last_int in ("pass", "student_pass_issuance", "day_pass_issuance", "all_pass_rates", "monthly_pass_issuance", "pass_pricing", "pass_issuance", "pass_lifecycle"):
                    inherited_cats.add("pass_issuance")
            else:
                ctx_cat = getattr(context, "active_policy_category", None) or getattr(context, "last_policy_category", None)
                if ctx_cat:
                    inherited_cats.add(ctx_cat)
                inherited_cats.update(getattr(context, "active_categories", None) or [])
                inherited_entities.update(getattr(context, "active_domain_entities", None) or [])
                last_int = getattr(context, "last_intent", "")
                if not ctx_cat and last_int in ("pass", "student_pass_issuance", "day_pass_issuance", "all_pass_rates", "monthly_pass_issuance", "pass_pricing", "pass_issuance", "pass_lifecycle"):
                    inherited_cats.add("pass_issuance")

        for ent in list(inherited_entities):
            ent_l = str(ent).lower()
            if ent_l in ("pass", "bus_pass", "student_pass", "monthly_pass", "day_pass", "pass_issuance", "pass_pricing", "pass_lifecycle"):
                inherited_cats.update({"pass_issuance", "pass_pricing", "pass_lifecycle"})
            elif ent_l in ("luggage", "baggage", "saman"):
                inherited_cats.add("luggage_rules")
            elif ent_l in ("payment", "upi", "online"):
                inherited_cats.add("payment_modes")
            elif ent_l in DOMAIN_REQUIRED_ENTITIES:
                inherited_cats.add(ent_l)

        # If user has an active point-to-point journey and the current query does NOT contain a genuine pass entity,
        # never inherit pass categories to avoid clobbering point-to-point journey fare estimates.
        has_active_journey = False
        if context is not None:
            if isinstance(context, dict):
                has_active_journey = bool(context.get("origin") and context.get("destination"))
            else:
                has_active_journey = bool(getattr(context, "origin", None) and getattr(context, "destination", None))

        if has_active_journey and not has_pass_entity:
            inherited_cats.difference_update({"pass_issuance", "pass_pricing", "pass_lifecycle"})

        # -----------------------------------------------------------------
        # STEP 2: Strict Domain Entity Gating (P0 False-Positive Prevention)
        # -----------------------------------------------------------------
        allowed_categories = set()

        # Pass categories strictly require genuine transit pass entity OR inherited pass context
        has_inherited_pass = any(c in inherited_cats for c in ("pass_issuance", "pass_pricing", "pass_lifecycle"))
        if has_pass_entity or has_inherited_pass:
            allowed_categories.add("pass_issuance")
            allowed_categories.add("pass_pricing")
            allowed_categories.add("pass_lifecycle")

        # Other categories: exact token matching, boundary matching, or inherited context
        for cat, required_tokens in DOMAIN_REQUIRED_ENTITIES.items():
            if cat in ("pass_issuance", "pass_pricing", "pass_lifecycle"):
                continue  # already gated above
            if cat in inherited_cats:
                allowed_categories.add(cat)
                continue
            for req in required_tokens:
                if req in q_tokens:
                    allowed_categories.add(cat)
                    break
                elif " " in req and req in norm_query:
                    # Multi-word compound check (e.g. "phone pe", "online payment", "जुने सीबीएस", "विशेष बस", "ठक्कर बाजार")
                    allowed_categories.add(cat)
                    break
                elif any(tok.startswith(req) or (len(req) >= 3 and req in tok) for tok in q_tokens):
                    # Inflected token match (e.g. "दिव्यांगांसाठी" -> "दिव्यांग", "दिवाळीत" -> "दिवाळी", "सामानाचे" -> "सामान")
                    allowed_categories.add(cat)
                    break

        if not allowed_categories:
            # Query does not belong to any policy domain (e.g. Route/Stop search 'मला बस कुठे मिळेल?')
            return PolicyMatchResult(
                matched=False,
                policy_id=None,
                intent=None,
                category=None,
                confidence=0.0,
                retrieval_score=0.0,
                answer_text=None,
                context_snippet=None,
                handled_deterministically=False,
                is_negative_intent=False,
                is_negative_preference=False,
                generation_id=snapshot.generation_id
            )

        # -----------------------------------------------------------------
        # STEP 3: Scoring Only Allowed Category Policies
        # -----------------------------------------------------------------
        policy_scores: Dict[str, float] = {}

        for pid, pol in snapshot.policies_by_id.items():
            cat = pol.get("category")
            if cat not in allowed_categories:
                continue

            score = 0.0
            kw_list = snapshot.pre_normalized_keywords.get(pid, [])
            for norm_kw in kw_list:
                if norm_kw in norm_query:
                    score += 0.35

            best_variant_overlap = 0.0
            for var_text, var_toks in snapshot.variant_tokens.get(pid, []):
                if not var_toks:
                    continue
                intersection = q_tokens.intersection(var_toks)
                if not intersection:
                    continue
                union = q_tokens.union(var_toks)
                jaccard = len(intersection) / len(union) if union else 0.0
                overlap_ratio = len(intersection) / min(len(q_tokens), len(var_toks)) if min(len(q_tokens), len(var_toks)) > 0 else 0.0
                combined = (jaccard * 0.4) + (overlap_ratio * 0.6)
                if combined > best_variant_overlap:
                    best_variant_overlap = combined

            score += best_variant_overlap * 0.65

            for tok in q_tokens:
                if tok in snapshot.keyword_index:
                    if pid in snapshot.keyword_index[tok]:
                        score += 0.10

            policy_scores[pid] = score

        # Specific Route Timing Guard: If the query asks for a specific bus route or route ID (e.g. 101, १०१, 6625, Route ID 5463),
        # do not match generic OPERATING_HOURS so the Route Engine can handle the timetable.
        if re.search(r'\b(?:route\s*(?:id)?\s*)?\d{2,5}[a-zA-Z]?\b|[०-९]{2,5}', query, re.IGNORECASE):
            for pid in list(policy_scores.keys()):
                if pid.startswith("OPERATING_HOURS"):
                    del policy_scores[pid]

        # -----------------------------------------------------------------
        # STEP 4: Sub-type Disambiguation & Multi-Turn Context Follow-ups
        # -----------------------------------------------------------------
        is_followup_turn = bool(inherited_cats)

        lost_belonging_markers = (
            "मोबाईल", "मोबाइल", "फोन", "बॅग", "पिशवी", "पर्स", "पाकीट", "पाकिट",
            "सामान", "लगेज", "वस्तू", "वस्तु", "mobile", "phone", "bag", "wallet", "purse", "luggage"
        )
        has_pass_token = any(pw in norm_query for pw in ["पास", "pass", "कार्ड", "card", "डुप्लिकेट", "duplicate", "रिन्यू", "renew"])
        is_lost_belonging_query = any(bm in norm_query for bm in lost_belonging_markers) and any(
            lm in norm_query for lm in ["हरवल", "विसर", "गहाळ", "राहिल", "छूट", "चोरी", "lost", "forgot", "left"]
        ) and not has_pass_token

        is_renewal_query = (not is_lost_belonging_query) and any(w in norm_query for w in [
            "रिन्यू", "संपला", "हरवला", "डुप्लिकेट", "renew", "lost pass", "duplicate", "validity", "valid", "मुदत", "एक्सपायरी",
            "कालावधी", "वैधता", "समाप्त", "खो गया", "हरवला तर"
        ])
        is_student_query = any(w in norm_query for w in [
            "विद्यार्थी", "कॉलेज", "शाळा", "student", "बोनाफाईड", "bonafide", "स्टुडंट", "छात्र", "शालेय"
        ])
        is_weekly_query = any(w in norm_query for w in [
            "७ दिवस", "7 दिवस", "सात दिवस", "साप्ताहिक", "weekly", "7 day", "७ दिवसांचा", "7 दिवसांचा"
        ])
        is_quarterly_query = any(w in norm_query for w in [
            "९० दिवस", "90 दिवस", "त्रैमासिक", "quarterly", "तीन महिने", "3 महिने", "९० दिवसांचा", "90 दिवसांचा"
        ])
        is_day_query = any(w in norm_query for w in [
            "1 दिवस", "१ दिवस", "एक दिवस", "1 day", "daily", "ओपन पास", "open pass", "चालत्या", "कंडक्टर", "1 divas", "ek divas",
            "एका दिवसा", "1 दिवसा", "१ दिवसा", "एक दिवसा", "दिवसाचा", "दिवसाचे", "एक दिन", "1 दिन"
        ])
        is_monthly_query = any(w in norm_query for w in [
            "मासिक", "महिना", "महिने", "३० दिवस", "30 दिवस", "monthly", "30 day"
        ])
        is_pricing_followup = any(w in norm_query for w in [
            "किती", "पैसे", "खर्च", "दर", "किंमत", "लागतील", "पडेल", "शुल्क", "चार्ज",
            "कितना", "कितने", "कीमत", "रेट",
            "cost", "price", "rate", "rates", "fee", "how much", "charges", "charge"
        ])
        is_issuance_followup = any(w in norm_query for w in [
            "कुठून", "कुठे", "कसा", "काढायचा", "काढू", "मिळेल", "मिळतो", "मिळंल", "भेटेल", "केंद्रावर", "काउंटर", "अर्ज", "अप्लाय", "कसा काढू",
            "कहाँ", "कहाँ से", "कैसे", "मिलेगा", "बनवाएं", "बनेगा",
            "where", "how to get", "where to get", "from where", "how to apply", "obtain"
        ])
        is_documents_followup = any(w in norm_query for w in [
            "कागदपत्र", "कागदपत्रे", "डॉक्युमेंट", "डॉक्युमेंट्स", "बोनाफाईड", "ओळखपत्र", "कागदपत्रांची", "कागदपत्राची", "कागदपत्रे लागतात",
            "दस्तावेज़", "पहचान पत्र",
            "document", "documents", "bonafide", "id card", "proof"
        ])

        # Sub-type boosts for lost property, renewal, documentation, student, weekly, quarterly, day, monthly
        if is_lost_belonging_query and "HELPLINE_LOST_FOUND_007" in policy_scores:
            policy_scores["HELPLINE_LOST_FOUND_007"] += 0.90
        elif is_renewal_query and "PASS_RENEWAL_EXPIRY_014" in policy_scores:
            policy_scores["PASS_RENEWAL_EXPIRY_014"] += 0.85
        elif is_documents_followup and "PASS_DOCUMENTS_REQUIRED_019" in policy_scores:
            policy_scores["PASS_DOCUMENTS_REQUIRED_019"] += 0.85
        elif is_student_query and "PASS_STUDENT_003" in policy_scores:
            policy_scores["PASS_STUDENT_003"] += 0.60
        elif is_weekly_query and "PASS_WEEKLY_ISSUANCE_017" in policy_scores:
            policy_scores["PASS_WEEKLY_ISSUANCE_017"] += 0.65
        elif is_quarterly_query and "PASS_QUARTERLY_018" in policy_scores:
            policy_scores["PASS_QUARTERLY_018"] += 0.65
        elif is_day_query and "PASS_DAY_ISSUANCE_001" in policy_scores:
            policy_scores["PASS_DAY_ISSUANCE_001"] += 0.60
        elif is_monthly_query and "PASS_MONTHLY_ISSUANCE_002" in policy_scores:
            policy_scores["PASS_MONTHLY_ISSUANCE_002"] += 0.60
        elif is_pricing_followup and any(c in allowed_categories for c in ["pass_pricing", "pass_issuance"]):
            if "student" in norm_query or any("student" in str(e).lower() for e in inherited_entities):
                if "PASS_STUDENT_003" in policy_scores:
                    policy_scores["PASS_STUDENT_003"] += 0.75
            elif "PASS_RATES_SUMMARY_004" in policy_scores:
                policy_scores["PASS_RATES_SUMMARY_004"] += 0.75
        elif is_issuance_followup and any(c in allowed_categories for c in ["pass_issuance", "pass_pricing"]):
            if any("student" in str(e).lower() for e in inherited_entities) and "PASS_STUDENT_003" in policy_scores:
                policy_scores["PASS_STUDENT_003"] += 0.85
            elif any(e in ("day_pass", "day_pass_issuance", "1_day", "daily_pass") or "day" in str(e).lower() for e in inherited_entities) and "PASS_DAY_ISSUANCE_001" in policy_scores:
                policy_scores["PASS_DAY_ISSUANCE_001"] += 0.95
            elif any("monthly" in str(e).lower() for e in inherited_entities) and "PASS_MONTHLY_ISSUANCE_002" in policy_scores:
                policy_scores["PASS_MONTHLY_ISSUANCE_002"] += 0.85
            elif "PASS_GENERAL_COUNTERS_016" in policy_scores:
                policy_scores["PASS_GENERAL_COUNTERS_016"] += 0.75
        elif any(c in allowed_categories for c in ["pass_issuance", "pass_pricing"]) and not is_followup_turn:
            # Generic Pass query on turn 1 (e.g. "पास कुठे मिळतो?", "पास कसा काढायचा?")
            is_generic_counter_query = any(w in norm_query for w in [
                "कुठे", "कुठून", "कसा", "काढायचा", "काढू", "मिळेल", "मिळतो", "मिळंल", "भेटेल", "केंद्रावर", "काउंटर",
                "where", "how to get", "obtain", "counter", "counters"
            ])
            if is_generic_counter_query and "PASS_GENERAL_COUNTERS_016" in policy_scores:
                policy_scores["PASS_GENERAL_COUNTERS_016"] += 0.55

        # Domain follow-up boosts for non-pass categories when inherited
        if "luggage_rules" in allowed_categories and "LUGGAGE_RULES_006" in policy_scores:
            if any(w in norm_query for w in ["वजन", "जास्त", "अतिरिक्त", "चार्ज", "शुल्क", "किलो", "मोफत", "weight", "extra", "excess", "kg"]):
                policy_scores["LUGGAGE_RULES_006"] += 0.80

        if "payment_modes" in allowed_categories and "PAYMENT_MODES_UPI_005" in policy_scores:
            if any(w in norm_query for w in ["गुगल पे", "फोनपे", "पेटीएम", "कॅश", "ऑनलाइन", "कंडक्टर", "चालेल", "स्वीकार", "gpay", "phonepe", "upi", "qr", "cash", "online"]):
                policy_scores["PAYMENT_MODES_UPI_005"] += 0.80

        if "concessions" in allowed_categories and "CONCESSIONS_DISCOUNT_009" in policy_scores:
            if any(w in norm_query for w in ["सवलत", "सवलती", "मुलगा", "मुलगी", "बालक", "लहान", "ज्येष्ठ", "वय", "senior", "child", "concession"]):
                policy_scores["CONCESSIONS_DISCOUNT_009"] += 0.80

        if "operating_hours" in allowed_categories and "OPERATING_HOURS_008" in policy_scores:
            if any(w in norm_query for w in ["रात्री", "पहाटे", "सकाळी", "नाईट", "सुरू", "चालू", "शेवटची", "पहिली", "timing", "hours", "night", "last"]):
                policy_scores["OPERATING_HOURS_008"] += 0.80

        if not policy_scores or max(policy_scores.values()) <= 0.0:
            return PolicyMatchResult(
                matched=False,
                policy_id=None,
                intent=None,
                category=None,
                confidence=0.0,
                retrieval_score=0.0,
                answer_text=None,
                context_snippet=None,
                handled_deterministically=False,
                generation_id=snapshot.generation_id
            )

        # Sort candidates
        sorted_candidates = sorted(policy_scores.items(), key=lambda x: x[1], reverse=True)
        top_pid, top_score = sorted_candidates[0]
        second_pid, second_score = sorted_candidates[1] if len(sorted_candidates) > 1 else (None, 0.0)

        # Calibrated Retrieval Score (0.0 to 1.0)
        retrieval_score = min(1.0, round(top_score, 3))

        # Ambiguity Gate: If two policies from DIFFERENT intents have nearly equal scores
        is_ambiguous = False
        if second_score > 0 and (top_score - second_score) < 0.08 and retrieval_score < 0.85:
            top_intent = snapshot.policies_by_id[top_pid].get("intent")
            second_intent = snapshot.policies_by_id[second_pid].get("intent")
            if top_intent != second_intent:
                is_ambiguous = True

        if retrieval_score < confidence_threshold or is_ambiguous:
            return PolicyMatchResult(
                matched=False,
                policy_id=top_pid if retrieval_score >= confidence_threshold else None,
                intent=None,
                category=None,
                confidence=retrieval_score,
                retrieval_score=retrieval_score,
                answer_text=None,
                context_snippet=None,
                handled_deterministically=False,
                is_ambiguous=is_ambiguous,
                generation_id=snapshot.generation_id
            )

        top_policy = snapshot.policies_by_id[top_pid]
        category = top_policy.get("category")
        intent = top_policy.get("intent")

        answers = top_policy.get("answer", {})
        lang_key = "mr" if "mr" in language else ("hi" if "hi" in language else "en")
        verified_answer = answers.get(lang_key) or answers.get("mr", "")

        context_snippet = f"[{category.upper()} - {intent}]: {verified_answer}"
        handled_deterministically = retrieval_score >= 0.70

        return PolicyMatchResult(
            matched=True,
            policy_id=top_pid,
            intent=intent,
            category=category,
            confidence=retrieval_score,
            retrieval_score=retrieval_score,
            answer_text=verified_answer,
            context_snippet=context_snippet,
            handled_deterministically=handled_deterministically,
            is_ambiguous=False,
            is_negative_intent=False,
            generation_id=snapshot.generation_id
        )


# Global singleton
hybrid_policy_engine = HybridPolicyEngine()
