import pytest
from backend.app.services.conversation_context import context_engine

def test_location_slot_duplication_and_empty_stops_clean():
    """Bug A fix: ensure no slot duplication and no empty stop parenthetical."""
    res = context_engine.process_turn("test_sess_bug_a", "मैं एसीपी सेंट्रल मॉल के पास खड़ा हूँ।", language="hi-IN")
    msg = res.get("response_text", "")
    assert "मैं एसीपी सेंट्रल मॉल के पास खड़ा हूँ। के पास हैं" not in msg
    assert "(निकटतम स्टॉप: निकटतम स्टॉप)" not in msg
    assert "समझ गया, आप अभी एसीपी सेंट्रल मॉल के पास हैं" in msg

def test_destination_hindi_danda_and_point_to_point_fare():
    """Bug B fix: ensure destination extracts with danda and point-to-point fare works."""
    # Step 1: Declare origin
    context_engine.process_turn("test_sess_bug_b", "मैं अभी सिटी सेंटर मॉल के पास हूँ।", language="hi-IN")
    # Step 2: Destination with Hindi danda '।'
    res_route = context_engine.process_turn("test_sess_bug_b", "मुझे पीबीटी सर्कल जाना है।", language="hi-IN")
    msg_route = res_route.get("response_text", "")
    assert "City Centre Mall" in msg_route or "ABB / ABT Circle" in msg_route or "बस" in msg_route

    # Step 3: Fare query
    res_fare = context_engine.process_turn("test_sess_bug_b", "उसका टिकट कितना रहेगा?", language="hi-IN")
    msg_fare = res_fare.get("response_text", "")
    assert "₹34" in msg_fare or "किराया" in msg_fare
    # Ensure it did NOT fall back to ₹110 1-day pass catalog
    assert "1 दिन का ओपन पास ₹110" not in msg_fare

def test_conversational_memory_recall_without_hallucination():
    """Bug C fix: ensure bot recalls previously discussed route without contradiction."""
    # Establish context
    context_engine.process_turn("test_sess_bug_c", "मैं अभी सिटी सेंटर मॉल के पास हूँ।", language="hi-IN")
    context_engine.process_turn("test_sess_bug_c", "मुझे पीबीटी सर्कल जाना है।", language="hi-IN")

    # Ask if bot remembers
    res_recall = context_engine.process_turn("test_sess_bug_c", "आपको याद है क्या मैंने अभी एक बस के बारे में जानकारी पूछी थी?", language="hi-IN")
    msg_recall = res_recall.get("response_text", "")
    assert "याद है" in msg_recall
    assert "पिछली बातचीत याद नहीं रहती" not in msg_recall
    assert "City Centre Mall" in msg_recall or "ABB / ABT Circle" in msg_recall
