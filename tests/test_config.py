from __future__ import annotations

import json
import os
from typing import TYPE_CHECKING

import pytest

from weather_briefing.config import (
    ConfigurationError,
    Settings,
    backfill_location_fields,
    clean_env,
    headers_from_env,
    load_feeds,
    load_locations,
    state_path_from_env,
)
from weather_briefing.models import LocationSpec, ResolvedLocation

if TYPE_CHECKING:
    from pathlib import Path


def _write_min_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, **overrides: str) -> Path:
    for key in list(os.environ):
        if key.startswith(
            (
                "BRIEFING_",
                "RSS_",
                "LLM_",
                "DEEPSEEK_",
                "TELEGRAM_",
                "BARK_",
                "PUBLISHER",
                "WEATHER_",
                "SERVICE_STATUS_",
                "QWEATHER_",
                "NEA_",
                "OPEN_METEO_",
                "AQICN_",
                "GEOCODING_",
                "GREETING_",
                "HISTORY_",
                "WARNING_",
                "HTTP_",
                "DEBUG",
            )
        ):
            monkeypatch.delenv(key, raising=False)
    locs = tmp_path / "locations.json"
    locs.write_text(
        json.dumps([{"id": "home", "name": "Test City", "latitude": 1.0, "longitude": 2.0}]), encoding="utf-8"
    )
    env = {
        "BRIEFING_LOCATIONS_FILE": str(locs),
        "RSS_SOURCES_FILE": str(tmp_path / "rss.json"),
        "BRIEFING_STATE_PATH": str(tmp_path / "state.sqlite3"),
        "LLM_PROVIDER": "deepseek",
        "LLM_MODEL": "deepseek-chat",
        "PUBLISHER": "stdout",
        **overrides,
    }
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    return locs


def test_clean_env_and_state_path_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    assert clean_env(None) is None
    assert clean_env('  "quoted"  ') == "quoted"
    assert clean_env(" 'single' ") == "single"
    assert clean_env(" plain ") == "plain"
    monkeypatch.setenv("BRIEFING_STATE_PATH", "custom/state.sqlite3")
    assert str(state_path_from_env()) == "custom/state.sqlite3"
    monkeypatch.setenv("BRIEFING_STATE_PATH", "   ")
    with pytest.raises(ConfigurationError, match="must not be empty"):
        state_path_from_env()


def test_headers_from_env_parses_and_rejects_invalid_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TEST_HEADERS", raising=False)
    assert dict(headers_from_env("TEST_HEADERS")) == {}
    monkeypatch.setenv("TEST_HEADERS", '{"X-Title": "weather-briefing", "HTTP-Referer": "https://example.com"}')
    assert dict(headers_from_env("TEST_HEADERS")) == {
        "X-Title": "weather-briefing",
        "HTTP-Referer": "https://example.com",
    }

    bad_cases = [
        ("{invalid", "valid JSON object"),
        ("[]", "JSON object"),
        ('{"Bad Header": "v"}', "invalid HTTP header name"),
        ('{"X-A": "1", "x-a": "2"}', "duplicate HTTP header names"),
        ('{"X-A": 123}', "must be strings"),
        ('{"X-A": "中文"}', "ASCII"),
        ('{"X-A": "bad\\nvalue"}', "control characters"),
    ]
    for raw, pattern in bad_cases:
        monkeypatch.setenv("TEST_HEADERS", raw)
        with pytest.raises(ConfigurationError, match=pattern):
            headers_from_env("TEST_HEADERS")


def test_load_locations_and_feeds_validate_boundaries(tmp_path: Path) -> None:
    loc_file = tmp_path / "locations.json"
    with pytest.raises(ConfigurationError, match="at least one location"):
        load_locations(loc_file)

    loc_file.write_text("{bad", encoding="utf-8")
    with pytest.raises(ConfigurationError, match="valid JSON"):
        load_locations(loc_file)

    loc_file.write_text('{"id": "a"}', encoding="utf-8")
    with pytest.raises(ConfigurationError, match="JSON array"):
        load_locations(loc_file)

    invalid_payloads = [
        ([{"id": "bad id!", "name": "City"}], "letters, numbers"),
        ([{"id": "dup", "name": "A"}, {"id": "dup", "name": "B"}], "Duplicate location id"),
        ([{"id": "a", "latitude": 1.0}], "both latitude and longitude"),
        ([{"id": "a", "latitude": "bad", "longitude": 2.0}], "must be numbers"),
        ([{"id": "a", "latitude": 95, "longitude": 2.0}], "latitude is out of range"),
        ([{"id": "a", "latitude": 10, "longitude": 200}], "longitude is out of range"),
        ([{"id": "a"}], "name or coordinates"),
        ([{"id": "a", "name": "A", "language": 123}], "BCP 47"),
        ([{"id": "a", "name": "A", "language": "bad_tag!"}], "BCP 47"),
        ([{"id": "a", "name": "A", "jma_office_code": "123"}], "six-digit JMA"),
    ]
    for payload, pattern in invalid_payloads:
        loc_file.write_text(json.dumps(payload), encoding="utf-8")
        with pytest.raises(ConfigurationError, match=pattern):
            load_locations(loc_file)

    loc_file.write_text(
        json.dumps([{"id": "tokyo-1", "name": "Tokyo", "language": "ja-jp", "jma_office_code": "130000"}]),
        encoding="utf-8",
    )
    loaded = load_locations(loc_file)
    assert loaded == (LocationSpec("tokyo-1", "Tokyo", None, None, "ja-JP", "130000"),)

    feed_file = tmp_path / "rss.json"
    assert load_feeds(feed_file) == ()
    feed_file.write_text(
        json.dumps(
            [
                {
                    "id": "obs",
                    "name": "Obs",
                    "url": "https://example.com/rss",
                    "verbatim_title_patterns": ["Forecast"],
                    "content_remove_selectors": [".ads"],
                    "content_remove_patterns": ["^footer$"],
                    "location_ids": ["tokyo-1"],
                }
            ]
        ),
        encoding="utf-8",
    )
    feeds = load_feeds(feed_file)
    assert len(feeds) == 1
    assert feeds[0].location_ids == ("tokyo-1",)

    for bad_feed, pattern in (
        ([{"id": "f", "name": "F", "url": "u", "location_ids": "not-list"}], "JSON array"),
        ([{"id": "f", "name": "F", "url": "u", "location_ids": [""]}], "non-empty string"),
        ([{"id": "f", "name": "F", "url": "u", "content_remove_selectors": ["[bad"]}], "is invalid"),
        ([{"id": "f", "name": "F", "url": "u", "content_remove_patterns": ["("]}], "is invalid"),
    ):
        feed_file.write_text(json.dumps(bad_feed), encoding="utf-8")
        with pytest.raises(ConfigurationError, match=pattern):
            load_feeds(feed_file)


def test_backfill_location_fields_preserves_inode_and_skips_reduced_precision(tmp_path: Path) -> None:
    path = tmp_path / "locations.json"
    path.write_text(
        json.dumps(
            [
                {"id": "by-name", "name": "Exact"},
                {"id": "by-coords", "latitude": 1.23, "longitude": 4.56},
                {"id": "approx", "name": "Approx"},
            ]
        ),
        encoding="utf-8",
    )
    inode_before = path.stat().st_ino
    configured = load_locations(path)
    resolved = (
        ResolvedLocation("by-name", "Exact", 10.0, 20.0, "SG", None, "Asia/Singapore", False),
        ResolvedLocation("by-coords", "Found Name", 1.23, 4.56, "SG", None, "Asia/Singapore", False),
        ResolvedLocation("approx", "Approx", 30.0, 40.0, "CN", None, None, True, precision_reduced=True),
    )
    assert backfill_location_fields(path, configured, resolved) is True
    assert path.stat().st_ino == inode_before
    saved = {item["id"]: item for item in json.loads(path.read_text(encoding="utf-8"))}
    assert saved["by-name"]["latitude"] == 10.0
    assert saved["by-coords"]["name"] == "Found Name"
    assert "latitude" not in saved["approx"]
    assert backfill_location_fields(path, configured, resolved) is False

    bad_res = (ResolvedLocation("by-coords", "   ", 1.23, 4.56, None, None, None, False),)
    with pytest.raises(ConfigurationError, match="Resolved name"):
        backfill_location_fields(path, (LocationSpec("by-coords", None, 1.23, 4.56),), bad_res)
    bad_lat = (ResolvedLocation("by-name", "Exact", 99.0, 20.0, None, None, None, False),)
    with pytest.raises(ConfigurationError, match="Resolved latitude"):
        backfill_location_fields(path, (LocationSpec("by-name", "Exact"),), bad_lat)
    bad_lon = (ResolvedLocation("by-name", "Exact", 10.0, 200.0, None, None, None, False),)
    with pytest.raises(ConfigurationError, match="Resolved longitude"):
        backfill_location_fields(path, (LocationSpec("by-name", "Exact"),), bad_lon)


def test_settings_from_env_defaults_bark_service_status_only_and_validation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _write_min_env(monkeypatch, tmp_path, DEBUG="yes", DEEPSEEK_API_KEY="k", DEEPSEEK_BASE_URL="https://api.example/")
    s = Settings.from_env()
    assert s.debug is True
    assert s.llm_base_url == "https://api.example"
    assert s.weather_briefings_enabled is True
    assert s.briefing_max_characters == 3500

    # Service-status-only mode allows missing locations.json
    _write_min_env(
        monkeypatch,
        tmp_path,
        BRIEFING_LOCATIONS_FILE=str(tmp_path / "missing.json"),
        SERVICE_STATUS_PROVIDERS="openai,anthropic",
        SERVICE_STATUS_PUBLISHERS="stdout",
        SERVICE_STATUS_LANGUAGE="zh-cn",
    )
    ss = Settings.from_env()
    assert ss.weather_briefings_enabled is False
    assert ss.service_status_providers == ("openai", "anthropic")
    assert ss.service_status_language == "zh-CN"

    # Bark publisher defaults and encryption validation
    _write_min_env(
        monkeypatch,
        tmp_path,
        PUBLISHER="bark",
        BARK_DEVICE_KEY="dev-key",
        BARK_ENCRYPTION_KEY="0123456789abcdef",
        BARK_ENCRYPTION_IV="0123456789ab",
        BARK_BASE_URL="https://bark.example.com/",
    )
    sb = Settings.from_env()
    assert sb.briefing_max_characters == 650
    assert sb.llm_max_output_tokens == 4096
    assert sb.bark_base_url == "https://bark.example.com"

    # Error validation matrix
    error_cases: list[tuple[dict[str, str], str]] = [
        ({"BRIEFING_TIMEZONE": "No/Zone"}, "Invalid timezone"),
        ({"RSS_RETRY_MIN_SECONDS": "5", "RSS_RETRY_MAX_SECONDS": "2"}, "retry delay range"),
        ({"PUBLISHER": "sms"}, "PUBLISHER must be one of"),
        ({"PUBLISHER": "telegram"}, "TELEGRAM_BOT_TOKEN"),
        ({"PUBLISHER": "telegram", "TELEGRAM_BOT_TOKEN": "t"}, "TELEGRAM_CHAT_ID"),
        ({"PUBLISHER": "bark"}, "BARK_DEVICE_KEY"),
        (
            {"PUBLISHER": "bark", "BARK_DEVICE_KEY": "k", "BARK_ENCRYPTION_KEY": "0123456789abcdef"},
            "configured together",
        ),
        (
            {
                "PUBLISHER": "bark",
                "BARK_DEVICE_KEY": "k",
                "BARK_ENCRYPTION_KEY": "short",
                "BARK_ENCRYPTION_IV": "0123456789ab",
            },
            "16, 24, or 32",
        ),
        ({"PUBLISHER": "bark", "BARK_DEVICE_KEY": "k", "BARK_BASE_URL": "ftp://bad"}, "HTTP\\(S\\) URL"),
        ({"PUBLISHER": "bark", "BARK_DEVICE_KEY": "k", "BARK_GROUP": "  "}, "BARK_GROUP"),
        ({"LLM_MODEL": ""}, "LLM_MODEL"),
        ({"LLM_PROVIDER": "unknown"}, "Unsupported"),
        ({"LLM_PROVIDER": "anthropic"}, "JSON Object"),
        ({"LLM_FALLBACK_PROVIDER": "openai"}, "configured together"),
        ({"LLM_FALLBACK_EXTRA_HEADERS": '{"X-A": "1"}'}, "requires LLM_FALLBACK_PROVIDER"),
        ({"WEATHER_PROVIDERS": "nea-sg,open-meteo"}, "after all primary"),
        ({"SERVICE_STATUS_LANGUAGE": "fr"}, "SERVICE_STATUS_LANGUAGE"),
        ({"GREETING_HOUR": "25"}, "between 0 and 23"),
        ({"HISTORY_HOURS": "0"}, "greater than zero"),
        ({"HISTORY_HOURS": "abc"}, "integer"),
        ({"HTTP_TIMEOUT_SECONDS": "0"}, "greater than zero"),
        ({"HTTP_TIMEOUT_SECONDS": "abc"}, "number"),
        ({"DEBUG": "maybe"}, "true, false"),
        ({"BRIEFING_CRON": "bad-cron"}, "APScheduler hour"),
        ({"SERVICE_STATUS_CRON": "bad"}, "five-field cron"),
    ]
    for overrides, pattern in error_cases:
        _write_min_env(monkeypatch, tmp_path, **overrides)
        with pytest.raises(ConfigurationError, match=pattern):
            Settings.from_env()

    # Unknown location_ids in RSS sources rejected
    rss_path = tmp_path / "rss.json"
    _write_min_env(monkeypatch, tmp_path)
    rss_path.write_text(
        json.dumps([{"id": "f", "name": "F", "url": "https://x", "location_ids": ["ghost"]}]), encoding="utf-8"
    )
    with pytest.raises(ConfigurationError, match="unknown location ids: ghost"):
        Settings.from_env()
