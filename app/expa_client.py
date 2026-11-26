"""
EXPA sign-up data source abstraction for the AIESEC EXPA automation project.

Two implementations are provided:

- **MockSource** – reads ``data/mock_signups.json`` for local development.
  Safe to use at any time with no credentials required.

- **ExpaGraphQLSource** – sends a GraphQL query to the EXPA *staging* API.
  IMPORTANT: This path is UNTESTED until staging access is approved and the
  following two developer-created files exist:

  * ``query_file`` – a ``.graphql`` file containing the exact GraphQL query
    to run, created by the developer after verifying the schema in Altair
    against the EXPA staging endpoint.

  * ``mapping_file`` – a JSON file describing how to extract records from the
    API response into our internal mock schema.  Format::

        {
            "list_path": "data.some.nested.key",
            "fields": {
                "id":            "<response field path>",
                "full_name":     "<response field path>",
                "phone":         "<response field path>",
                "interest_text": "<response field path>",
                "created_at":    "<response field path>"
            }
        }

    Paths use dot notation; integer segments index into lists.
    The developer must create this file after verifying the real EXPA response
    shape.  No EXPA field names are hardcoded in this module.

SECURITY:
- Production host (gis-api.aiesec.org) is blocked; staging only.
- Only HTTPS URLs are accepted.
- The access token is sent in the ``Authorization`` header exactly as stored.
  Whether a ``"Bearer "`` prefix is required is NOT documented and must be
  verified against the EXPA developer guide before use.
- The token and all response payloads are NEVER written to logs.
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any, Protocol, TYPE_CHECKING

import requests

from app.data_processor import load_mock_signups

if TYPE_CHECKING:
    from app.config import Settings

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_PRODUCTION_HOST: str = "gis-api.aiesec.org"
_BASE_DELAY: float = 1.0
_MAX_RETRIES: int = 2
_RETRYABLE_HTTP_CODES: frozenset[int] = frozenset({429})

# ---------------------------------------------------------------------------
# Custom exceptions
# ---------------------------------------------------------------------------


class ExpaNotConfiguredError(Exception):
    """
    Raised when required configuration (URL, token, file paths) is missing
    or empty.  This is a setup problem, not a runtime API error.
    """


class ExpaConfigError(Exception):
    """
    Raised when the configuration is present but violates a safety rule
    (e.g. production URL used in development, non-HTTPS URL).
    """


class ExpaApiError(Exception):
    """
    Raised when the EXPA API returns an unexpected response (GraphQL errors,
    network failure after all retries, bad response structure).
    Message is intentionally short and free of response body content.
    """


# ---------------------------------------------------------------------------
# Protocol (structural typing — no ABC needed)
# ---------------------------------------------------------------------------


class SignupSource(Protocol):
    """
    Protocol for all sign-up data sources.

    Implementations must return raw dicts in the **internal mock schema**:
    ``id``, ``full_name``, ``phone``, ``interest_text``, ``created_at``.
    This schema is NOT EXPA's real API schema.
    """

    def fetch_new_signups(self) -> list[dict]:  # noqa: D102
        ...


# ---------------------------------------------------------------------------
# Mock source
# ---------------------------------------------------------------------------


class MockSource:
    """
    Loads sign-up records from a local JSON file.

    Uses the ``load_mock_signups`` helper so file-not-found and invalid-JSON
    errors are reported cleanly.
    """

    def __init__(self, path: str | Path = "data/mock_signups.json") -> None:
        self._path = Path(path)

    def fetch_new_signups(self) -> list[dict]:
        """Return all records from the mock JSON file."""
        records = load_mock_signups(self._path)
        logger.info("MockSource loaded %d records from %s", len(records), self._path)
        return records


# ---------------------------------------------------------------------------
# EXPA GraphQL source (staging only)
# ---------------------------------------------------------------------------


def _get_nested(data: Any, path: str) -> Any:
    """
    Traverse a nested dict/list using a dot-separated *path*.

    Integer segments (e.g. ``"0"``) index into lists; all other segments are
    dict keys.

    Raises:
        KeyError, IndexError, TypeError, ValueError: if the path cannot be
        followed.
    """
    current = data
    for segment in path.split("."):
        if isinstance(current, list):
            current = current[int(segment)]
        else:
            current = current[segment]
    return current


class ExpaGraphQLSource:
    """
    Fetches sign-up records from the EXPA staging GraphQL API.

    See module docstring for the ``query_file`` and ``mapping_file``
    requirements.  This class validates configuration eagerly in
    ``__init__`` so errors surface before any network call is attempted.
    """

    def __init__(
        self,
        settings: "Settings",
        query_file: str | Path,
        mapping_file: str | Path,
    ) -> None:
        # --- Required config present? ---
        if not settings.expa_api_url:
            raise ExpaNotConfiguredError("EXPA_API_URL is not set or empty")
        if not settings.expa_access_token:
            raise ExpaNotConfiguredError("EXPA_ACCESS_TOKEN is not set or empty")
        if not str(query_file):
            raise ExpaNotConfiguredError("EXPA_QUERY_FILE path is not set or empty")
        if not str(mapping_file):
            raise ExpaNotConfiguredError("EXPA_MAPPING_FILE path is not set or empty")

        # --- Safety checks ---
        import urllib.parse
        parsed = urllib.parse.urlparse(settings.expa_api_url)

        if parsed.scheme != "https":
            raise ExpaConfigError(
                f"EXPA_API_URL must use https (got scheme={parsed.scheme!r})"
            )
        if parsed.hostname == _PRODUCTION_HOST:
            raise ExpaConfigError("production is not allowed for development")

        self._url = settings.expa_api_url
        # Token stored as attribute; NEVER logged
        self._token = settings.expa_access_token
        self._query_file = Path(query_file)
        self._mapping_file = Path(mapping_file)

    # ------------------------------------------------------------------

    def fetch_new_signups(self) -> list[dict]:
        """
        Execute the GraphQL query and return mapped records.

        Raises:
            ExpaNotConfiguredError: If query or mapping files cannot be read.
            ExpaApiError:           On GraphQL errors, bad response structure,
                                    or network failure after all retries.
        """
        query_text = self._read_query()
        mapping = self._read_mapping()

        response_data = self._post_with_retry(query_text)

        if "errors" in response_data:
            # Never dump the response body — it may contain personal data
            raise ExpaApiError(
                "EXPA GraphQL response contained errors; check staging logs"
            )

        return self._map_records(response_data, mapping)

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _read_query(self) -> str:
        try:
            return self._query_file.read_text(encoding="utf-8")
        except OSError as exc:
            raise ExpaNotConfiguredError(
                f"Cannot read EXPA query file ({self._query_file.name}): "
                "create it after verifying the schema in Altair"
            ) from exc

    def _read_mapping(self) -> dict:
        try:
            raw = self._mapping_file.read_text(encoding="utf-8")
            return json.loads(raw)
        except OSError as exc:
            raise ExpaNotConfiguredError(
                f"Cannot read EXPA mapping file ({self._mapping_file.name}): "
                "create it after verifying the schema in Altair"
            ) from exc
        except json.JSONDecodeError as exc:
            raise ExpaNotConfiguredError(
                f"EXPA mapping file contains invalid JSON: {exc}"
            ) from exc

    def _post_with_retry(self, query_text: str) -> dict:
        """
        POST the GraphQL query with exponential back-off retry.

        Retries on: Timeout, ConnectionError, HTTP 429, HTTP 5xx.
        Does NOT retry other 4xx errors.

        NOTE: The Authorization header carries the token exactly as stored.
        Whether a "Bearer " prefix is required is NOT documented and must be
        verified against the EXPA developer guide before use.
        """
        headers = {
            "Content-Type": "application/json",
            # The guide shows the token passed as the Authorization header
            # value; whether a "Bearer " prefix is needed is NOT documented
            # and must be verified.
            "Authorization": self._token,
        }
        payload = {"query": query_text}
        delay = _BASE_DELAY
        total_attempts = _MAX_RETRIES + 1

        for attempt in range(total_attempts):
            try:
                response = requests.post(
                    self._url,
                    json=payload,
                    headers=headers,
                    timeout=20,
                )
                response.raise_for_status()
                # Never log response content — may contain personal data
                logger.info(
                    "EXPA request succeeded on attempt %d.", attempt + 1
                )
                return response.json()

            except (requests.Timeout, requests.ConnectionError):
                if attempt < total_attempts - 1:
                    logger.debug(
                        "EXPA network issue on attempt %d; retrying in %.1fs.",
                        attempt + 1,
                        delay,
                    )
                    time.sleep(delay)
                    delay *= 2
                # On last attempt: fall through loop → raise below

            except requests.HTTPError as exc:
                status_code: int | None = (
                    exc.response.status_code if exc.response is not None else None
                )
                retryable = status_code in _RETRYABLE_HTTP_CODES or (
                    status_code is not None and status_code >= 500
                )
                if retryable and attempt < total_attempts - 1:
                    logger.debug(
                        "EXPA HTTP %s on attempt %d; retrying.", status_code, attempt + 1
                    )
                    time.sleep(delay)
                    delay *= 2
                else:
                    raise ExpaApiError(
                        f"EXPA request failed with HTTP {status_code} (not retryable)"
                    ) from exc

        raise ExpaApiError(
            f"EXPA request failed after {total_attempts} attempts (network error)"
        )

    def _map_records(self, data: dict, mapping: dict) -> list[dict]:
        """
        Extract records from *data* according to *mapping*.

        Missing optional fields are stored as ``None`` rather than raising.
        """
        list_path: str = mapping["list_path"]
        fields: dict[str, str] = mapping["fields"]

        try:
            raw_records = _get_nested(data, list_path)
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise ExpaApiError(
                f"Cannot find record list at mapping path {list_path!r}"
            ) from exc

        result: list[dict] = []
        for raw in raw_records:
            mapped: dict[str, Any] = {}
            for internal_key, source_path in fields.items():
                try:
                    mapped[internal_key] = _get_nested(raw, source_path)
                except (KeyError, IndexError, TypeError, ValueError):
                    mapped[internal_key] = None
            result.append(mapped)

        logger.info("Mapped %d records from EXPA response.", len(result))
        return result


# ---------------------------------------------------------------------------
# Factory
# ---------------------------------------------------------------------------


def get_source(settings: "Settings") -> SignupSource:
    """
    Return the correct :class:`SignupSource` for the configured ``expa_mode``.

    Modes:
    - ``"mock"``    → :class:`MockSource` (default; no credentials needed)
    - ``"staging"`` → :class:`ExpaGraphQLSource` (requires query and mapping
                      files; see module docstring)

    Raises:
        ValueError:              If ``settings.expa_mode`` is not recognised.
        ExpaNotConfiguredError:  If staging mode is selected but required
                                 config values are missing.
        ExpaConfigError:         If a safety rule is violated (e.g. production
                                 URL).
    """
    mode = settings.expa_mode

    if mode == "mock":
        return MockSource()

    if mode == "staging":
        return ExpaGraphQLSource(
            settings,
            query_file=settings.expa_query_file,
            mapping_file=settings.expa_mapping_file,
        )

    raise ValueError(
        f"Unknown EXPA mode {mode!r}. Expected 'mock' or 'staging'."
    )
