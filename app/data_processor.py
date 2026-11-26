"""
Sign-up data validator and normaliser for the AIESEC EXPA automation project.

IMPORTANT: The schema defined here (RawSignup, ProcessedSignup) is our OWN
internal mock schema used for local testing.  It is NOT EXPA's real API schema;
EXPA field names, endpoints, and GraphQL queries are intentionally omitted to
avoid inventing undocumented API details.

Pipeline:
  raw dict  →  RawSignup (Pydantic parse)  →  normalise  →  ProcessedSignup
"""

from __future__ import annotations

import json
import logging
import re
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, field_validator

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Custom exception
# ---------------------------------------------------------------------------

class SignupValidationError(ValueError):
    """
    Raised when a sign-up record cannot be processed.

    The ``reason_code`` attribute carries a short machine-readable label
    (e.g. "invalid_phone", "missing_name", "missing_id").  The exception
    message MUST NOT contain personal data (name, phone, interest text).
    """

    def __init__(self, reason_code: str) -> None:
        self.reason_code = reason_code
        super().__init__(reason_code)


# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------

class RawSignup(BaseModel):
    """
    Represents a single record as it arrives from the mock data source.

    This is our internal test schema — not EXPA's production schema.
    Fields are intentionally loose (all strings) to reflect real-world
    messiness before normalisation.
    """

    id: str
    full_name: str
    phone: str
    interest_text: str
    created_at: str

    @field_validator("id", "full_name", mode="before")
    @classmethod
    def _require_non_empty_string(cls, v: Any) -> str:
        if not isinstance(v, str) or not v.strip():
            raise ValueError("field must be a non-empty string")
        return v


class ProcessedSignup(BaseModel):
    """
    A cleaned, normalised sign-up record ready for storage and classification.
    """

    signup_id: str
    first_name: str
    phone_e164: str           # digits only, e.g. "6281200000001"
    interest_text: str        # trimmed to 500 chars, control chars stripped
    created_at: datetime


# ---------------------------------------------------------------------------
# Phone normalisation
# ---------------------------------------------------------------------------

_STRIP_RE = re.compile(r"[\s\-\(\)\+]")


def normalize_phone(raw: str) -> str | None:
    """
    Normalise a raw phone string to E.164 digit-only format for Indonesia.

    Steps:
    1. Strip spaces, dashes, parentheses, and "+" characters.
    2. If the result starts with "0", replace the leading "0" with "62".
    3. Accept strings already starting with "62" unchanged.
    4. Reject anything that is not 10–15 digits or does not start with "62".

    Returns the normalised digit string, or ``None`` if the input is invalid.
    No personal data (the phone number itself) is written to the log.
    """
    if not isinstance(raw, str):
        return None

    cleaned = _STRIP_RE.sub("", raw)

    # Must be all digits after stripping
    if not cleaned.isdigit():
        logger.debug("normalize_phone: non-digit characters remain after strip")
        return None

    if cleaned.startswith("0"):
        cleaned = "62" + cleaned[1:]

    if not cleaned.startswith("62"):
        logger.debug("normalize_phone: result does not start with country code 62")
        return None

    if not (10 <= len(cleaned) <= 15):
        logger.debug("normalize_phone: digit length %d out of range [10, 15]", len(cleaned))
        return None

    return cleaned


# ---------------------------------------------------------------------------
# Name helpers
# ---------------------------------------------------------------------------

def extract_first_name(full_name: str) -> str:
    """
    Extract the first token of *full_name* and return it title-cased.

    Raises:
        ValueError: If *full_name* is empty or contains no non-whitespace token.
    """
    tokens = full_name.strip().split()
    if not tokens:
        raise ValueError("full_name produced no tokens")
    return tokens[0].title()


# ---------------------------------------------------------------------------
# Control-character stripping
# ---------------------------------------------------------------------------

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _strip_control_chars(text: str) -> str:
    """Remove ASCII control characters (keeps newline \\n and tab \\t)."""
    return _CONTROL_CHAR_RE.sub("", text)


# ---------------------------------------------------------------------------
# Single-record processor
# ---------------------------------------------------------------------------

def process_signup(raw: dict[str, Any]) -> ProcessedSignup:
    """
    Validate and normalise a single raw sign-up dict.

    Args:
        raw: A plain dict as loaded from JSON.

    Returns:
        A :class:`ProcessedSignup` with clean, normalised fields.

    Raises:
        SignupValidationError: With a reason_code and NO personal data in the
            message.  Possible codes:

        - ``"missing_id"``      – id field absent or blank
        - ``"missing_name"``    – full_name absent or blank
        - ``"parse_error"``     – Pydantic rejected the record for other reasons
        - ``"invalid_phone"``   – phone could not be normalised
        - ``"invalid_date"``    – created_at is not a valid ISO 8601 datetime
    """
    # --- Check id/name before Pydantic so we can emit the right reason code ---
    signup_id: str = str(raw.get("id", "")).strip()
    if not signup_id:
        raise SignupValidationError("missing_id")

    if not str(raw.get("full_name", "")).strip():
        raise SignupValidationError("missing_name")

    # --- Pydantic parse ---
    try:
        model = RawSignup.model_validate(raw)
    except Exception:
        # Pydantic error – log id only, not field contents
        logger.warning("Pydantic validation failed for signup_id=%s", signup_id)
        raise SignupValidationError("parse_error")

    # --- Phone ---
    phone_e164 = normalize_phone(model.phone)
    if phone_e164 is None:
        logger.warning("Invalid phone for signup_id=%s", signup_id)
        raise SignupValidationError("invalid_phone")

    # --- Date ---
    try:
        created_at = datetime.fromisoformat(model.created_at)
    except ValueError:
        logger.warning("Invalid created_at for signup_id=%s", signup_id)
        raise SignupValidationError("invalid_date")

    # --- First name ---
    try:
        first_name = extract_first_name(model.full_name)
    except ValueError:
        raise SignupValidationError("missing_name")

    # --- Interest text: strip control chars, trim to 500 chars ---
    interest_text = _strip_control_chars(model.interest_text)[:500]

    return ProcessedSignup(
        signup_id=model.id,
        first_name=first_name,
        phone_e164=phone_e164,
        interest_text=interest_text,
        created_at=created_at,
    )


# ---------------------------------------------------------------------------
# Batch processor
# ---------------------------------------------------------------------------

def process_batch(
    raw_list: list[dict[str, Any]],
) -> tuple[list[ProcessedSignup], list[tuple[str, str]]]:
    """
    Process a list of raw sign-up dicts.

    A single bad record never stops the batch; it is captured in the failures
    list instead.

    Args:
        raw_list: List of raw dicts (e.g. loaded from mock_signups.json).

    Returns:
        A 2-tuple of:
        - ``valid``:    List of successfully processed :class:`ProcessedSignup` objects.
        - ``failures``: List of ``(signup_id_or_"unknown", reason_code)`` pairs.
    """
    valid: list[ProcessedSignup] = []
    failures: list[tuple[str, str]] = []

    for raw in raw_list:
        signup_id = str(raw.get("id", "")).strip() or "unknown"
        try:
            processed = process_signup(raw)
            valid.append(processed)
            logger.info("Processed signup_id=%s successfully", signup_id)
        except SignupValidationError as exc:
            logger.warning(
                "Skipping signup_id=%s reason=%s", signup_id, exc.reason_code
            )
            failures.append((signup_id, exc.reason_code))
        except Exception:
            logger.exception("Unexpected error processing signup_id=%s", signup_id)
            failures.append((signup_id, "unexpected_error"))

    logger.info(
        "Batch complete: %d valid, %d failed out of %d total",
        len(valid),
        len(failures),
        len(raw_list),
    )
    return valid, failures


# ---------------------------------------------------------------------------
# Mock file loader
# ---------------------------------------------------------------------------

def load_mock_signups(path: str | Path) -> list[dict[str, Any]]:
    """
    Load sign-up records from a local JSON file.

    Args:
        path: Filesystem path to the JSON file (must contain a JSON array).

    Returns:
        A list of raw dicts.

    Raises:
        FileNotFoundError: If the file does not exist at *path*.
        ValueError:        If the file contains invalid JSON or the top-level
                           value is not a JSON array.
    """
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"Mock signup file not found: {p}")

    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in mock signup file: {p}") from exc

    if not isinstance(data, list):
        raise ValueError(
            f"Expected a JSON array at the top level of {p}, got {type(data).__name__}"
        )

    logger.debug("Loaded %d raw records from %s", len(data), p)
    return data
