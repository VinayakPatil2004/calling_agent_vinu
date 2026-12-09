"""Regression checks for caller-phone privacy in rate-limit logs."""

import logging

import pytest

from backend.app.database.call_storage import CallStorageEngine
from backend.app.services.call_restriction_service import CallRestrictionService


def _service(tmp_path):
    storage = CallStorageEngine(db_path=tmp_path / "phone_log_redaction.db")
    service = CallRestrictionService(storage=storage)
    service.max_daily_calls = 3
    return service


def test_rate_limit_logs_mask_normalized_caller_phone(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="citylinc.call_restriction")
    raw_phone = "+919876543210"

    result = _service(tmp_path).check_daily_call_limit(raw_phone=raw_phone)

    assert result.allowed is True
    assert result.remaining_calls == 3
    assert raw_phone not in caplog.text
    assert "+91XXXXXX3210" in caplog.text
    assert "Connected today = 0/3" in caplog.text


def test_invalid_phone_diagnostic_does_not_log_caller_digits(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="citylinc.call_restriction")
    raw_phone = "+14155552671"

    result = _service(tmp_path).check_daily_call_limit(raw_phone=raw_phone)

    assert result.allowed is False
    assert result.status == "invalid_caller"
    assert raw_phone not in caplog.text
    assert "141555" not in caplog.text
    assert "invalid caller identity" in caplog.text


@pytest.mark.asyncio
async def test_connected_call_invalid_phone_log_keeps_call_id_only(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="citylinc.call_restriction")
    raw_phone = "+14155552671"
    call_id = "privacy-check-call-1"

    result = await _service(tmp_path).register_connected_call(
        provider_call_id=call_id,
        raw_phone=raw_phone,
    )

    assert result.allowed is False
    assert result.status == "invalid_caller"
    assert call_id in caplog.text
    assert raw_phone not in caplog.text
    assert "141555" not in caplog.text
