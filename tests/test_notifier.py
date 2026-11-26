"""
Pytest suite for app/notifier.py.

No real webhook calls are made — requests.post is always mocked.
No personal data appears in this file.
"""

from __future__ import annotations

import logging
from unittest.mock import MagicMock, patch

import pytest
import requests

from app.config import Settings
from app.notifier import sanitize_detail, send_alert

# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _make_settings(webhook_url: str = "") -> Settings:
    return Settings(
        expa_mode="mock",
        expa_api_url="",
        expa_access_token="",
        expa_query_file="",
        expa_mapping_file="",
        llm_provider="none",
        llm_api_key="",
        llm_model="",
        alert_webhook_url=webhook_url,
        db_path="data/contacts.db",
        phone_hash_salt="test-salt",
    )


_SETTINGS_NO_HOOK = _make_settings()
_SETTINGS_WITH_HOOK = _make_settings(webhook_url="https://hooks.example.com/fake")


# ===========================================================================
# sanitize_detail
# ===========================================================================

class TestSanitizeDetail:
    def test_long_digit_sequence_redacted(self):
        result = sanitize_detail("Phone: 6281200000001 signup")
        assert "6281200000001" not in result
        assert "[REDACTED]" in result

    def test_exactly_7_digits_redacted(self):
        result = sanitize_detail("Code: 1234567 done")
        assert "1234567" not in result
        assert "[REDACTED]" in result

    def test_6_digits_not_redacted(self):
        """6-digit sequences (e.g. codes) should be preserved."""
        result = sanitize_detail("OTP: 123456 valid")
        assert "123456" in result

    def test_email_redacted(self):
        result = sanitize_detail("Contact user@example.com for details")
        assert "user@example.com" not in result
        assert "[REDACTED]" in result

    def test_multiple_emails_all_redacted(self):
        result = sanitize_detail("a@b.com and c@d.org both flagged")
        assert "a@b.com" not in result
        assert "c@d.org" not in result

    def test_plain_text_unchanged(self):
        result = sanitize_detail("Pipeline completed: reason=invalid_phone count=3")
        assert result == "Pipeline completed: reason=invalid_phone count=3"

    def test_empty_string_unchanged(self):
        assert sanitize_detail("") == ""

    def test_mixed_content_both_redacted(self):
        result = sanitize_detail("id=SIGNUP-001 phone=6281200000001 admin@acme.id")
        assert "6281200000001" not in result
        assert "admin@acme.id" not in result
        # Safe parts still present
        assert "id=SIGNUP-001" in result


# ===========================================================================
# send_alert — never raises
# ===========================================================================

class TestSendAlertNeverRaises:
    def test_does_not_raise_when_requests_raises_connection_error(self):
        with patch("app.notifier.requests.post", side_effect=requests.ConnectionError()):
            send_alert(_SETTINGS_WITH_HOOK, "Test", "detail")  # must not raise

    def test_does_not_raise_when_requests_raises_timeout(self):
        with patch("app.notifier.requests.post", side_effect=requests.Timeout()):
            send_alert(_SETTINGS_WITH_HOOK, "Test", "detail")

    def test_does_not_raise_when_webhook_returns_500(self):
        mock_resp = MagicMock()
        mock_resp.ok = False
        mock_resp.status_code = 500
        with patch("app.notifier.requests.post", return_value=mock_resp):
            send_alert(_SETTINGS_WITH_HOOK, "Test", "detail")

    def test_does_not_raise_when_no_webhook_configured(self):
        send_alert(_SETTINGS_NO_HOOK, "Test", "detail")

    def test_does_not_raise_on_generic_exception(self):
        with patch("app.notifier.requests.post", side_effect=RuntimeError("boom")):
            send_alert(_SETTINGS_WITH_HOOK, "Test", "detail")


# ===========================================================================
# send_alert — webhook payload
# ===========================================================================

class TestSendAlertWebhook:
    def test_webhook_called_when_url_configured(self):
        mock_resp = MagicMock()
        mock_resp.ok = True
        with patch("app.notifier.requests.post", return_value=mock_resp) as mock_post:
            send_alert(_SETTINGS_WITH_HOOK, "Title", "Some detail")
        mock_post.assert_called_once()

    def test_webhook_not_called_when_no_url(self):
        with patch("app.notifier.requests.post") as mock_post:
            send_alert(_SETTINGS_NO_HOOK, "Title", "Some detail")
        mock_post.assert_not_called()

    def test_webhook_payload_has_text_and_content_keys(self):
        mock_resp = MagicMock()
        mock_resp.ok = True
        with patch("app.notifier.requests.post", return_value=mock_resp) as mock_post:
            send_alert(_SETTINGS_WITH_HOOK, "Title", "detail")
        payload = mock_post.call_args.kwargs["json"]
        assert "text" in payload
        assert "content" in payload

    def test_webhook_text_and_content_match(self):
        mock_resp = MagicMock()
        mock_resp.ok = True
        with patch("app.notifier.requests.post", return_value=mock_resp) as mock_post:
            send_alert(_SETTINGS_WITH_HOOK, "Title", "some detail")
        payload = mock_post.call_args.kwargs["json"]
        assert payload["text"] == payload["content"]

    def test_webhook_payload_contains_title(self):
        mock_resp = MagicMock()
        mock_resp.ok = True
        with patch("app.notifier.requests.post", return_value=mock_resp) as mock_post:
            send_alert(_SETTINGS_WITH_HOOK, "MyTitle", "detail")
        payload = mock_post.call_args.kwargs["json"]
        assert "MyTitle" in payload["text"]

    def test_detail_truncated_at_500_chars(self):
        long_detail = "X" * 600
        mock_resp = MagicMock()
        mock_resp.ok = True
        with patch("app.notifier.requests.post", return_value=mock_resp) as mock_post:
            send_alert(_SETTINGS_WITH_HOOK, "T", long_detail)
        payload = mock_post.call_args.kwargs["json"]
        # The detail portion (after "T: ") must not exceed 500 chars
        after_prefix = payload["text"].split(": ", 1)[1]
        assert len(after_prefix) <= 500

    def test_long_digit_in_detail_redacted_before_sending(self):
        detail_with_phone = "Phone: 6281200000001 error"
        mock_resp = MagicMock()
        mock_resp.ok = True
        with patch("app.notifier.requests.post", return_value=mock_resp) as mock_post:
            send_alert(_SETTINGS_WITH_HOOK, "Alert", detail_with_phone)
        payload = mock_post.call_args.kwargs["json"]
        assert "6281200000001" not in payload["text"]
        assert "[REDACTED]" in payload["text"]

    def test_webhook_timeout_is_10s(self):
        mock_resp = MagicMock()
        mock_resp.ok = True
        with patch("app.notifier.requests.post", return_value=mock_resp) as mock_post:
            send_alert(_SETTINGS_WITH_HOOK, "T", "d")
        assert mock_post.call_args.kwargs["timeout"] == 10


# ===========================================================================
# send_alert — logging level
# ===========================================================================

class TestSendAlertLogging:
    def test_error_level_logs_at_error(self, caplog):
        with caplog.at_level(logging.ERROR, logger="app.notifier"):
            send_alert(_SETTINGS_NO_HOOK, "Title", "detail", level="error")
        assert any(r.levelno == logging.ERROR for r in caplog.records)

    def test_warning_level_logs_at_warning(self, caplog):
        with caplog.at_level(logging.WARNING, logger="app.notifier"):
            send_alert(_SETTINGS_NO_HOOK, "Title", "detail", level="warning")
        assert any(r.levelno == logging.WARNING for r in caplog.records)

    def test_log_contains_title(self, caplog):
        with caplog.at_level(logging.ERROR, logger="app.notifier"):
            send_alert(_SETTINGS_NO_HOOK, "UniqueTitle", "detail")
        assert any("UniqueTitle" in r.message for r in caplog.records)
