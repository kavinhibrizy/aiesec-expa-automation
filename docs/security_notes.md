# Security and Privacy Notes

This document lists the security and privacy controls **actually implemented** in the codebase, along with known residual risks.

---

## Implemented Controls

| Control | Implementation Details | File |
|---|---|---|
| **Secrets loaded from environment, masked in logs/repr** | Reads `.env` with `python-dotenv` into a frozen `Settings` dataclass; `__repr__` masks `expa_access_token`, `llm_api_key`, and `phone_hash_salt` as `'***'`. | `app/config.py` |
| **Secrets & local data excluded from Git** | `.gitignore` excludes `.env`, `venv/`, `.venv/`, `*.db`, `data/*.db`, `data/review_drafts.json`, and `logs/*.log`. | `.gitignore` |
| **Placeholder-only config template** | `.env.example` contains only empty keys or safe local defaults (`EXPA_MODE=mock`, `LLM_PROVIDER=none`, `PHONE_HASH_SALT=change-me-locally`). | `.env.example` |
| **Production EXPA host blocked & HTTPS enforced** | `ExpaGraphQLSource.__init__` rejects non-`https` URLs and explicitly blocks `gis-api.aiesec.org` with `ExpaConfigError`. | `app/expa_client.py` |
| **EXPA token & response payloads never logged** | `Authorization` header value is never logged; GraphQL `"errors"` raise a short `ExpaApiError` without dumping response bodies. | `app/expa_client.py` |
| **Minimal data sent to LLM** | `classify()` sends only `interest_text` to the Gemini endpoint; applicant name, phone, and `signup_id` are never sent. | `app/classifier.py` |
| **Gemini API key passed via header, not URL/logs** | `LLM_API_KEY` is sent in the `x-goog-api-key` request header and never written to log records. | `app/classifier.py` |
| **Prompt injection trust boundary** | `CLASSIFICATION_PROMPT` wraps user text in `<interest>...</interest>` tags and instructs the model to treat it as untrusted input; output is validated by `ClassificationResult`. | `app/classifier.py` |
| **Raw phone numbers never stored in SQLite** | `contacts` stores only `phone_hash` (salted HMAC-SHA256 hex digest via `hash_phone`) and `phone_masked` (last 3 digits visible via `mask_phone`). | `app/database.py` |
| **Duplicate prevention at DB layer** | Pre-check via `is_duplicate()` plus `UNIQUE` constraints on both `signup_id` and `phone_hash` (catching `sqlite3.IntegrityError`). | `app/database.py` |
| **Input sanitisation & length bounds** | `process_signup()` validates types with Pydantic, strips ASCII control characters, truncates `interest_text` to 500 chars, and normalises phones to 10–15 `62...` digits. | `app/data_processor.py` |
| **No personal data in logs or alerts** | Logs and `processing_log` events record only `signup_id`, reason codes, counts, `category`, `source`, `phone_masked`, and exception class names. | `app/main.py`, `app/data_processor.py`, `app/database.py` |
| **Last-line alert sanitisation & non-crashing alerts** | `sanitize_detail()` strips 7+ digit sequences and email patterns, `send_alert()` truncates detail to 500 chars, and catches all exceptions so alerts never crash the run. | `app/notifier.py` |
| **No automatic WhatsApp sending** | `whatsapp_draft.py` only formats templates and `wa.me` links; nothing sends messages. | `app/whatsapp_draft.py` |
| **Corrupt review file backup & atomic write** | Corrupt `data/review_drafts.json` is backed up to `.bak` and warned without logging file content; updates use a temp file + `os.replace()`. | `app/main.py` |

---

## Residual Risks and Unverified Areas

1. **Local review file contains personal data**: `data/review_drafts.json` (and `data/review_drafts.json.bak` if created) stores `draft_message` (containing `first_name`) and `click_to_chat` (`https://wa.me/<digits>?text=...` containing full phone numbers). It is excluded by `.gitignore`, but `.bak` is not explicitly listed in `.gitignore` and local disk access must be restricted.
2. **Webhook payload format is untested**: `send_alert()` posts `{"text": ..., "content": ...}` to `ALERT_WEBHOOK_URL`, which has only been tested against mocks and not a live Slack/Teams/Discord endpoint.
3. **EXPA staging integration is unverified**: Real EXPA staging GraphQL schema, field paths, and whether `Authorization` requires a `"Bearer "` prefix are not documented in the reviewed guides and remain untested until staging access is approved.
4. **Gemini endpoint/response shape is unverified live**: No real `LLM_API_KEY` has been tested against Google's live endpoint; response structure (`candidates[0].content.parts[0].text`) is verified only against mocked tests.
5. **Default/empty hash salt weakness**: `.env.example` uses a placeholder `PHONE_HASH_SALT=change-me-locally`, and `get_settings()` defaults to `""` if unset. Operators must set a strong random salt in `.env` before processing real records.
6. **SQLite database unencrypted at rest**: `data/contacts.db` stores `first_name` and `draft_message` (which includes `first_name`) in plain SQLite on local disk; filesystem permissions / disk encryption are relied upon for protection.
7. **Keyword fallback false positives**: Substring matching in `classify_with_keywords()` can misclassify certain words and assigns `0.65` confidence without semantic understanding when LLM mode is disabled or failing.
