"""
Bilingual Stops Registry for CityLinc Nashik.
Loads verified data/stops_master.json into fast in-memory indexes.
Provides sub-millisecond Marathi & English stop resolution, acronym expansion,
and bilingual localized voice announcements.
"""
import os
import json
import logging
import re
from typing import Dict, List, Any, Optional, Set, Tuple
from pydantic import BaseModel

try:
    from rapidfuzz import process, fuzz
    RAPIDFUZZ_AVAILABLE = True
except ImportError:
    RAPIDFUZZ_AVAILABLE = False

from backend.app.services.citylinc_knowledge import (
    DEVANAGARI_DIGITS,
    LOCATION_ALIASES,
    normalize_transit_acronyms
)

logger = logging.getLogger("citylinc.stops_registry")


class StopMatch(BaseModel):
    query_text: str
    canonical_name: str
    display_name_mr: str
    display_name_en: str
    display_name: str  # Default display name
    matched_station_ids: List[int]
    sample_stops: List[str]
    is_ambiguous: bool
    confidence_score: float = 1.0


# Generic transit tokens that must NOT trigger singleton fallback or landmark matching
GENERIC_STOPWORDS = {
    "circle", "stand", "stop", "phata", "fata", "road", "corner", "chowk", "chauk",
    "nagar", "depot", "station", "bridge", "point", "gate",
    "सर्कल", "रोड", "स्टॉप", "थांबा", "फाटा", "नाका", "चौक", "नगर", "डेपो", "स्टेशन", "पॉइंट"
}


class StopsRegistry:
    """In-memory singleton registry for all 1,187 bilingual CityLinc transit stops and landmarks."""

    def __init__(self, data_path: Optional[str] = None):
        if not data_path:
            base_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
            data_path = os.path.join(base_dir, "data", "stops_master.json")
        self.data_path = data_path
        self.stops_by_id: Dict[int, Dict[str, Any]] = {}
        self.landmarks: Dict[str, Dict[str, Any]] = {}
        
        # Exact lookup indexes (normalized string -> Match Object)
        self.exact_mr_map: Dict[str, StopMatch] = {}
        self.exact_en_map: Dict[str, StopMatch] = {}
        
        # Word token inverted index (token -> Set[station_id])
        self.token_mr_map: Dict[str, Set[int]] = {}
        self.token_en_map: Dict[str, Set[int]] = {}
        
        # RapidFuzz candidate pool
        self.fuzz_choices: List[str] = []
        self.fuzz_target_map: Dict[str, StopMatch] = {}

        self._load_and_index()

    def _normalize_key(self, text: str) -> str:
        """Converts to lowercase, normalizes acronyms & digits, removes punctuation."""
        if not text:
            return ""
        norm = text.strip()
        for d_char, a_digit in DEVANAGARI_DIGITS.items():
            norm = norm.replace(d_char, a_digit)
        norm = normalize_transit_acronyms(norm)
        # Collapse whitespace and remove extraneous punctuation
        norm = re.sub(r'[\.\,\'\"\?\!\(\)\-\/\_]', ' ', norm)
        norm = re.sub(r'\s+', ' ', norm).strip().lower()
        return norm

    def _clean_query(self, text: str) -> str:
        """Strips conversational prefixes, postpositions, and transit prepositions."""
        norm = self._normalize_key(text)
        # Postposition patterns for Marathi & Hindi
        postpositions = [
            r'(?:वरून|पा(?:सू|सु)न|तून|हून|कडून)',
            r'(?:पर्यंत|कडे|ला|मध्ये|वर|च्या|चे|ची|च्याने)',
            r'(?:से|तक|पर|में|को)'
        ]
        for pat in postpositions:
            norm = re.sub(rf'\s+{pat}$', '', norm)
            norm = re.sub(rf'^{pat}\s+', '', norm)
            norm = re.sub(rf'{pat}$', '', norm)
        return norm.strip()

    def _load_and_index(self):
        """Loads data/stops_master.json and compiles fast indexes."""
        if not os.path.exists(self.data_path):
            logger.warning(f"stops_master.json not found at {self.data_path}")
            return

        with open(self.data_path, "r", encoding="utf-8") as f:
            data = json.load(f)

        raw_landmarks = data.get("landmarks", {})
        raw_stops = data.get("stops", [])

        # 1. Index Landmarks
        for l_key, l_data in raw_landmarks.items():
            canonical = l_key.lower()
            disp_mr = l_data.get("display_name_mr", l_key)
            disp_en = l_data.get("display_name_en", l_key.title())
            sids = l_data.get("station_ids", [])
            samples = l_data.get("sample_stops", [])
            aliases_mr = l_data.get("aliases_mr", [])
            aliases_en = l_data.get("aliases_en", [])

            match_obj = StopMatch(
                query_text=canonical,
                canonical_name=canonical,
                display_name_mr=disp_mr,
                display_name_en=disp_en,
                display_name=disp_en,
                matched_station_ids=sids,
                sample_stops=samples,
                is_ambiguous=False,
                confidence_score=1.0
            )
            self.landmarks[canonical] = l_data

            # Index exact aliases
            for a_mr in aliases_mr:
                k = self._normalize_key(a_mr)
                if k:
                    self.exact_mr_map[k] = match_obj
                    self._add_fuzz_choice(k, match_obj)

            for a_en in aliases_en:
                k = self._normalize_key(a_en)
                if k:
                    self.exact_en_map[k] = match_obj
                    self._add_fuzz_choice(k, match_obj)

        # 2. Index Individual Stops
        for st in raw_stops:
            sid = st.get("station_id")
            if sid is None:
                continue
            self.stops_by_id[sid] = st

            name_en = st.get("name_en", "")
            name_mr = st.get("name_mr", "")
            clean_key = st.get("clean_key", "")
            aliases_mr = st.get("aliases_mr", [])
            aliases_en = st.get("aliases_en", [])
            raw_name = st.get("raw_name", name_en)

            stop_match = StopMatch(
                query_text=name_en,
                canonical_name=clean_key or name_en.lower(),
                display_name_mr=name_mr,
                display_name_en=name_en,
                display_name=name_en,
                matched_station_ids=[sid],
                sample_stops=[raw_name],
                is_ambiguous=False,
                confidence_score=1.0
            )

            # Map main names
            k_en = self._normalize_key(name_en)
            if k_en:
                if k_en not in self.exact_en_map:
                    self.exact_en_map[k_en] = stop_match
                else:
                    self._merge_match(self.exact_en_map[k_en], sid, raw_name)
                self._add_fuzz_choice(k_en, self.exact_en_map[k_en])

            k_mr = self._normalize_key(name_mr)
            if k_mr:
                if k_mr not in self.exact_mr_map:
                    self.exact_mr_map[k_mr] = stop_match
                else:
                    self._merge_match(self.exact_mr_map[k_mr], sid, raw_name)
                self._add_fuzz_choice(k_mr, self.exact_mr_map[k_mr])

            # Map aliases
            for a in aliases_mr:
                ak = self._normalize_key(a)
                if ak:
                    if ak not in self.exact_mr_map:
                        self.exact_mr_map[ak] = stop_match
                    else:
                        self._merge_match(self.exact_mr_map[ak], sid, raw_name)
                    self._add_fuzz_choice(ak, self.exact_mr_map[ak])

            for a in aliases_en:
                ak = self._normalize_key(a)
                if ak:
                    if ak not in self.exact_en_map:
                        self.exact_en_map[ak] = stop_match
                    else:
                        self._merge_match(self.exact_en_map[ak], sid, raw_name)
                    self._add_fuzz_choice(ak, self.exact_en_map[ak])

            # Tokenize for multi-word index
            for w in k_mr.split():
                if len(w) >= 3:
                    if w not in self.token_mr_map:
                        self.token_mr_map[w] = set()
                    self.token_mr_map[w].add(sid)

            for w in k_en.split():
                if len(w) >= 3:
                    if w not in self.token_en_map:
                        self.token_en_map[w] = set()
                    self.token_en_map[w].add(sid)

        logger.info(
            f"StopsRegistry initialized: {len(self.stops_by_id)} stops, "
            f"{len(self.landmarks)} landmarks, {len(self.exact_mr_map)} MR exact keys, "
            f"{len(self.exact_en_map)} EN exact keys, {len(self.fuzz_choices)} fuzz targets."
        )

    def _merge_match(self, existing: StopMatch, sid: int, raw_name: str):
        # Do not pollute verified landmark hubs with random stops via shared aliases
        if existing.canonical_name in self.landmarks:
            return
        if sid not in existing.matched_station_ids:
            existing.matched_station_ids.append(sid)
        if raw_name not in existing.sample_stops and len(existing.sample_stops) < 4:
            existing.sample_stops.append(raw_name)

    def _add_fuzz_choice(self, key: str, target: StopMatch):
        if key not in self.fuzz_target_map and len(key) >= 3:
            self.fuzz_choices.append(key)
            self.fuzz_target_map[key] = target

    def resolve(self, place_query: str) -> Optional[StopMatch]:
        """
        Resolves colloquial user queries (Marathi, Hindi, English) to verified transit stops.
        Executes multi-tier resolution:
        1. Exact Normalized Devanagari & English lookup (0ms)
        2. Cleaned query lookup without postpositions (0ms)
        3. Substring containment in exact keys (0ms)
        4. RapidFuzz token match (< 2ms)
        """
        if not place_query or not place_query.strip():
            return None

        # Exclude lone generic transit tokens from matching
        raw_norm = self._normalize_key(place_query)
        clean_norm = self._clean_query(place_query)
        q = clean_norm or raw_norm
        if q in GENERIC_STOPWORDS or raw_norm in GENERIC_STOPWORDS or clean_norm in GENERIC_STOPWORDS:
            return None

        # Step 1: Direct exact match on normalized key
        if raw_norm in self.exact_mr_map:
            match = self.exact_mr_map[raw_norm]
            return self._clone_match(match, place_query)
        if raw_norm in self.exact_en_map:
            match = self.exact_en_map[raw_norm]
            return self._clone_match(match, place_query)

        # Step 2: Cleaned query (stripping postpositions like 'वरून', 'ला')
        if clean_norm and clean_norm != raw_norm:
            if clean_norm in self.exact_mr_map:
                match = self.exact_mr_map[clean_norm]
                return self._clone_match(match, place_query)
            if clean_norm in self.exact_en_map:
                match = self.exact_en_map[clean_norm]
                return self._clone_match(match, place_query)

        # Step 3: Substring containment (for queries >= 3 chars)
        q = clean_norm or raw_norm
        if len(q) >= 3:
            # Check landmarks first (matches landmark aliases contained within sentence)
            for lk, ldata in self.landmarks.items():
                aliases = [lk] + ldata.get("aliases_mr", []) + ldata.get("aliases_en", [])
                for a in aliases:
                    an = self._normalize_key(a)
                    if an and len(an) >= 4 and an not in GENERIC_STOPWORDS:
                        if an in q or q == an:
                            match = self.exact_mr_map.get(an) or self.exact_en_map.get(an)
                            if match:
                                return self._clone_match(match, place_query)

            # Check exact keys (only match if exact, or if the stop key is contained within a longer query phrase)
            for k, match in self.exact_mr_map.items():
                if len(k) >= 4 and (q == k or k in q):
                    return self._clone_match(match, place_query)

            for k, match in self.exact_en_map.items():
                if len(k) >= 4 and (q == k or k in q):
                    return self._clone_match(match, place_query)

        # Step 4: RapidFuzz Phonetic & Token Sort Fuzzy Search (< 2ms)
        if RAPIDFUZZ_AVAILABLE and len(q) >= 3:
            best = process.extractOne(
                q,
                self.fuzz_choices,
                scorer=fuzz.token_sort_ratio,
                score_cutoff=75
            )
            if best:
                matched_choice, score, _ = best
                match = self.fuzz_target_map.get(matched_choice)
                if match:
                    logger.info(f"[StopsRegistry] Fuzzy match '{q}' -> '{matched_choice}' (Score: {score})")
                    cloned = self._clone_match(match, place_query)
                    cloned.confidence_score = float(score) / 100.0
                    return cloned

        return None

    def _clone_match(self, match: StopMatch, original_query: str) -> StopMatch:
        return StopMatch(
            query_text=original_query,
            canonical_name=match.canonical_name,
            display_name_mr=match.display_name_mr,
            display_name_en=match.display_name_en,
            display_name=match.display_name,
            matched_station_ids=list(match.matched_station_ids),
            sample_stops=list(match.sample_stops),
            is_ambiguous=match.is_ambiguous,
            confidence_score=match.confidence_score
        )

    def get_localized_station_name(self, station_id: int, lang: str = "mr-IN") -> str:
        """Returns clean localized station name without directional artifacts for TTS."""
        st = self.stops_by_id.get(station_id)
        if not st:
            return f"थांबा {station_id}" if lang.startswith("mr") else f"Stop {station_id}"

        if lang.startswith("mr") or lang.startswith("hi"):
            name = st.get("name_mr") or st.get("name_en", "")
        else:
            name = st.get("name_en", "")

        # Clean any remaining (U)/(D) or numbered platforms
        name = re.sub(r'\s*\([UD]\)', '', name, flags=re.IGNORECASE)
        name = re.sub(r'\s+[12]\s*$', '', name)
        return name.strip()


# Global singleton instance
stops_registry = StopsRegistry()
