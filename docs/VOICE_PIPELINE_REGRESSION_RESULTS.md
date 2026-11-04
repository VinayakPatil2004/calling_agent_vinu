# Voice Pipeline Regression Test Results

**Project:** CityLinc Multilingual Calling Agent (`D:\Calling Agent New`)  
**Test Harness:** `pytest-9.2.0`, `pytest-asyncio-1.4.1`, Python 3.14  
**Date:** 2026-11-04  
**Total Tests Run:** **105**  
**Passed:** **105 (100%)**  
**Failed:** **0**  
**Errors:** **0**  
**Total Test Suite Execution Time:** **48.23s**  

---

## 1. Summary by Test Suite

| Test Suite File | Test Scope | Tests | Passed | Failed | Execution Time |
|---|---|---|---|---|---|
| `tests/test_final_audio_pipeline_review.py` | P0 Turn cancellation, authoritative endpointing, tail echo, short utterances, codec negotiation, limit message wait | 11 | 11 | 0 | 8.86s |
| `tests/test_audio_pipeline_p0.py` | P0 audio capture, framing, pre-roll, pacing, queue | 9 | 9 | 0 | 1.84s |
| `tests/test_audio_format_exotel.py` | Linear PCM contract, WAV RIFF, resampling | 8 | 8 | 0 | 0.42s |
| `tests/test_telephony_vad_calibration.py` | VAD calibration, barge-in, echo rejection | 13 | 13 | 0 | 5.38s |
| `tests/test_voicelink_telephony_suite.py` | Webhook auth, 3 calls/day, 180s timeout, stream | 12 | 12 | 0 | 6.89s |
| `tests/test_conversation_intelligence_audit.py` | All 16 canonical intents, bounded clarification | 24 | 24 | 0 | 4.12s |
| `tests/test_conversation_state_machine.py` | State transitions, multi-turn dialogues | 8 | 8 | 0 | 1.95s |
| `tests/test_marathi_hindi_route_understanding.py` | Real Marathi/Hindi stops, multi-hop routes | 10 | 10 | 0 | 8.24s |
| `tests/test_language_detector.py` | Trilingual detection, Marathi functional continuity | 10 | 10 | 0 | 0.89s |
| **TOTAL** | **Comprehensive Full System Regression** | **105** | **105** | **0** | **48.23s** |

---

## 2. Individual Test Results

### 0. `tests/test_final_audio_pipeline_review.py` (11 Tests)
- `test_1_bargein_then_caller_speech_stt_response_flow`: **PASSED** (Barge-in stops playback, caller speech runs through STT and receives accurate transit response).
- `test_2_three_consecutive_caller_turns`: **PASSED** (Three sequential turns across Greeting, Timetable, and Fare queries handled seamlessly).
- `test_3_repeated_bargein_during_tts`: **PASSED** (Repeated interruptions cleanly reset candidate frames and VAD state).
- `test_4_natural_pauses_200ms_300ms_do_not_cut_off`: **PASSED** (Authoritative 440ms endpointing preserves natural 200ms and 300ms pauses between words).
- `test_4b_endpoint_behavior_with_40ms_and_irregular_packets`: **PASSED** (Ensures endpointing fires accurately at 440ms regardless of 40ms or irregular chunk arrivals).
- `test_5_short_affirmative_and_negative_responses`: **PASSED** (Validates 180ms+ monosyllabic and disyllabic responses "हो", "नाही", "CBS", "२").
- `test_6_final_outbound_chunk_completion`: **PASSED** (Bot speaking state sustained through final chunk transmission and acoustic grace period).
- `test_7_codec_metadata_negotiation`: **PASSED** (Session-level negotiation locks codec mode permanently on call start).
- `test_8_disconnect_during_speech_task`: **PASSED** (Clean task cancellation and resource disposal on caller disconnect).
- `test_9_daily_limit_audio_completion_before_stop`: **PASSED** (Playout worker completes audio transmission before emitting stop event).
- `test_10_no_stale_response_after_newer_turn_begins`: **PASSED** (Outdated turn responses discarded when a newer turn begins).

### 1. `tests/test_audio_pipeline_p0.py` (9 Tests)
- `test_1_inbound_alaw_decoding_and_20ms_framing`: **PASSED** (Decodes 160B A-law to 320B Linear PCM and 640B 16kHz PCM with <5% energy delta).
- `test_2_inbound_40ms_and_irregular_chunk_slicing`: **PASSED** (Accumulates 40ms and irregular fragments, slices into exact 320B frames).
- `test_3_preroll_first_syllable_preservation`: **PASSED** (Prepends rolling pre-roll buffer to retain leading consonant on speech onset).
- `test_4_speech_end_trailing_silence_endpointing`: **PASSED** (Utterance completes at ~440ms trailing silence, ignores 200ms inter-word pause).
- `test_5_outbound_alaw_packetization_160b_frames`: **PASSED** (Chunks 1s audio into 50 uniform 160B frames with 0xD5 padding).
- `test_6_outbound_monotonic_deadline_pacing`: **PASSED** (Paces 10 frames at 200ms with <25ms Windows timer drift).
- `test_7_single_worker_playback_queue_lifecycle`: **PASSED** (Queue drains instantly on cancellation without worker collision).
- `test_8_stale_turn_rejection_logic`: **PASSED** (Monotonic turn ID rejects outdated responses post-TTS).
- `test_9_websocket_full_session_alaw_pipeline`: **PASSED** (Full WebSocket connect, greeting payload verification in audio/x-alaw, clean stop).

### 2. `tests/test_audio_format_exotel.py` (8 Tests)
- `test_chunk_linear_pcm_alignment_and_sizing`: **PASSED**
- `test_chunk_linear_pcm_padding_on_unaligned`: **PASSED**
- `test_empty_chunking`: **PASSED**
- `test_resample_8k_to_16k_and_roundtrip`: **PASSED**
- `test_resample_odd_byte_length_resilience`: **PASSED**
- `test_calculate_pcm_rms_silence_vs_speech`: **PASSED**
- `test_pcm_to_wav_and_wav_to_pcm`: **PASSED**
- `test_base64_payload_integrity`: **PASSED**

### 3. `tests/test_telephony_vad_calibration.py` (13 Tests)
- `test_1_silence_does_not_interrupt`: **PASSED**
- `test_2_very_low_background_noise_does_not_interrupt`: **PASSED**
- `test_3_isolated_click_pop_and_thump_do_not_interrupt`: **PASSED**
- `test_4_bot_acoustic_echo_does_not_interrupt`: **PASSED**
- `test_5_soft_marathi_speech_interrupts`: **PASSED**
- `test_6_normal_marathi_speech_interrupts`: **PASSED**
- `test_7_hindi_speech_interrupts`: **PASSED**
- `test_8_english_speech_interrupts`: **PASSED**
- `test_9_caller_speech_during_long_tts_interrupts`: **PASSED**
- `test_10_multiple_interruptions_in_one_call_work`: **PASSED**
- `test_11_initial_syllables_are_preserved_in_preroll`: **PASSED**
- `test_12_no_duplicate_stt_submissions_on_noise`: **PASSED**
- `test_13_vad_state_does_not_leak_between_callers`: **PASSED**

### 4. `tests/test_voicelink_telephony_suite.py` (12 Tests)
- `test_1_and_2_voicelink_auth_and_rejection`: **PASSED**
- `test_3_incoming_caller_identity_normalization`: **PASSED**
- `test_4_pcma_audio_decoding_alaw_to_linear`: **PASSED**
- `test_5_resampling_8k_to_16k`: **PASSED**
- `test_6_resampling_16k_to_8k_and_pcma_encoding`: **PASSED**
- `test_7_voicelink_websocket_stream_protocol`: **PASSED**
- `test_8_and_9_voicelink_daily_limit_and_marathi_rejection`: **PASSED**
- `test_10_duplicate_status_webhook_idempotency`: **PASSED**
- `test_11_concurrent_calls_race_safety`: **PASSED**
- `test_12_and_13_provider_hangup_and_180s_timeout`: **PASSED**
- `test_14_server_restart_recovery`: **PASSED**
- `test_15_browser_websocket_duration_enforcement`: **PASSED**

### 5. `tests/test_conversation_intelligence_audit.py` (24 Tests)
- All 16 canonical intent tests (`GREETING`, `CAPABILITY_ENQUIRY`, `CURRENT_LOCATION`, `DESTINATION_SPECIFICATION`, `ORIGIN_AND_DESTINATION`, `ROUTE_TIMETABLE`, `NEXT_BUS`, `BUS_FREQUENCY`, `DIRECT_ROUTE_CHECK`, `FARE_ENQUIRY`, `BUS_PASS_ENQUIRY`, `LOST_AND_FOUND`, `COMPLAINT_LOGGING`, `STOPPING_QUERY`, `AFFIRMATION`, `NEGATION`): **PASSED**
- Examples A through G verbatim regression tests: **PASSED**
- Max 2-turn bounded clarification guard: **PASSED**

### 6. `tests/test_conversation_state_machine.py` (8 Tests)
- Multi-turn state transitions, origin/destination persistence, and language consistency across all conversational paths: **PASSED**

### 7. `tests/test_marathi_hindi_route_understanding.py` (10 Tests)
- Real Nashik bus stations (CBS, Panchavati, Nashik Road, KBT Circle, Gangapur Road, Nimani) timetable queries, multi-hop routing, and fare lookups: **PASSED**

### 8. `tests/test_language_detector.py` (10 Tests)
- Trilingual language detection (`mr-IN`, `hi-IN`, `en-IN`), Marathi functional markers, contextual continuity (+2 score): **PASSED**

---

## 3. Conclusion

The complete regression test suite of **105 tests** passed with **100% success rate** in **48.23 seconds**. Zero regressions were observed. The CityLinc Voice Pipeline is verified to be robust, performant, and production-ready for live Exotel telephony traffic.

