"""
Comprehensive Automated Test Suite for Marathi and Hindi Route Understanding & Language Consistency.
Verifies fixes for the 5 confirmed failures from real-time browser testing:
1. Marathi: 'मला दत्त मंदिरपासून ते नाशिक रोडला जायचं आहे.'
2. Marathi: 'हॅलो, मला दत्त मंदिर बस स्टॉपपासून ते आपलं मुंबई नाक्याला जायचं आहे.'
3. Marathi: 'मला दत्त मंदिरपासून नाशिक रोडला जाण्यासाठी कोणती बस उपलब्ध आहे?'
4. Marathi: 'दत्त मंदिरपासून शालीमारकडे कोणती बस जाते?'
5. Hindi: 'बस बंद कर देंगे।'
"""
import pytest
from backend.app.services.language_detector import language_detector
from backend.app.services.conversation_context import context_engine
from backend.app.services.route_engine import route_engine


class TestConfirmedFailuresBugFixes:
    """Verifies all five confirmed browser conversation bug fixes."""

    def test_bug_1_datta_mandir_to_nashik_road_with_te(self):
        """Bug 1: 'मला दत्त मंदिरपासून ते नाशिक रोडला जायचं आहे.'
        Must NOT truncate destination to 'ते'. Must resolve Datta Mandir -> Nashik Road."""
        inp = "मला दत्त मंदिरपासून ते नाशिक रोडला जायचं आहे."
        det = language_detector.detect(inp)
        assert det.language == "mr-IN"

        context_engine.clear_context("test_sess_bug1")
        res = context_engine.process_turn("test_sess_bug1", inp, language=det.language)

        assert res["handled_deterministically"] is True
        assert res["intent"] == "route_search"
        ctx = context_engine.get_context("test_sess_bug1")
        assert ctx is not None
        assert ctx.origin == "दत्त मंदिर"
        assert ctx.destination == "नाशिक रोड"
        assert "ते दरम्यान थेट किंवा जोडणी मार्ग आढळला नाही" not in res["response_text"]
        assert len(ctx.last_direct_routes) > 0
        assert "थेट बस मार्ग" in res["response_text"]
        assert "245EXP" in [r["rno"] for r in ctx.last_direct_routes] or "201" in [r["rno"] for r in ctx.last_direct_routes]

    def test_bug_2_colloquial_fillers_and_oblique_mumbai_naka(self):
        """Bug 2: 'हॅलो, मला दत्त मंदिर बस स्टॉपपासून ते आपलं मुंबई नाक्याला जायचं आहे.'
        Must strip 'हॅलो', 'बस स्टॉप', 'ते', 'आपलं', and normalize 'मुंबई नाक्या' to 'मुंबई नाका'."""
        inp = "हॅलो, मला दत्त मंदिर बस स्टॉपपासून ते आपलं मुंबई नाक्याला जायचं आहे."
        det = language_detector.detect(inp)
        assert det.language == "mr-IN"

        context_engine.clear_context("test_sess_bug2")
        res = context_engine.process_turn("test_sess_bug2", inp, language=det.language)

        assert res["handled_deterministically"] is True
        assert res["intent"] == "route_search"
        ctx = context_engine.get_context("test_sess_bug2")
        assert ctx is not None
        assert ctx.origin == "दत्त मंदिर"
        assert ctx.destination == "मुंबई नाका"
        assert "ते आपलं मुंबई" not in res["response_text"]
        assert len(ctx.last_direct_routes) > 0
        assert "201" in [r["rno"] for r in ctx.last_direct_routes]

    def test_bug_3_datta_mandir_to_nashik_road_with_jasathi(self):
        """Bug 3: 'मला दत्त मंदिरपासून नाशिक रोडला जाण्यासाठी कोणती बस उपलब्ध आहे?'
        Must resolve Datta Mandir -> Nashik Road without dropping destination."""
        inp = "मला दत्त मंदिरपासून नाशिक रोडला जाण्यासाठी कोणती बस उपलब्ध आहे?"
        det = language_detector.detect(inp)
        assert det.language == "mr-IN"

        context_engine.clear_context("test_sess_bug3")
        res = context_engine.process_turn("test_sess_bug3", inp, language=det.language)

        assert res["handled_deterministically"] is True
        assert res["intent"] == "route_search"
        ctx = context_engine.get_context("test_sess_bug3")
        assert ctx is not None
        assert ctx.origin == "दत्त मंदिर"
        assert ctx.destination == "नाशिक रोड"
        assert len(ctx.last_direct_routes) > 0
        assert "थेट बस मार्ग" in res["response_text"]

    def test_bug_4_datta_mandir_to_shalimar_routes(self):
        """Bug 4: 'दत्त मंदिरपासून शालीमारकडे कोणती बस जाते?'
        Must recognize 'शालीमार' (दीर्घ ई) and find direct CityLinc bus routes."""
        inp = "दत्त मंदिरपासून शालीमारकडे कोणती बस जाते?"
        det = language_detector.detect(inp)
        assert det.language == "mr-IN"

        context_engine.clear_context("test_sess_bug4")
        res = context_engine.process_turn("test_sess_bug4", inp, language=det.language)

        assert res["handled_deterministically"] is True
        assert res["intent"] == "route_search"
        ctx = context_engine.get_context("test_sess_bug4")
        assert ctx is not None
        assert ctx.origin == "दत्त मंदिर"
        assert ctx.destination == "शालीमार"
        assert len(ctx.last_direct_routes) > 0
        assert "मार्ग आढळला नाही" not in res["response_text"]
        assert "थेट बस मार्ग" in res["response_text"]

    def test_bug_5_hindi_verbal_inflection_and_termination(self):
        """Bug 5: 'बस बंद कर देंगे।'
        Must detect Hindi (hi-IN) with high confidence and terminate call politely in Hindi."""
        inp = "बस बंद कर देंगे।"
        det = language_detector.detect(inp)
        assert det.language == "hi-IN"
        assert det.confidence >= 0.80

        context_engine.clear_context("test_sess_bug5")
        res = context_engine.process_turn("test_sess_bug5", inp, language=det.language)

        assert res["handled_deterministically"] is True
        assert res["intent"] == "termination"
        assert res["is_terminated"] is True
        # Must respond in pure Hindi, NOT Marathi
        assert "सिटीलिंक नाशिक बस सेवा का उपयोग करने के लिए धन्यवाद" in res["response_text"]
        assert "अलविदा" in res["response_text"]
        assert "बाय" not in res["response_text"] or "अलविदा" in res["response_text"]


class TestPlaceResolutionIntegrity:
    """Verifies place resolution for key transit hubs and colloquial landmarks."""

    def test_datta_mandir_resolution(self):
        p1 = route_engine.resolve_place("दत्त मंदिर")
        assert 529 in p1.matched_station_ids
        assert 530 in p1.matched_station_ids
        assert p1.canonical_name == "datta mandir"

        p2 = route_engine.resolve_place("दत्त मंदिर बस स्टॉप")
        assert 529 in p2.matched_station_ids

        p3 = route_engine.resolve_place("दत्ता मंदिर")
        assert 529 in p3.matched_station_ids
        assert p3.canonical_name == "datta mandir"

    def test_mumbai_naka_resolution(self):
        p1 = route_engine.resolve_place("मुंबई नाका")
        assert 202 in p1.matched_station_ids or 887 in p1.matched_station_ids
        assert p1.canonical_name == "mumbai naka"

        p2 = route_engine.resolve_place("मुंबई नाक्याला")
        assert 202 in p2.matched_station_ids or 887 in p2.matched_station_ids

    def test_shalimar_resolution(self):
        p_ee = route_engine.resolve_place("शालीमार")
        assert p_ee.canonical_name == "shalimar"
        assert len(p_ee.matched_station_ids) > 0

        p_i = route_engine.resolve_place("शालिमार")
        assert p_i.canonical_name == "shalimar"
        assert len(p_i.matched_station_ids) > 0


class TestMultilingualConsistency:
    """Verifies that Hindi, Marathi, and English inputs produce matching language outputs."""

    def test_hindi_journey_search(self):
        inp = "मुझे दत्त मंदिर से नाशिक रोड जाना है"
        det = language_detector.detect(inp)
        assert det.language == "hi-IN"

        res = context_engine.process_turn("test_hi_1", inp, language=det.language)
        assert res["handled_deterministically"] is True
        assert "सीधी बसें" in res["response_text"]

        inp2 = "दत्ता मंदिर से नाशिक रोड जाना है।"
        det2 = language_detector.detect(inp2)
        assert det2.language == "hi-IN"
        res2 = context_engine.process_turn("test_hi_2", inp2, language=det2.language)
        assert res2["handled_deterministically"] is True
        assert "सीधी बसें" in res2["response_text"]

    def test_english_journey_search(self):
        inp = "How can I reach Shalimar from Datta Mandir?"
        det = language_detector.detect(inp)
        assert det.language == "en-IN"

        res = context_engine.process_turn("test_en_1", inp, language=det.language)
        assert res["handled_deterministically"] is True
        assert "Direct CityLinc routes" in res["response_text"]


class TestAcronymsAndSpacedAbbreviations:
    """Verifies that spaced and dotted transit acronyms (e.g. CBS, KBT, CCM) resolve seamlessly."""

    def test_cbs_spaced_devanagari_query(self):
        # User query from real voice session: "मला सी बी एस वरून निमानी जायचं आहे"
        res = context_engine.process_turn("test_cbs_1", "मला सी बी एस वरून निमानी जायचं आहे", language="mr-IN")
        assert res["handled_deterministically"] is True
        assert res["intent"] == "route_search"
        assert "Cbs ते Nimani" in res["response_text"] or "थेट बस मार्ग" in res["response_text"]

    def test_cbs_dotted_and_colloquial_variants(self):
        # Variants: सी.बी.एस., सी. बी. एस., सीव्हीएस, सीव्हीएसएस
        for variant in ["सी.बी.एस. वरून निमानी जायचं आहे", "सीव्हीएस वरून निमानी", "सीव्हीएसएस वरून निमानी", "cbs ते निमानी"]:
            res = context_engine.process_turn(f"test_cbs_var_{variant[:5]}", variant, language="mr-IN")
            assert res["handled_deterministically"] is True
            assert res["intent"] == "route_search"
            assert "थेट बस मार्ग" in res["response_text"]

    def test_kbt_circle_and_ccm_spaced_acronyms(self):
        res1 = context_engine.process_turn("test_kbt_cbs", "के बी टी सर्कल ते सी बी एस", language="mr-IN")
        assert res1["handled_deterministically"] is True
        assert res1["intent"] == "route_search"
        assert "KBT Circle" in res1["response_text"] or "केबीटी सर्कल" in res1["response_text"]

        res2 = context_engine.process_turn("test_ccm_nr", "सी सी एम ते नाशिक रोड", language="mr-IN")
        assert res2["handled_deterministically"] is True
        assert res2["intent"] == "route_search"
        assert "City Centre Mall" in res2["response_text"] or "सिटी सेंटर मॉल" in res2["response_text"]

        res3 = context_engine.process_turn("test_abb_nimani", "ए बी बी सर्कल ते निमानी", language="mr-IN")
        assert res3["handled_deterministically"] is True
        assert res3["intent"] == "route_search"
        assert "ABT Circle" in res3["response_text"] or "एबीबी" in res3["response_text"] or "एबीटी" in res3["response_text"]


class TestBilingualStopsRegistry:
    """Verifies bilingual dictionary indexing, RapidFuzz fuzzy resolution, and localized station announcements."""

    def test_marathi_stop_resolution(self):
        from backend.app.services.stops_registry import stops_registry
        
        # Test prominent landmarks
        cbs_match = stops_registry.resolve("सी बी एस")
        assert cbs_match is not None
        assert "सीबीएस" in cbs_match.display_name_mr
        assert 82 in cbs_match.matched_station_ids

        nimani_match = stops_registry.resolve("निमाणी")
        assert nimani_match is not None
        assert "निमाणी" in nimani_match.display_name_mr
        assert 691 in nimani_match.matched_station_ids

        # Test arbitrary Marathi station from 1,187 stops
        jehan = stops_registry.resolve("जहान सर्कल")
        assert jehan is not None
        assert 2 in jehan.matched_station_ids

    def test_rapid_fuzz_fuzzy_matching(self):
        from backend.app.services.stops_registry import stops_registry
        
        # Slight phonetic or ASR variations
        res = stops_registry.resolve("सीव्हीएसएस")
        assert res is not None
        assert "सीबीएस" in res.display_name_mr

        res2 = stops_registry.resolve("निम्मानी")
        assert res2 is not None
        assert "निमाणी" in res2.display_name_mr

    def test_station_name_localization(self):
        from backend.app.services.stops_registry import stops_registry
        
        # Marathi localization removes directional tags (U)/(D)
        name_mr = stops_registry.get_localized_station_name(82, "mr-IN")
        assert "(D)" not in name_mr and "(U)" not in name_mr


class TestConversationalAffirmationsAndFallbacks:
    """Verifies that affirmations with vocatives/honorifics ('हो, बरं सर') resolve deterministically."""

    def test_polite_affirmations(self):
        samples = ["हो.", "हो, बरं सर.", "बरं सर", "होय दादा", "ठीक आहे"]
        for s in samples:
            res = context_engine.process_turn(f"ack_{s[:4]}", s, language="mr-IN")
            assert res["handled_deterministically"] is True
            assert res["intent"] == "acknowledgment"
            assert "होय, सांगा" in res["response_text"]

    def test_polite_negations(self):
        samples = ["नाही.", "नाही सर", "नको"]
        for s in samples:
            res = context_engine.process_turn(f"neg_{s[:4]}", s, language="mr-IN")
            assert res["handled_deterministically"] is True
            assert res["intent"] == "negation"
            assert "ठीक आहे, काही अडचण नाही" in res["response_text"]


class TestIntercityOutOfDomainHandling:
    """Verifies that out-of-domain intercity queries (Pune, Mumbai, Delhi, etc.)
    inform the user that CityLinc only operates within Nashik and direct them to MSRTC ST stands,
    while local Nashik queries like 'मुंबई नाका' remain routed within Nashik."""

    def test_intercity_pune_query(self):
        inp = "ठीक आहे आणि जर का मला पुण्याला जायचं असेल तर…"
        res = context_engine.process_turn("test_intercity_pune", inp, language="mr-IN")
        assert res["handled_deterministically"] is True
        assert res["intent"] == "intercity_out_of_domain"
        assert "केवळ नाशिक शहर" in res["response_text"]
        assert "पुणे" in res["response_text"]
        assert "महामार्ग" in res["response_text"] or "सीबीएस" in res["response_text"]

    def test_intercity_delhi_query(self):
        inp = "मला दिल्लीला जायचं आहे."
        res = context_engine.process_turn("test_intercity_delhi", inp, language="mr-IN")
        assert res["handled_deterministically"] is True
        assert res["intent"] == "intercity_out_of_domain"
        assert "केवळ नाशिक शहर" in res["response_text"]
        assert "दिल्ली" in res["response_text"]
        assert "एसटी" in res["response_text"]

    def test_mumbai_naka_remains_local_while_mumbai_is_intercity(self):
        # 1. Local Mumbai Naka
        res_local = context_engine.process_turn("test_local_mn", "मला मुंबई नाका जायचंय.", language="mr-IN")
        assert res_local["intent"] == "route_search"
        assert "मुंबई नाका" in res_local["response_text"]

        # 2. Mumbai city (intercity)
        res_intercity = context_engine.process_turn("test_intercity_mum", "मला मुंबईला जायचं आहे.", language="mr-IN")
        assert res_intercity["intent"] == "intercity_out_of_domain"
        assert "मुंबई" in res_intercity["response_text"]
        assert "एसटी" in res_intercity["response_text"]

    def test_shirdi_and_malegaon_intercity(self):
        res_shirdi = context_engine.process_turn("test_shirdi", "शिर्डीसाठी कोणती बस आहे?", language="mr-IN")
        assert res_shirdi["intent"] == "intercity_out_of_domain"
        assert "शिर्डी" in res_shirdi["response_text"]

        res_malegaon = context_engine.process_turn("test_malegaon", "मालेगाव साठी बस आहे का?", language="mr-IN")
        assert res_malegaon["intent"] == "intercity_out_of_domain"
        assert "मालेगाव" in res_malegaon["response_text"]


class TestTelephonyTerminationAndConversationalFlow:
    """Verifies Marathi colloquial termination ('ठेवू', 'हा जी बस', Thanks -> No -> Exit),
    timing questions with 'केव्हा', and 'सी एस एम' alias for City Centre Mall."""

    def test_thanks_followed_by_no_terminates_gracefully(self):
        sid = "sess_thanks_no"
        context_engine.clear_context(sid)
        r1 = context_engine.process_turn(sid, "धन्यवाद.", language="mr-IN")
        assert r1["intent"] == "thanks"
        assert "आणखी काही मदत करू का" in r1["response_text"]

        r2 = context_engine.process_turn(sid, "नाही.", language="mr-IN")
        assert r2["intent"] == "termination"
        assert r2["is_terminated"] is True
        assert "बाय" in r2["response_text"]

    def test_thevu_and_marathi_phone_closure(self):
        closures = ["ठेवू।", "ठेवू", "ठेवू का", "फोन ठेवू", "हा जी बस", "बस एवढंच", "ओके बाय"]
        for c in closures:
            context_engine.clear_context(f"cl_{c[:3]}")
            res = context_engine.process_turn(f"cl_{c[:3]}", c, language="mr-IN")
            assert res["is_terminated"] is True, f"Failed for {c}"
            assert res["intent"] == "termination"

    def test_timing_with_kevha(self):
        sid = "sess_kevha"
        context_engine.clear_context(sid)
        context_engine.process_turn(sid, "केबीटी सर्कल ते पंचवटी", language="mr-IN")
        r_time = context_engine.process_turn(sid, "बस केव्हा आहे?", language="mr-IN")
        assert r_time["intent"] == "next_bus"
        assert ("पुढची बस" in r_time["response_text"]) or ("सर्व नियोजित बसेस निघून गेल्या आहेत" in r_time["response_text"])

    def test_csm_alias_for_ccm(self):
        sid = "sess_csm"
        context_engine.clear_context(sid)
        context_engine.process_turn(sid, "मी केबीटी सर्कलजवळ उभा आहे.", language="mr-IN")
        res = context_engine.process_turn(sid, "मी मला सी एस एम जायचं आहे.", language="mr-IN")
        assert res["intent"] == "route_search"
        assert "City Centre Mall" in res["response_text"] or "सिटी सेंटर मॉल" in res["response_text"]





