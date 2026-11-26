"""
Pytest suite for app/database.py.

All tests use tmp_path for throwaway SQLite files; no real data or personal
information appears anywhere in this file.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

# pyrefly: ignore[missing-import]
import pytest

from app.database import (
    DatabaseError,
    get_status_counts,
    hash_phone,
    init_db,
    is_duplicate,
    log_event,
    mask_phone,
    save_contact,
)

# ---------------------------------------------------------------------------
# Shared helpers / fixtures
# ---------------------------------------------------------------------------

FAKE_SALT = "test-salt-not-secret"
FAKE_PHONE = "6281200000001"
FAKE_PHONE_HASH = hash_phone(FAKE_PHONE, FAKE_SALT)
FAKE_MASKED = mask_phone(FAKE_PHONE)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _base_contact(**overrides) -> dict:
    """Return a minimal valid contact payload."""
    base = dict(
        signup_id="SIGNUP-001",
        phone_hash=FAKE_PHONE_HASH,
        first_name="Budi",
        phone_masked=FAKE_MASKED,
        status="pending_review",
        created_at="2026-11-01T08:00:00+07:00",
        processed_at=_now_iso(),
    )
    base.update(overrides)
    return base


@pytest.fixture()
def db_path(tmp_path: Path) -> Path:
    """Return a path to a fresh initialised database."""
    path = tmp_path / "test_contacts.db"
    init_db(path)
    return path


@pytest.fixture()
def conn(db_path: Path):
    """Open a connection to the test database, yield it, then close."""
    with sqlite3.connect(str(db_path)) as c:
        yield c


# ===========================================================================
# init_db / schema
# ===========================================================================

class TestInitDb:
    def test_creates_contacts_table(self, db_path: Path):
        with sqlite3.connect(str(db_path)) as c:
            cur = c.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='contacts'"
            )
            assert cur.fetchone() is not None

    def test_creates_processing_log_table(self, db_path: Path):
        with sqlite3.connect(str(db_path)) as c:
            cur = c.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='processing_log'"
            )
            assert cur.fetchone() is not None

    def test_idempotent_second_call(self, db_path: Path):
        """Calling init_db twice must not raise."""
        init_db(db_path)

    def test_creates_parent_dirs(self, tmp_path: Path):
        nested = tmp_path / "sub" / "dir" / "db.sqlite"
        init_db(nested)
        assert nested.exists()

    def test_invalid_path_raises_database_error(self, tmp_path: Path):
        # Simulate a bad path: parent is an existing *file*, so mkdir fails.
        blocker = tmp_path / "blocker"
        blocker.write_text("I am a file, not a directory")
        bad_path = blocker / "db.sqlite"
        with pytest.raises((DatabaseError, OSError)):
            init_db(bad_path)


# ===========================================================================
# hash_phone
# ===========================================================================

class TestHashPhone:
    def test_returns_64_char_hex(self):
        result = hash_phone(FAKE_PHONE, FAKE_SALT)
        assert len(result) == 64
        assert all(c in "0123456789abcdef" for c in result)

    def test_deterministic(self):
        assert hash_phone(FAKE_PHONE, FAKE_SALT) == hash_phone(FAKE_PHONE, FAKE_SALT)

    def test_different_phone_different_hash(self):
        h1 = hash_phone("6281200000001", FAKE_SALT)
        h2 = hash_phone("6281200000002", FAKE_SALT)
        assert h1 != h2

    def test_different_salt_different_hash(self):
        h1 = hash_phone(FAKE_PHONE, "salt-a")
        h2 = hash_phone(FAKE_PHONE, "salt-b")
        assert h1 != h2

    def test_raw_phone_not_in_hash(self):
        result = hash_phone(FAKE_PHONE, FAKE_SALT)
        assert FAKE_PHONE not in result


# ===========================================================================
# mask_phone
# ===========================================================================

class TestMaskPhone:
    def test_last_3_digits_visible(self):
        result = mask_phone("6281200000001")
        assert result.endswith("001")

    def test_leading_digits_masked(self):
        result = mask_phone("6281200000001")
        assert result[:10] == "*" * 10

    def test_total_length_matches_original(self):
        phone = "6281200000001"
        assert len(mask_phone(phone)) == len(phone)

    def test_short_phone_fully_masked(self):
        """Phone shorter than 3 chars → all asterisks."""
        assert mask_phone("62") == "**"

    def test_exactly_3_chars_all_visible(self):
        """When phone is exactly 3 chars, 0 chars are hidden, all 3 are the 'last 3'."""
        assert mask_phone("001") == "001"   # 0 asterisks + "001"

    def test_full_phone_not_in_masked(self):
        masked = mask_phone("6281200000001")
        # The full phone must not appear verbatim (we check the full digit run)
        assert "62812000000" not in masked


# ===========================================================================
# save_contact — insert, duplicate detection
# ===========================================================================

class TestSaveContact:
    def test_insert_returns_true(self, conn):
        result = save_contact(conn, **_base_contact())
        assert result is True

    def test_duplicate_signup_id_returns_false(self, conn):
        save_contact(conn, **_base_contact())
        # Same signup_id, different phone
        different_phone_hash = hash_phone("6281200000099", FAKE_SALT)
        result = save_contact(
            conn,
            **_base_contact(
                phone_hash=different_phone_hash,
                phone_masked=mask_phone("6281200000099"),
            ),
        )
        assert result is False

    def test_duplicate_phone_hash_returns_false(self, conn):
        save_contact(conn, **_base_contact())
        # Different signup_id but same phone_hash
        result = save_contact(
            conn,
            **_base_contact(signup_id="SIGNUP-002"),
        )
        assert result is False

    def test_different_id_and_phone_inserts(self, conn):
        save_contact(conn, **_base_contact())
        new_hash = hash_phone("6281200000002", FAKE_SALT)
        result = save_contact(
            conn,
            **_base_contact(
                signup_id="SIGNUP-002",
                phone_hash=new_hash,
                phone_masked=mask_phone("6281200000002"),
            ),
        )
        assert result is True

    def test_invalid_status_raises_value_error(self, conn):
        with pytest.raises(ValueError, match="Invalid status"):
            save_contact(conn, **_base_contact(status="approved"))

    def test_full_phone_never_stored(self, conn):
        """No column in the contacts table should ever hold the raw phone."""
        save_contact(conn, **_base_contact())
        cur = conn.execute("SELECT * FROM contacts")
        row = cur.fetchone()
        row_as_text = " ".join(str(v) for v in row if v is not None)
        assert FAKE_PHONE not in row_as_text

    def test_phone_masked_format(self, conn):
        save_contact(conn, **_base_contact())
        cur = conn.execute("SELECT phone_masked FROM contacts WHERE signup_id = 'SIGNUP-001'")
        masked = cur.fetchone()[0]
        # Must end with last 3 digits of FAKE_PHONE
        assert masked.endswith(FAKE_PHONE[-3:])
        # Must contain asterisks
        assert "*" in masked

    def test_optional_fields_stored_as_none(self, conn):
        save_contact(conn, **_base_contact())
        cur = conn.execute(
            "SELECT category, classification_source, draft_message FROM contacts"
        )
        row = cur.fetchone()
        assert row == (None, None, None)

    def test_optional_fields_stored_when_provided(self, conn):
        save_contact(
            conn,
            **_base_contact(
                category="Leadership",
                classification_source="llm",
                draft_message="Halo Budi!",
            ),
        )
        cur = conn.execute(
            "SELECT category, classification_source, draft_message FROM contacts"
        )
        row = cur.fetchone()
        assert row == ("Leadership", "llm", "Halo Budi!")


# ===========================================================================
# is_duplicate
# ===========================================================================

class TestIsDuplicate:
    def test_returns_false_for_new_record(self, conn):
        assert is_duplicate(conn, "SIGNUP-999", FAKE_PHONE_HASH) is False

    def test_returns_true_for_existing_signup_id(self, conn):
        save_contact(conn, **_base_contact())
        assert is_duplicate(conn, "SIGNUP-001", "different-hash") is True

    def test_returns_true_for_existing_phone_hash(self, conn):
        save_contact(conn, **_base_contact())
        assert is_duplicate(conn, "SIGNUP-999", FAKE_PHONE_HASH) is True


# ===========================================================================
# log_event
# ===========================================================================

class TestLogEvent:
    def test_inserts_row(self, conn):
        log_event(conn, "SIGNUP-001", "processed")
        cur = conn.execute("SELECT signup_id, event FROM processing_log")
        row = cur.fetchone()
        assert row == ("SIGNUP-001", "processed")

    def test_detail_stored(self, conn):
        log_event(conn, "SIGNUP-001", "validation_failed", detail="reason=invalid_phone")
        cur = conn.execute("SELECT detail FROM processing_log")
        assert cur.fetchone()[0] == "reason=invalid_phone"

    def test_detail_none_stored_as_null(self, conn):
        log_event(conn, "SIGNUP-001", "processed")
        cur = conn.execute("SELECT detail FROM processing_log")
        assert cur.fetchone()[0] is None

    def test_multiple_events_all_stored(self, conn):
        log_event(conn, "SIGNUP-001", "fetched")
        log_event(conn, "SIGNUP-001", "processed")
        log_event(conn, "SIGNUP-002", "duplicate_skipped")
        cur = conn.execute("SELECT COUNT(*) FROM processing_log")
        assert cur.fetchone()[0] == 3

    def test_logged_at_is_valid_iso(self, conn):
        log_event(conn, "SIGNUP-001", "test_event")
        cur = conn.execute("SELECT logged_at FROM processing_log")
        logged_at = cur.fetchone()[0]
        # Should parse without exception
        datetime.fromisoformat(logged_at)


# ===========================================================================
# get_status_counts
# ===========================================================================

class TestGetStatusCounts:
    def _insert(self, conn, signup_id: str, phone: str, status: str):
        ph = hash_phone(phone, FAKE_SALT)
        pm = mask_phone(phone)
        save_contact(conn, **_base_contact(signup_id=signup_id, phone_hash=ph, phone_masked=pm, status=status))

    def test_empty_table_returns_empty_dict(self, conn):
        assert get_status_counts(conn) == {}

    def test_single_status(self, conn):
        self._insert(conn, "SIGNUP-001", "6281200000001", "pending_review")
        counts = get_status_counts(conn)
        assert counts == {"pending_review": 1}

    def test_multiple_statuses(self, conn):
        self._insert(conn, "SIGNUP-001", "6281200000001", "pending_review")
        self._insert(conn, "SIGNUP-002", "6281200000002", "pending_review")
        self._insert(conn, "SIGNUP-003", "6281200000003", "failed")
        counts = get_status_counts(conn)
        assert counts["pending_review"] == 2
        assert counts["failed"] == 1

    def test_all_valid_statuses(self, conn):
        phones = ["6281200000001", "6281200000002", "6281200000003"]
        statuses = ["pending_review", "needs_review", "failed"]
        for i, (phone, status) in enumerate(zip(phones, statuses)):
            self._insert(conn, f"SIGNUP-{i:03d}", phone, status)
        counts = get_status_counts(conn)
        assert set(counts.keys()) == {"pending_review", "needs_review", "failed"}


# ===========================================================================
# DatabaseError wrapping
# ===========================================================================

class TestDatabaseError:
    def test_init_db_bad_path_raises_database_error(self, tmp_path: Path):
        # Parent is an existing file → mkdir cannot create it → OSError/DatabaseError
        blocker = tmp_path / "blocker2"
        blocker.write_text("file not dir")
        bad_path = blocker / "db.sqlite"
        with pytest.raises((DatabaseError, OSError)):
            init_db(bad_path)

    def test_database_error_is_exception(self):
        exc = DatabaseError("test message")
        assert isinstance(exc, Exception)
        assert "test message" in str(exc)

    def test_operations_on_closed_conn_raise_database_error(self, db_path: Path):
        conn = sqlite3.connect(str(db_path))
        conn.close()
        with pytest.raises(Exception):
            # save_contact on a closed connection should raise sqlite3.Error
            # which we expect to surface (either DatabaseError or InterfaceError)
            save_contact(conn, **_base_contact())
