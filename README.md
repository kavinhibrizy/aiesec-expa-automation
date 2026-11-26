# AIESEC EXPA Automation Prototype

A beginner-friendly Python prototype built for the **AIESEC Indonesia IID Automation Specialist** technical task. It fetches new sign-up records (from local mock data or an EXPA staging GraphQL endpoint), validates and normalises contact fields, classifies each applicant's interest using an AI prompt with keyword fallback, drafts personalised Bahasa Indonesia WhatsApp outreach messages with `wa.me` click-to-chat links for human review, stores deduplicated privacy-safe records in SQLite, and sends sanitised operational alerts on failures. **This prototype never sends WhatsApp messages automatically.**

---

## What It Does

1. **Fetch new EXPA sign-ups** — `app/expa_client.py` provides a `SignupSource` protocol with `MockSource` (reads `data/mock_signups.json`) and `ExpaGraphQLSource` (staging-only GraphQL client configured via developer-supplied query and field-mapping files).
2. **Validate and normalise sign-up data** — `app/data_processor.py` validates incoming records with Pydantic (`RawSignup` → `ProcessedSignup`), converts Indonesian phone numbers to E.164 digits (`62...`), extracts title-cased first names, strips control characters, and isolates invalid records per batch (`process_batch`).
3. **Classify applicant interest** — `app/classifier.py` classifies `interest_text` (and only `interest_text`) into `Leadership`, `Technical`, or `Other` via the Gemini `generateContent` REST API when configured, or falls back automatically to English/Indonesian keyword matching (`classify_with_keywords`). Results with confidence below `0.6` are flagged via `needs_human_review()`.
4. **Draft WhatsApp outreach for human review** — `app/whatsapp_draft.py` fills short Bahasa Indonesia templates using only `{first_name}` (`build_draft`) and constructs URL-encoded `https://wa.me/<digits>?text=...` links (`build_click_to_chat_link`). Approved drafts are merged by `signup_id` and written atomically to `data/review_drafts.json` for manual human outreach.
5. **Persist contacts and prevent duplicates** — `app/database.py` stores contacts and audit events in SQLite (`contacts` and `processing_log` tables). Phone numbers are never stored in full; they are hashed with HMAC-SHA256 (`hash_phone`) and masked to the last 3 digits (`mask_phone`). Both `is_duplicate()` pre-checks and `UNIQUE` constraints on `signup_id` and `phone_hash` block duplicates.
6. **Log safely and alert humans on errors** — `app/main.py` writes rotating logs (`logs/app.log`) and console output without personal data, and `app/notifier.py` emits sanitised alerts to the logger and an optional webhook (`send_alert`) without ever crashing the pipeline.

---

## Architecture and Data Flow

```mermaid
flowchart TD
    A["CLI Entry: python -m app.main"] --> B["setup_logging() & get_settings()"]
    B --> C["Step 1: init_db(db_path)"]
    C -- "DatabaseError / OSError" --> C_ERR["send_alert (fatal) & return RunSummary(run_failed=True)"]
    C -- "OK" --> D["Step 2: get_source(settings) & fetch_new_signups()"]
    D -- "Expa*Error / Exception" --> D_ERR["send_alert (fatal) & return RunSummary(run_failed=True)"]
    D -- "Raw records" --> E["Step 3: process_batch(raw_records)"]
    E --> E_LOG["Log 'validation_failed' to processing_log"]
    E --> F["Step 4: Loop each valid ProcessedSignup (own try/except)"]
    F --> G{"is_duplicate(signup_id, phone_hash)?"}
    G -- "Yes" --> G_SKIP["Count skipped_duplicates & log 'skipped_duplicate'"]
    G -- "No" --> H["classify(interest_text, settings)"]
    H --> I["build_draft() & build_click_to_chat_link()"]
    I --> J["save_contact() -> 'pending_review' or 'needs_review' (<0.6)"]
    J -- "False (UNIQUE race)" --> G_SKIP
    J -- "True" --> K["Log 'processed' & append to in-memory drafts"]
    F -- "DatabaseError / Exception" --> F_ERR["Count processing_failures, log 'processing_failed', do not save"]
    G_SKIP --> L["Step 5: Load existing data/review_drafts.json (backup .bak if corrupt)"]
    K --> L
    F_ERR --> L
    L --> M["Merge by signup_id & atomic write via os.replace()"]
    M --> N{"Any validation or processing failures?"}
    N -- "Yes" --> O["Step 6: Send ONE summary send_alert()"]
    N -- "No" --> P["Step 7: Return & print RunSummary"]
    O --> P
```

### Step-by-Step Pipeline Order (`app/main.py`)

1. **Startup & DB Init**: `main()` configures rotating file + console logging (`setup_logging`), parses `--mode` and `--db-path` overrides, loads `Settings`, and calls `init_db()`. A database init failure sends an alert and exits with code `1`.
2. **Fetch**: `get_source(settings)` selects `MockSource` or `ExpaGraphQLSource` and calls `fetch_new_signups()`. Any configuration or fetch error sends an alert and exits cleanly with `run_failed=True` (exit code `1`).
3. **Validate & Normalise**: `process_batch()` validates every record independently. Failures are recorded in `processing_log` with `event="validation_failed"` and a short reason code (never personal data).
4. **Per-Record Processing**: Each valid record runs inside its own `try/except`:
   - `is_duplicate()` checks `signup_id` and `phone_hash` **before** calling the AI classifier so duplicates incur no AI calls.
   - `classify()` sends only `interest_text` (or uses keyword fallback).
   - `build_draft()` and `build_click_to_chat_link()` generate the Bahasa Indonesia message and `wa.me` link.
   - `save_contact()` inserts the row with status `"needs_review"` (when confidence `< 0.6`) or `"pending_review"`. Any unexpected error logs only `signup_id` and exception class name, skips saving so a future run can retry, and continues the batch.
5. **Merge & Atomic Review Output**: `_load_existing_review_drafts()` reads any existing `data/review_drafts.json` (backing up corrupt files to `data/review_drafts.json.bak`), `_merge_review_drafts()` merges without duplicating `signup_id`, and `_write_review_drafts_atomic()` writes via a temporary file and `os.replace()`.
6. **Summary Alert & Exit**: If any validation or processing failures occurred, one summary alert is sent with counts and reason codes. `main()` prints `RunSummary.format()` and returns `0` (or `1` on fatal errors).

---

## Project Structure

| File | Purpose |
|---|---|
| `app/__init__.py` | Package marker for `app`. |
| `app/main.py` | CLI entry point, rotating logging setup, pipeline orchestrator (`run_pipeline`, `main`), and atomic review draft merging. |
| `app/config.py` | Loads `.env` via `python-dotenv` into a frozen `Settings` dataclass with secret masking in `__repr__`. |
| `app/expa_client.py` | `SignupSource` protocol, `MockSource`, staging-only `ExpaGraphQLSource` with retry/safety guards, and `get_source()` factory. |
| `app/data_processor.py` | Internal mock Pydantic schemas (`RawSignup`, `ProcessedSignup`), phone normalisation, first-name extraction, and batch validation. |
| `app/classifier.py` | AI classification prompt, Gemini REST client with retries, `ClassificationResult` validation, and English/Indonesian keyword fallback. |
| `app/whatsapp_draft.py` | Bahasa Indonesia message templates and `wa.me` click-to-chat URL builder (never sends messages). |
| `app/database.py` | SQLite schema (`contacts`, `processing_log`), HMAC-SHA256 phone hashing, phone masking, duplicate detection, and `DatabaseError` wrapping. |
| `app/notifier.py` | Dual-channel alert helper (logger + optional webhook) with regex sanitisation (`sanitize_detail`) that never raises. |
| `data/mock_signups.json` | 9 fictional Indonesian sign-up records covering Leadership, Technical, ambiguous, empty interest, invalid phone, duplicate ID, and duplicate phone cases. |
| `data/expa_mapping.example.json` | Placeholder JSON field-mapping template for `EXPA_MAPPING_FILE` (to be completed after verifying EXPA staging in Altair). |
| `data/expa_query.example.graphql` | Placeholder GraphQL query template for `EXPA_QUERY_FILE` (to be replaced after verifying the staging schema in Altair). |
| `data/review_drafts.example.json` | Safe sample output showing the structure of generated `data/review_drafts.json` entries (using fictional mock data). |
| `logs/.gitkeep` | Keeps the `logs/` directory tracked in Git while `logs/*.log` stays ignored. |
| `tests/__init__.py` | Package marker for `tests`. |
| `tests/test_data_processor.py` | Unit tests for phone normalisation, first-name extraction, validation errors, batch isolation, and mock file loading. |
| `tests/test_database.py` | Unit tests using `tmp_path` for schema creation, hashing, masking, duplicate blocking, status validation, event logging, and `DatabaseError`. |
| `tests/test_classifier.py` | Offline unit tests (mocked HTTP) for JSON/code-fence parsing, retries, backoff, fallbacks, prompt injection handling, and `needs_human_review`. |
| `tests/test_whatsapp_draft.py` | Unit tests for template placeholders, category fallback, URL encoding, and digit-only phone validation. |
| `tests/test_notifier.py` | Offline unit tests (mocked HTTP) for exception suppression, detail truncation, digit/email redaction, and logging levels. |
| `tests/test_expa_client.py` | Offline unit tests (mocked HTTP) for `MockSource`, URL safety rules, missing config errors, field mapping, retries, and log secret safety. |
| `tests/test_pipeline.py` | Offline integration tests for `run_pipeline` and `main`: happy path, idempotency, isolated failures, privacy checks, corrupt backup, and atomic writes. |
| `.env.example` | Template of supported environment variables with placeholder values only. |
| `.gitignore` | Excludes `.env`, virtual environments, caches, `*.db`, `data/*.db`, `data/review_drafts.json`, `data/review_drafts.json.bak`, and `logs/*.log`. |
| `requirements.txt` | Runtime and test dependencies (`requests`, `python-dotenv`, `pydantic`, `pytest`). |
| `README.md` | Project overview, setup, architecture, privacy, and verification documentation. |
| `docs/ai_prompt.md` | Verbatim AI prompt, schema examples, design rationale, validation rules, and keyword fallback limitations. |
| `docs/security_notes.md` | Checklist of implemented security/privacy controls and known residual risks. |

---

## How to Run

### 1. Create and Activate a Virtual Environment

**Windows (PowerShell):**
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
```

**macOS / Linux:**
```bash
python3 -m venv .venv
source .venv/bin/activate
```

### 2. Install Dependencies

```bash
python -m pip install -r requirements.txt
```

### 3. Configure Environment Variables

**Windows:**
```powershell
copy .env.example .env
```

**macOS / Linux:**
```bash
cp .env.example .env
```

Edit `.env` as needed (defaults work out of the box in `mock` mode; replace `PHONE_HASH_SALT` with a local random secret). Never commit `.env`.

### 4. Run the Pipeline in Mock Mode

```bash
python -m app.main --mode mock
```

Optional flags:
- `--mode {mock,staging}` — overrides `EXPA_MODE` for the run.
- `--db-path <path>` — overrides `DB_PATH` for the run.

After running, review generated drafts locally in `data/review_drafts.json` and open the `click_to_chat` link manually in WhatsApp to review and send.

### 5. Run the Test Suite

```bash
python -m pytest -q
```

---

## Configuration

All variables are defined in `.env.example` and loaded via `app/config.py`:

| Variable | Default in `.env.example` | Code Default (`get_settings`) | Purpose |
|---|---|---|---|
| `EXPA_MODE` | `mock` | `"mock"` | Source mode: `"mock"` or `"staging"`. Any other value raises `ValueError`. |
| `EXPA_API_URL` | *(empty)* | `""` | HTTPS URL for EXPA staging GraphQL endpoint (required in `staging` mode). |
| `EXPA_ACCESS_TOKEN` | *(empty)* | `""` | EXPA staging access token sent in `Authorization` header (masked in logs/repr). |
| `EXPA_QUERY_FILE` | *(empty)* | `""` | Path to developer-created `.graphql` query file for staging mode. |
| `EXPA_MAPPING_FILE` | *(empty)* | `""` | Path to developer-created JSON field-mapping file for staging mode. |
| `LLM_PROVIDER` | `none` | `"none"` | AI provider: `"gemini"` or `"none"` (anything else uses keyword fallback). |
| `LLM_API_KEY` | *(empty)* | `""` | Gemini API key sent via `x-goog-api-key` header (masked in logs/repr). |
| `LLM_MODEL` | *(empty)* | `""` | Gemini model name interpolated into the `generateContent` endpoint URL. |
| `ALERT_WEBHOOK_URL` | *(empty)* | `""` | Optional webhook URL for operational alerts (Slack/Teams-style JSON). |
| `DB_PATH` | `data/contacts.db` | `"data/contacts.db"` | Path to the local SQLite database file. |
| `PHONE_HASH_SALT` | `change-me-locally` | `""` | Secret salt for HMAC-SHA256 phone hashing (masked in logs/repr). |

---

## AI Classification

Classification is implemented in `app/classifier.py`:

- **Categories**: `"Leadership"`, `"Technical"`, or `"Other"`.
- **LLM mode (`LLM_PROVIDER=gemini` and non-empty `LLM_API_KEY`)**:
  - Sends **only** `interest_text` (wrapped in `<interest>...</interest>` tags inside `CLASSIFICATION_PROMPT`) to the Gemini `generateContent` REST endpoint with `x-goog-api-key` in the request header.
  - Strips markdown code fences (````json ... ````) and validates JSON structure, category, and confidence (`0.0` to `1.0`) via `ClassificationResult`.
- **Retry rules (`_call_llm_with_retry`)**:
  - Request timeout: **15 seconds**.
  - Retries: up to **2 retries** (3 total attempts) with exponential backoff (`1.0s`, then `2.0s`).
  - Retries **only** on `requests.Timeout`, `requests.ConnectionError`, HTTP `429`, and HTTP `5xx`.
  - Does **not** retry other `4xx` responses (e.g. HTTP `400`) or invalid JSON/schema responses.
- **Fallback behaviour (`classify_with_keywords`)**:
  - **Empty/whitespace `interest_text`**: immediately returns `"Other"` (`confidence=0.20`, `source="fallback"`) without making an API call.
  - **`LLM_PROVIDER != "gemini"` or missing key**: skips the API and runs English/Indonesian keyword matching (`confidence=0.65` for clear Leadership or Technical hit majority; `"Other"` with `confidence=0.30` on ties or no match).
  - **Any AI failure**: logs a warning **without** the applicant's text and falls back to `classify_with_keywords()`.
- **Human review threshold**: `needs_human_review(result)` returns `True` when `result.confidence < 0.6`, causing `app/main.py` to save the DB row with `status="needs_review"` instead of `"pending_review"`.

---

## Error Handling

| Failure Type | What the Code Does | Where It Is Tested |
|---|---|---|
| **EXPA API / source failure** | `ExpaGraphQLSource` validates URL/config eagerly (`ExpaNotConfiguredError`, `ExpaConfigError`), retries timeouts/connection errors/HTTP 429/5xx up to 2 times (20s timeout), and raises `ExpaApiError` on GraphQL `"errors"` or non-retryable 4xx without dumping body. In `main.py`, any fetch failure sends one alert, sets `run_failed=True`, stops cleanly, and returns exit code `1`. | `tests/test_expa_client.py`, `tests/test_pipeline.py` (`TestSourceFetchFailure`, `TestMainReturnCodes`) |
| **AI classification failure** | Invalid JSON, unknown category, out-of-range confidence, non-retryable 4xx, or exhausted retries log a warning (without `interest_text`) and fall back to `classify_with_keywords()`. Unexpected exceptions inside a record's loop are caught in `main.py`, logged as `exc_type`, and counted as `processing_failures` without saving the record. | `tests/test_classifier.py`, `tests/test_pipeline.py` (`TestClassifierException`) |
| **Invalid sign-up data** | `process_signup()` raises `SignupValidationError` with short reason codes (`missing_id`, `missing_name`, `parse_error`, `invalid_phone`, `invalid_date`) and no personal data. `process_batch()` captures failures without halting valid items; `main.py` logs `validation_failed` to `processing_log` and sends one summary alert. | `tests/test_data_processor.py`, `tests/test_pipeline.py` (`TestHappyPathMockFile`) |
| **Database error** | `app/database.py` wraps `sqlite3.Error` (and directory `OSError` in `init_db`) in `DatabaseError`, while `sqlite3.IntegrityError` on insert returns `False` (duplicate). In `main.py`, `init_db` failure is fatal (`run_failed=True`, alert, exit `1`), while a per-record `DatabaseError` skips only that record so a later run can retry it. | `tests/test_database.py`, `tests/test_pipeline.py` (`TestDbFailureOnRecord`, `TestMainReturnCodes`) |
| **Notifier failure** | `send_alert()` wraps all logger and webhook logic in `try/except Exception` and checks `response.ok`, logging a warning on failure and **never** raising an exception back to the pipeline. | `tests/test_notifier.py` |
| **One bad record** | Both `process_batch()` and the per-record loop in `run_pipeline()` isolate exceptions per record. A bad phone, classifier crash, or DB error on one record never stops subsequent records in the same batch. | `tests/test_data_processor.py`, `tests/test_pipeline.py` |
| **Corrupt review file** | If an existing `data/review_drafts.json` is invalid JSON or not a list of objects, `_load_existing_review_drafts()` copies it to `data/review_drafts.json.bak`, logs a warning without file content, and starts fresh; atomic write preserves the previous file if `os.replace()` fails. | `tests/test_pipeline.py` (`TestReviewDraftsPersistence`) |

---

## Data Privacy and API Key Protection

- **Minimal LLM payload**: Only `interest_text` is sent to the Gemini endpoint (`app/classifier.py`). Applicant name, phone number, and `signup_id` are never included in the prompt or request.
- **Privacy-preserving DB storage**: `app/database.py` never stores full phone numbers. It stores `phone_hash` (HMAC-SHA256 hex digest keyed with `PHONE_HASH_SALT`), `phone_masked` (only the last 3 digits visible, e.g. `**********001`), and `first_name` only (extracted first token).
- **Redacted logging and alerting**:
  - Log messages and `processing_log.detail` contain only `signup_id`, reason codes, counts, `category`, `classification_source`, `phone_masked`, and exception class names.
  - `app/notifier.py` applies `sanitize_detail()` to redact any sequence of 7+ digits and email-like strings before logging or posting alerts, and truncates details to 500 characters.
  - `Settings.__repr__` in `app/config.py` masks `expa_access_token`, `llm_api_key`, and `phone_hash_salt` as `'***'`.
- **`.env` and `.gitignore`**: Secrets live only in a local `.env` file (not committed). `.gitignore` excludes `.env`, `venv/`, `.venv/`, `__pycache__/`, `*.pyc`, `*.db`, `data/*.db`, `data/review_drafts.json`, `data/review_drafts.json.bak`, `logs/*.log`, and test/IDE caches.
- **Local-only runtime files**: `data/review_drafts.json` (and `.bak` if created) contains `first_name` in `draft_message` and full E.164 digits inside `wa.me` `click_to_chat` URLs, so it stays strictly local and git-ignored.
- **Staging-only EXPA guard**: `ExpaGraphQLSource.__init__` rejects any non-`https` URL and explicitly blocks the production host `gis-api.aiesec.org` with `ExpaConfigError("production is not allowed for development")`.

---

## Verified vs Unverified

| Area | Status | Details |
|---|---|---|
| Mock data pipeline, validation, deduplication, SQLite storage, draft generation, error isolation, atomic review file merge, and log/console privacy | **Verified** *(via offline tests & mock mode)* | Covered by unit and integration tests in `tests/` using `data/mock_signups.json`, `tmp_path` SQLite DBs, and mocked `requests.post`. |
| EXPA staging access & network connectivity | **Unverified** | Staging credentials/access are not configured in this prototype; `ExpaGraphQLSource` has only been tested against mocked HTTP responses. |
| Real EXPA sign-up GraphQL query & field names | **Unverified** | Not documented in the referenced AIESEC developer guides (which only show a `person(id)` example). No EXPA schema fields are hardcoded; developer must verify in Altair and supply `EXPA_QUERY_FILE` and `EXPA_MAPPING_FILE`. |
| EXPA `Authorization` header `"Bearer "` prefix | **Unverified** | `ExpaGraphQLSource` sends `EXPA_ACCESS_TOKEN` verbatim in the `Authorization` header as shown in the guide example; whether `"Bearer "` is required must be verified against staging. |
| Live Gemini LLM classification call | **Unverified** | No real `LLM_API_KEY` was used. Endpoint URL, model name, and `candidates[0].content.parts[0].text` response shape are mocked in tests and must be verified against current Google AI docs when a key is configured. |
| Live alert webhook delivery | **Unverified** | `send_alert()` sends `{"text": ..., "content": ...}` to `ALERT_WEBHOOK_URL`; payload compatibility with a specific Slack/Teams/Discord service is untested against a live webhook. |

---

## Future Improvements

- **EXPA Webhooks (if supported later)**: Webhooks are not mentioned in the AIESEC developer guides reviewed for this task, so polling/batch runs are used today. If EXPA provides webhook events in the future, an ingestion endpoint could trigger per-signup processing in near real time.
- **Scheduled execution**: Run `python -m app.main` on a fixed schedule (e.g., cron, GitHub Actions, or Windows Task Scheduler) to pick up new sign-ups automatically.
- **Human-review UI**: Replace manual inspection of `data/review_drafts.json` with a lightweight internal review dashboard (or synced spreadsheet/queue) backed by SQLite `pending_review` / `needs_review` statuses.
- **Approved WhatsApp Business API integration**: Only after formal policy review, template approval, and verified user opt-in, replace manual `wa.me` click-to-chat outreach with an approved WhatsApp Business API provider.
- **n8n / Make equivalent workflow**: The same pipeline maps cleanly to low-code nodes:
  1. **Schedule Trigger** — runs periodically.
  2. **HTTP Request / GraphQL Node** — queries EXPA staging using stored credentials.
  3. **Code / Filter Node** — normalises Indonesian phones (`62...`), extracts first name, and branches invalid records to an error handler.
  4. **Data Store / SQLite / Airtable Lookup** — checks `signup_id` and salted `phone_hash` to skip duplicates early.
  5. **LLM Node + Fallback Router** — sends only `interest_text` using the prompt in `docs/ai_prompt.md`, routing failures or low confidence (`< 0.6`) to keyword rules / manual review.
  6. **Template / Set Node** — formats the Bahasa Indonesia draft and `https://wa.me/...` URL without auto-sending.
  7. **Database / Sheet Upsert + Slack/Teams Error Node** — saves `pending_review` / `needs_review` records and sends one sanitised summary alert on failures.

---

## Test Results

Test result (`python -m pytest -q`): `242 passed` (offline suite with mocked HTTP and `tmp_path` SQLite).
