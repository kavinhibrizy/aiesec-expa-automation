"""
Pipeline orchestrator for the AIESEC EXPA automation project.

Flow (all steps for AIESEC Indonesia IID use-case):
  1.  Init DB
  2.  Fetch sign-ups (mock or staging)
  3.  Validate & normalise (data_processor.process_batch)
  4.  For each valid record:
        a. Duplicate check (is_duplicate) — skip if already seen
        b. Classify interest text (classifier.classify) — ONLY text, never name/phone
        c. Build WhatsApp draft and wa.me click-to-chat link
        d. Save to DB (status pending_review or needs_review)
        e. Log event
  5.  Write data/review_drafts.json for human review
  6.  Send one summary alert if any failures occurred
  7.  Return RunSummary

IMPORTANT: Messages are NEVER sent by this code.
  The review file (data/review_drafts.json) holds the drafts and links.
  A human reviews the file and manually sends them via WhatsApp.
  data/review_drafts.json is in .gitignore because it may contain names.

Privacy contract:
  - Logs and alerts contain only signup_id, reason codes, and counts.
  - Console output uses masked phone numbers only.
  - Full phone numbers, interest text, and names never appear in logs/app.log.
"""

from __future__ import annotations

import argparse
import json
import logging
import logging.handlers
import os
import shutil
import sqlite3
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.classifier import classify, needs_human_review
from app.config import Settings, get_settings
from app.data_processor import process_batch
from app.database import (
    DatabaseError,
    hash_phone,
    init_db,
    is_duplicate,
    log_event,
    mask_phone,
    save_contact,
)
from app.expa_client import ExpaApiError, ExpaConfigError, ExpaNotConfiguredError, get_source
from app.notifier import send_alert
from app.whatsapp_draft import build_click_to_chat_link, build_draft

logger = logging.getLogger(__name__)

_LOG_DIR = Path("logs")
_LOG_FILE = _LOG_DIR / "app.log"
_REVIEW_FILE = Path("data") / "review_drafts.json"

# ---------------------------------------------------------------------------
# Logging setup
# ---------------------------------------------------------------------------


def setup_logging() -> None:
    """
    Configure root logging with:
    - A rotating file handler  → logs/app.log  (1 MB, 3 backups)
    - A stream handler         → console (stderr)

    Format: ``%(asctime)s %(levelname)s %(name)s %(message)s``

    Creates the ``logs/`` directory if it does not exist.
    """
    _LOG_DIR.mkdir(parents=True, exist_ok=True)

    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")

    file_handler = logging.handlers.RotatingFileHandler(
        _LOG_FILE,
        maxBytes=1_048_576,  # 1 MB
        backupCount=3,
        encoding="utf-8",
    )
    file_handler.setFormatter(fmt)
    file_handler.setLevel(logging.DEBUG)

    console_handler = logging.StreamHandler()
    console_handler.setFormatter(fmt)
    console_handler.setLevel(logging.INFO)

    root = logging.getLogger()
    root.setLevel(logging.DEBUG)
    # Avoid adding duplicate handlers on repeated calls (e.g. in tests)
    if not root.handlers:
        root.addHandler(file_handler)
        root.addHandler(console_handler)


# ---------------------------------------------------------------------------
# RunSummary
# ---------------------------------------------------------------------------


@dataclass
class RunSummary:
    """
    Counters collected during a single pipeline run.

    All counters are non-personal; they describe record dispositions, not
    individuals.
    """

    fetched: int = 0
    processed_ok: int = 0
    skipped_duplicates: int = 0
    validation_failures: int = 0
    needs_review: int = 0
    processing_failures: int = 0
    failure_reason_codes: list[str] = field(default_factory=list)
    run_failed: bool = False          # True only on a fatal (early-exit) failure

    def format(self) -> str:
        """Return a short human-readable text summary."""
        lines = [
            "── Pipeline Run Summary ──────────────────",
            f"  Fetched            : {self.fetched}",
            f"  Processed OK       : {self.processed_ok}",
            f"  Skipped (duplicate): {self.skipped_duplicates}",
            f"  Validation failures: {self.validation_failures}",
            f"  Needs human review : {self.needs_review}",
            f"  Processing failures: {self.processing_failures}",
        ]
        if self.failure_reason_codes:
            lines.append(f"  Reason codes       : {', '.join(self.failure_reason_codes)}")
        if self.run_failed:
            lines.append("  ** RUN FAILED (see alerts) **")
        lines.append("─────────────────────────────────────────")
        return "\n".join(lines)


def _load_existing_review_drafts(review_file: Path) -> list[dict[str, Any]]:
    """
    Load existing review drafts from *review_file* if it exists and is a JSON list.

    If the file exists but is corrupt, back it up to ``<review_file>.bak``,
    log a warning without any file content, and return an empty list.
    """
    if not review_file.exists():
        return []

    backup_file = review_file.with_name(f"{review_file.name}.bak")
    try:
        raw_text = review_file.read_text(encoding="utf-8")
        data = json.loads(raw_text)
        if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
            raise ValueError("review file must contain a JSON list of objects")
        return data
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        try:
            shutil.copyfile(review_file, backup_file)
            logger.warning(
                "Corrupt review file %s (%s); backed up to %s and starting fresh.",
                review_file.name,
                type(exc).__name__,
                backup_file.name,
            )
        except OSError as copy_exc:
            logger.warning(
                "Corrupt review file %s (%s) and backup failed (%s); starting fresh.",
                review_file.name,
                type(exc).__name__,
                type(copy_exc).__name__,
            )
        return []


def _merge_review_drafts(
    existing: list[dict[str, Any]],
    new_records: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """
    Merge *existing* and *new_records* by ``signup_id``.

    Existing entries are kept in order; new entries are appended only if their
    ``signup_id`` is not already present.
    """
    merged: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for entry in (*existing, *new_records):
        sid = entry.get("signup_id")
        if not isinstance(sid, str) or not sid or sid in seen_ids:
            continue
        seen_ids.add(sid)
        merged.append(entry)

    return merged


def _write_review_drafts_atomic(
    review_file: Path,
    records: list[dict[str, Any]],
) -> None:
    """
    Atomically write *records* as JSON to *review_file*.

    Writes to a temporary file in the same directory and replaces the target
    with ``os.replace``.
    """
    review_file.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(records, ensure_ascii=False, indent=2)

    fd, tmp_name = tempfile.mkstemp(
        dir=str(review_file.parent),
        prefix=f".{review_file.stem}_",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        file_obj = os.fdopen(fd, "w", encoding="utf-8")
    except BaseException:
        os.close(fd)
        tmp_path.unlink(missing_ok=True)
        raise

    try:
        with file_obj:
            file_obj.write(payload)
            file_obj.flush()
            os.fsync(file_obj.fileno())
        os.replace(tmp_path, review_file)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


# ---------------------------------------------------------------------------
# Pipeline
# ---------------------------------------------------------------------------


def run_pipeline(
    settings: Settings,
    source: Any = None,         # injected for tests; None → auto via get_source
) -> RunSummary:
    """
    Execute the full AIESEC EXPA sign-up automation pipeline.

    Args:
        settings: Application settings (from :func:`~app.config.get_settings`).
        source:   Optional pre-built :class:`~app.expa_client.SignupSource`
                  (used in tests to avoid real network calls).

    Returns:
        A :class:`RunSummary` with counts for this run.
    """
    summary = RunSummary()
    review_records: list[dict[str, str]] = []

    # ------------------------------------------------------------------ step 1
    # Initialise database — fatal if this fails
    # ------------------------------------------------------------------ ------
    try:
        init_db(settings.db_path)
        logger.info("Database initialised: path=%s", settings.db_path)
    except (DatabaseError, OSError) as exc:
        msg = f"DB init failed: {type(exc).__name__}"
        logger.critical(msg)
        send_alert(settings, "Pipeline fatal: DB init failed", msg, level="error")
        summary.run_failed = True
        return summary

    # ------------------------------------------------------------------ step 2
    # Fetch sign-ups
    # ------------------------------------------------------------------ ------
    if source is None:
        try:
            source = get_source(settings)
        except (ExpaNotConfiguredError, ExpaConfigError, ValueError) as exc:
            msg = f"Source configuration error: {type(exc).__name__}"
            logger.error(msg)
            send_alert(settings, "Pipeline failed: source config error", msg)
            summary.run_failed = True
            return summary

    try:
        raw_records = source.fetch_new_signups()
        summary.fetched = len(raw_records)
        logger.info("Fetched %d raw records.", summary.fetched)
    except (ExpaApiError, ExpaNotConfiguredError, ExpaConfigError, FileNotFoundError, ValueError, Exception) as exc:
        msg = f"Fetch failed: {type(exc).__name__}"
        logger.error(msg)
        send_alert(settings, "Pipeline failed: fetch error", msg)
        summary.run_failed = True
        return summary

    # ------------------------------------------------------------------ step 3
    # Validate & normalise
    # ------------------------------------------------------------------ ------
    valid_signups, failures = process_batch(raw_records)
    summary.validation_failures = len(failures)

    with sqlite3.connect(settings.db_path) as conn:
        for signup_id, reason_code in failures:
            summary.failure_reason_codes.append(reason_code)
            try:
                log_event(conn, signup_id, "validation_failed", detail=f"reason={reason_code}")
            except DatabaseError:
                logger.warning("Could not log validation_failed for signup_id=%s", signup_id)

    # ------------------------------------------------------------------ step 4
    # Process each valid signup independently
    # ------------------------------------------------------------------ ------
    with sqlite3.connect(settings.db_path) as conn:
        for signup in valid_signups:
            sid = signup.signup_id
            try:
                # a. Duplicate check — skip AI call if already in DB
                phone_hash = hash_phone(signup.phone_e164, settings.phone_hash_salt)
                if is_duplicate(conn, sid, phone_hash):
                    summary.skipped_duplicates += 1
                    log_event(conn, sid, "skipped_duplicate")
                    logger.info("Skipped duplicate signup_id=%s", sid)
                    continue

                # b. Classify — ONLY interest_text is passed; never name or phone
                result = classify(signup.interest_text, settings)

                # c. Build draft and link
                draft_msg = build_draft(signup.first_name, result.category)
                link = build_click_to_chat_link(signup.phone_e164, draft_msg)

                # d. Save to DB
                status = "needs_review" if needs_human_review(result) else "pending_review"
                phone_masked = mask_phone(signup.phone_e164)
                inserted = save_contact(
                    conn,
                    signup_id=sid,
                    phone_hash=phone_hash,
                    first_name=signup.first_name,
                    phone_masked=phone_masked,
                    status=status,
                    created_at=signup.created_at.isoformat(),
                    processed_at=datetime.now(timezone.utc).isoformat(),
                    category=result.category,
                    classification_source=result.source,
                    draft_message=draft_msg,
                )

                if not inserted:
                    # Race condition — UNIQUE constraint fired after the pre-check
                    summary.skipped_duplicates += 1
                    log_event(conn, sid, "skipped_duplicate", detail="race_condition")
                    continue

                summary.processed_ok += 1
                if status == "needs_review":
                    summary.needs_review += 1

                # e. Log event — no personal data; only signup_id, category, source
                log_event(
                    conn, sid, "processed",
                    detail=f"category={result.category} source={result.source}",
                )
                logger.info(
                    "Processed signup_id=%s category=%s source=%s phone_masked=%s",
                    sid, result.category, result.source, phone_masked,
                )

                # f. Collect for review file — contains first_name and link
                #    (this file stays local; it is in .gitignore)
                review_records.append(
                    {
                        "signup_id": sid,
                        "category": result.category,
                        "phone_masked": phone_masked,  # masked — no full phone
                        "draft_message": draft_msg,
                        "click_to_chat": link,
                        "needs_review": str(status == "needs_review"),
                    }
                )

            except DatabaseError as exc:
                logger.error(
                    "DB error for signup_id=%s exc_type=%s", sid, type(exc).__name__
                )
                summary.processing_failures += 1
                summary.failure_reason_codes.append("db_error")
                try:
                    log_event(conn, sid, "processing_failed", detail="reason=db_error")
                except DatabaseError:
                    pass
                # Do NOT save; a later run can retry this record.
                continue

            except Exception as exc:
                # Log only signup_id and exception class — no personal data
                logger.error(
                    "Unexpected error for signup_id=%s exc_type=%s",
                    sid, type(exc).__name__,
                )
                summary.processing_failures += 1
                summary.failure_reason_codes.append("unexpected_error")
                try:
                    log_event(conn, sid, "processing_failed", detail="reason=unexpected_error")
                except DatabaseError:
                    pass
                # Do NOT save; a later run can retry this record.
                continue

    # ------------------------------------------------------------------ step 5
    # Merge & atomically write review file — stays local; console shows masked phone only
    # ------------------------------------------------------------------ ------
    try:
        existing_drafts = _load_existing_review_drafts(_REVIEW_FILE)
        merged_drafts = _merge_review_drafts(existing_drafts, review_records)
        _write_review_drafts_atomic(_REVIEW_FILE, merged_drafts)
        logger.info(
            "Review drafts written to %s (%d total, %d new).",
            _REVIEW_FILE,
            len(merged_drafts),
            len(review_records),
        )
    except OSError as exc:
        logger.warning("Could not write review file: %s", type(exc).__name__)

    # ------------------------------------------------------------------ step 6
    # One summary alert if anything went wrong
    # ------------------------------------------------------------------ ------
    had_issues = (
        summary.validation_failures > 0
        or summary.processing_failures > 0
        or summary.run_failed
    )
    if had_issues:
        detail = (
            f"validation_failures={summary.validation_failures} "
            f"processing_failures={summary.processing_failures} "
            f"reasons={','.join(summary.failure_reason_codes)}"
        )
        send_alert(
            settings,
            "Pipeline completed with issues",
            detail,
            level="warning",
        )

    logger.info("Pipeline complete. %s", summary.format().replace("\n", " | "))
    return summary


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    """
    CLI entry point for the AIESEC EXPA automation pipeline.

    Args:
        argv: Argument list (defaults to sys.argv). Pass a list in tests.

    Returns:
        0 on a completed run (even with some skipped/failed records).
        1 on a fatal pipeline failure or unhandled exception.
    """
    setup_logging()

    parser = argparse.ArgumentParser(
        description="AIESEC EXPA sign-up automation pipeline"
    )
    parser.add_argument(
        "--mode",
        choices=["mock", "staging"],
        default=None,
        help="Override EXPA_MODE (mock or staging).",
    )
    parser.add_argument(
        "--db-path",
        default=None,
        help="Override DB_PATH.",
    )
    args = parser.parse_args(argv)

    try:
        settings = get_settings()

        # Apply CLI overrides (rebuild the frozen dataclass)
        overrides: dict[str, str] = {}
        if args.mode is not None:
            overrides["expa_mode"] = args.mode
        if args.db_path is not None:
            overrides["db_path"] = args.db_path

        if overrides:
            import dataclasses
            settings = dataclasses.replace(settings, **overrides)

        summary = run_pipeline(settings)
        print(summary.format())
        return 1 if summary.run_failed else 0

    except Exception as exc:
        # Last-resort catch — no unhandled traceback should ever escape main()
        logger.critical("Unhandled exception in main: %s", type(exc).__name__, exc_info=True)
        try:
            settings = get_settings()
            send_alert(settings, "Pipeline crashed", f"exc_type={type(exc).__name__}")
        except Exception:
            pass  # If even alerting fails, we still exit cleanly
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
