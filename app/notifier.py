"""
Human-alert notifier for the AIESEC EXPA automation pipeline.

Sends structured alerts to two channels:
1. The Python logger (always, at ERROR or WARNING level).
2. An optional webhook endpoint (Slack, Teams, etc.) if configured.

IMPORTANT: detail text is sanitised before sending to strip patterns that
could inadvertently contain personal data (long digit sequences, e-mails).
This module NEVER raises an exception — if delivery fails it logs a warning
so the pipeline can continue.
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING

import requests

if TYPE_CHECKING:
    from app.config import Settings

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Sanitisation
# ---------------------------------------------------------------------------

_LONG_DIGIT_RE = re.compile(r"\d{7,}")
_EMAIL_RE = re.compile(
    r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}"
)

_DETAIL_MAX_CHARS = 500


def sanitize_detail(detail: str) -> str:
    """
    Strip patterns from *detail* that could accidentally expose personal data.

    Replacements:
    - Any run of 7 or more consecutive digits (e.g. phone numbers) → ``[REDACTED]``
    - E-mail-like patterns → ``[REDACTED]``

    This is a last-line-of-defence helper; callers should still avoid passing
    personal data in the first place.

    Args:
        detail: Raw detail string to sanitise.

    Returns:
        Sanitised string.
    """
    text = _LONG_DIGIT_RE.sub("[REDACTED]", detail)
    text = _EMAIL_RE.sub("[REDACTED]", text)
    return text


# ---------------------------------------------------------------------------
# Alert sender
# ---------------------------------------------------------------------------

def send_alert(
    settings: "Settings",
    title: str,
    detail: str,
    level: str = "error",
) -> None:
    """
    Send a human alert through all configured channels.

    This function NEVER raises.  If any step fails, it logs a warning and
    returns so the calling pipeline can continue.

    Channels:
    1. **Logger** – always emits at ``logging.ERROR`` (level="error") or
       ``logging.WARNING`` (any other level string).
    2. **Webhook** – if ``settings.alert_webhook_url`` is non-empty, a POST
       is made with a JSON body containing both ``"text"`` and ``"content"``
       keys so the payload works with common webhook services.

    NOTE: payload format depends on the chosen service; untested until a real
    webhook URL is configured.

    Args:
        settings: Application settings (reads ``alert_webhook_url``).
        title:    Short alert title (e.g. "Pipeline failure").
        detail:   Descriptive detail — MUST NOT contain personal data.
                  Truncated to 500 chars after sanitisation.
        level:    ``"error"`` (default) or ``"warning"``.
    """
    try:
        sanitized = sanitize_detail(detail)[:_DETAIL_MAX_CHARS]
        full_message = f"{title}: {sanitized}"

        # Channel 1 — logger (always)
        if level == "error":
            logger.error("ALERT: %s", full_message)
        else:
            logger.warning("ALERT: %s", full_message)

        # Channel 2 — webhook (optional)
        if settings.alert_webhook_url:
            # payload format depends on the chosen service; untested until
            # a real webhook is configured.
            payload = {
                "text": full_message,
                "content": full_message,
            }
            response = requests.post(
                settings.alert_webhook_url,
                json=payload,
                timeout=10,
            )
            if not response.ok:
                logger.warning(
                    "Alert webhook returned HTTP %s; alert may not be visible.",
                    response.status_code,
                )

    except Exception:
        logger.warning(
            "send_alert encountered an error; alert may not have been delivered.",
            exc_info=True,
        )
