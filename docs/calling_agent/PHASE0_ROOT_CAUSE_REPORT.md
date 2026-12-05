# CityLinc Calling Agent — Phase 0 Root Cause Investigation Report

> **Date:** 2026-12-04  
> **Scope:** Strictly read-only root-cause audit of three critical production issues across the Voice Orchestration, Intent/Context Engine, and Call Storage / Session Synchronization layers.  
> **Non-Modification Guarantee:** Zero application code, live database records (`data/call_records.db`, Supabase PostgreSQL), or `.env` configuration files were altered during Phase 0. All reproductions used read-only SQLite URIs, isolated temporary databases, and in-memory `context_engine` invocations.

---

## Executive Summary

| Problem Area | Severity | Primary Confirmed Root Causes | Immediate Operational Impact |
| :--- | :---: | :--- | :--- |
| **1. Excessively Long Voice Responses** | **HIGH** | Unpaired `speech_text` fallback to verbose `msg` in `conversation_context.py`; hardcoded policy handlers shadowing shorter `citylinc_policies.json` answers; un-capped word expansion in `number_formatter.py`; zero post-generation length caps; monolithic 2500-char TTS calls; `latency_ms` measured after playback finishes | Spoken replies reach **271–405 chars (42–68 words)** across `mr-IN`, `hi-IN`, `en-IN` (~15–28s audio); inflated `24,255–24,997ms` turn latency logs; cross-language speech bug on Hindi `next_bus` |
| **2. Wrong Intent & Repetition** | **CRITICAL** | First-match heuristic `detect_intent()` with zero confidence scoring; standalone `"झाले"`/`"झालं"`/`"कट"` triggers false call hangup; `location_declaration` wipes prior `destination`; `HybridPolicyEngine` score `0.60–0.69` drops to Step 10 pass-tariff dump; near-zero Roman Marathi/Hinglish support (`ambient_noise` silence); no general repetition detector | Mid-call hangups on `"उशीर झाला"` / `"पैसे कट झाले"`; `"बस पास बदलण्याची परमिशन नाही."` dumps pass prices; `"tikit kiti ahe?"` silently dropped; verbatim script loops |
| **3. Database Sync & Stuck Records** | **CRITICAL** | Core lifecycle methods never call `_sync_to_postgres()`; Postgres missing 11 of 16 SQLite tables; `record_incoming_attempt()` inserts `'initiated'` even on pre-check rejection; `websocket_routes.py` skips disconnect when `caller_phone is None`; duplicate timers; `start_watchdog_loop()` and `session_janitor.start()` never started | **37** calls stuck as `'initiated'`; **146** calls marked `'timeout'` (durations up to **175,167.77s / 48.6h**); **650** PG vs **403** SQLite `call_records`; **0** PG `daily_call_counters`; orphan PG `call_transcripts` |

---

## End-to-End Request-to-Response Flow (As Implemented)

```
Exotel / VoiceLink Inbound
  ├─ HTTP GET/POST /api/telephony/exotel/incoming (or /stream) [voicelink_routes.py:244-434]
  │    ├─ check_daily_call_limit() -> allowed OR rejected (3/day IST)
  │    ├─ record_incoming_attempt() [SQLite ONLY; runs EVEN WHEN REJECTED -> stuck 'initiated']
  │    └─ Pre-warms in-memory ConversationManager + ContextEngine
  │
  └─ WS /api/telephony/exotel/stream [voicelink_routes.py:589-1312]
       ├─ event="start" -> register_connected_call() -> SQLite ONLY (not Postgres)
       │    └─ Schedules process-local 180s timeout task (no distributed watchdog running)
       ├─ Audio VAD -> Sarvam STT (saaras:v4) -> normalize_stt_phonetics() -> language_detector
       ├─ context_engine.process_turn() [conversation_context.py:1885]
       │    ├─ detect_intent() -> Hardcoded branches OR Step 3C HybridPolicyEngine -> Step 10 fallback
       │    ├─ If handled_deterministically=False -> response_orchestrator.orchestrate() -> Gemini LLM
       │    └─ _response() -> speech_text = format_text_for_speech(speech_text or msg)
       ├─ maybe_create_voice_complaint() -> apply_voice_complaint_result()
       ├─ _play_text_to_caller(speech_text) -> SarvamTTSClient.synthesize() (monolithic, 2500c cap)
       └─ call_storage.save_turn() [SQLite + Postgres INSERT -> orphan if parent missing]
            └─ latency_ms = time.time() - playback_started_at (includes TTS + full playback!)
```

---

## Problem 1: Excessively Long Voice Responses

### 1.1 Observed Behavior
- Voice turns speak full written explanations, parenthetical bilingual translations, multi-tier tariff lists, disclaimers, and sample entity lists instead of crisp 15–20 word telephone answers.
- Production call logs in `data/call_records.db` show single-turn spoken outputs up to **370 chars** (`helpline_complaint`, `0b4f7604ae1dbf5a0375a9c9d8b51ac4`, before the server reload at `16:34 IST`) and **276 chars** (`fare` pass catalog across multiple calls), accompanied by logged latencies of **20,913–24,997 ms**.
- Multilingual parity defect: Hindi `next_bus` route-specific timetable queries speak Marathi (`mr-IN`) audio text with Hindi number words mixed in.

### 1.2 Reproduction Evidence (Controlled Non-Live Runs)
Executing `context_engine.process_turn()` across `mr-IN`, `hi-IN`, and `en-IN` reproduces the following spoken outputs passed to TTS:

| Case / Language | Intent | Raw `response_text` | Final `speech_text` | Exact Truncated Output Sample |
| :--- | :--- | :---: | :---: | :--- |
| `station_diff_mr` (`mr-IN`) | `station_difference` | 381c / 61w | **381c / 61w** | `जुने सीबीएस (मेळा बसस्थानक / Old CBS) हे सिटीलिंक स्थानिक नाशिक शहर बसेसचे मुख्य केंद्र आहे...` |
| `hospital_count_mr` (`mr-IN`) | `hospital_count` | 378c / 51w | **378c / 51w** | `सिटीलिंक अधिकृत ट्रॅन्झिट नोंदणीत एकूण 16 प्रमुख पडताळलेली रुग्णालये समाविष्ट आहेत...` |
| `senior_citizen_mr` (`mr-IN`) | `senior_citizen` | 291c / 40w | **291c / 40w** | `सिटीलिंक बसेसमध्ये ६५ वर्षे (65 years) व त्यावरील ज्येष्ठ नागरिकांसाठी...` |
| `pass_perm_mr` (`mr-IN`) | `fare` | 201c / 34w | **276c / 49w** | `सिटीलिंक बस पास दर: १ दिवसाचा ओपन पास एकशे दहा रुपये, ७ दिवस पाचशे तीस रुपये...` |
| `payment_modes_mr` (`mr-IN`) | `payment_modes` | 271c / 41w | **271c / 41w** | `होय, सिटीलिंक बसेसमध्ये सर्व वाहकांकडे (Conductors) इलेक्ट्रॉनिक तिकीट मशिनवर...` |
| `pass_rates_en` (`en-IN`) | `fare` | 141c / 22w | **271c / 42w** | `CityLinc pass fares: 1-Day One Hundred Ten rupees, 7-Day Five Hundred Thirty rupees...` |
| `service_hours_mr` (`mr-IN`) | `service_timing_night_bus` | 148c / 23w | **172c / 28w** | `...रात्री साडे अकरा वाजता पर्यंत... (साडे अकरा वाजता नंतर)...` (duplicate `वाजता`!) |
| `next_bus_hi` (`hi-IN`, `"मार्ग 202 अगली बस कब है?"`) | `next_bus` | 57c (Hindi) | **89c (Marathi leak!)** | `मार्ग दो सौ दो ची पुढची बस साढ़े पाँच बजे Nashik Road Depot येथून सुटेल.` |

### 1.3 Confirmed Root Causes & Affected Code Paths
1. **Default Fallback to Verbose `msg` in `_response()` (`backend/app/services/conversation_context.py:944-969`):**
   - `spoken_raw = speech_text if speech_text else msg` (line 957), followed by `format_text_for_speech(spoken_raw, lang)` (line 964).
   - Most deterministic branches omit `speech_text` completely: `payment_modes` (`2228-2234`), `luggage` (`2239-2245`), `senior_citizen` (`2250-2256`), `divyang` (`2261-2267`), `service_hours` (`2272-2278`), `station_difference` (`2283-2289`), `hospital_count` (`2550-2558`), `hospital_navigation` (`2663-2703`, up to 6 routes at line 2675), OD fare lookup (`3178-3199`), pass catalog/application fallbacks (`3071-3084`, `3169-3175`), and multi-hop/infeasible `route_search` (`1729-1735`, `1779-1827`).
   - `location_declaration` (`2352-2437`) sets `speech_msg = msg` (line 2435), speaking parenthetical nearest-stop lists.
   - **Confirmed Cross-Language Defect (`conversation_context.py:3008-3020`):** The route-number `next_bus`/`timetable` branch builds `spoken_txt_mr` strictly from `tt_res.message_mr` and passes `speech_text=spoken_txt_mr` even when `lang` is `"hi-IN"` or `"en-IN"`.
   - **Hardcoded Handlers Shadow Shorter Curated Policies:** `detect_intent()` routes `payment_modes`, `senior_citizen`, `station_difference`, etc. to lines `2228-2289` *before* Step 3C `hybrid_policy_engine.match()` (`2510`) can run; meanwhile Step 3C itself passes the full `policy_res.answer_text` (`113-232` raw chars) verbatim as `speech_text` (`2544`).
2. **Verbose Number Expansion & Regex Corruption (`backend/app/services/number_formatter.py:214-422`):**
   - `format_text_for_speech()` (`319-422`) expands every `₹` amount into multi-word strings (`₹2,100` -> `दोन हजार शंभर रुपये` / `Two Thousand One Hundred rupees`), swelling `pass_rates_en` by **+92% characters (141 -> 271c)** and `pass_perm_mr` by **+37% chars / +44% words (201 -> 276c)**.
   - Time regex `r'(\d{1,2}:\d{2})\s*(?:वाजता|बजे)?'` (line 371) misses Devanagari `५:३०` and expands `५:३० (5:30 AM) वाजल्यापासून` or `11:30 नंतर` into `"साडे अकरा वाजता नंतर"` (doubled `वाजता`).
   - `fare_service.format_fare_message()` (`backend/app/services/fare_service.py:113-145`) appends `(१ जानेवारी २०२३ तक्त्यानुसार अंदाजित; वाहकाकडे खात्री करावी)` inside strings consumed by `route_search` (`conversation_context.py:1656-1777`).
   - Phone numbers (`1800 233 0088`, `0253-2578500`) have no dedicated speech formatter; although `helpline_complaint` (`conversation_context.py:2200-2206`) was recently updated to omit phone numbers from `short_spoken`, `human_escalation` (`2213-2222`) still sets `speech_text=msg` containing `०२५३-२५७८५००`.
3. **Zero Post-Generation Length Enforcement in Orchestrator, LLM Clients, & Cleaners:**
   - `clean_text_for_voice()` (`backend/app/services/transit_tools.py:110-127`) strips markdown/emojis only; it does not remove parenthetical glosses/disclaimers or cap sentence/word count.
   - `GeminiClient.generate_response()` (`backend/app/integrations/llm/gemini_client.py:75-144`) asks for 15–20 words in `SYSTEM_PROMPTS` (`22-50`) but allows `maxOutputTokens: 180` (`115`) with no Python truncation; fallback (`143`) returns raw `knowledge_service.answer_query_locally()` whose `format_multi_route_summary()` (`citylinc_knowledge.py:611-620`) concatenates up to 3 route summaries (~450–600 chars).
   - `LLMClient` (`backend/app/integrations/llm/client.py:159`) permits `2 to 3 sentences` (`max_tokens: 150`), inconsistent with Gemini's 15–20 word target.
   - `ResponseOrchestrator.orchestrate()` (`response_orchestrator.py:82-302`) applies no word/character ceiling in Tier 1, Tier 2, or Tier 3.
4. **Monolithic TTS Synthesis & Playback Latency Inflation:**
   - `SarvamTTSClient.synthesize()` (`backend/app/integrations/sarvam/tts.py:98-313`) truncates only at **2500 characters** (`119-120`) and performs **no sentence segmentation or incremental streaming**; the full response goes in one HTTP POST (`5.0s` timeout, line `211`), preventing per-sentence hits in `DynamicTTSCache`.
   - `voice_complaints.py:181-207` (`append_ticket_confirmation`) correctly avoids reading `CMP-...` aloud, but concatenates `confirm_spoken` onto `speech_text` (`206`) on first report.
   - **Latency Measurement Bug (`backend/app/api/voicelink_routes.py:673,872-886`):** `playback_started_at = time.time()` is set *before* `_play_text_to_caller()` runs TTS synthesis and real-time paced WebSocket streaming (`stream_telephony_chunks_with_jitter_buffer`), and `latency_ms = round((time.time() - playback_started_at) * 1000, 1)` is computed *after* playback finishes (line `886`). Thus `latency_ms` logs TTS + full spoken audio duration (~24–25s on long scripts).
   - `webrtc_routes.py:334` also logs `saved_characters = len(response_text)` instead of `len(spoken_text)`.

### 1.4 Database & Log Evidence
Top `call_transcripts` entries in `data/call_records.db`:
- `0b4f7604ae...` Turn 3 (`helpline_complaint`): `bot_response=370c`, `speech_text=370c`, `latency_ms=24255.7` (prior to `16:34 IST` uvicorn reload; note Turn 4 repeated `303c` with `24997.6ms`).
- `b1c2959061...` Turn 5 (`fare`, `mr-IN`): `bot_response=201c`, `speech_text=276c`, `latency_ms=22342.5`.
- `e7e37051b8...` Turn 5 (`fare`, `mr-IN`): `bot_response=201c`, `speech_text=242c`, `latency_ms=20913.3`.

### 1.5 Hypotheses (Not Directly Observed Without Live Production Audio Timing)
- Monolithic strings >250 chars may exceed Sarvam's `5.0s` HTTP timeout (`tts.py:211`), triggering fallback to Edge-TTS / static chime and compounding perceived dead air.

### 1.6 Severity & Proposed Minimum-Scope Fix
- **Severity:** **HIGH** (degrades live telephony UX, causes dead air / barge-in collisions, inflates latency KPIs, and leaks Marathi audio on Hindi `next_bus`).
- **Minimum-Scope Fix:**
  1. Introduce a central `enforce_voice_brevity(text, lang, max_sentences=2, max_words=28)` sanitizer that strips parenthetical English/Marathi glosses, tariff/estimate disclaimers, and extra list items beyond top 2.
  2. Fix `conversation_context.py:3008-3020` to generate `spoken_txt` from `reply` in the active `lang` instead of hardcoded `tt_res.message_mr`.
  3. Provide concise `speech_text` (<=20 words) on `station_difference`, `payment_modes`, `senior_citizen`, `divyang`, `service_hours`, `hospital_count`, `location_declaration`, `human_escalation`, and Step 3C/Step 10 pass/fare branches; add optional currency compact mode for spoken multi-rate lists.
  4. Fix `voicelink_routes.py:886` so `latency_ms` tracks turn-to-first-audio-byte (STT + NLU + TTS synthesis before playback streaming) rather than post-playback wall time.
- **Verification Strategy:** Unit assertions across all intents in `mr-IN`/`hi-IN`/`en-IN` verifying `speech_text` language matches `lang` and word count <= 30w (with explicit voice-route checks in `tests/`), plus `pytest` voice pipeline regression.

---

## Problem 2: Wrong Intent & Repetition

### 2.1 Observed Behavior
- Live call `27c4374faedcea39c15c4b39bb851ac4` (`call_evaluations` score `1/5`, `critical_breakdown`):
  - Turn 4 (`"बस पास बदलण्याची परमिशन नाही."`) misclassified as `fare`, dumping full pass prices.
  - Turn 9 (`"माझा मोबाईल हरवला"`) failed intent routing (before recent lost-property fix) and received bus-pass renewal instructions.
- Live call `0b4f7604ae1dbf5a0375a9c9d8b51ac4` (`call_evaluations` score `3/5`, `partial_breakdown`):
  - Turn 4 repeated `"माझा मोबाईल हरवला."` and received a near-identical verbatim script loop.
- Historical evaluations (`b1c29590...`, `d39e6cb6...`) show empty responses (`ignore_playback` / silent drops), forgotten origin/destination slots, and meta-questions misclassified as stop names.

### 2.2 Reproduction Evidence (Controlled Non-Live Runs)
All defects below were reproduced verbatim by calling `context_engine.process_turn()`:

1. **Dispute/Constraint Misclassified as `fare` Pass Tariff Dump:**
   - Input: `"बस पास बदलण्याची परमिशन नाही."` (`mr-IN`) -> `intent='fare'`, `det=True` -> outputs full pass pricing (`₹110, ₹530, ₹2,100...`).
2. **False Call Termination on Delay / Payment Complaints:**
   - Input: `"बसला खूप उशीर झाला"` (`mr-IN`) -> `intent='termination'`, **`is_terminated=True`** -> immediately terminates call with `"बाय!"`.
   - Input: `"पैसे कट झाले तिकीट नाही आले"` (`mr-IN`) -> `intent='termination'`, **`is_terminated=True`** -> immediately terminates call (`"कट"` substring match).
3. **Turn-1 Language Keyword Hijack:**
   - Input: `"मला english school थांब्यावर जायचं आहे"` (`mr-IN`) -> `intent='language_choice_en'` -> flips session to English (`"Thank you! I am your CityLinc Nashik Voice Assistant..."`) and drops the route query.
4. **Slot Destruction (`location_declaration` Wipes `destination` & Re-Asks):**
   - Turn 0: `"मला नाशिक रोडला जायचंय"` -> `O=None, D='नाशिक रोड'` (asks for origin).
   - Turn 1: `"मी आता केबीटी सर्कल जवळ उभा आहे"` -> `intent='location_declaration'` -> **`O='Kbt Circle', D=None`** -> re-asks `"तुम्हाला कोठे जायचे आहे ते सांगा."`!
   - Also reproduced on `[p2_context_reset]`: Turn 0 sets `O='सीबीएस', D='नाशिक रोड'`; Turn 1 `"मी सीबीएस जवळ उभा आहे"` wipes `D=None`.
5. **General Repetition Loop & Query-as-Destination Corruption:**
   - `"माझा मोबाईल हरवला."` x2 in `context_engine` returns identical `helpline_complaint` text both turns (dedup only happens later in `voicelink_routes.py` / `websocket_routes.py` via `voice_complaints.py`, leaving all non-complaint intents unprotected).
   - `"सीधे सीबीएस चे तिकीट किती आहे?"` x2: Turn 0 sets `O='Cbs', D=None`; Turn 1 overwrites **`D='सीधे सीबीएस चे तिकीट किती आहे?'`** and replies `"तुम्ही आधीच त्या ठिकाणी आहात."`.
   - `"माझा मोबाईल हरवला"` -> Turn 1 `"हो"` (`acknowledgment`) ignores lost-mobile context and asks `"आपल्याला कोणत्या बस मार्गाची, वेळेची किंवा थांब्याची माहिती हवी आहे?"`.
6. **Roman Marathi / Hinglish Dropping, Misclassification & Swapped Origin:**
   - `"tikit kiti ahe?"` (`mr-IN`) -> **`intent='ambient_noise'`, `ignore_playback=True`, `reply=''`** (completely silenced!).
   - `"mazya bag bas madhe rahili"` (`mr-IN`) -> `intent='general'`, `det=False` (misses lost-property detection).
   - `"cbs te nashik road bus kadhi ahe"` -> `O='Nashik Road', D=None` (drops `cbs` and puts destination into `origin`).
   - `"mera mobile bus me kho gaya"` (`hi-IN`) -> `intent='general'`, `det=False` (fails to detect complaint).
   - `"kal subah first bus kab hai"` (`hi-IN`) -> **`intent='intercity_out_of_domain'`** (erroneously rejects valid city-bus timing query as intercity!).
   - `"bus madhe gpay chalel ka?"` -> `language_detector` returns `en-IN (0.83)`.

### 2.3 Confirmed Root Causes & Affected Code Paths
1. **First-Match Heuristic Pipeline with Zero Confidence (`backend/app/services/conversation_context.py:1140-1548`):**
   - `detect_intent()` returns immediately on the first regex/substring hit without scoring or ambiguity checks.
   - `TERMINATION_PATTERNS` (`41-56`) matches unanchored `"झाले"`/`"झालं"`/`"झाला"` (line `51`) and `"कट"` (line `50`), killing complaint turns like `"उशीर झाला"` or `"पैसे कट झाले"`.
   - `awaiting_language_selection` defaults to `True` (`70`); lines `1199-1206` perform `in t_choice` substring checks (`"english"`, `"मराठी"`, `"हिंदी"`), hijacking Turn-1 queries containing stop/school names (`"english school"`). After Turn 1, `language_locked` is auto-set to `True` (`1929-1932`), blocking genuine mid-call language switches at `2080-2093`.
2. **Policy Score Gap & Narrow Negative/Constraint Patterns (`backend/app/services/hybrid_policy_engine.py:59-72,560-945` & `conversation_context.py:2517,3096-3175`):**
   - `"बस पास बदलण्याची परमिशन नाही."` hits `has_genuine_pass_entity()` (`282/289`) -> `detect_intent` returns `"fare"`.
   - `COMPILED_NEGATIVE_INTENT_PATTERN` (`59-65`) and `COMPILED_NEGATIVE_PREFERENCE_PATTERN` (`68-72`) miss `"परमिशन नाही"`, `"परवानगी नाही"`, `"बदलण्याची"`, `"बदलता येत नाही"`, `"जास्त पैसे"`.
   - `HybridPolicyEngine.match()` scores `PASS_GENERAL_COUNTERS_016` at ~`0.616` (`< 0.70` threshold), so `handled_deterministically=False` (`939`). Step 3C (`conversation_context.py:2517`) skips it, and execution falls into Step 10 (`3096-3175`), hitting the unconditional **pass-tariff catalog dump** (`3169-3175`).
3. **Slot Destruction, Unused Fields, & Missing Repetition Detector (`conversation_context.py`):**
   - `SessionTransitContext` has no user-utterance history, asked-prompt tracking, or repeat-question detector (`repeat` at `1249` only catches `"परत सांगा"`/`"repeat"`, and `voice_complaints.py:229-242` only deduplicates active complaint calls).
   - `location_declaration` (`2380-2390`): when `has_standing_verb` is `True`, line `2384` is skipped and lines `2388-2389` unconditionally execute `ctx.destination = None`, wiping an already-declared destination and triggering re-ask (`2424/2430`).
   - `negation` (`2016-2039`) calls `clear_journey_context()`, erasing all slots (`origin`, `destination`, `selected_rno`, `active_policy_category`).
   - `acknowledgment` (`1992-2011`) ignores `active_policy_category` and repeatedly asks generic route/fare follow-ups.
   - `_extract_single_destination` / bare-stop fallback (`2914-2950`) can store an entire sentence into `ctx.destination` because `stops_registry.resolve()` (`stops_registry.py:283-319`) runs substring containment on full sentences, and overwrites `ctx.destination` even when `ctx.origin` and `ctx.destination` are already populated (`2945`).
4. **Roman Marathi / Hinglish & Language Detector Blindspots:**
   - `is_transit_relevant()` (`conversation_context.py:992-1138`) lacks Roman Marathi/Hinglish terms (`tikit`, `bhade`, `kiraya`, `kadhi`, `kuthe`, `kasa`, `madhe`, `varun`, `pasun`, `takrar`, `shikayat`, `kho gaya`, `rahili`), causing `detect_intent` (`1536-1537`) to classify genuine queries like `"tikit kiti ahe?"` as **`"ambient_noise"`** and drop them silently (`1937-1946`). (Note: in `websocket_routes.py:521-562` text mode, `ignore_playback` is unchecked so `reply=""` is returned!)
   - `_extract_origin_destination()` (`3660-3788`) misses Roman Marathi `te` / `pasun` / `varun` connectors (`"cbs te nashik road"` swaps `Nashik Road` into `origin`).
   - `language_detector.py:173` checks raw substring `"से"` inside Marathi words (`"पैसे"`, `"बसेस"`, `"कसे"`), adding `+3` to `hi_hits`; lines `63-77` omit Roman Marathi/Hinglish markers; `232` checks substring `"ahe"` (matches `"ahead"`).
   - `citylinc_knowledge.py:172` rewrites `"tell me about last bus"` into `"i need pass bus"`.
5. **Channel Context Desync (`voicelink_routes.py:844-857`, `rest_routes.py:187-213`):**
   - When `handled_deterministically=False`, `voicelink_routes.py` passes only `[ctx_session.last_response_text, caller_text]` to `response_orchestrator.orchestrate()` (losing earlier turns and structured slots because `conversation_manager` history is never populated during VoiceLink calls).
   - `POST /api/chat` (`rest_routes.py:187-213`) bypasses `context_engine.process_turn()` entirely.

### 2.4 Hypotheses (Unverified Without Full Replay of Historical Audio)
- In historical call `27c4374fae` (`16:20 IST`, Turn 9 `"माझा मोबाईल हरवला"`), `general` + pass-renewal output likely occurred before the lost-property patch (`16:34 IST` reload) or via LLM/policy fallback; today `"माझा मोबाईल हरवला"` resolves deterministically to `helpline_complaint`.

### 2.5 Severity & Proposed Minimum-Scope Fix
- **Severity:** **CRITICAL** (false hangups, silent drops on Roman Marathi, wiped destinations, and irrelevant tariff dumps on disputes).
- **Minimum-Scope Fix:**
  1. Tighten `TERMINATION_PATTERNS` (`conversation_context.py:50-51`) so `"झाले"`/`"झालं"`/`"झाला"` and `"कट"` only match whole goodbye phrases (and never grievance/delay/payment utterances).
  2. Guard Turn-1 `awaiting_language_selection` against stop/transit sentences (`"english school"`), preserve `ctx.destination` inside `location_declaration` unless explicitly changed, and forbid overwriting `ctx.destination` with raw sentences.
  3. Expand `COMPILED_NEGATIVE_INTENT_PATTERN` & `classify_voice_complaint` for permission/refusal/dispute/overcharge phrases (`"परमिशन नाही"`, `"बदलता येत नाही"`, `"जास्त पैसे"`), and stop Step 10 from dumping full pass rates when a pass-dispute/constraint is detected.
  4. Add Roman Marathi / Hinglish vocabulary to `is_transit_relevant()`, `detect_intent()`, `_extract_origin_destination` (`te`, `pasun`, `varun`), and `language_detector.py` (with word boundaries for `"से"` and `"ahe"`).
  5. Track recent `(normalized_query, intent, response_text)` on `SessionTransitContext` (`last_n_turns`) so consecutive identical queries return a concise varied acknowledgment + clarifying prompt instead of repeating verbatim.
- **Verification Strategy:** Add deterministic unit tests in `tests/` covering all 7 reproduced scenarios above (`उशीर झाला`, `पैसे कट झाले`, `english school`, `destination` preservation across `location_declaration`, `"बस पास बदलण्याची परमिशन नाही."`, `"tikit kiti ahe?"`, `"cbs te nashik road"`, and consecutive repeat turns) alongside existing `test_lost_property_vs_pass_intent.py`.

---

## Problem 3: Database Synchronization & Stuck Records

### 3.1 Observed Behavior (Read-Only Snapshot of `data/call_records.db` & Supabase PostgreSQL)

| Storage / Metric | SQLite (`data/call_records.db`) | Supabase PostgreSQL (`DATABASE_URL`) | Observed Anomaly |
| :--- | :---: | :---: | :--- |
| Tables initialized | **16 tables** | **5 tables** (`active_sessions`, `call_analytics`, `call_records`, `call_transcripts`, `daily_call_counters`) | **11 tables missing** in Postgres (`call_evaluations`, `complaints`, `admin_users`, `admin_audit_logs`, etc.) |
| `call_records` total | **403** | **650** | Completely diverged row counts (`+247` PG-only historical rows) |
| `call_transcripts` total | **91** | **489** | Orphan transcripts in PG whose parent `call_records` were never synced |
| `daily_call_counters` | **2** (`+91XXXXXX0079` = 3 on `2026-12-04`) | **0** | Rate-limit counters are **never replicated** to Postgres |
| `call_records` `status='initiated'` | **37 rows** (`stream_sid=NULL`, `connected_at=NULL`, `idempotency_key='init_*'`) | — | Includes real 2026-12-04 Exotel CallSids `920180f089d5...` and `749bd166a75c...` rejected at limit! |
| `call_records` `status='timeout'` | **146 rows** (`termination_reason='max_duration_180s'`) | — | 21 rows have corrupted durations `>305s`, **up to `175,167.77s` (~48.6 hours)**; avg **`13,378.6s`** |
| `active_sessions` / `REDIS_URL` | `0` rows (`SESSION_STORE_BACKEND=memory`) | `0` rows | Multi-worker session state & Redis disabled (`REDIS_URL` unset) |

### 3.2 Reproduction Evidence (Controlled Isolated Temp-DB Runs)
Running `CallStorageEngine(db_path=tmp_db)` and `CallRestrictionService` in an isolated temporary directory verified:
- **Repro A (Pre-check Limit Rejection Stuck as `'initiated'`):** Calling `record_incoming_attempt("call_rej_precheck", ch, cm, "2026-12-04")` followed by limit rejection (without termination update) leaves `('initiated', None, 'init_call_rej_precheck')`.
- **Repro B (Unconnected Carrier Busy/Failed Marked `'completed'`):** Calling `record_call_termination("call_rej_precheck", "unconnected_busy")` transitions `'initiated'` to **`('completed', 'unconnected_busy')`**.
- **Repro C (`rejected_limit` Idempotency Gap):** After `atomic_check_and_register_connected("call_rej_2", ..., max_limit=1)` returns `(False, 1, 'daily_limit_exceeded')` and stores `status='rejected_limit'`, re-calling `atomic_check_and_register_connected` checks only `in ('connected', 'completed', 'timeout')` (`call_storage.py:693`), omitting `'rejected_limit'`.
- **Repro D (Anonymous Web Session Stuck -> Multi-Day `timeout` Duration):** `register_connected_web_session("web_anon_1", "203.0.113.10")` inserts `('connected', 'IP:203.0.113.10', deadline)` (`300s`). Because `websocket_routes.py:629` skips `register_call_disconnect` when `caller_phone is None`, disconnecting leaves it `'connected'`; when later terminated (`max_duration_180s`) after downtime, `call_storage.py:815` calculates wall-clock delta `now_utc - connected_at` = **`301,032.3s` (`83.6 hours`)**.

### 3.3 Confirmed Root Causes & Affected Code Paths
1. **Broken & Incomplete SQLite -> PostgreSQL Dual-Write Architecture:**
   - **Silent Exception Swallowing (`backend/app/database/call_storage.py:47-56`):** `_sync_to_postgres()` executes synchronous SQLAlchemy transactions inside async handlers and hides errors at `logger.debug` (`55-56`).
   - **Core Lifecycle Never Replicated:** `_sync_to_postgres()` is only invoked in `record_call()` (`591`), `save_turn()` (`940`), `update_recording_url()` (`977`), and `update_call_metadata()` (`1025`). It is **absent** from `record_incoming_attempt()` (`625`), `atomic_check_and_register_connected()` (`656`, including `daily_call_counters` at `736` and `call_records` at `715`), `record_call_termination()` (`773`), and `save_call_evaluation()` (`1143`). Consequently, Postgres `call_records` misses Exotel/WebSocket calls while `update_call_metadata`/`update_recording_url` hit 0 rows and `save_turn` writes orphan `call_transcripts`.
   - **Schema Drift (`scripts/init_postgres_db.py:9-92` vs `call_storage.py:78-470`):** `init_postgres_db.py` creates only 5 tables; 11 SQLite tables do not exist in Supabase Postgres. Also `record_call()` (`578-604`) uses `INSERT OR REPLACE` in SQLite (regenerating `record_id` on collision) vs `ON CONFLICT DO UPDATE` in Postgres.
2. **Stuck `'initiated'` Call Records (`voicelink_routes.py`, `telephony_routes.py`, `call_storage.py`):**
   - `voicelink_routes.py:301` (`/incoming` & `/stream`) and `telephony_routes.py:99` (`/inbound`) call `record_incoming_attempt()` **even when `check_daily_call_limit()` returns `allowed=False`**, then hang up without setting `'rejected_limit'`. Real calls `920180f089d5` and `749bd166a75c` (`2026-12-04`) are stuck as `'initiated'` for this reason.
   - Inside WS `"start"` (`voicelink_routes.py:1003-1020`), rejection before `atomic_check_and_register_connected()` leaves pre-inserted `'initiated'` rows open; missing `CallSid` on HTTP generates synthetic `vl_<ms>` IDs (`280`) orphaned when WS/status uses real `CallSid`.
   - `record_call_termination()` (`call_storage.py:819`) treats every reason != `"max_duration_180s"` as `'completed'`, misclassifying `unconnected_busy`/`failed`/`no-answer` calls.
   - `recover_active_call_timeouts()` (`call_restriction_service.py:604`) only scans `status='connected'`; `'initiated'` rows are never expired.
3. **Corrupted `'timeout'` Records & Unstarted Watchdogs (`websocket_routes.py`, `call_restriction_service.py`, `main.py`):**
   - **Browser Disconnect Bug (`websocket_routes.py:629-635`):** `finally:` guards `register_call_disconnect()` with `if caller_phone and call_registered:`. Anonymous web sessions (`caller_phone=None`, registered at `167-184` with public/proxied IPs) never close on disconnect and get reaped later as `'timeout'`.
   - **Watchdog Never Started (`call_restriction_service.py:549-595`, `main.py:34-68`):** `start_watchdog_loop()` (`577`) is dead code never called by `main.py`. Only process-local `asyncio` timers exist, and `register_connected_call()` (`267-276`) schedules duplicate timers even when `status_code == "already_registered"`, causing multi-worker race hangups.
   - **Startup Recovery Clamping Bug (`call_restriction_service.py:617-624`):** Expired `'connected'` rows found on restart call `record_call_termination(..., "max_duration_180s")`, writing `now_utc - connected_at` (days/hours later -> up to `175,167.77s`) instead of capping at `deadline_at - connected_at`. Rows with `deadline_at IS NULL` are skipped permanently; `terminate_call_at_limit()` (`343`) hardcodes `"max_duration_180s"` even for 300s web sessions.
4. **Session Store Synchronization, Memory Leaks, & Shutdown Gaps (`session_store.py`, `conversation_manager.py`, `policy_broadcast.py`, `main.py`):**
   - `SESSION_STORE_BACKEND=memory` and `REDIS_URL=""` (`config.py:68,86`) leave multi-worker session sharing inactive.
   - `ConversationManager.get_or_create_session()` (`conversation_manager.py:40-53`) saves only on initial creation; subsequent `UnifiedSession.history` / `metadata` updates (`session_store.py:69-100`) are never written back to `SharedSQLiteSessionStore` / `RedisSessionStore`.
   - `session_janitor.start()` (`session_store.py:582`) is **never called anywhere in `backend/`**, leaving expired `InMemoryTTLSessionStore`, `active_sessions`, `ConversationManager.sessions`, and `ContextEngine.sessions`/`caller_memory` uncollected.
   - `RedisSessionStore.cleanup_expired()` (`476-478`) is a no-op returning `0` and never clears `_local_fallback`; `webrtc_routes.py:502-534` never deletes `session_store` / `context_engine` state on cleanup; `policy_broadcast.py:277,367-372,437` mutates `self.redis_client` without locking across listener reconnects and `publish_reload()`.
   - `main.py:64-68` shutdown skips cancelling active call timers or closing DB engines.

### 3.4 Hypotheses
- The `+247` extra rows in Postgres (`650` PG vs `403` SQLite) likely came from earlier test/staging runs against the same Supabase DB or historical runs that called `record_call()` directly, combined with a newer/reset local `data/call_records.db`.

### 3.5 Severity & Proposed Minimum-Scope Fix
- **Severity:** **CRITICAL** (corrupted analytics/SLA metrics, un-synced DBs, stale `'initiated'`/`'connected'` state, multi-worker race hazards).
- **Minimum-Scope Fix:**
  1. Fix pre-check rejections in `voicelink_routes.py` & `telephony_routes.py` so limit rejections either write `'rejected_limit'` atomically (`record_limit_rejection`) or transition `'initiated' -> 'rejected_limit'`/`'failed'` instead of staying `'initiated'`; fix `record_call_termination` so `unconnected_*` does not become `'completed'`.
  2. Fix `websocket_routes.py:629` (`if call_registered:` regardless of `caller_phone`) so anonymous web sessions close cleanly on disconnect.
  3. Clamp `duration_seconds` to `deadline_at - connected_at` for expired watchdog/startup recovery timeouts instead of `now_utc - connected_at`, expire stale `'initiated'` rows (>15 min) on startup, and skip scheduling duplicate timers when `status_code == "already_registered"`.
  4. Decide authoritative DB topology: either add missing `_sync_to_postgres` calls (with `logger.warning` + async offloading + `scripts/init_postgres_db.py` parity for all active tables) OR clearly gate dual-write sync so orphan `call_transcripts` are prevented; start `session_janitor.start()` and `call_restriction_service.start_watchdog_loop()` in `main.py` lifespan.
- **Verification Strategy:** Automated isolated SQLite + mocked-Postgres tests in `tests/` verifying pre-check rejection final status, anonymous WS disconnect closing `call_records`, startup recovery capped timeout duration, `already_registered` single-timer invariant, and cleanup janitor execution.

---

## Prioritized Remediation Plan (Recommended Execution Order)

| Priority | Phase | Target Scope | Why First |
| :---: | :---: | :--- | :--- |
| **P0** | **Phase 1** | **Problem 3 Lifecycle & Stuck Records** (`voicelink_routes.py`, `telephony_routes.py`, `websocket_routes.py`, `call_storage.py`, `call_restriction_service.py`, `main.py`) | Stops daily corruption (`initiated`/`timeout` inflation), fixes anonymous WS disconnect leak, enables watchdog/janitor, eliminates multi-worker duplicate hangups. |
| **P1** | **Phase 2** | **Problem 2 Intent, Slot Integrity & Repetition** (`conversation_context.py`, `hybrid_policy_engine.py`, `language_detector.py`, `citylinc_policies.json`) | Eliminates false call hangups (`उशीर झाला`), destination slot wiping, Roman Marathi/Hinglish silent drops, pass-dispute tariff dumps, and verbatim loops. |
| **P2** | **Phase 3** | **Problem 1 Voice Response Brevity & TTS** (`conversation_context.py`, `number_formatter.py`, `transit_tools.py`, `response_orchestrator.py`, `tts.py`, `voicelink_routes.py`) | Cuts TTS replies to <=20–25 spoken words across `mr-IN`/`hi-IN`/`en-IN`, fixes Hindi->Marathi `next_bus` speech leak, fixes `latency_ms` metric, improves TTS cache reuse. |
| **P3** | **Phase 4** | **PostgreSQL Dual-Write & Redis Convergence** (`call_storage.py`, `init_postgres_db.py`, `session_store.py`, `conversation_manager.py`) | Aligns SQLite/Supabase schema & lifecycle sync and persists mutated `UnifiedSession` turns for multi-worker Redis/SQLite parity. |

---

*End of Phase 0 Report. Awaiting explicit user approval before modifying any code, configuration, or database state.*
