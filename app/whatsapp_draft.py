"""
WhatsApp outreach message drafter for AIESEC EXPA automation.

Responsibilities:
- Build personalised draft messages in Bahasa Indonesia using only the
  applicant's first name and their interest category.
- Build wa.me click-to-chat links using URL-encoded messages.

IMPORTANT: This module NEVER sends a WhatsApp message. All output is a
draft string or a URL for a human to review and send manually.
No network calls are made here.
"""

from __future__ import annotations

import logging
from urllib.parse import quote

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Message templates (Bahasa Indonesia, max ~400 chars each)
# Only {first_name} is substituted; no other placeholders exist.
# Content is intentionally generic — no program promises or specific claims.
# ---------------------------------------------------------------------------

_TEMPLATE_LEADERSHIP = (
    "Halo {first_name}! 👋 Terima kasih sudah mendaftar di AIESEC Indonesia. "
    "Kami melihat kamu punya ketertarikan di bidang kepemimpinan — dan kami "
    "senang sekali kamu ada di sini! 🌟 Yuk kita ngobrol lebih lanjut soal "
    "hal-hal yang mungkin cocok buatmu di AIESEC. Klik link ini untuk mulai "
    "percakapan kita ya 😊"
)

_TEMPLATE_TECHNICAL = (
    "Halo {first_name}! 👋 Makasih udah daftar di AIESEC Indonesia ya! "
    "Sepertinya kamu punya minat di bidang teknologi — keren banget! 💻 "
    "Kami pengin cerita lebih banyak tentang apa yang bisa AIESEC tawarkan "
    "buat kamu. Yuk kita mulai ngobrol dan kenalan lebih jauh! 😊"
)

_TEMPLATE_OTHER = (
    "Halo {first_name}! 👋 Terima kasih telah mendaftar di AIESEC Indonesia. "
    "Kami senang kamu tertarik untuk bergabung! 🌍 Kami ingin mengenal kamu "
    "lebih jauh dan berbagi tentang pengalaman-pengalaman yang ada di AIESEC. "
    "Yuk kita ngobrol — klik link ini untuk memulai! 😊"
)

_TEMPLATES: dict[str, str] = {
    "Leadership": _TEMPLATE_LEADERSHIP,
    "Technical": _TEMPLATE_TECHNICAL,
    "Other": _TEMPLATE_OTHER,
}

# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def build_draft(first_name: str, category: str) -> str:
    """
    Return a personalised draft outreach message.

    Uses the template matching *category*; falls back to the "Other" template
    for any unrecognised category value.

    Args:
        first_name: The applicant's first name (title-cased).
        category:   One of "Leadership", "Technical", or "Other".

    Returns:
        A ready-to-review draft message string.
    """
    template = _TEMPLATES.get(category, _TEMPLATE_OTHER)
    draft = template.format(first_name=first_name)
    logger.debug("Draft built for category=%s", category)
    return draft


def build_click_to_chat_link(phone_e164: str, message: str) -> str:
    """
    Build a wa.me click-to-chat URL for a human to click and review before sending.

    Format: ``https://wa.me/<phone>?text=<url-encoded message>``

    Args:
        phone_e164: Digit-only phone string (e.g. "6281200000001").
        message:    The draft message to pre-fill in WhatsApp.

    Returns:
        A wa.me URL string.

    Raises:
        ValueError: If *phone_e164* contains any non-digit characters.
    """
    if not phone_e164.isdigit():
        raise ValueError(
            "phone_e164 must contain digits only "
            f"(received a string with non-digit characters)"
        )
    encoded_message = quote(message, safe="")
    link = f"https://wa.me/{phone_e164}?text={encoded_message}"
    logger.debug("Click-to-chat link built for phone ending ...%s", phone_e164[-3:])
    return link
