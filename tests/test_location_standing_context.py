"""
Regression tests for conversational current location declarations, standing verb markers,
and multi-turn origin resetting.
Ensures that stating current location after an already-completed route does NOT
treat the new location as a destination from the previous origin.
"""
import pytest
from backend.app.services.conversation_context import context_engine


def test_user_reported_kbt_standing_flow():
    """
    Exact recreation of user's session:
    Turn 1: 'मला सी बी एस वरून निमानी जायचं आहे.' -> Route 301 CBS to Nimani
    Turn 2: 'मी आता केबीटी सर्कलजवळ उभा आहे.' -> Recognizes current location, asks where to go (NOT CBS to KBT!)
    Turn 3: 'आता केबीटी सर्कल तेवढं उभा आहे फक्त.' -> Retains current location KBT
    Turn 4: 'वर नाही आहे, मी केबीटी सर्कलवर उभा आहे आता, माझे करंट लोकेशन केबीटी सर्कल आहे.' -> Location KBT
    Turn 5: 'मला निमाणी जायचं आहे.' -> Routes from KBT Circle to Nimani (NOT from CBS!)
    """
    sid = "test_user_reported_kbt_flow"

    # Turn 1: Search CBS to Nimani
    t1 = context_engine.process_turn(sid, "मला सी बी एस वरून निमानी जायचं आहे.", "mr-IN")
    assert t1["intent"] == "route_search"
    assert "सीबीएस" in t1["response_text"] and "निमाणी" in t1["response_text"]
    ctx = context_engine.get_context(sid)
    assert ctx.route_search_completed is True

    # Turn 2: User states they are standing near KBT circle
    t2 = context_engine.process_turn(sid, "मी आता केबीटी सर्कलजवळ उभा आहे.", "mr-IN")
    assert t2["intent"] == "location_declaration"
    assert "समजले, तुम्ही सध्या केबीटी सर्कल" in t2["response_text"]
    assert "सीबीएस ते केबीटी सर्कल" not in t2["response_text"]
    assert ctx.destination is None
    assert "kbt" in (ctx.origin or "").lower()

    # Turn 3: User clarifies they are only standing at KBT circle
    t3 = context_engine.process_turn(sid, "आता केबीटी सर्कल तेवढं उभा आहे फक्त.", "mr-IN")
    assert t3["intent"] == "location_declaration"
    assert "केबीटी सर्कल" in t3["response_text"]
    assert "सीबीएस ते केबीटी सर्कल" not in t3["response_text"]

    # Turn 4: Compound clarification
    t4 = context_engine.process_turn(sid, "वर नाही आहे, मी केबीटी सर्कलवर उभा आहे आता, माझे करंट लोकेशन केबीटी सर्कल आहे.", "mr-IN")
    assert t4["intent"] == "location_declaration"
    assert "केबीटी सर्कल" in t4["response_text"]
    assert "सीबीएस ते केबीटी सर्कल" not in t4["response_text"]

    # Turn 5: User supplies destination
    t5 = context_engine.process_turn(sid, "मला निमाणी जायचं आहे.", "mr-IN")
    assert t5["intent"] == "route_search"
    assert "केबीटी सर्कल" in t5["response_text"] and "निमाणी" in t5["response_text"]
    assert "सीबीएस" not in t5["response_text"].split("ते")[0]


def test_multilingual_standing_markers():
    """Verify Hindi and English standing declarations."""
    # Hindi
    sid_hi = "test_standing_hi"
    t_hi = context_engine.process_turn(sid_hi, "मैं अभी केबीटी सर्कल पर खड़ा हूँ", "hi-IN")
    assert t_hi["intent"] == "location_declaration"
    assert "केबीटी सर्कल" in t_hi["response_text"]

    # English
    sid_en = "test_standing_en"
    t_en = context_engine.process_turn(sid_en, "I am standing at KBT Circle", "en-IN")
    assert t_en["intent"] == "location_declaration"
    assert "KBT Circle" in t_en["response_text"]


def test_standing_with_destination_in_single_sentence():
    """Verify single sentence with both standing location and destination routes immediately."""
    sid = "test_standing_and_dest_single"
    t = context_engine.process_turn(sid, "मी आता केबीटी सर्कलजवळ उभा आहे, मला निमाणीला जायचं आहे", "mr-IN")
    assert t["intent"] == "route_search"
    assert "केबीटी सर्कल" in t["response_text"] and "निमाणी" in t["response_text"]
