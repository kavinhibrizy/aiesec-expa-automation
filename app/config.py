"""
Configuration loader for the AIESEC EXPA automation project.
Reads all settings from environment variables (via a .env file) and exposes
them as a frozen dataclass so the rest of the app never touches os.environ
directly.  Secret values are masked in __repr__ for safe logging.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Load .env once at import time (safe to call multiple times – dotenv is
# idempotent and will not overwrite vars already set in the environment).
# ---------------------------------------------------------------------------
load_dotenv(Path(__file__).parent.parent / ".env", override=False)

_MASK = "***"
_SECRET_FIELDS = {"expa_access_token", "llm_api_key", "phone_hash_salt"}


@dataclass(frozen=True)
class Settings:
    """
    Immutable application settings.

    All fields are populated exclusively from environment variables; no
    default values embed credentials or personally-identifiable information.
    Secret fields (tokens, keys, salt) are masked when the object is printed
    or converted to a string so they cannot accidentally appear in log files.
    """

    expa_mode: str
    expa_api_url: str
    expa_access_token: str
    expa_query_file: str
    expa_mapping_file: str
    llm_provider: str
    llm_api_key: str
    llm_model: str
    alert_webhook_url: str
    db_path: str
    phone_hash_salt: str

    def __repr__(self) -> str:  # noqa: D105
        parts = []
        for f in self.__dataclass_fields__:  # type: ignore[attr-defined]
            value = _MASK if f in _SECRET_FIELDS else getattr(self, f)
            parts.append(f"{f}={value!r}")
        return f"Settings({', '.join(parts)})"


def get_settings() -> Settings:
    """
    Build and return a :class:`Settings` instance from environment variables.

    Environment variables read (all optional except where noted):
    - EXPA_MODE            Operational mode: "mock" or "staging" (default: "mock")
    - EXPA_API_URL         Base URL for the EXPA staging API (may be empty in mock mode)
    - EXPA_ACCESS_TOKEN    Bearer token for EXPA API (secret – never logged)
    - EXPA_QUERY_FILE      Path to the GraphQL query file (must be created after Altair verification)
    - EXPA_MAPPING_FILE    Path to the JSON field-mapping file (must be created after Altair verification)
    - LLM_PROVIDER         LLM backend to use, e.g. "none", "openai" (default: "none")
    - LLM_API_KEY          API key for the chosen LLM provider (secret – never logged)
    - LLM_MODEL            Model identifier, e.g. "gpt-4o-mini"
    - ALERT_WEBHOOK_URL    Webhook URL for human-alert notifications
    - DB_PATH              Filesystem path to the SQLite database (default: "data/contacts.db")
    - PHONE_HASH_SALT      Salt used when hashing phone numbers for deduplication (secret)
    """
    settings = Settings(
        expa_mode=os.getenv("EXPA_MODE", "mock"),
        expa_api_url=os.getenv("EXPA_API_URL", ""),
        expa_access_token=os.getenv("EXPA_ACCESS_TOKEN", ""),
        expa_query_file=os.getenv("EXPA_QUERY_FILE", ""),
        expa_mapping_file=os.getenv("EXPA_MAPPING_FILE", ""),
        llm_provider=os.getenv("LLM_PROVIDER", "none"),
        llm_api_key=os.getenv("LLM_API_KEY", ""),
        llm_model=os.getenv("LLM_MODEL", ""),
        alert_webhook_url=os.getenv("ALERT_WEBHOOK_URL", ""),
        db_path=os.getenv("DB_PATH", "data/contacts.db"),
        phone_hash_salt=os.getenv("PHONE_HASH_SALT", ""),
    )
    # Log only non-secret, structural settings so we can confirm mode at startup.
    logger.debug(
        "Settings loaded: expa_mode=%s llm_provider=%s db_path=%s",
        settings.expa_mode,
        settings.llm_provider,
        settings.db_path,
    )
    return settings
