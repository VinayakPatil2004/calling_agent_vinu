"""
Comprehensive test suite for Phase 5 Call Storage, Conversational Transcripts,
Audio Recording Callbacks, and Supervisor REST Dashboard.
"""
import pytest
from pathlib import Path
from fastapi.testclient import TestClient
from backend.app.main import app
from backend.app.database.call_storage import CallStorageEngine
from backend.app.services.timezone_utils import get_ist_business_date


@pytest.fixture
def temp_storage(tmp_path: Path):
    db_file = tmp_path / "test_records.db"
    return CallStorageEngine(db_path=db_file)


def test_schema_initialization_and_migration(temp_storage: CallStorageEngine):
    """Verifies that all required tables and upgraded columns exist."""
    conn = temp_storage._get_connection()
    try:
        cur = conn.cursor()
        # Verify call_transcripts table
        cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='call_transcripts';")
        assert cur.fetchone() is not None

        # Verify call_records columns
        cur.execute("PRAGMA table_info(call_records);")
        cols = {row["name"] for row in cur.fetchall()}
        assert "recording_url" in cols
        assert "stream_sid" in cols
        assert "detected_language" in cols
    finally:
        conn.close()


def test_turn_by_turn_persistence_and_retrieval(temp_storage: CallStorageEngine):
    """Verifies saving multiple conversational turns and retrieving them chronologically."""
    call_id = "test_call_flow_101"
    temp_storage.record_call(call_id, duration_seconds=42.0)
    
    # Save turns
    temp_storage.save_turn(
        call_id=call_id,
        turn_index=0,
        role="assistant",
        user_text="[Call Connected]",
        bot_response="नमस्कार! मी CityLinc नाशिक बस सेवेचा सहाय्यक आहे.",
        speech_text="नमस्कार! मी CityLinc नाशिक बस सेवेचा सहाय्यक आहे.",
        language="mr-IN",
        intent="greeting"
    )
    temp_storage.save_turn(
        call_id=call_id,
        turn_index=1,
        role="assistant",
        user_text="मला पंचवटी जायचे आहे.",
        bot_response="मार्ग 131 उपलब्ध आहे.",
        speech_text="मार्ग एकशे एकतीस उपलब्ध आहे.",
        language="mr-IN",
        intent="route_search",
        latency_ms=180.5
    )

    turns = temp_storage.get_call_transcripts(call_id)
    assert len(turns) == 2
    assert turns[0]["turn_index"] == 0
    assert turns[0]["role"] == "assistant"
    assert turns[1]["turn_index"] == 1
    assert turns[1]["user_text"] == "मला पंचवटी जायचे आहे."
    assert turns[1]["latency_ms"] == 180.5


def test_recording_url_update_and_metadata(temp_storage: CallStorageEngine):
    """Verifies updating carrier recording URL and stream metadata."""
    call_id = "test_call_rec_202"
    temp_storage.record_call(call_id, duration_seconds=25.0)

    # Update metadata
    temp_storage.update_call_metadata(call_id, stream_sid="sid_9988", detected_language="hi-IN")
    rec_url = "https://s3.ap-south-1.amazonaws.com/exotel-recordings/test_call_rec_202.mp3"
    temp_storage.update_recording_url(call_id, rec_url)

    details = temp_storage.get_call_details(call_id)
    assert details is not None
    assert details["stream_sid"] == "sid_9988"
    assert details["detected_language"] == "hi-IN"
    assert details["recording_url"] == rec_url


def test_dashboard_metrics_aggregation(temp_storage: CallStorageEngine):
    """Verifies KPI metrics calculation for live dashboard."""
    call_1 = "call_metric_1"
    call_2 = "call_metric_2"
    today = get_ist_business_date()

    temp_storage.record_call(call_1, duration_seconds=30.0)
    temp_storage.update_call_metadata(call_1, detected_language="mr-IN")

    temp_storage.record_call(call_2, duration_seconds=60.0)
    temp_storage.update_call_metadata(call_2, detected_language="hi-IN")

    metrics = temp_storage.get_dashboard_metrics()
    assert metrics["ist_date"] == today
    assert metrics["total_calls_today"] >= 2
    assert metrics["connected_calls_today"] >= 2
    assert metrics["total_duration_seconds"] >= 90.0
    assert "mr-IN" in metrics["languages"]
    assert "hi-IN" in metrics["languages"]


def test_rest_api_calls_and_recording_callback():
    """Verifies FastAPI REST endpoints for /calls, /calls/{id}, and /recording."""
    client = TestClient(app)

    # 1. Test recent calls endpoint
    res = client.get("/api/telephony/exotel/calls?limit=10")
    assert res.status_code == 200
    data = res.json()
    assert "metrics" in data
    assert "calls" in data

    # 2. Test recording webhook callback
    test_call_sid = "test_api_call_303"
    from backend.app.database.call_storage import call_storage
    call_storage.record_call(test_call_sid, duration_seconds=12.0)

    rec_res = client.post("/api/telephony/exotel/recording", json={
        "CallSid": test_call_sid,
        "RecordingUrl": "https://api.exotel.com/v1/recordings/test_api_call_303.mp3"
    })
    assert rec_res.status_code == 200
    assert rec_res.json()["status"] == "saved"

    # 3. Test call detail endpoint
    detail_res = client.get(f"/api/telephony/exotel/calls/{test_call_sid}")
    assert detail_res.status_code == 200
    call_data = detail_res.json()["call"]
    assert call_data["provider_call_id"] == test_call_sid
    assert "https://api.exotel.com" in call_data["recording_url"]
