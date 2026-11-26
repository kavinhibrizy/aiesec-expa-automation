"""
Integration tests for app/main.py (run_pipeline and main).

Design principles:
- DB uses tmp_path so tests are fully isolated.
- A fake in-memory SignupSource is injected; no real EXPA calls.
- classifier.classify is mocked to avoid LLM calls and make counts deterministic.
- send_alert is patched to capture calls without hitting real webhooks.
- No personal data appears in this file; phone numbers are obviously fictional.
- Full phone numbers from mock data must NOT appear in log files or console output.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, call, patch

import pytest

from app.classifier import ClassificationResult
from app.config import Settings
from app.database import DatabaseError, init_db, save_contact, hash_phone, mask_phone
from app.expa_client import ExpaApiError, MockSource
from app.main import RunSummary, main, run_pipeline, setup_logging

# ---------------------------------------------------------------------------
# Shared fixtures and helpers
# ---------------------------------------------------------------------------

# Phones that appear in mock_signups.json — must NOT appear in logs/review file
_MOCK_PHONES_E164 = {
    "6281200000001",
    "6281200000002",
    "6281200000003",
    "6281200000004",
    "6281200000005",
    "6281200000006",
}


def _make_settings(tmp_path: Path, **overrides) -> Settings:
    base = dict(
        expa_mode="mock",
        expa_api_url="",
        expa_access_token="",
        expa_query_file="",
        expa_mapping_file="",
        llm_provider="none",
        llm_api_key="",
        llm_model="",
        alert_webhook_url="",
        db_path=str(tmp_path / "test_contacts.db"),
        phone_hash_salt="test-salt-pipeline",
    )
    base.update(overrides)
    return Settings(**base)


def _ok_result(category: str = "Leadership") -> ClassificationResult:
    return ClassificationResult(
        category=category, confidence=0.85, reason="test", source="fallback"
    )


def _low_confidence_result() -> ClassificationResult:
    return ClassificationResult(
        category="Other", confidence=0.30, reason="ambiguous", source="fallback"
    )


class _FakeSource:
    """Deterministic in-memory sign-up source for testing."""

    def __init__(self, records: list[dict]):
        self._records = records

    def fetch_new_signups(self) -> list[dict]:
        return self._records


def _make_record(
    signup_id: str,
    phone: str = "081200000099",
    interest_text: str = "Leadership interest",
    full_name: str = "Budi Test",
    created_at: str = "2026-11-01T08:00:00+07:00",
) -> dict:
    return {
        "id": signup_id,
        "full_name": full_name,
        "phone": phone,
        "interest_text": interest_text,
        "created_at": created_at,
    }


@pytest.fixture(autouse=True)
def _isolate_review_files():
    """
    Ensure each test starts without leftover data/review_drafts.json(.bak)
    and restores any pre-existing files afterwards.
    """
    review_path = Path("data") / "review_drafts.json"
    backup_path = Path("data") / "review_drafts.json.bak"
    saved: dict[Path, bytes | None] = {}
    for p in (review_path, backup_path):
        saved[p] = p.read_bytes() if p.exists() else None
        p.unlink(missing_ok=True)
    try:
        yield
    finally:
        for p, content in saved.items():
            p.unlink(missing_ok=True)
            if content is not None:
                p.write_bytes(content)


# ---------------------------------------------------------------------------
# Happy-path: real mock_signups.json
# ---------------------------------------------------------------------------

class TestHappyPathMockFile:
    """
    Use the real data/mock_signups.json via MockSource (no injected source).
    Counts derived by analysing the file:
      - 9 raw records fetched
      - 1 validation failure  : SIGNUP-007 (phone "0812" → invalid)
      - 8 pass validation
      - From the 8 valid, in processing order:
          SIGNUP-001 : first occurrence → processed_ok
          SIGNUP-002 : new            → processed_ok
          SIGNUP-003 : new            → processed_ok
          SIGNUP-004 : new            → processed_ok
          SIGNUP-005 : new            → processed_ok
          SIGNUP-006 : new (empty interest) → processed_ok
          SIGNUP-001 (dup): duplicate signup_id → skipped
          SIGNUP-009 : duplicate phone hash    → skipped
      - processed_ok = 6, skipped_duplicates = 2, validation_failures = 1
    """

    @patch("app.main.send_alert")
    @patch("app.main.classify", return_value=_ok_result())
    def test_happy_path_counts(self, mock_classify, mock_alert, tmp_path):
        settings = _make_settings(tmp_path)
        source = MockSource()   # real file, no network
        summary = run_pipeline(settings, source=source)

        assert summary.fetched == 9
        assert summary.validation_failures == 1
        assert summary.processed_ok == 6
        assert summary.skipped_duplicates == 2
        assert summary.processing_failures == 0
        assert not summary.run_failed

    @patch("app.main.send_alert")
    @patch("app.main.classify", return_value=_ok_result())
    def test_invalid_phone_record_not_saved(self, mock_classify, mock_alert, tmp_path):
        """SIGNUP-007 (invalid phone) must have no row in contacts."""
        settings = _make_settings(tmp_path)
        run_pipeline(settings, source=MockSource())
        with sqlite3.connect(settings.db_path) as conn:
            cur = conn.execute(
                "SELECT COUNT(*) FROM contacts WHERE signup_id='SIGNUP-007'"
            )
            assert cur.fetchone()[0] == 0

    @patch("app.main.send_alert")
    @patch("app.main.classify", return_value=_ok_result())
    def test_six_contacts_saved(self, mock_classify, mock_alert, tmp_path):
        settings = _make_settings(tmp_path)
        run_pipeline(settings, source=MockSource())
        with sqlite3.connect(settings.db_path) as conn:
            cur = conn.execute("SELECT COUNT(*) FROM contacts")
            assert cur.fetchone()[0] == 6

    @patch("app.main.send_alert")
    @patch("app.main.classify", return_value=_ok_result())
    def test_summary_alert_sent_for_validation_failure(self, mock_classify, mock_alert, tmp_path):
        """One validation failure → exactly one summary alert."""
        settings = _make_settings(tmp_path)
        run_pipeline(settings, source=MockSource())
        mock_alert.assert_called_once()

    @patch("app.main.send_alert")
    @patch("app.main.classify", return_value=_ok_result())
    def test_review_file_written(self, mock_classify, mock_alert, tmp_path):
        settings = _make_settings(tmp_path)
        run_pipeline(settings, source=MockSource())
        review_path = Path("data") / "review_drafts.json"
        assert review_path.exists()
        data = json.loads(review_path.read_text(encoding="utf-8"))
        assert isinstance(data, list)
        assert len(data) == 6

    @patch("app.main.send_alert")
    @patch("app.main.classify", return_value=_ok_result())
    def test_review_file_no_full_phone_outside_link(self, mock_classify, mock_alert, tmp_path):
        """
        The click_to_chat URL in the review file necessarily contains the E.164
        phone (wa.me/<digits>?text=... requires it).  The test verifies that:
        1. The phone_masked field is correctly masked (not the full number).
        2. Full phones do NOT appear in fields OTHER than click_to_chat.
        """
        settings = _make_settings(tmp_path)
        run_pipeline(settings, source=MockSource())
        review_path = Path("data") / "review_drafts.json"
        entries = json.loads(review_path.read_text(encoding="utf-8"))

        for entry in entries:
            # phone_masked must be masked (asterisks present, last 3 digits visible)
            assert "*" in entry["phone_masked"]
            # Fields other than click_to_chat must not carry a full E.164 phone
            for field_name in ("signup_id", "category", "phone_masked", "draft_message", "needs_review"):
                for phone in _MOCK_PHONES_E164:
                    assert phone not in entry[field_name], (
                        f"Full phone {phone} found in field {field_name!r}"
                    )

    @patch("app.main.send_alert")
    @patch("app.main.classify", return_value=_ok_result())
    def test_needs_review_counted_for_low_confidence(self, mock_classify, mock_alert, tmp_path):
        """When classifier returns low confidence, needs_review counter increments."""
        mock_classify.return_value = _low_confidence_result()
        settings = _make_settings(tmp_path)
        run_pipeline(settings, source=MockSource())
        with sqlite3.connect(settings.db_path) as conn:
            cur = conn.execute(
                "SELECT COUNT(*) FROM contacts WHERE status='needs_review'"
            )
            needs_review_count = cur.fetchone()[0]
        assert needs_review_count == 6  # all 6 saved contacts → low confidence


# ---------------------------------------------------------------------------
# Idempotency: running twice yields 0 new rows on second run
# ---------------------------------------------------------------------------

class TestIdempotency:
    @patch("app.main.send_alert")
    @patch("app.main.classify", return_value=_ok_result())
    def test_second_run_all_duplicates(self, mock_classify, mock_alert, tmp_path):
        settings = _make_settings(tmp_path)
        source = MockSource()

        summary1 = run_pipeline(settings, source=source)
        summary2 = run_pipeline(settings, source=source)

        assert summary1.processed_ok == 6
        assert summary2.processed_ok == 0
        assert summary2.skipped_duplicates == 8   # all 8 valid → all dup now
        assert summary2.validation_failures == 1   # still 1 bad phone

    @patch("app.main.send_alert")
    @patch("app.main.classify", return_value=_ok_result())
    def test_second_run_classifier_not_called_for_all_duplicates(
        self, mock_classify, mock_alert, tmp_path
    ):
        settings = _make_settings(tmp_path)
        source = MockSource()
        run_pipeline(settings, source=source)

        mock_classify.reset_mock()
        run_pipeline(settings, source=source)
        # All valid records are now duplicates → classifier must not be called
        mock_classify.assert_not_called()

    @patch("app.main.send_alert")
    @patch("app.main.classify", return_value=_ok_result())
    def test_db_row_count_unchanged_on_second_run(self, mock_classify, mock_alert, tmp_path):
        settings = _make_settings(tmp_path)
        source = MockSource()
        run_pipeline(settings, source=source)
        run_pipeline(settings, source=source)
        with sqlite3.connect(settings.db_path) as conn:
            cur = conn.execute("SELECT COUNT(*) FROM contacts")
            assert cur.fetchone()[0] == 6


# ---------------------------------------------------------------------------
# Classifier raises an unexpected exception for one record
# ---------------------------------------------------------------------------

class TestClassifierException:
    @patch("app.main.send_alert")
    def test_one_classifier_exception_does_not_stop_batch(self, mock_alert, tmp_path):
        """One record's classify() raises; others continue."""
        records = [
            _make_record("T-001", phone="081200000011"),
            _make_record("T-002", phone="081200000012"),
            _make_record("T-003", phone="081200000013"),
        ]
        source = _FakeSource(records)
        settings = _make_settings(tmp_path)

        call_count = 0

        def _flaky_classify(text, s):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise RuntimeError("simulated classifier crash")
            return _ok_result()

        with patch("app.main.classify", side_effect=_flaky_classify):
            summary = run_pipeline(settings, source=source)

        assert summary.processing_failures == 1
        assert summary.processed_ok == 2
        assert not summary.run_failed

    @patch("app.main.send_alert")
    def test_exactly_one_summary_alert_on_processing_failure(self, mock_alert, tmp_path):
        """Failures → exactly ONE summary alert (not one per record)."""
        records = [_make_record("T-001", phone="081200000011")]
        source = _FakeSource(records)
        settings = _make_settings(tmp_path)

        with patch("app.main.classify", side_effect=RuntimeError("boom")):
            run_pipeline(settings, source=source)

        mock_alert.assert_called_once()

    @patch("app.main.send_alert")
    def test_failed_record_not_saved(self, mock_alert, tmp_path):
        """A record whose processing raises must NOT be in the DB (retryable)."""
        records = [_make_record("T-001", phone="081200000011")]
        source = _FakeSource(records)
        settings = _make_settings(tmp_path)

        with patch("app.main.classify", side_effect=RuntimeError("boom")):
            run_pipeline(settings, source=source)

        with sqlite3.connect(settings.db_path) as conn:
            cur = conn.execute("SELECT COUNT(*) FROM contacts WHERE signup_id='T-001'")
            assert cur.fetchone()[0] == 0


# ---------------------------------------------------------------------------
# Source fetch failure
# ---------------------------------------------------------------------------

class TestSourceFetchFailure:
    @patch("app.main.send_alert")
    def test_fetch_error_ends_cleanly(self, mock_alert, tmp_path):
        """ExpaApiError during fetch → run_failed=True, no unhandled exception."""
        source = MagicMock()
        source.fetch_new_signups.side_effect = ExpaApiError("simulated fetch error")
        settings = _make_settings(tmp_path)

        summary = run_pipeline(settings, source=source)

        assert summary.run_failed is True
        assert summary.fetched == 0
        mock_alert.assert_called_once()

    @patch("app.main.send_alert")
    def test_generic_exception_during_fetch_ends_cleanly(self, mock_alert, tmp_path):
        source = MagicMock()
        source.fetch_new_signups.side_effect = IOError("disk gone")
        settings = _make_settings(tmp_path)

        summary = run_pipeline(settings, source=source)
        assert summary.run_failed is True


# ---------------------------------------------------------------------------
# DB failure on one record
# ---------------------------------------------------------------------------

class TestDbFailureOnRecord:
    @patch("app.main.send_alert")
    def test_db_error_on_one_record_others_continue(self, mock_alert, tmp_path):
        """patch save_contact to raise DatabaseError for one id; rest succeed."""
        records = [
            _make_record("DB-001", phone="081200000021"),
            _make_record("DB-002", phone="081200000022"),
            _make_record("DB-003", phone="081200000023"),
        ]
        source = _FakeSource(records)
        settings = _make_settings(tmp_path)

        original_save = save_contact

        def _patched_save(conn, *, signup_id, **kwargs):
            if signup_id == "DB-002":
                raise DatabaseError("simulated DB failure")
            return original_save(conn, signup_id=signup_id, **kwargs)

        with patch("app.main.classify", return_value=_ok_result()):
            with patch("app.main.save_contact", side_effect=_patched_save):
                summary = run_pipeline(settings, source=source)

        assert summary.processing_failures == 1
        assert summary.processed_ok == 2

    @patch("app.main.send_alert")
    def test_db_failed_record_not_in_db(self, mock_alert, tmp_path):
        records = [_make_record("DB-FAIL", phone="081200000031")]
        source = _FakeSource(records)
        settings = _make_settings(tmp_path)

        with patch("app.main.classify", return_value=_ok_result()):
            with patch("app.main.save_contact", side_effect=DatabaseError("forced")):
                run_pipeline(settings, source=source)

        with sqlite3.connect(settings.db_path) as conn:
            cur = conn.execute("SELECT COUNT(*) FROM contacts WHERE signup_id='DB-FAIL'")
            assert cur.fetchone()[0] == 0


# ---------------------------------------------------------------------------
# Classifier NOT called for duplicates
# ---------------------------------------------------------------------------

class TestClassifierNotCalledForDuplicates:
    @patch("app.main.send_alert")
    def test_classifier_skipped_for_duplicate(self, mock_alert, tmp_path):
        """is_duplicate returns True → classify must not be called."""
        records = [_make_record("DUP-001", phone="081200000041")]
        source = _FakeSource(records)
        settings = _make_settings(tmp_path)

        # Pre-insert the record so it appears as a duplicate
        init_db(settings.db_path)
        with sqlite3.connect(settings.db_path) as conn:
            ph = hash_phone("6281200000041", settings.phone_hash_salt)
            save_contact(
                conn,
                signup_id="DUP-001",
                phone_hash=ph,
                first_name="Test",
                phone_masked=mask_phone("6281200000041"),
                status="pending_review",
                created_at="2026-11-01T08:00:00+07:00",
                processed_at="2026-11-01T08:00:00+00:00",
            )

        with patch("app.main.classify") as mock_classify:
            run_pipeline(settings, source=source)

        mock_classify.assert_not_called()

    @patch("app.main.send_alert")
    @patch("app.main.classify", return_value=_ok_result())
    def test_classifier_call_count_equals_non_duplicates(
        self, mock_classify, mock_alert, tmp_path
    ):
        """Classifier called exactly once per non-duplicate valid record."""
        records = [
            _make_record("CC-001", phone="081200000051"),
            _make_record("CC-002", phone="081200000052"),
        ]
        source = _FakeSource(records)
        settings = _make_settings(tmp_path)
        run_pipeline(settings, source=source)
        assert mock_classify.call_count == 2


# ---------------------------------------------------------------------------
# Privacy: no full phone in logs or console
# ---------------------------------------------------------------------------

class TestPrivacyInOutputs:
    @patch("app.main.send_alert")
    @patch("app.main.classify", return_value=_ok_result())
    def test_no_full_phone_in_caplog(self, mock_classify, mock_alert, tmp_path, caplog):
        """Full E.164 phone numbers must NOT appear in any captured log record."""
        settings = _make_settings(tmp_path)
        source = MockSource()

        with caplog.at_level(logging.DEBUG, logger="app"):
            run_pipeline(settings, source=source)

        for record in caplog.records:
            for phone in _MOCK_PHONES_E164:
                assert phone not in record.getMessage(), (
                    f"Full phone {phone} found in log: {record.getMessage()!r}"
                )

    @patch("app.main.send_alert")
    @patch("app.main.classify", return_value=_ok_result())
    def test_no_full_phone_in_capsys(self, mock_classify, mock_alert, tmp_path, capsys):
        """Full E.164 phone numbers must NOT appear in stdout/stderr."""
        settings = _make_settings(tmp_path)
        source = MockSource()
        run_pipeline(settings, source=source)
        captured = capsys.readouterr()
        combined = captured.out + captured.err
        for phone in _MOCK_PHONES_E164:
            assert phone not in combined, (
                f"Full phone {phone} found in console output"
            )

    @patch("app.main.send_alert")
    @patch("app.main.classify", return_value=_ok_result())
    def test_no_interest_text_in_caplog(self, mock_classify, mock_alert, tmp_path, caplog):
        """Interest text snippets must NOT appear in any log record."""
        records = [_make_record("IT-001", phone="081200000061", interest_text="UNIQUEINTERESTXYZ")]
        source = _FakeSource(records)
        settings = _make_settings(tmp_path)

        with caplog.at_level(logging.DEBUG, logger="app"):
            run_pipeline(settings, source=source)

        for record in caplog.records:
            assert "UNIQUEINTERESTXYZ" not in record.getMessage()

    @patch("app.main.send_alert")
    @patch("app.main.classify", return_value=_ok_result())
    def test_review_file_uses_masked_phone(self, mock_classify, mock_alert, tmp_path):
        """click_to_chat link contains the full E.164 phone (wa.me requires it),
        but phone_masked field must show masked format."""
        records = [_make_record("MASK-001", phone="081200000071")]
        source = _FakeSource(records)
        settings = _make_settings(tmp_path)
        run_pipeline(settings, source=source)

        review = json.loads(Path("data/review_drafts.json").read_text())
        entry = next(r for r in review if r["signup_id"] == "MASK-001")
        assert entry["phone_masked"].endswith("071")
        assert "*" in entry["phone_masked"]


# ---------------------------------------------------------------------------
# main() return codes
# ---------------------------------------------------------------------------

class TestMainReturnCodes:
    @patch("app.main.send_alert")
    @patch("app.main.classify", return_value=_ok_result())
    def test_main_returns_0_on_normal_run(self, mock_classify, mock_alert, tmp_path, monkeypatch):
        monkeypatch.setenv("DB_PATH", str(tmp_path / "main_test.db"))
        monkeypatch.setenv("EXPA_MODE", "mock")
        monkeypatch.setenv("PHONE_HASH_SALT", "test-salt-main")
        monkeypatch.setenv("LLM_PROVIDER", "none")
        code = main(["--mode", "mock", "--db-path", str(tmp_path / "main_test.db")])
        assert code == 0

    @patch("app.main.send_alert")
    @patch("app.main.run_pipeline", side_effect=RuntimeError("boom"))
    def test_main_returns_1_on_fatal_exception(self, mock_pipeline, mock_alert, tmp_path, monkeypatch):
        monkeypatch.setenv("DB_PATH", str(tmp_path / "crash.db"))
        code = main([])
        assert code == 1

    @patch("app.main.send_alert")
    @patch("app.main.classify", return_value=_ok_result())
    def test_main_returns_1_when_run_failed(self, mock_classify, mock_alert, tmp_path, monkeypatch):
        monkeypatch.setenv("PHONE_HASH_SALT", "test-salt-main")
        monkeypatch.setenv("LLM_PROVIDER", "none")
        with patch("app.main.init_db", side_effect=DatabaseError("forced")):
            code = main(["--mode", "mock", "--db-path", str(tmp_path / "fail.db")])
        assert code == 1

    @patch("app.main.send_alert")
    @patch("app.main.classify", return_value=_ok_result())
    def test_main_prints_summary(self, mock_classify, mock_alert, tmp_path, capsys, monkeypatch):
        monkeypatch.setenv("DB_PATH", str(tmp_path / "print_test.db"))
        monkeypatch.setenv("EXPA_MODE", "mock")
        monkeypatch.setenv("PHONE_HASH_SALT", "test-salt-print")
        monkeypatch.setenv("LLM_PROVIDER", "none")
        main(["--mode", "mock", "--db-path", str(tmp_path / "print_test.db")])
        out = capsys.readouterr().out
        assert "Pipeline Run Summary" in out


# ---------------------------------------------------------------------------
# RunSummary.format()
# ---------------------------------------------------------------------------

class TestRunSummaryFormat:
    def test_format_contains_all_counters(self):
        s = RunSummary(
            fetched=9,
            processed_ok=6,
            skipped_duplicates=2,
            validation_failures=1,
            needs_review=1,
            processing_failures=0,
            failure_reason_codes=["invalid_phone"],
        )
        text = s.format()
        assert "9" in text
        assert "6" in text
        assert "2" in text
        assert "1" in text
        assert "invalid_phone" in text

    def test_format_run_failed_flag(self):
        s = RunSummary(run_failed=True)
        assert "FAILED" in s.format()

    def test_format_no_reason_codes_when_empty(self):
        s = RunSummary()
        text = s.format()
        assert "Reason codes" not in text


# ---------------------------------------------------------------------------
# Review file persistence, merge, corrupt backup, and atomic write
# ---------------------------------------------------------------------------

class TestReviewDraftsPersistence:
    @patch("app.main.send_alert")
    @patch("app.main.classify", return_value=_ok_result())
    def test_rerun_preserves_existing_drafts(
        self, mock_classify, mock_alert, tmp_path, monkeypatch
    ):
        """Running the pipeline twice keeps the exact same drafts in the review file."""
        review_file = tmp_path / "review_dir" / "review_drafts.json"
        monkeypatch.setattr("app.main._REVIEW_FILE", review_file)
        settings = _make_settings(tmp_path)
        source = MockSource()

        summary1 = run_pipeline(settings, source=source)
        drafts_after_first = json.loads(review_file.read_text(encoding="utf-8"))

        summary2 = run_pipeline(settings, source=source)
        drafts_after_second = json.loads(review_file.read_text(encoding="utf-8"))

        assert summary1.processed_ok == 6
        assert summary2.processed_ok == 0
        assert len(drafts_after_first) == 6
        assert drafts_after_second == drafts_after_first

    @patch("app.main.send_alert")
    @patch("app.main.classify", return_value=_ok_result())
    def test_corrupt_review_file_backed_up_and_run_completes(
        self, mock_classify, mock_alert, tmp_path, monkeypatch, caplog
    ):
        """Corrupt existing file is copied to .bak, logged without content, and replaced cleanly."""
        review_dir = tmp_path / "review_dir"
        review_dir.mkdir(parents=True, exist_ok=True)
        review_file = review_dir / "review_drafts.json"
        backup_file = review_dir / "review_drafts.json.bak"
        corrupt_payload = "{NOT_VALID_JSON_CORRUPT_SECRET_081299999999"
        review_file.write_text(corrupt_payload, encoding="utf-8")

        monkeypatch.setattr("app.main._REVIEW_FILE", review_file)
        settings = _make_settings(tmp_path)
        source = _FakeSource([_make_record("NEW-001", phone="081200000081")])

        with caplog.at_level(logging.WARNING, logger="app.main"):
            summary = run_pipeline(settings, source=source)

        assert not summary.run_failed
        assert summary.processed_ok == 1
        assert backup_file.exists()
        assert backup_file.read_text(encoding="utf-8") == corrupt_payload

        saved_drafts = json.loads(review_file.read_text(encoding="utf-8"))
        assert len(saved_drafts) == 1
        assert saved_drafts[0]["signup_id"] == "NEW-001"

        # Warning must be logged without leaking any file content
        assert any(r.levelno == logging.WARNING for r in caplog.records)
        for record in caplog.records:
            msg = record.getMessage()
            assert "CORRUPT_SECRET" not in msg
            assert "081299999999" not in msg

    @patch("app.main.send_alert")
    @patch("app.main.classify", return_value=_ok_result())
    def test_non_list_json_review_file_treated_as_corrupt(
        self, mock_classify, mock_alert, tmp_path, monkeypatch
    ):
        """A valid JSON object (not a list) is also backed up and replaced fresh."""
        review_dir = tmp_path / "review_dir"
        review_dir.mkdir(parents=True, exist_ok=True)
        review_file = review_dir / "review_drafts.json"
        backup_file = review_dir / "review_drafts.json.bak"
        review_file.write_text('{"unexpected": "object"}', encoding="utf-8")

        monkeypatch.setattr("app.main._REVIEW_FILE", review_file)
        settings = _make_settings(tmp_path)
        source = _FakeSource([_make_record("NEW-002", phone="081200000082")])

        summary = run_pipeline(settings, source=source)

        assert not summary.run_failed
        assert backup_file.exists()
        assert backup_file.read_text(encoding="utf-8") == '{"unexpected": "object"}'
        saved_drafts = json.loads(review_file.read_text(encoding="utf-8"))
        assert [d["signup_id"] for d in saved_drafts] == ["NEW-002"]

    @patch("app.main.send_alert")
    @patch("app.main.classify", return_value=_ok_result())
    def test_merge_appends_new_and_never_duplicates_signup_id(
        self, mock_classify, mock_alert, tmp_path, monkeypatch
    ):
        """Merging keeps existing entries, adds new ones, and avoids duplicate signup_ids."""
        review_dir = tmp_path / "review_dir"
        review_dir.mkdir(parents=True, exist_ok=True)
        review_file = review_dir / "review_drafts.json"
        existing = [
            {
                "signup_id": "M-001",
                "category": "Leadership",
                "phone_masked": "**********091",
                "draft_message": "existing draft",
                "click_to_chat": "https://wa.me/6281200000091?text=existing",
                "needs_review": "False",
            }
        ]
        review_file.write_text(json.dumps(existing), encoding="utf-8")

        monkeypatch.setattr("app.main._REVIEW_FILE", review_file)
        settings = _make_settings(tmp_path)
        # Fresh DB, so M-001 and M-002 both process; M-001 must not duplicate in the file
        source = _FakeSource([
            _make_record("M-001", phone="081200000091"),
            _make_record("M-002", phone="081200000092"),
        ])

        summary = run_pipeline(settings, source=source)
        assert summary.processed_ok == 2

        merged = json.loads(review_file.read_text(encoding="utf-8"))
        ids = [entry["signup_id"] for entry in merged]
        assert ids == ["M-001", "M-002"]
        # Existing entry is preserved
        assert merged[0]["draft_message"] == "existing draft"

    @patch("app.main.send_alert")
    @patch("app.main.classify", return_value=_ok_result())
    def test_atomic_write_leaves_no_temp_file(
        self, mock_classify, mock_alert, tmp_path, monkeypatch
    ):
        """Atomic write leaves only the target review file (and no .tmp files)."""
        review_dir = tmp_path / "review_dir"
        review_file = review_dir / "review_drafts.json"
        monkeypatch.setattr("app.main._REVIEW_FILE", review_file)
        settings = _make_settings(tmp_path)
        source = _FakeSource([_make_record("AT-001", phone="081200000093")])

        run_pipeline(settings, source=source)

        files_in_dir = [p.name for p in review_dir.iterdir()]
        assert files_in_dir == ["review_drafts.json"]

    @patch("app.main.send_alert")
    @patch("app.main.classify", return_value=_ok_result())
    def test_atomic_write_failure_preserves_existing_and_cleans_temp(
        self, mock_classify, mock_alert, tmp_path, monkeypatch
    ):
        """If os.replace fails, original review file is untouched and temp file is removed."""
        review_dir = tmp_path / "review_dir"
        review_dir.mkdir(parents=True, exist_ok=True)
        review_file = review_dir / "review_drafts.json"
        original_content = json.dumps([{"signup_id": "KEEP-001"}])
        review_file.write_text(original_content, encoding="utf-8")

        monkeypatch.setattr("app.main._REVIEW_FILE", review_file)
        settings = _make_settings(tmp_path)
        source = _FakeSource([_make_record("AT-002", phone="081200000094")])

        with patch("app.main.os.replace", side_effect=OSError("simulated replace failure")):
            summary = run_pipeline(settings, source=source)

        assert not summary.run_failed
        assert review_file.read_text(encoding="utf-8") == original_content
        assert [p.name for p in review_dir.iterdir()] == ["review_drafts.json"]
