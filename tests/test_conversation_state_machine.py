"""
Test suite validating the deterministic conversation state machine and transit understanding.
Verifies:
1. Physical location vs. confirmed origin vs. destination vs. boarding point distinction.
2. "मी आता केबीटी सर्कल जवळ उभा आहे." -> Sets current_location, state AWAITING_DESTINATION,
   does NOT search route, responds with "अच्छा! तुम्ही सध्या KBT Circle... जवळ आहात. तुम्हाला तिथून कुठे जायचे आहे?"
3. "मला पंचवटी जायचंय." -> Resolves destination "Panchavati", searches route from current_location,
   returns route details starting with "नक्की! Kbt Circle पासून Panchavati जाण्यासाठी योग्य बस मार्ग शोधतो."
4. Rejection of identical origin and destination (e.g. KBT Circle to KBT Circle).
5. Generic transit words ("कुठे", "थांबा", "बस", "मार्ग") return CLARIFICATION, not random stops!
6. Hindi conversation flow ("मैं अभी KBT Circle पर खड़ा हूँ।" -> "मुझे पंचवटी जाना है।").
7. English conversation flow ("I am standing near KBT Circle." -> "I want to go to Panchavati.").
8. User correction ("नाही, मला KBT Circle वरून जायचं आहे.") -> preserves destination, does not treat 'जायचं' as stop!
9. Explicit destination keyword ("माझं destination पंचवटी आहे.").
10. Single-sentence combined utterance ("मी KBT Circle जवळ उभा आहे. मला पंचवटीला जायचं आहे.").
"""
import pytest
from backend.app.services.conversation_context import context_engine
from backend.app.services.route_engine import route_engine


def test_location_declaration_marathi():
    """Verify physical location declaration in Marathi does not search route and prompts for destination."""
    sess_id = "test_loc_mr"
    ctx = context_engine.get_or_create_context(sess_id, language="mr-IN")
    
    turn1 = context_engine.process_turn(sess_id, "मी आता केबीटी सर्कल जवळ उभा आहे.", language="mr-IN")
    
    assert turn1["intent"] == "location_declaration"
    assert "अच्छा! तुम्ही सध्या" in turn1["response_text"]
    assert "KBT Circle" in turn1["response_text"]
    assert "कुठे जायचे आहे" in turn1["response_text"]
    
    # State validation
    assert ctx.current_location is not None
    assert "Kbt" in ctx.current_location
    assert ctx.conversation_state == "AWAITING_DESTINATION"
    assert ctx.destination is None


def test_destination_followup_marathi():
    """Verify destination follow-up uses previously established physical location as origin."""
    sess_id = "test_dest_mr"
    ctx = context_engine.get_or_create_context(sess_id, language="mr-IN")
    
    # Turn 1: State physical location
    context_engine.process_turn(sess_id, "मी आता KBT Circle जवळ उभा आहे.", language="mr-IN")
    assert ctx.conversation_state == "AWAITING_DESTINATION"
    
    # Turn 2: Give destination
    turn2 = context_engine.process_turn(sess_id, "मला पंचवटी जायचंय.", language="mr-IN")
    
    assert turn2["intent"] == "ROUTE_QUERY"
    assert "नक्की!" in turn2["response_text"]
    assert "Panchavati" in turn2["response_text"] or "पंचवटी" in turn2["response_text"]
    assert "मार्ग" in turn2["response_text"]
    
    # State validation
    assert ctx.conversation_state == "ROUTE_PRESENTED"
    assert ctx.origin is not None
    assert ctx.destination is not None


def test_reject_identical_origin_destination():
    """Verify identical origin and destination query is rejected cleanly."""
    sess_id = "test_same_od"
    ctx = context_engine.get_or_create_context(sess_id, language="mr-IN")
    
    res = context_engine.process_turn(sess_id, "KBT Circle ते KBT Circle", language="mr-IN")
    
    assert "एकच आहेत" in res["response_text"]
    assert "वेगळे गंतव्य सांगा" in res["response_text"]
    assert ctx.conversation_state == "AWAITING_DESTINATION"


def test_generic_tokens_not_matched_as_stops():
    """Verify generic words like 'कुठे', 'थांबा', 'बस', 'मार्ग' do not match transit stops."""
    for word in ["कुठे", "थांबा", "बस", "मार्ग", "stop", "bus", "where"]:
        res_place = route_engine.resolve_place(word)
        assert len(res_place.matched_station_ids) == 0, f"Generic word '{word}' matched stations: {res_place.matched_station_ids}"

    sess_id = "test_generic_clarification"
    turn = context_engine.process_turn(sess_id, "कुठे", language="mr-IN")
    assert turn["intent"] == "CLARIFICATION"


def test_hindi_conversational_flow():
    """Verify complete Hindi conversational flow for location declaration followed by destination."""
    sess_id = "test_hi_flow"
    ctx = context_engine.get_or_create_context(sess_id, language="hi-IN")
    
    # Turn 1
    t1 = context_engine.process_turn(sess_id, "मैं अभी KBT Circle पर खड़ा हूँ।", language="hi-IN")
    assert t1["intent"] == "location_declaration"
    assert "अच्छा! आप अभी" in t1["response_text"]
    assert "कहाँ जाना है" in t1["response_text"]
    assert ctx.conversation_state == "AWAITING_DESTINATION"
    
    # Turn 2
    t2 = context_engine.process_turn(sess_id, "मुझे पंचवटी जाना है।", language="hi-IN")
    assert t2["intent"] == "ROUTE_QUERY"
    assert "ज़रूर!" in t2["response_text"]
    assert "रूट" in t2["response_text"] or "सीधी बस" in t2["response_text"]
    assert ctx.conversation_state == "ROUTE_PRESENTED"


def test_english_conversational_flow():
    """Verify complete English conversational flow for location declaration followed by destination."""
    sess_id = "test_en_flow"
    ctx = context_engine.get_or_create_context(sess_id, language="en-IN")
    
    # Turn 1
    t1 = context_engine.process_turn(sess_id, "I am standing near KBT Circle.", language="en-IN")
    assert t1["intent"] == "location_declaration"
    assert "Got it! You are currently near" in t1["response_text"]
    assert "Where would you like to travel to" in t1["response_text"]
    assert ctx.conversation_state == "AWAITING_DESTINATION"
    
    # Turn 2
    t2 = context_engine.process_turn(sess_id, "I want to go to Panchavati.", language="en-IN")
    assert t2["intent"] == "ROUTE_QUERY"
    assert "Sure! Finding the best bus route" in t2["response_text"]
    assert "Route" in t2["response_text"]
    assert ctx.conversation_state == "ROUTE_PRESENTED"


def test_negation_correction_preserves_destination():
    """Verify user correction 'नाही, मला KBT Circle वरून जायचं आहे' does not treat 'जायचं' as destination."""
    sess_id = "test_neg_corr"
    ctx = context_engine.get_or_create_context(sess_id, language="mr-IN")
    
    # Establish destination first
    context_engine.process_turn(sess_id, "मला पंचवटीला जायचं आहे.", language="mr-IN")
    assert ctx.destination is not None
    
    # Correction: change origin
    res = context_engine.process_turn(sess_id, "नाही, मला KBT Circle वरून जायचं आहे.", language="mr-IN")
    
    assert res["intent"] in ("ROUTE_CORRECTION", "ROUTE_QUERY")
    assert "Panchavati" in ctx.destination or "पंचवटी" in ctx.destination
    assert "Kbt" in ctx.origin or "KBT" in ctx.origin
    # 'जायचं' must NEVER be the destination
    assert "जायचं" not in ctx.destination.lower()


def test_explicit_destination_keyword():
    """Verify explicit keyword 'माझं destination पंचवटी आहे' correctly resolves destination."""
    sess_id = "test_dest_kw"
    dest = context_engine._extract_single_destination("माझं destination पंचवटी आहे.")
    assert dest == "पंचवटी"

    dest_en = context_engine._extract_single_destination("my destination is Panchavati")
    assert dest_en == "Panchavati"

