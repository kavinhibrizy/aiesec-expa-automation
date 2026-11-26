"""
Pytest suite for app/expa_client.py.

No real EXPA network calls are made — requests.post is always mocked.
Temporary files created with tmp_path contain only fictional data.
Personal data never appears in this file.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import requests

from app.config import Settings
from app.expa_client import (
    ExpaApiError,
    ExpaConfigError,
    ExpaNotConfiguredError,
    MockSource,
    ExpaGraphQLSource,
    get_source,
)

# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

_FAKE_TOKEN = "fake-staging-token-xyz"
_FAKE_STAGING_URL = "https://staging-api.example.com/graphql"


def _make_settings(**overrides) -> Settings:
    base = dict(
        expa_mode="mock",
        expa_api_url="",
        expa_access_token="",
        expa_query_file="",
        expa_mapping_file="",
        llm_provider="none",
        llm_api_key="",
        llm_model="",
        alert_webhook_url="",
        db_path="data/contacts.db",
        phone_hash_salt="test-salt",
    )
    base.update(overrides)
    return Settings(**base)


def _staging_settings(tmp_path: Path, **overrides) -> Settings:
    """Settings wired to a valid (non-production, https) staging URL."""
    return _make_settings(
        expa_mode="staging",
        expa_api_url=_FAKE_STAGING_URL,
        expa_access_token=_FAKE_TOKEN,
        expa_query_file=str(tmp_path / "query.graphql"),
        expa_mapping_file=str(tmp_path / "mapping.json"),
        **overrides,
    )


def _write_query_and_mapping(tmp_path: Path) -> tuple[Path, Path]:
    """Write minimal fictional query and mapping files."""
    query_file = tmp_path / "query.graphql"
    query_file.write_text("{ fakePeople { uid name mobile motivation createdAt } }", encoding="utf-8")

    mapping_file = tmp_path / "mapping.json"
    mapping_file.write_text(
        json.dumps(
            {
                "list_path": "data.fakePeople",
                "fields": {
                    "id": "uid",
                    "full_name": "name",
                    "phone": "mobile",
                    "interest_text": "motivation",
                    "created_at": "createdAt",
                },
            }
        ),
        encoding="utf-8",
    )
    return query_file, mapping_file


def _fake_api_response(records: list[dict]) -> MagicMock:
    """Build a mock requests.Response with a Gemini-style fake EXPA payload."""
    mock_resp = MagicMock()
    mock_resp.ok = True
    mock_resp.raise_for_status.return_value = None
    mock_resp.json.return_value = {"data": {"fakePeople": records}}
    return mock_resp


def _http_error(status_code: int) -> requests.HTTPError:
    mock_resp = MagicMock()
    mock_resp.status_code = status_code
    err = requests.HTTPError(response=mock_resp)
    err.response = mock_resp
    return err


# ===========================================================================
# MockSource
# ===========================================================================

class TestMockSource:
    def test_loads_repo_mock_file(self):
        source = MockSource()
        records = source.fetch_new_signups()
        assert isinstance(records, list)
        assert len(records) > 0

    def test_all_records_are_dicts(self):
        records = MockSource().fetch_new_signups()
        assert all(isinstance(r, dict) for r in records)

    def test_records_have_expected_internal_keys(self):
        records = MockSource().fetch_new_signups()
        required = {"id", "full_name", "phone", "interest_text", "created_at"}
        for record in records:
            assert required.issubset(record.keys())

    def test_loads_from_custom_path(self, tmp_path: Path):
        data = [
            {
                "id": "CUSTOM-001",
                "full_name": "Andi Test",
                "phone": "081200000099",
                "interest_text": "Test record",
                "created_at": "2026-11-01T08:00:00+07:00",
            }
        ]
        custom_file = tmp_path / "custom.json"
        custom_file.write_text(json.dumps(data), encoding="utf-8")
        source = MockSource(path=custom_file)
        records = source.fetch_new_signups()
        assert len(records) == 1
        assert records[0]["id"] == "CUSTOM-001"

    def test_missing_file_raises(self, tmp_path: Path):
        source = MockSource(path=tmp_path / "nonexistent.json")
        with pytest.raises(FileNotFoundError):
            source.fetch_new_signups()


# ===========================================================================
# ExpaGraphQLSource — constructor validation
# ===========================================================================

class TestExpaGraphQLSourceConfig:
    def test_missing_url_raises_not_configured(self, tmp_path: Path):
        s = _make_settings(
            expa_mode="staging",
            expa_access_token=_FAKE_TOKEN,
            expa_query_file=str(tmp_path / "q.graphql"),
            expa_mapping_file=str(tmp_path / "m.json"),
        )
        with pytest.raises(ExpaNotConfiguredError):
            ExpaGraphQLSource(s, s.expa_query_file, s.expa_mapping_file)

    def test_missing_token_raises_not_configured(self, tmp_path: Path):
        s = _make_settings(
            expa_mode="staging",
            expa_api_url=_FAKE_STAGING_URL,
            expa_query_file=str(tmp_path / "q.graphql"),
            expa_mapping_file=str(tmp_path / "m.json"),
        )
        with pytest.raises(ExpaNotConfiguredError):
            ExpaGraphQLSource(s, s.expa_query_file, s.expa_mapping_file)

    def test_missing_query_file_path_raises_not_configured(self, tmp_path: Path):
        s = _make_settings(
            expa_mode="staging",
            expa_api_url=_FAKE_STAGING_URL,
            expa_access_token=_FAKE_TOKEN,
            expa_mapping_file=str(tmp_path / "m.json"),
        )
        with pytest.raises(ExpaNotConfiguredError):
            ExpaGraphQLSource(s, "", s.expa_mapping_file)

    def test_missing_mapping_file_path_raises_not_configured(self, tmp_path: Path):
        s = _make_settings(
            expa_mode="staging",
            expa_api_url=_FAKE_STAGING_URL,
            expa_access_token=_FAKE_TOKEN,
            expa_query_file=str(tmp_path / "q.graphql"),
        )
        with pytest.raises(ExpaNotConfiguredError):
            ExpaGraphQLSource(s, s.expa_query_file, "")

    def test_production_url_raises_config_error(self, tmp_path: Path):
        s = _make_settings(
            expa_mode="staging",
            expa_api_url="https://gis-api.aiesec.org/graphql",
            expa_access_token=_FAKE_TOKEN,
            expa_query_file=str(tmp_path / "q.graphql"),
            expa_mapping_file=str(tmp_path / "m.json"),
        )
        with pytest.raises(ExpaConfigError, match="production"):
            ExpaGraphQLSource(s, s.expa_query_file, s.expa_mapping_file)

    def test_http_url_raises_config_error(self, tmp_path: Path):
        s = _make_settings(
            expa_mode="staging",
            expa_api_url="http://staging-api.example.com/graphql",
            expa_access_token=_FAKE_TOKEN,
            expa_query_file=str(tmp_path / "q.graphql"),
            expa_mapping_file=str(tmp_path / "m.json"),
        )
        with pytest.raises(ExpaConfigError, match="https"):
            ExpaGraphQLSource(s, s.expa_query_file, s.expa_mapping_file)

    def test_valid_staging_config_constructs(self, tmp_path: Path):
        s = _staging_settings(tmp_path)
        source = ExpaGraphQLSource(s, s.expa_query_file, s.expa_mapping_file)
        assert isinstance(source, ExpaGraphQLSource)


# ===========================================================================
# ExpaGraphQLSource — fetch_new_signups
# ===========================================================================

class TestExpaGraphQLSourceFetch:
    def _make_source(self, tmp_path: Path) -> ExpaGraphQLSource:
        _write_query_and_mapping(tmp_path)
        s = _staging_settings(tmp_path)
        return ExpaGraphQLSource(s, s.expa_query_file, s.expa_mapping_file)

    def test_records_mapped_to_internal_schema(self, tmp_path: Path):
        source = self._make_source(tmp_path)
        raw_records = [
            {
                "uid": "EXPA-001",
                "name": "Budi Santoso",
                "mobile": "081200000001",
                "motivation": "Ingin bergabung AIESEC.",
                "createdAt": "2026-11-01T08:00:00+07:00",
            }
        ]
        with patch("app.expa_client.requests.post", return_value=_fake_api_response(raw_records)):
            results = source.fetch_new_signups()

        assert len(results) == 1
        assert results[0]["id"] == "EXPA-001"
        assert results[0]["full_name"] == "Budi Santoso"
        assert results[0]["phone"] == "081200000001"
        assert results[0]["interest_text"] == "Ingin bergabung AIESEC."
        assert results[0]["created_at"] == "2026-11-01T08:00:00+07:00"

    def test_graphql_errors_key_raises_expa_api_error(self, tmp_path: Path):
        source = self._make_source(tmp_path)
        error_resp = MagicMock()
        error_resp.raise_for_status.return_value = None
        error_resp.json.return_value = {
            "errors": [{"message": "Some GraphQL error"}],
            "data": None,
        }
        with patch("app.expa_client.requests.post", return_value=error_resp):
            with pytest.raises(ExpaApiError):
                source.fetch_new_signups()

    def test_missing_query_file_raises_not_configured(self, tmp_path: Path):
        s = _staging_settings(tmp_path)
        # Only write the mapping file, not the query file
        mapping_file = tmp_path / "mapping.json"
        mapping_file.write_text(
            json.dumps({"list_path": "data.people", "fields": {"id": "uid"}}),
            encoding="utf-8",
        )
        source = ExpaGraphQLSource(s, s.expa_query_file, s.expa_mapping_file)
        with pytest.raises(ExpaNotConfiguredError):
            source.fetch_new_signups()

    def test_authorization_header_carries_raw_token(self, tmp_path: Path):
        source = self._make_source(tmp_path)
        with patch("app.expa_client.requests.post", return_value=_fake_api_response([])) as mock_post:
            source.fetch_new_signups()
        headers = mock_post.call_args.kwargs["headers"]
        assert headers["Authorization"] == _FAKE_TOKEN

    def test_token_never_in_caplog(self, tmp_path: Path, caplog):
        source = self._make_source(tmp_path)
        with caplog.at_level(logging.DEBUG, logger="app.expa_client"):
            with patch("app.expa_client.requests.post", return_value=_fake_api_response([])):
                source.fetch_new_signups()
        for record in caplog.records:
            assert _FAKE_TOKEN not in record.message

    def test_timeout_then_success_retried(self, tmp_path: Path):
        source = self._make_source(tmp_path)
        raw = [{"uid": "X-001", "name": "Dewi", "mobile": "081200000002",
                "motivation": "test", "createdAt": "2026-11-01T08:00:00+07:00"}]
        with patch("app.expa_client.requests.post") as mock_post:
            with patch("app.expa_client.time.sleep"):
                mock_post.side_effect = [requests.Timeout(), _fake_api_response(raw)]
                results = source.fetch_new_signups()
        assert mock_post.call_count == 2
        assert len(results) == 1
        assert results[0]["id"] == "X-001"

    def test_all_timeouts_raises_expa_api_error(self, tmp_path: Path):
        source = self._make_source(tmp_path)
        with patch("app.expa_client.requests.post", side_effect=requests.Timeout()):
            with patch("app.expa_client.time.sleep"):
                with pytest.raises(ExpaApiError):
                    source.fetch_new_signups()

    def test_http_429_retried(self, tmp_path: Path):
        source = self._make_source(tmp_path)
        err_429 = _http_error(429)
        first = MagicMock()
        first.raise_for_status.side_effect = err_429
        raw = [{"uid": "X-002", "name": "Rizky", "mobile": "081200000003",
                "motivation": "test", "createdAt": "2026-11-01T09:00:00+07:00"}]
        with patch("app.expa_client.requests.post") as mock_post:
            with patch("app.expa_client.time.sleep"):
                mock_post.side_effect = [first, _fake_api_response(raw)]
                results = source.fetch_new_signups()
        assert mock_post.call_count == 2
        assert results[0]["id"] == "X-002"

    def test_http_400_not_retried(self, tmp_path: Path):
        """HTTP 400 is a client error; must NOT be retried."""
        source = self._make_source(tmp_path)
        err_400 = _http_error(400)
        mock_resp = MagicMock()
        mock_resp.raise_for_status.side_effect = err_400
        with patch("app.expa_client.requests.post", return_value=mock_resp) as mock_post:
            with patch("app.expa_client.time.sleep"):
                with pytest.raises(ExpaApiError):
                    source.fetch_new_signups()
        assert mock_post.call_count == 1

    def test_missing_field_in_record_stored_as_none(self, tmp_path: Path):
        """A record missing a mapped field should produce None, not raise."""
        source = self._make_source(tmp_path)
        raw = [{"uid": "X-003", "name": "Sari"}]   # mobile, motivation, createdAt absent
        with patch("app.expa_client.requests.post", return_value=_fake_api_response(raw)):
            results = source.fetch_new_signups()
        assert results[0]["phone"] is None
        assert results[0]["interest_text"] is None

    def test_timeout_exponential_backoff(self, tmp_path: Path):
        source = self._make_source(tmp_path)
        with patch("app.expa_client.requests.post", side_effect=requests.Timeout()):
            with patch("app.expa_client.time.sleep") as mock_sleep:
                with pytest.raises(ExpaApiError):
                    source.fetch_new_signups()
        assert mock_sleep.call_count == 2
        delays = [c.args[0] for c in mock_sleep.call_args_list]
        assert delays[1] == pytest.approx(delays[0] * 2)


# ===========================================================================
# get_source factory
# ===========================================================================

class TestGetSource:
    def test_mock_mode_returns_mock_source(self):
        s = _make_settings(expa_mode="mock")
        source = get_source(s)
        assert isinstance(source, MockSource)

    def test_staging_mode_returns_graphql_source(self, tmp_path: Path):
        _write_query_and_mapping(tmp_path)
        s = _staging_settings(tmp_path)
        source = get_source(s)
        assert isinstance(source, ExpaGraphQLSource)

    def test_unknown_mode_raises_value_error(self):
        s = _make_settings(expa_mode="production")
        with pytest.raises(ValueError, match="production"):
            get_source(s)

    def test_staging_mode_missing_config_raises_not_configured(self):
        s = _make_settings(expa_mode="staging")  # URL and token empty
        with pytest.raises(ExpaNotConfiguredError):
            get_source(s)
