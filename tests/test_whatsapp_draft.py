"""
Pytest suite for app/whatsapp_draft.py.

No network calls; no personal data in assertions beyond obviously fictional
first names used to verify template substitution.
"""

from __future__ import annotations

import re
from urllib.parse import unquote

import pytest

from app.whatsapp_draft import build_click_to_chat_link, build_draft

# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

_CATEGORIES = ("Leadership", "Technical", "Other")
_PLACEHOLDER_RE = re.compile(r"\{[^}]+\}")   # matches any unfilled {placeholder}

FAKE_PHONE = "6281200000001"
FAKE_NAME = "Budi"


# ===========================================================================
# build_draft — template content
# ===========================================================================

class TestBuildDraft:
    @pytest.mark.parametrize("category", _CATEGORIES)
    def test_first_name_present(self, category: str):
        draft = build_draft(FAKE_NAME, category)
        assert FAKE_NAME in draft

    @pytest.mark.parametrize("category", _CATEGORIES)
    def test_no_unfilled_placeholders(self, category: str):
        draft = build_draft(FAKE_NAME, category)
        assert not _PLACEHOLDER_RE.search(draft), (
            f"Unfilled placeholder found in {category!r} template: {draft!r}"
        )

    @pytest.mark.parametrize("category", _CATEGORIES)
    def test_aiesec_mentioned(self, category: str):
        draft = build_draft(FAKE_NAME, category)
        assert "AIESEC" in draft

    @pytest.mark.parametrize("category", _CATEGORIES)
    def test_draft_within_length_limit(self, category: str):
        draft = build_draft(FAKE_NAME, category)
        assert len(draft) <= 450, (
            f"{category!r} template exceeds 450-char limit: {len(draft)} chars"
        )

    def test_unknown_category_falls_back_to_other(self):
        draft_unknown = build_draft(FAKE_NAME, "Nonexistent")
        draft_other = build_draft(FAKE_NAME, "Other")
        assert draft_unknown == draft_other

    def test_different_first_names_produce_different_drafts(self):
        d1 = build_draft("Dewi", "Leadership")
        d2 = build_draft("Rizky", "Leadership")
        assert d1 != d2

    def test_leadership_draft_contains_leadership_theme(self):
        draft = build_draft(FAKE_NAME, "Leadership")
        lower = draft.lower()
        # At least one leadership-related word should appear
        leadership_words = {"kepemimpinan", "pemimpin", "leadership", "leader"}
        assert any(w in lower for w in leadership_words)

    def test_technical_draft_contains_technical_theme(self):
        draft = build_draft(FAKE_NAME, "Technical")
        lower = draft.lower()
        technical_words = {"teknologi", "technology", "teknis", "technical"}
        assert any(w in lower for w in technical_words)

    def test_draft_does_not_promise_specific_outcomes(self):
        """Templates should not make specific program claims."""
        for category in _CATEGORIES:
            draft = build_draft(FAKE_NAME, category).lower()
            forbidden = ["dijamin", "pasti", "guaranteed", "you will get", "you will receive"]
            for phrase in forbidden:
                assert phrase not in draft, (
                    f"Forbidden phrase {phrase!r} found in {category!r} template."
                )

    def test_first_name_not_duplicated_unexpectedly(self):
        """The name should appear exactly once (one {first_name} in template)."""
        draft = build_draft("Sari", "Other")
        assert draft.count("Sari") == 1


# ===========================================================================
# build_click_to_chat_link
# ===========================================================================

class TestBuildClickToChatLink:
    def test_link_starts_with_wame(self):
        link = build_click_to_chat_link(FAKE_PHONE, "Halo!")
        assert link.startswith("https://wa.me/")

    def test_link_contains_phone(self):
        link = build_click_to_chat_link(FAKE_PHONE, "Halo!")
        assert FAKE_PHONE in link

    def test_link_contains_text_param(self):
        link = build_click_to_chat_link(FAKE_PHONE, "Halo!")
        assert "?text=" in link

    def test_message_url_encoded(self):
        message = "Halo Budi! Apa kabar?"
        link = build_click_to_chat_link(FAKE_PHONE, message)
        # Spaces must be percent-encoded
        assert " " not in link
        assert "?" in link

    def test_decoded_message_matches_original(self):
        message = "Halo Budi! Yuk ngobrol 😊"
        link = build_click_to_chat_link(FAKE_PHONE, message)
        encoded_part = link.split("?text=", 1)[1]
        assert unquote(encoded_part) == message

    def test_special_chars_encoded(self):
        message = "Halo! & yuk coba <link> ini"
        link = build_click_to_chat_link(FAKE_PHONE, message)
        # Raw ampersand and angle brackets must not appear unencoded
        after_text = link.split("?text=", 1)[1]
        assert "&" not in after_text or "%26" in after_text
        assert "<" not in after_text
        assert ">" not in after_text

    def test_non_digit_phone_raises_value_error(self):
        with pytest.raises(ValueError):
            build_click_to_chat_link("+6281200000001", "Halo!")

    def test_phone_with_spaces_raises_value_error(self):
        with pytest.raises(ValueError):
            build_click_to_chat_link("628 1200 000001", "Halo!")

    def test_phone_with_letters_raises_value_error(self):
        with pytest.raises(ValueError):
            build_click_to_chat_link("628120000000X", "Halo!")

    def test_link_format_exact(self):
        """Verify the exact URL structure."""
        link = build_click_to_chat_link("6281200000001", "Hi")
        assert link == "https://wa.me/6281200000001?text=Hi"

    def test_empty_message_produces_valid_link(self):
        link = build_click_to_chat_link(FAKE_PHONE, "")
        assert link == f"https://wa.me/{FAKE_PHONE}?text="

    def test_full_pipeline_draft_to_link(self):
        """Smoke test: build a draft then embed it in a click-to-chat link."""
        draft = build_draft("Maya", "Technical")
        link = build_click_to_chat_link(FAKE_PHONE, draft)
        assert link.startswith("https://wa.me/")
        assert "Maya" not in link.split("?text=")[0]  # name only in encoded part
        decoded = unquote(link.split("?text=", 1)[1])
        assert "Maya" in decoded
