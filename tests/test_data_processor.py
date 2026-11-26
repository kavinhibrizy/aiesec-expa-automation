"""
Pytest suite for app/data_processor.py.

Tests run entirely offline (no network, no real EXPA connection).
Personal data never appears in assertions; only signup_ids and reason codes.
"""

from __future__ import annotations

import json
import textwrap
from pathlib import Path

# pyrefly: ignore[missing-import]
import pytest

from app.data_processor import (
    SignupValidationError,
    extract_first_name,
    load_mock_signups,
    normalize_phone,
    process_batch,
    process_signup,
)


# ===========================================================================
# normalize_phone
# ===========================================================================

class TestNormalizePhone:
    """Phone normalisation – covers all documented variants."""

    def test_leading_zero_converted(self):
        assert normalize_phone("081200000001") == "6281200000001"

    def test_already_62_prefix_accepted(self):
        assert normalize_phone("6281200000001") == "6281200000001"

    def test_plus_62_prefix_stripped_and_accepted(self):
        # "+" is stripped, then "62..." is accepted as-is
        assert normalize_phone("+6281200000001") == "6281200000001"

    def test_spaces_stripped(self):
        assert normalize_phone("0812 0000 0001") == "6281200000001"

    def test_dashes_stripped(self):
        assert normalize_phone("0812-0000-0001") == "6281200000001"

    def test_parentheses_stripped(self):
        assert normalize_phone("(0812)00000001") == "6281200000001"

    def test_mixed_separators_stripped(self):
        assert normalize_phone("+62 (812) 0000-0001") == "6281200000001"

    def test_too_short_returns_none(self):
        # "0812" → "62812" = 5 digits, below the 10-digit minimum
        assert normalize_phone("0812") is None

    def test_non_numeric_returns_none(self):
        assert normalize_phone("ABCD1234") is None

    def test_non_string_returns_none(self):
        assert normalize_phone(None) is None  # type: ignore[arg-type]

    def test_empty_string_returns_none(self):
        assert normalize_phone("") is None

    def test_wrong_country_code_returns_none(self):
        # Starts with "1" (US), not "62"
        assert normalize_phone("12025551234") is None

    def test_exactly_10_digits_accepted(self):
        # "0812000001" → "62812000001" = 11 digits (valid)
        result = normalize_phone("0812000001")
        assert result is not None
        assert result.startswith("62")

    def test_exactly_15_digits_accepted(self):
        # 15-digit result: "62" + 13 more digits
        result = normalize_phone("0" + "8" * 13)   # → "62" + "8"*13 = 15 digits
        assert result is not None
        assert len(result) == 15

    def test_16_digits_returns_none(self):
        # 16-digit result is too long
        result = normalize_phone("0" + "8" * 14)   # → "62" + "8"*14 = 16 digits
        assert result is None


# ===========================================================================
# extract_first_name
# ===========================================================================

class TestExtractFirstName:
    def test_single_name_title_cased(self):
        assert extract_first_name("budi") == "Budi"

    def test_full_name_returns_first_token(self):
        assert extract_first_name("Dewi Rahayu Putri") == "Dewi"

    def test_already_title_case_unchanged(self):
        assert extract_first_name("Rizky Pratama") == "Rizky"

    def test_uppercase_title_cased(self):
        assert extract_first_name("SARI Wulandari") == "Sari"

    def test_leading_whitespace_ignored(self):
        assert extract_first_name("  Maya Kusuma") == "Maya"

    def test_empty_string_raises(self):
        with pytest.raises(ValueError):
            extract_first_name("")

    def test_whitespace_only_raises(self):
        with pytest.raises(ValueError):
            extract_first_name("   ")


# ===========================================================================
# process_signup – individual field validations
# ===========================================================================

class TestProcessSignup:
    """Unit tests for the single-record processor."""

    _VALID_BASE = {
        "id": "TEST-001",
        "full_name": "Budi Santoso",
        "phone": "081200000001",
        "interest_text": "Ingin bergabung AIESEC.",
        "created_at": "2026-11-01T08:00:00+07:00",
    }

    def _make(self, **overrides) -> dict:
        return {**self._VALID_BASE, **overrides}

    def test_valid_record_succeeds(self):
        result = process_signup(self._VALID_BASE)
        assert result.signup_id == "TEST-001"
        assert result.phone_e164 == "6281200000001"
        assert result.first_name == "Budi"

    def test_missing_id_raises(self):
        with pytest.raises(SignupValidationError) as exc_info:
            process_signup(self._make(id=""))
        assert exc_info.value.reason_code == "missing_id"

    def test_absent_id_raises(self):
        raw = {k: v for k, v in self._VALID_BASE.items() if k != "id"}
        with pytest.raises(SignupValidationError) as exc_info:
            process_signup(raw)
        assert exc_info.value.reason_code == "missing_id"

    def test_missing_name_raises(self):
        with pytest.raises(SignupValidationError) as exc_info:
            process_signup(self._make(full_name=""))
        assert exc_info.value.reason_code == "missing_name"

    def test_invalid_phone_raises(self):
        with pytest.raises(SignupValidationError) as exc_info:
            process_signup(self._make(phone="0812"))
        assert exc_info.value.reason_code == "invalid_phone"

    def test_empty_interest_text_allowed(self):
        """An empty interest_text is valid; it should be processed as an empty string."""
        result = process_signup(self._make(interest_text=""))
        assert result.interest_text == ""

    def test_interest_text_trimmed_to_500(self):
        long_text = "A" * 600
        result = process_signup(self._make(interest_text=long_text))
        assert len(result.interest_text) == 500

    def test_interest_text_control_chars_stripped(self):
        dirty = "Hello\x00World\x07!"
        result = process_signup(self._make(interest_text=dirty))
        assert "\x00" not in result.interest_text
        assert "\x07" not in result.interest_text

    def test_newline_preserved_in_interest(self):
        """Newlines (\\n) are NOT control characters we strip."""
        result = process_signup(self._make(interest_text="Line1\nLine2"))
        assert "\n" in result.interest_text

    def test_invalid_date_raises(self):
        with pytest.raises(SignupValidationError) as exc_info:
            process_signup(self._make(created_at="not-a-date"))
        assert exc_info.value.reason_code == "invalid_date"

    def test_phone_with_plus62_prefix(self):
        result = process_signup(self._make(phone="+6281200000001"))
        assert result.phone_e164 == "6281200000001"

    def test_phone_with_spaces_and_dashes(self):
        result = process_signup(self._make(phone="0812-0000-0001"))
        assert result.phone_e164 == "6281200000001"

    def test_error_message_contains_no_personal_data(self):
        """Reason code must not embed name or phone."""
        try:
            process_signup(self._make(phone="0812"))
        except SignupValidationError as exc:
            assert "0812" not in str(exc)
            assert "Budi" not in str(exc)


# ===========================================================================
# process_batch
# ===========================================================================

class TestProcessBatch:
    """Batch processor – bad records must not stop the batch."""

    _GOOD = {
        "id": "BATCH-001",
        "full_name": "Andi Firmansyah",
        "phone": "081200000005",
        "interest_text": "Kepemimpinan dan kolaborasi.",
        "created_at": "2026-11-01T10:00:00+07:00",
    }
    _BAD_PHONE = {
        "id": "BATCH-002",
        "full_name": "Nurul Hidayah",
        "phone": "0812",
        "interest_text": "Leadership.",
        "created_at": "2026-11-01T10:05:00+07:00",
    }
    _MISSING_ID = {
        "id": "",
        "full_name": "Fajar Kurniawan",
        "phone": "081200000006",
        "interest_text": "Teknologi.",
        "created_at": "2026-11-01T10:10:00+07:00",
    }

    def test_all_valid(self):
        valid, failures = process_batch([self._GOOD])
        assert len(valid) == 1
        assert len(failures) == 0

    def test_bad_record_does_not_stop_batch(self):
        records = [self._GOOD, self._BAD_PHONE, self._MISSING_ID]
        valid, failures = process_batch(records)
        assert len(valid) == 1
        assert len(failures) == 2

    def test_failure_tuple_contains_reason_code(self):
        _, failures = process_batch([self._BAD_PHONE])
        signup_id, reason = failures[0]
        assert signup_id == "BATCH-002"
        assert reason == "invalid_phone"

    def test_missing_id_failure_uses_unknown_or_id(self):
        _, failures = process_batch([self._MISSING_ID])
        signup_id, reason = failures[0]
        # id is "" → process_signup raises missing_id before id is known,
        # so batch captures "" → converts to "unknown" (empty strip)
        assert reason == "missing_id"

    def test_empty_batch_returns_empty_lists(self):
        valid, failures = process_batch([])
        assert valid == []
        assert failures == []

    def test_mixed_batch_counts(self):
        records = [self._GOOD, self._BAD_PHONE]
        valid, failures = process_batch(records)
        assert len(valid) + len(failures) == len(records)


# ===========================================================================
# load_mock_signups
# ===========================================================================

class TestLoadMockSignups:
    def test_loads_valid_file(self, tmp_path: Path):
        data = [{"id": "X-001", "full_name": "Test User"}]
        f = tmp_path / "signups.json"
        f.write_text(json.dumps(data), encoding="utf-8")
        result = load_mock_signups(f)
        assert result == data

    def test_missing_file_raises_file_not_found(self, tmp_path: Path):
        with pytest.raises(FileNotFoundError):
            load_mock_signups(tmp_path / "nonexistent.json")

    def test_invalid_json_raises_value_error(self, tmp_path: Path):
        f = tmp_path / "bad.json"
        f.write_text("not valid json {{{", encoding="utf-8")
        with pytest.raises(ValueError, match="Invalid JSON"):
            load_mock_signups(f)

    def test_non_array_json_raises_value_error(self, tmp_path: Path):
        f = tmp_path / "obj.json"
        f.write_text(json.dumps({"key": "value"}), encoding="utf-8")
        with pytest.raises(ValueError, match="JSON array"):
            load_mock_signups(f)

    def test_empty_array_returns_empty_list(self, tmp_path: Path):
        f = tmp_path / "empty.json"
        f.write_text("[]", encoding="utf-8")
        result = load_mock_signups(f)
        assert result == []

    def test_actual_mock_file_loads(self):
        """Smoke-test: the repo's own mock_signups.json loads without error."""
        repo_root = Path(__file__).parent.parent
        result = load_mock_signups(repo_root / "data" / "mock_signups.json")
        assert isinstance(result, list)
        assert len(result) > 0
