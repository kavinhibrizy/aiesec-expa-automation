"""
SQLite persistence layer for the AIESEC EXPA automation project.

Responsibilities:
- Create and migrate the 'contacts' and 'processing_log' tables.
- Store processed sign-up contacts without ever persisting a raw phone number.
  Privacy controls: phone is stored only as an HMAC-SHA256 hash (for
  deduplication) and a masked string showing the last 3 digits.
- Detect duplicates via UNIQUE constraints on signup_id and phone_hash.
- Emit structured events to processing_log; detail column must never contain
  personal data.
- Wrap all sqlite3.Error exceptions in a custom DatabaseError so callers
  never need to import sqlite3 directly.

This module is intentionally independent of EXPA's real API schema.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Allowed values
# ---------------------------------------------------------------------------

VALID_STATUSES: frozenset[str] = frozenset(
    {"pending_review", "needs_review", "failed"}
)

# ---------------------------------------------------------------------------
# Custom exception
# ---------------------------------------------------------------------------


class DatabaseError(Exception):
    """
    Wraps any sqlite3.Error raised inside this module.

    Callers catch ``DatabaseError`` rather than sqlite3-specific types so
    the rest of the application stays decoupled from the storage backend.
    The message is intentionally short and free of personal data.
    """


# ---------------------------------------------------------------------------
# Schema DDL
# ---------------------------------------------------------------------------

_DDL_CONTACTS = """
CREATE TABLE IF NOT EXISTS contacts (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    signup_id             TEXT    NOT NULL UNIQUE,
    phone_hash            TEXT    NOT NULL UNIQUE,
    first_name            TEXT    NOT NULL,
    phone_masked          TEXT    NOT NULL,
    category              TEXT,
    classification_source TEXT,
    status                TEXT    NOT NULL,
    draft_message         TEXT,
    created_at            TEXT    NOT NULL,
    processed_at          TEXT    NOT NULL
);
"""

_DDL_PROCESSING_LOG = """
CREATE TABLE IF NOT EXISTS processing_log (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    signup_id  TEXT,
    event      TEXT    NOT NULL,
    detail     TEXT,
    logged_at  TEXT    NOT NULL
);
"""


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def init_db(db_path: str | Path) -> None:
    """
    Create the database file and ensure both tables exist.

    Safe to call on every startup (uses CREATE TABLE IF NOT EXISTS).

    Args:
        db_path: Filesystem path for the SQLite database file.
                 Parent directories are created automatically.

    Raises:
        DatabaseError: If SQLite reports any error during initialisation.
    """
    path = Path(db_path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise DatabaseError(f"init_db could not create directory for {path}: {exc}") from exc

    try:
        with sqlite3.connect(str(path)) as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute(_DDL_CONTACTS)
            conn.execute(_DDL_PROCESSING_LOG)
            conn.commit()
        logger.debug("Database initialised at %s", path)
    except sqlite3.Error as exc:
        raise DatabaseError(f"init_db failed: {exc}") from exc


def hash_phone(phone_e164: str, salt: str) -> str:
    """
    Return the HMAC-SHA256 hex digest of *phone_e164* keyed with *salt*.

    The result is used as the unique ``phone_hash`` column value so we can
    detect same-phone duplicates without ever storing the number itself.

    Args:
        phone_e164: Digit-only phone string (e.g. "6281200000001").
        salt:       Secret salt from :attr:`~app.config.Settings.phone_hash_salt`.

    Returns:
        64-character lowercase hex string.
    """
    return hmac.new(
        salt.encode("utf-8"),
        phone_e164.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def mask_phone(phone_e164: str) -> str:
    """
    Return a masked phone string that reveals only the last 3 digits.

    Example: "6281200000001" → "62**********001"

    The mask character count equals the number of hidden digits so the
    overall length matches the original, making the format unambiguous
    without exposing the full number.

    Args:
        phone_e164: Digit-only phone string.

    Returns:
        Masked string with asterisks replacing all but the last 3 characters.
    """
    if len(phone_e164) < 3:
        return "*" * len(phone_e164)
    visible = phone_e164[-3:]
    return "*" * (len(phone_e164) - 3) + visible


def is_duplicate(conn: sqlite3.Connection, signup_id: str, phone_hash: str) -> bool:
    """
    Check whether a record with the given *signup_id* OR *phone_hash* already
    exists in the contacts table.

    This is a best-effort pre-check; the definitive duplicate guard is the
    UNIQUE constraint enforced by :func:`save_contact`.

    Args:
        conn:       An open SQLite connection (not closed by this function).
        signup_id:  The sign-up identifier to check.
        phone_hash: HMAC-SHA256 hex digest of the normalised phone number.

    Returns:
        ``True`` if a matching row exists, ``False`` otherwise.

    Raises:
        DatabaseError: On any SQLite error.
    """
    try:
        cur = conn.execute(
            "SELECT 1 FROM contacts WHERE signup_id = ? OR phone_hash = ? LIMIT 1",
            (signup_id, phone_hash),
        )
        return cur.fetchone() is not None
    except sqlite3.Error as exc:
        raise DatabaseError(f"is_duplicate query failed: {exc}") from exc


def save_contact(
    conn: sqlite3.Connection,
    *,
    signup_id: str,
    phone_hash: str,
    first_name: str,
    phone_masked: str,
    status: str,
    created_at: str,
    processed_at: str,
    category: str | None = None,
    classification_source: str | None = None,
    draft_message: str | None = None,
) -> bool:
    """
    Insert a new contact row into the database.

    Relies on the UNIQUE constraints on ``signup_id`` and ``phone_hash`` as
    the authoritative duplicate check; an ``sqlite3.IntegrityError`` is caught
    and translated to a ``False`` return value so callers can handle the race
    condition safely.

    Args:
        conn:                  An open SQLite connection.
        signup_id:             Unique sign-up identifier (e.g. "SIGNUP-001").
        phone_hash:            HMAC-SHA256 hex digest of the normalised phone.
        first_name:            Extracted first name (title-cased).
        phone_masked:          Masked phone string (last 3 digits visible).
        status:                One of ``VALID_STATUSES``.
        created_at:            ISO 8601 string from the original sign-up record.
        processed_at:          ISO 8601 UTC string of when processing occurred.
        category:              Optional interest category label.
        classification_source: Optional label indicating the classifier used.
        draft_message:         Optional pre-drafted outreach message.

    Returns:
        ``True`` if the row was inserted; ``False`` if it was a duplicate.

    Raises:
        ValueError:     If *status* is not in :data:`VALID_STATUSES`.
        DatabaseError:  On any non-integrity SQLite error.
    """
    if status not in VALID_STATUSES:
        raise ValueError(
            f"Invalid status {status!r}. Must be one of {sorted(VALID_STATUSES)}."
        )

    sql = """
        INSERT INTO contacts
            (signup_id, phone_hash, first_name, phone_masked,
             category, classification_source, status,
             draft_message, created_at, processed_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """
    params = (
        signup_id,
        phone_hash,
        first_name,
        phone_masked,
        category,
        classification_source,
        status,
        draft_message,
        created_at,
        processed_at,
    )

    try:
        conn.execute(sql, params)
        conn.commit()
        logger.info("Saved contact signup_id=%s", signup_id)
        return True
    except sqlite3.IntegrityError:
        # UNIQUE constraint violation → duplicate record
        logger.warning("Duplicate contact detected for signup_id=%s", signup_id)
        return False
    except sqlite3.Error as exc:
        raise DatabaseError(f"save_contact failed for signup_id={signup_id}: {exc}") from exc


def log_event(
    conn: sqlite3.Connection,
    signup_id: str,
    event: str,
    detail: str | None = None,
) -> None:
    """
    Append a row to the ``processing_log`` table.

    ``detail`` must NOT contain personal data (name, phone, interest text);
    callers are responsible for sanitising it before passing it here.

    Args:
        conn:      An open SQLite connection.
        signup_id: The sign-up identifier this event relates to.
        event:     Short event label (e.g. "processed", "duplicate_skipped").
        detail:    Optional non-personal context (e.g. "reason=invalid_phone").

    Raises:
        DatabaseError: On any SQLite error.
    """
    logged_at = datetime.now(timezone.utc).isoformat()
    try:
        conn.execute(
            "INSERT INTO processing_log (signup_id, event, detail, logged_at) VALUES (?, ?, ?, ?)",
            (signup_id, event, detail, logged_at),
        )
        conn.commit()
        logger.debug("Log event signup_id=%s event=%s", signup_id, event)
    except sqlite3.Error as exc:
        raise DatabaseError(f"log_event failed: {exc}") from exc


def get_status_counts(conn: sqlite3.Connection) -> dict[str, int]:
    """
    Return a mapping of ``{status: count}`` for all rows in the contacts table.

    Args:
        conn: An open SQLite connection.

    Returns:
        A dict such as ``{"pending_review": 5, "failed": 1}``.
        Statuses with zero rows are omitted.

    Raises:
        DatabaseError: On any SQLite error.
    """
    try:
        cur = conn.execute(
            "SELECT status, COUNT(*) FROM contacts GROUP BY status"
        )
        return {row[0]: row[1] for row in cur.fetchall()}
    except sqlite3.Error as exc:
        raise DatabaseError(f"get_status_counts failed: {exc}") from exc
