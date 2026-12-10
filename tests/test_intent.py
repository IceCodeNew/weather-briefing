from __future__ import annotations

import base64
import json
import logging
import os
import sqlite3
from contextlib import closing
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import httpx
import pendulum
import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from weather_briefing import cli

if TYPE_CHECKING:
    from pathlib import Path


def _write_json(path: Path, payload: object) -> Path:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def _open_meteo_weather_json(day: str = "2026-06-15", next_day: str = "2026-06-16") -> dict[str, object]:
    return {
        "timezone": "Asia/Shanghai",
        "utc_offset_seconds": 28800,
        "current": {"time": f"{day}T08:00", "relative_humidity_2m": 62},
        "daily": {
            "time": [day, next_day],
            "weather_code": [1, 61],
            "temperature_2m_max": [28.5, 24.0],
            "temperature_2m_min": [19.0, 17.5],
            "apparent_temperature_max": [30.0, 25.0],
            "apparent_temperature_min": [18.5, 17.0],
            "precipitation_sum": [0.0, 8.2],
            "precipitation_probability_max": [10, 80],
            "wind_speed_10m_max": [14.0, 22.0],
            "wind_gusts_10m_max": [25.0, 38.0],
            "wind_direction_10m_dominant": [180, 210],
            "uv_index_max": [7.5, 4.0],
        },
    }


def _open_meteo_air_quality_json(day: str = "2026-06-15") -> dict[str, object]:
    return {
        "timezone": "Asia/Shanghai",
        "utc_offset_seconds": 28800,
        "current_units": {"pm2_5": "μg/m³"},
        "hourly_units": {"pm2_5": "μg/m³"},
        "current": {"time": f"{day}T08:00", "us_aqi": 42, "us_aqi_pm2_5": 38, "pm2_5": 9.5, "grass_pollen": 35.0},
        "hourly": {
            "time": [f"{day}T08:00", f"{day}T12:00"],
            "us_aqi": [42, 48],
            "us_aqi_pm2_5": [38, 44],
            "pm2_5": [9.5, 11.2],
            "grass_pollen": [12.0, 35.0],
        },
    }


def _rss_feed_xml(items: list[tuple[str, str, str, str]]) -> bytes:
    rendered = []
    for item_id, title, pub_date, body in items:
        rendered.append(
            f"<item><guid>{item_id}</guid><title>{title}</title>"
            f"<link>https://rss.example.invalid/{item_id}</link>"
            f"<pubDate>{pub_date}</pubDate><description><![CDATA[{body}]]></description></item>"
        )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f"<rss version='2.0'><channel><title>Weather Feed</title>{''.join(rendered)}</channel></rss>"
    ).encode()


def _valid_forecast_json(
    source_id: str,
    allergen_source_id: str | None = None,
    *,
    warnings: list[dict[str, object]] | None = None,
    resolved_warning_ids: list[str] | None = None,
) -> dict[str, object]:
    advice = [
        {"topic": "clothing", "text": "Wear light breathable layers.", "source_ids": [source_id]},
        {"topic": "dehumidification", "text": "No dehumidifier needed.", "source_ids": [source_id]},
        {"topic": "exercise", "text": "Morning outdoor runs are comfortable.", "source_ids": [source_id]},
        {"topic": "mask", "text": "No mask required for air quality.", "source_ids": [source_id]},
    ]
    if allergen_source_id:
        advice.append(
            {"topic": "allergen", "text": "Rinse face after outdoor exposure.", "source_ids": [allergen_source_id]}
        )
    return {
        "headline": "Warm and mostly clear today",
        "headline_source_ids": [source_id],
        "conclusions": [{"text": "High 28.5C with low rain chance.", "source_ids": [source_id]}],
        "active_warnings": warnings or [],
        "resolved_warning_ids": resolved_warning_ids or [],
        "advice": advice,
        "disaster_tracking": [],
    }


def _valid_briefing_json(
    source_id: str,
    *,
    headline: str = "Rain approaching this afternoon",
    warnings: list[dict[str, object]] | None = None,
    resolved_warning_ids: list[str] | None = None,
) -> dict[str, object]:
    return {
        "headline": headline,
        "headline_source_ids": [source_id],
        "conclusions": [{"text": "Carry an umbrella for afternoon showers.", "source_ids": [source_id]}],
        "active_warnings": warnings or [],
        "resolved_warning_ids": resolved_warning_ids or [],
        "advice": [],
        "disaster_tracking": [],
    }


class _FakeAnyLLMClient:
    def __init__(self, handler: Any) -> None:
        self._handler = handler
        self.calls: list[dict[str, object]] = []
        self.closed = False

    async def acompletion(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        result = self._handler(kwargs, len(self.calls))
        if isinstance(result, Exception):
            raise result
        content = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content, parsed=None))])

    async def aclose(self) -> None:
        self.closed = True


def _patch_network_and_llm(
    monkeypatch: pytest.MonkeyPatch,
    transport_handler: Any,
    llm_factory: Any,
) -> None:
    real_client_cls = cli.LoggedAsyncClient

    class _MockTransportClient(real_client_cls):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            kwargs["transport"] = httpx.MockTransport(transport_handler)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(cli, "LoggedAsyncClient", _MockTransportClient)
    monkeypatch.setattr("any_llm.AnyLLM.create", staticmethod(llm_factory))


def _base_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, overrides: dict[str, str] | None = None) -> None:
    for key in list(os.environ):
        if key.startswith(
            (
                "LLM_",
                "DEEPSEEK_",
                "OPENAI_",
                "PUBLISHER",
                "TELEGRAM_",
                "BARK_",
                "BRIEFING_",
                "GREETING_",
                "WEATHER_",
                "SERVICE_STATUS_",
                "QWEATHER_",
                "OPEN_METEO_",
                "NEA_",
                "AQICN_",
                "RSS_",
                "GEOCODING_",
                "WARNING_",
                "HISTORY_",
                "HTTP_",
                "DEBUG",
            )
        ):
            monkeypatch.delenv(key, raising=False)
    defaults = {
        "LLM_PROVIDER": "deepseek",
        "LLM_MODEL": "deepseek-chat",
        "DEEPSEEK_API_KEY": "sk-test-secret-token",
        "PUBLISHER": "stdout",
        "BRIEFING_TIMEZONE": "Asia/Shanghai",
        "BRIEFING_LOCATIONS_FILE": str(tmp_path / "locations.json"),
        "RSS_SOURCES_FILE": str(tmp_path / "rss-sources.json"),
        "BRIEFING_STATE_PATH": str(tmp_path / "state" / "weather.sqlite3"),
        "GEOCODING_CACHE_PATH": str(tmp_path / "state" / "geocoding.json"),
        "RSS_RETRY_MIN_SECONDS": "0",
        "RSS_RETRY_MAX_SECONDS": "0",
    }
    if overrides:
        defaults.update(overrides)
    for key, value in defaults.items():
        monkeypatch.setenv(key, value)


async def test_intent_daily_forecast_with_rss_allergen_and_verbatim_forwarding(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_json(
        tmp_path / "locations.json",
        [{"id": "paris", "name": "Paris", "latitude": 48.8566, "longitude": 2.3522, "language": "en"}],
    )
    _write_json(
        tmp_path / "rss-sources.json",
        [
            {
                "id": "met",
                "name": "Local Met Office",
                "url": "https://rss.example.invalid/feed.xml",
                "verbatim_title_patterns": ["Official Bulletin"],
                "content_remove_selectors": [".noise"],
            }
        ],
    )
    _base_env(monkeypatch, tmp_path)

    feed_xml = _rss_feed_xml(
        [
            (
                "v1",
                "Official Bulletin: Heat Advisory",
                "Mon, 15 Jun 2026 00:10:00 GMT",
                "<div class='noise'>Popup</div><script>evil()</script><p>Stay hydrated indoors.</p>",
            ),
            (
                "v-empty",
                "Official Bulletin: Empty Notice",
                "Mon, 15 Jun 2026 00:15:00 GMT",
                "<div class='noise'>Only noise</div>",
            ),
        ]
    )

    def handle_http(request: httpx.Request) -> httpx.Response:
        if "air-quality-api.open-meteo.com" in str(request.url):
            return httpx.Response(200, json=_open_meteo_air_quality_json())
        if "api.open-meteo.com" in str(request.url):
            return httpx.Response(200, json=_open_meteo_weather_json())
        if "rss.example.invalid" in str(request.url):
            return httpx.Response(200, content=feed_xml, headers={"content-type": "application/xml"})
        pytest.fail(f"Unexpected HTTP request: {request.url}")

    llm_client = _FakeAnyLLMClient(
        lambda _kwargs, _call: _valid_forecast_json("weather:open-meteo", "allergen:open-meteo")
    )
    _patch_network_and_llm(monkeypatch, handle_http, lambda *_a, **_kw: llm_client)

    await cli.run("forecast", enforce_window=False, at="2026-06-15T08:00:00+08:00", run_now=True)

    output = capsys.readouterr().out
    assert "Warm and mostly clear today" in output
    assert "Wear light breathable layers." in output
    assert "Rinse face after outdoor exposure." in output
    assert "Official Bulletin: Heat Advisory" in output
    assert "Stay hydrated indoors." in output
    assert "Popup" not in output
    assert "Empty Notice" not in output

    # Empty-after-cleaning verbatim article must not be marked processed.
    with closing(sqlite3.connect(tmp_path / "state" / "weather.sqlite3")) as conn:
        titles = {row[0] for row in conn.execute("SELECT title FROM articles").fetchall()}
    assert "Official Bulletin: Heat Advisory" in titles
    assert "Official Bulletin: Empty Notice" not in titles


async def test_intent_future_date_forecast_and_past_date_rejection(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_json(
        tmp_path / "locations.json",
        [{"id": "london", "name": "London", "latitude": 51.5072, "longitude": -0.1276, "language": "en"}],
    )
    _base_env(monkeypatch, tmp_path)

    seen_urls: list[str] = []

    def handle_http(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        if "air-quality-api.open-meteo.com" in str(request.url):
            return httpx.Response(200, json=_open_meteo_air_quality_json("2026-06-17"))
        if "api.open-meteo.com" in str(request.url):
            return httpx.Response(200, json=_open_meteo_weather_json("2026-06-17", "2026-06-18"))
        pytest.fail(f"Unexpected HTTP request: {request.url}")

    llm_client = _FakeAnyLLMClient(
        lambda _kwargs, _call: _valid_forecast_json("weather:open-meteo", "allergen:open-meteo")
    )
    _patch_network_and_llm(monkeypatch, handle_http, lambda *_a, **_kw: llm_client)

    with pytest.raises(ValueError, match="earlier"):
        await cli.run("forecast", enforce_window=False, at="2026-06-15T08:00:00+08:00", forecast_date="2026-06-14")

    await cli.run(
        "forecast",
        enforce_window=False,
        at="2026-06-15T08:00:00+08:00",
        forecast_date="2026-06-17",
        run_now=True,
    )
    assert any("start_date=2026-06-17" in url for url in seen_urls)
    assert "Warm and mostly clear today" in capsys.readouterr().out


async def test_intent_briefing_gating_silent_final_window_and_manual_run_now(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _write_json(
        tmp_path / "locations.json",
        [{"id": "paris", "name": "Paris", "latitude": 48.8566, "longitude": 2.3522, "language": "en"}],
    )
    _base_env(
        monkeypatch,
        tmp_path,
        {
            "PUBLISHER": "telegram",
            "TELEGRAM_BOT_TOKEN": "123:secret-bot-token",
            "TELEGRAM_CHAT_ID": "999888777",
            "BRIEFING_CRON": "9-23",
        },
    )

    telegram_requests: list[dict[str, object]] = []

    def handle_http(request: httpx.Request) -> httpx.Response:
        if "api.telegram.org" in str(request.url):
            telegram_requests.append(json.loads(request.content))
            return httpx.Response(200, json={"ok": True, "result": {"message_id": len(telegram_requests)}})
        if "air-quality-api.open-meteo.com" in str(request.url):
            return httpx.Response(200, json=_open_meteo_air_quality_json())
        if "api.open-meteo.com" in str(request.url):
            return httpx.Response(200, json=_open_meteo_weather_json())
        pytest.fail(f"Unexpected HTTP request: {request.url}")

    def handle_llm(kwargs: dict[str, object], _call: int) -> dict[str, object]:
        messages = kwargs["messages"]
        assert isinstance(messages, list)
        last = messages[-1]
        assert isinstance(last, dict)
        user_content = str(last.get("content", ""))
        if "should_notify" in user_content:
            return {"should_notify": False}
        return _valid_briefing_json("weather:open-meteo")

    _patch_network_and_llm(monkeypatch, handle_http, lambda *_a, **_kw: _FakeAnyLLMClient(handle_llm))

    # 1. Normal hourly check with should_notify=False delivers nothing.
    await cli.run("briefing", enforce_window=True, at="2026-06-15T10:00:00+08:00")
    assert telegram_requests == []

    # 2. Final scheduled window with no briefing sent today delivers silently.
    await cli.run("briefing", enforce_window=True, at="2026-06-15T23:00:00+08:00")
    assert len(telegram_requests) == 1
    assert telegram_requests[0]["disable_notification"] is True

    # 3. Manual --run-now delivers audibly immediately.
    await cli.run("briefing", enforce_window=False, at="2026-06-15T23:30:00+08:00", run_now=True)
    assert len(telegram_requests) == 2
    assert telegram_requests[1]["disable_notification"] is False


async def test_intent_geocoding_backfill_preserves_inode_and_reduced_precision_alerts(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    locations_path = _write_json(
        tmp_path / "locations.json",
        [
            {"id": "exact-city", "name": "Testville, Wonderland", "language": "en"},
            {"id": "approx-cn", "name": "北京市海淀区不存在路88号", "language": "zh-CN"},
        ],
    )
    original_inode = locations_path.stat().st_ino
    _base_env(monkeypatch, tmp_path)

    geocode_calls = 0

    def handle_http(request: httpx.Request) -> httpx.Response:
        nonlocal geocode_calls
        url = str(request.url)
        if "geocoding-api.open-meteo.com" in url:
            geocode_calls += 1
            query = request.url.params.get("name", "")
            if "Testville" in query:
                return httpx.Response(
                    200,
                    json={
                        "results": [
                            {
                                "name": "Testville",
                                "admin1": "Wonderland",
                                "country_code": "US",
                                "country": "United States",
                                "latitude": 37.7749,
                                "longitude": -122.4194,
                                "timezone": "America/Los_Angeles",
                            }
                        ]
                    },
                )
            if "海淀" in query and "88" not in query and "不存在路" not in query:
                return httpx.Response(
                    200,
                    json={
                        "results": [
                            {
                                "name": "北京市海淀区",
                                "admin1": "北京市",
                                "country_code": "CN",
                                "country": "China",
                                "latitude": 39.9593,
                                "longitude": 116.2981,
                                "timezone": "Asia/Shanghai",
                            }
                        ]
                    },
                )
            return httpx.Response(200, json={"results": []})
        if "nominatim.openstreetmap.org" in url:
            geocode_calls += 1
            return httpx.Response(200, json=[])
        if "air-quality-api.open-meteo.com" in url:
            return httpx.Response(200, json=_open_meteo_air_quality_json())
        if "api.open-meteo.com" in url:
            return httpx.Response(200, json=_open_meteo_weather_json())
        pytest.fail(f"Unexpected HTTP request: {url}")

    _patch_network_and_llm(
        monkeypatch,
        handle_http,
        lambda *_a, **_kw: _FakeAnyLLMClient(
            lambda _k, _c: _valid_forecast_json("weather:open-meteo", "allergen:open-meteo")
        ),
    )

    await cli.run("forecast", enforce_window=False, at="2026-06-15T08:00:00+08:00", run_now=True)

    output = capsys.readouterr().out
    assert "Location match requires confirmation" in output
    assert locations_path.stat().st_ino == original_inode

    saved = json.loads(locations_path.read_text(encoding="utf-8"))
    assert saved[0]["latitude"] == pytest.approx(37.7749)
    assert saved[0]["longitude"] == pytest.approx(-122.4194)
    # Reduced-precision match must NOT auto-write coordinates.
    assert "latitude" not in saved[1]

    # Multi-location state isolation: one SQLite DB per location ID.
    assert (tmp_path / "state" / "weather-exact-city.sqlite3").is_file()
    assert (tmp_path / "state" / "weather-approx-cn.sqlite3").is_file()

    # Subsequent run reuses geocoded cache and backfilled coordinates without geocoding again.
    calls_before = geocode_calls
    await cli.run("forecast", enforce_window=False, at="2026-06-15T08:05:00+08:00", run_now=True)
    assert geocode_calls == calls_before


async def test_intent_bark_encrypted_delivery_with_numbered_sources_and_no_urls(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _write_json(
        tmp_path / "locations.json",
        [{"id": "paris", "name": "Paris", "latitude": 48.8566, "longitude": 2.3522, "language": "en"}],
    )
    enc_key = "Bark integration test key phrase"
    _base_env(
        monkeypatch,
        tmp_path,
        {
            "PUBLISHER": "bark",
            "BARK_DEVICE_KEY": "bark-secret-device-key",
            "BARK_ENCRYPTION_KEY": enc_key,
            "BARK_ENCRYPTION_IV": "initialiv123",
            "BARK_GROUP": "weather-alerts",
        },
    )

    bark_requests: list[dict[str, object]] = []

    def handle_http(request: httpx.Request) -> httpx.Response:
        if "api.day.app" in str(request.url):
            bark_requests.append(json.loads(request.content))
            return httpx.Response(200, json={"code": 200, "message": "success"})
        if "air-quality-api.open-meteo.com" in str(request.url):
            return httpx.Response(200, json=_open_meteo_air_quality_json())
        if "api.open-meteo.com" in str(request.url):
            return httpx.Response(200, json=_open_meteo_weather_json())
        pytest.fail(f"Unexpected HTTP request: {request.url}")

    _patch_network_and_llm(
        monkeypatch,
        handle_http,
        lambda *_a, **_kw: _FakeAnyLLMClient(
            lambda _k, _c: _valid_forecast_json("weather:open-meteo", "allergen:open-meteo")
        ),
    )

    await cli.run("forecast", enforce_window=False, at="2026-06-15T08:00:00+08:00", run_now=True)

    assert len(bark_requests) == 1
    req = bark_requests[0]
    assert req["device_key"] == "bark-secret-device-key"
    assert req["iv"] != "initialiv123"
    assert "body" not in req
    plaintext = AESGCM(enc_key.encode("ascii")).decrypt(
        str(req["iv"]).encode("ascii"),
        base64.b64decode(str(req["ciphertext"])),
        None,
    )
    payload = json.loads(plaintext)
    assert "Warm and mostly clear today" in payload["title"]
    assert "[1]" in payload["body"]
    assert "https://" not in payload["body"]


async def test_intent_llm_fallback_on_request_error_and_contract_repair_on_bad_json(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_json(
        tmp_path / "locations.json",
        [{"id": "paris", "name": "Paris", "latitude": 48.8566, "longitude": 2.3522, "language": "en"}],
    )
    _base_env(
        monkeypatch,
        tmp_path,
        {
            "LLM_FALLBACK_PROVIDER": "openai",
            "LLM_FALLBACK_MODEL": "gpt-4o-mini",
            "OPENAI_API_KEY": "sk-fallback-secret",
        },
    )

    def handle_http(request: httpx.Request) -> httpx.Response:
        if "air-quality-api.open-meteo.com" in str(request.url):
            return httpx.Response(200, json=_open_meteo_air_quality_json())
        if "api.open-meteo.com" in str(request.url):
            return httpx.Response(200, json=_open_meteo_weather_json())
        pytest.fail(f"Unexpected HTTP request: {request.url}")

    # Primary raises transport error -> switches to fallback.
    # Fallback returns invalid JSON on attempt 1 -> repaired on attempt 2 without losing output.
    primary = _FakeAnyLLMClient(lambda _k, _c: RuntimeError("upstream 503"))
    fallback = _FakeAnyLLMClient(
        lambda _k, call: (
            {"headline": "Bad", "headline_source_ids": ["unknown-src"], "conclusions": []}
            if call == 1
            else _valid_forecast_json("weather:open-meteo", "allergen:open-meteo")
        )
    )

    def fake_create(provider: str, **_kwargs: Any) -> _FakeAnyLLMClient:
        return primary if provider == "deepseek" else fallback

    _patch_network_and_llm(monkeypatch, handle_http, fake_create)

    await cli.run("forecast", enforce_window=False, at="2026-06-15T08:00:00+08:00", run_now=True)

    assert len(primary.calls) == 1
    assert len(fallback.calls) == 2
    assert primary.closed
    assert fallback.closed
    assert "Warm and mostly clear today" in capsys.readouterr().out


async def test_intent_warning_persistence_and_unknown_resolved_id_tolerance(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _write_json(
        tmp_path / "locations.json",
        [{"id": "paris", "name": "Paris", "latitude": 48.8566, "longitude": 2.3522, "language": "en"}],
    )
    _base_env(monkeypatch, tmp_path)

    def handle_http(request: httpx.Request) -> httpx.Response:
        if "air-quality-api.open-meteo.com" in str(request.url):
            return httpx.Response(200, json=_open_meteo_air_quality_json())
        if "api.open-meteo.com" in str(request.url):
            return httpx.Response(200, json=_open_meteo_weather_json())
        pytest.fail(f"Unexpected HTTP request: {request.url}")

    responses = iter(
        [
            _valid_forecast_json(
                "weather:open-meteo",
                "allergen:open-meteo",
                warnings=[
                    {
                        "id": "warn-storm-1",
                        "title": "Thunderstorm Warning",
                        "status": "active",
                        "detail": "Severe lightning expected.",
                        "source_ids": ["weather:open-meteo"],
                    }
                ],
            ),
            _valid_briefing_json(
                "weather:open-meteo",
                resolved_warning_ids=["nonexistent-warning-id"],
            ),
        ]
    )
    _patch_network_and_llm(
        monkeypatch,
        handle_http,
        lambda *_a, **_kw: _FakeAnyLLMClient(lambda _k, _c: next(responses)),
    )

    await cli.run("forecast", enforce_window=False, at="2026-06-15T08:00:00+08:00", run_now=True)
    await cli.run("briefing", enforce_window=False, at="2026-06-15T10:00:00+08:00", run_now=True)

    with closing(sqlite3.connect(tmp_path / "state" / "weather.sqlite3")) as conn:
        warning_ids = [row[0] for row in conn.execute("SELECT id FROM warnings").fetchall()]
    assert warning_ids == ["warn-storm-1"]


async def test_intent_service_status_baseline_gating_translation_and_partial_retry(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # Service-status-only mode must work without locations.json.
    _base_env(
        monkeypatch,
        tmp_path,
        {
            "SERVICE_STATUS_PROVIDERS": "openai",
            "SERVICE_STATUS_PUBLISHERS": "bark,telegram",
            "SERVICE_STATUS_LANGUAGE": "zh-CN",
            "TELEGRAM_BOT_TOKEN": "123:tg-secret",
            "TELEGRAM_CHAT_ID": "999",
            "BARK_DEVICE_KEY": "bark-key-secret",
        },
    )

    status_feed = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<rss version='2.0'><channel><title>OpenAI Status</title>"
        "<item><guid>inc-old</guid><link>https://status.openai.com/incidents/old</link>"
        "<title>Old outage</title><pubDate>Mon, 15 Jun 2026 01:00:00 GMT</pubDate>"
        "<description><![CDATA[<b>Status: Resolved</b><br/>Everything recovered."
        "<b>Affected components</b><ul><li>Responses (Operational)</li></ul>]]></description></item>"
        "<item><guid>inc-live</guid><link>https://status.openai.com/incidents/live</link>"
        "<title>APIエラー増加</title><pubDate>Mon, 15 Jun 2026 02:00:00 GMT</pubDate>"
        "<description><![CDATA[<b>Status: Investigating</b><br/>エラー率の上昇を調査中です。"
        "<b>Affected components</b><ul><li>Responses (Degraded)</li></ul>]]></description></item>"
        "</channel></rss>"
    ).encode()

    tg_sent: list[dict[str, object]] = []
    bark_sent: list[dict[str, object]] = []
    bark_should_fail = True

    def handle_http(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "status.openai.com" in url:
            return httpx.Response(200, content=status_feed)
        if "api.telegram.org" in url:
            tg_sent.append(json.loads(request.content))
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})
        if "api.day.app" in url:
            if bark_should_fail:
                return httpx.Response(503, json={"code": 503})
            bark_sent.append(json.loads(request.content))
            return httpx.Response(200, json={"code": 200})
        pytest.fail(f"Unexpected HTTP request: {url}")

    def handle_llm(kwargs: dict[str, object], _call: int) -> dict[str, object]:
        messages = kwargs["messages"]
        assert isinstance(messages, list)
        last = messages[-1]
        assert isinstance(last, dict)
        user_msg = str(last.get("content", ""))
        if "should_notify" in user_msg:
            return {"should_notify": True}
        return {"title": "API 错误上升", "body": "正在调查错误率上升。"}

    _patch_network_and_llm(monkeypatch, handle_http, lambda *_a, **_kw: _FakeAnyLLMClient(handle_llm))

    await cli.run_service_status()
    assert len(tg_sent) == 1
    assert "API 错误上升" in str(tg_sent[0]["text"])
    assert bark_sent == []

    bark_should_fail = False
    await cli.run_service_status()
    assert len(tg_sent) == 1
    assert len(bark_sent) == 1
    assert bark_sent[0]["title"] == "API 错误上升"


async def test_intent_privacy_logs_and_timed_diagnostics_cli(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_json(
        tmp_path / "locations.json",
        [{"id": "secret-home", "name": "Private Home Address", "latitude": 31.234567, "longitude": 121.567891}],
    )
    _base_env(
        monkeypatch,
        tmp_path,
        {
            "PUBLISHER": "telegram",
            "TELEGRAM_BOT_TOKEN": "987654:SUPER_SECRET_BOT_TOKEN",
            "TELEGRAM_CHAT_ID": "555444333",
        },
    )

    def handle_http(request: httpx.Request) -> httpx.Response:
        if "api.telegram.org" in str(request.url):
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})
        if "air-quality-api.open-meteo.com" in str(request.url):
            return httpx.Response(200, json=_open_meteo_air_quality_json())
        if "api.open-meteo.com" in str(request.url):
            return httpx.Response(200, json=_open_meteo_weather_json())
        pytest.fail(f"Unexpected HTTP request: {request.url}")

    _patch_network_and_llm(
        monkeypatch,
        handle_http,
        lambda *_a, **_kw: _FakeAnyLLMClient(
            lambda _k, _c: _valid_forecast_json("weather:open-meteo", "allergen:open-meteo")
        ),
    )

    monkeypatch.setattr(logging.getLogger("weather_briefing"), "handlers", [])
    await cli.run("forecast", enforce_window=False, at="2026-06-15T08:00:00+08:00", run_now=True)

    joined_logs = capsys.readouterr().err
    assert "Telegram delivery prepared" in joined_logs
    for secret in ("SUPER_SECRET_BOT_TOKEN", "555444333", "31.234567", "121.567891", "Warm and mostly clear today"):
        assert secret not in joined_logs

    # Timed diagnostics toggle via CLI entrypoint.
    monkeypatch.setattr("sys.argv", ["weather-briefing", "diagnostics", "rendered-text", "enable", "--for", "15m"])
    cli.main()
    assert "enabled until" in capsys.readouterr().out

    monkeypatch.setattr("sys.argv", ["weather-briefing", "diagnostics", "rendered-text", "disable"])
    cli.main()
    assert "disabled" in capsys.readouterr().out


async def test_intent_regional_weather_supplements_and_optional_failure_isolation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_json(
        tmp_path / "locations.json",
        [
            {"id": "tokyo", "name": "Tokyo", "language": "ja", "jma_office_code": "130000"},
            {"id": "sg", "name": "Singapore", "language": "en"},
        ],
    )
    _base_env(monkeypatch, tmp_path)

    seen_hosts: list[str] = []

    def handle_http(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        seen_hosts.append(request.url.host)
        if "geocoding-api.open-meteo.com" in url:
            name = request.url.params.get("name", "")
            if name == "Tokyo":
                return httpx.Response(
                    200,
                    json={
                        "results": [
                            {
                                "name": "Tokyo",
                                "admin1": "Tokyo",
                                "country_code": "JP",
                                "latitude": 35.6762,
                                "longitude": 139.6503,
                                "timezone": "Asia/Tokyo",
                            }
                        ]
                    },
                )
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "name": "Singapore",
                            "country_code": "SG",
                            "latitude": 1.3521,
                            "longitude": 103.8198,
                            "timezone": "Asia/Singapore",
                        }
                    ]
                },
            )
        if "www.jma.go.jp" in url:
            return httpx.Response(
                200,
                json=[
                    {
                        "reportDatetime": "2026-06-15T08:00:00+09:00",
                        "timeSeries": [
                            {
                                "timeDefines": ["2026-06-15T09:00:00+09:00"],
                                "areas": [{"area": {"name": "東京地方"}, "weathers": ["晴れ"], "winds": ["南の風"]}],
                            }
                        ],
                    }
                ],
            )
        if "api-open.data.gov.sg" in url:
            # Optional regional supplement failure must not block the main briefing.
            return httpx.Response(503)
        if "air-quality-api.open-meteo.com" in url:
            return httpx.Response(200, json=_open_meteo_air_quality_json())
        if "api.open-meteo.com" in url:
            return httpx.Response(200, json=_open_meteo_weather_json())
        pytest.fail(f"Unexpected HTTP request: {url}")

    _patch_network_and_llm(
        monkeypatch,
        handle_http,
        lambda *_a, **_kw: _FakeAnyLLMClient(
            lambda _k, _c: _valid_forecast_json("weather:open-meteo", "allergen:open-meteo")
        ),
    )

    await cli.run("forecast", enforce_window=False, at="2026-06-15T08:00:00+08:00", run_now=True)

    assert "www.jma.go.jp" in seen_hosts
    assert "api-open.data.gov.sg" in seen_hosts
    output = capsys.readouterr().out
    assert output.count("Warm and mostly clear today") == 2


async def test_intent_multi_location_isolation_and_scoped_rss(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _write_json(
        tmp_path / "locations.json",
        [
            {"id": "alpha", "name": "Alpha City", "latitude": 1.35, "longitude": 103.82, "language": "en"},
            {"id": "beta", "name": "Beta City", "latitude": 35.68, "longitude": 139.65, "language": "zh-CN"},
        ],
    )
    _write_json(
        tmp_path / "rss-sources.json",
        [
            {
                "id": "alpha-only",
                "name": "Alpha Met",
                "url": "https://feeds.example/alpha.xml",
                "verbatim_title_patterns": ["Alpha Official"],
                "location_ids": ["alpha"],
            }
        ],
    )
    _base_env(
        monkeypatch,
        tmp_path,
        {
            "PUBLISHER": "telegram",
            "TELEGRAM_BOT_TOKEN": "bot-token",
            "TELEGRAM_CHAT_ID": "chat-1",
        },
    )

    rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>Alpha</title>
      <item><guid>a-1</guid><title>Alpha Official Forecast</title><link>https://feeds.example/a1</link>
        <pubDate>Mon, 15 Jun 2026 00:00:00 GMT</pubDate>
        <description>&lt;p&gt;Alpha verbatim body.&lt;/p&gt;</description></item>
    </channel></rss>"""
    telegram_texts: list[str] = []
    llm_regions: list[tuple[str, int]] = []

    def handle_http(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "feeds.example/alpha.xml" in url:
            return httpx.Response(200, text=rss_xml, headers={"content-type": "application/rss+xml"})
        if "air-quality-api.open-meteo.com" in url:
            return httpx.Response(200, json=_open_meteo_air_quality_json())
        if "api.open-meteo.com" in url:
            return httpx.Response(200, json=_open_meteo_weather_json())
        if "api.telegram.org" in url:
            telegram_texts.append(str(json.loads(request.content)["text"]))
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})
        pytest.fail(f"Unexpected HTTP request: {url}")

    def handle_llm(kwargs: dict[str, object], _call: int) -> dict[str, object]:
        messages = kwargs["messages"]
        assert isinstance(messages, list)
        last = messages[-1]
        assert isinstance(last, dict)
        raw = str(last.get("content", "")).split("\n\nReturn only a JSON object", maxsplit=1)[0]
        payload = json.loads(raw)
        llm_regions.append((payload["region"], len(payload["new_articles"])))
        return _valid_forecast_json("weather:open-meteo", "allergen:open-meteo")

    _patch_network_and_llm(monkeypatch, handle_http, lambda *_a, **_kw: _FakeAnyLLMClient(handle_llm))

    await cli.run("forecast", enforce_window=False, at="2026-06-15T08:00:00+08:00", run_now=True)

    assert llm_regions == [("Alpha City", 1), ("Beta City", 0)]
    assert (tmp_path / "state" / "weather-alpha.sqlite3").is_file()
    assert (tmp_path / "state" / "weather-beta.sqlite3").is_file()
    assert sum("Alpha verbatim body." in text for text in telegram_texts) == 1


async def test_intent_readonly_locations_backfill_continues_and_reuses_cache(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    loc_file = _write_json(tmp_path / "locations.json", [{"id": "sg", "name": "Singapore", "language": "en"}])
    loc_file.chmod(0o444)
    _base_env(monkeypatch, tmp_path)

    geocode_calls = 0

    def handle_http(request: httpx.Request) -> httpx.Response:
        nonlocal geocode_calls
        url = str(request.url)
        if "geocoding-api.open-meteo.com" in url:
            geocode_calls += 1
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "name": "Singapore",
                            "country_code": "SG",
                            "latitude": 1.3521,
                            "longitude": 103.8198,
                            "timezone": "Asia/Singapore",
                        }
                    ]
                },
            )
        if "api-open.data.gov.sg" in url:
            return httpx.Response(503)
        if "air-quality-api.open-meteo.com" in url:
            return httpx.Response(200, json=_open_meteo_air_quality_json())
        if "api.open-meteo.com" in url:
            return httpx.Response(200, json=_open_meteo_weather_json())
        pytest.fail(f"Unexpected HTTP request: {url}")

    _patch_network_and_llm(
        monkeypatch,
        handle_http,
        lambda *_a, **_kw: _FakeAnyLLMClient(
            lambda _k, _c: _valid_forecast_json("weather:open-meteo", "allergen:open-meteo")
        ),
    )

    try:
        await cli.run("forecast", enforce_window=False, at="2026-06-15T08:00:00+08:00", run_now=True)
        assert geocode_calls == 1
        assert "Warm and mostly clear today" in capsys.readouterr().out

        await cli.run("forecast", enforce_window=False, at="2026-06-15T08:30:00+08:00", run_now=True)
        assert geocode_calls == 1
        assert "Warm and mostly clear today" in capsys.readouterr().out
    finally:
        loc_file.chmod(0o644)


@pytest.mark.parametrize("unconfirmed", [httpx.Response(503), httpx.Response(200, json={"ok": False})])
async def test_intent_verbatim_retry_empty_verbatim_skip_stale_obs_and_deferred_carryover(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    unconfirmed: httpx.Response,
) -> None:
    _write_json(
        tmp_path / "locations.json",
        [{"id": "home", "name": "Test City", "latitude": 31.23, "longitude": 121.47, "language": "en"}],
    )
    _write_json(
        tmp_path / "rss-sources.json",
        [
            {
                "id": "met",
                "name": "Met Office",
                "url": "https://feeds.example/met.xml",
                "verbatim_title_patterns": ["Verbatim"],
            }
        ],
    )
    _base_env(
        monkeypatch,
        tmp_path,
        {
            "PUBLISHER": "telegram",
            "TELEGRAM_BOT_TOKEN": "bot-token",
            "TELEGRAM_CHAT_ID": "chat-1",
        },
    )

    rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>Met</title>
      <item><guid>empty-v</guid><title>Verbatim Empty</title><link>https://feeds.example/empty</link>
        <pubDate>Mon, 15 Jun 2026 00:00:00 GMT</pubDate>
        <description>&lt;script&gt;ignored&lt;/script&gt;</description></item>
      <item><guid>v-1</guid><title>Verbatim Part 1</title><link>https://feeds.example/v1</link>
        <pubDate>Mon, 15 Jun 2026 00:10:00 GMT</pubDate>
        <description>&lt;p&gt;First verbatim body.&lt;/p&gt;</description></item>
      <item><guid>v-2</guid><title>Verbatim Part 2</title><link>https://feeds.example/v2</link>
        <pubDate>Mon, 15 Jun 2026 00:20:00 GMT</pubDate>
        <description>&lt;p&gt;Second verbatim body.&lt;/p&gt;</description></item>
      <item><guid>note-1</guid><title>Hourly Note</title><link>https://feeds.example/n1</link>
        <pubDate>Mon, 15 Jun 2026 01:00:00 GMT</pubDate>
        <description>&lt;p&gt;Deferred note body.&lt;/p&gt;</description></item>
    </channel></rss>"""

    fail_second_verbatim = True
    sent_texts: list[str] = []
    seen_llm_payloads: list[dict[str, object]] = []
    notify_answer = False

    def handle_http(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "feeds.example/met.xml" in url:
            return httpx.Response(200, text=rss_xml, headers={"content-type": "application/rss+xml"})
        if "air-quality-api.open-meteo.com" in url:
            return httpx.Response(
                200,
                json={
                    "timezone": "Asia/Shanghai",
                    "current": {
                        "time": "2026-06-15T04:00",
                        "us_aqi": 99,
                        "us_aqi_pm2_5": 95,
                        "pm2_5": 35.0,
                    },
                },
            )
        if "api.open-meteo.com" in url:
            return httpx.Response(200, json=_open_meteo_weather_json())
        if "api.telegram.org" in url:
            text = str(json.loads(request.content)["text"])
            if fail_second_verbatim and "Second verbatim body." in text:
                return unconfirmed
            sent_texts.append(text)
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})
        pytest.fail(f"Unexpected HTTP request: {url}")

    def handle_llm(kwargs: dict[str, object], _call: int) -> dict[str, object]:
        messages = kwargs["messages"]
        assert isinstance(messages, list)
        last = messages[-1]
        assert isinstance(last, dict)
        raw = str(last.get("content", "")).split("\n\nReturn only a JSON object", maxsplit=1)[0]
        payload = json.loads(raw)
        if "candidate_message" in payload:
            return {"should_notify": notify_answer}
        seen_llm_payloads.append(payload)
        return _valid_briefing_json("weather:open-meteo")

    _patch_network_and_llm(monkeypatch, handle_http, lambda *_a, **_kw: _FakeAnyLLMClient(handle_llm))

    await cli.run("briefing", enforce_window=False, at="2026-06-15T10:00:00+08:00")
    assert sent_texts == []
    raw_ctx = seen_llm_payloads[0].get("context_documents")
    assert isinstance(raw_ctx, list)
    first_ctx = [d.get("source_id") for d in raw_ctx if isinstance(d, dict)]
    assert "air-quality:open-meteo" not in first_ctx

    notify_answer = True
    with pytest.raises(RuntimeError):
        await cli.run("briefing", enforce_window=False, at="2026-06-15T11:00:00+08:00")
    raw_deferred = seen_llm_payloads[1].get("deferred_articles")
    assert isinstance(raw_deferred, list)
    deferred_titles = [a.get("title") for a in raw_deferred if isinstance(a, dict)]
    assert "Hourly Note" in deferred_titles
    assert "Verbatim Empty" not in deferred_titles
    assert sum("First verbatim body." in t for t in sent_texts) == 1
    assert sum("Second verbatim body." in t for t in sent_texts) == 0

    fail_second_verbatim = False
    notify_answer = False
    await cli.run("briefing", enforce_window=False, at="2026-06-15T12:00:00+08:00")
    assert sum("First verbatim body." in t for t in sent_texts) == 1
    assert sum("Second verbatim body." in t for t in sent_texts) == 1
    assert sum("Verbatim Empty" in t for t in sent_texts) == 0


async def test_intent_operational_alerts_for_rss_failures_stale_feeds_and_service_status_only(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _write_json(
        tmp_path / "locations.json",
        [{"id": "home", "name": "Test City", "latitude": 31.23, "longitude": 121.47, "language": "en"}],
    )
    _write_json(
        tmp_path / "rss-sources.json",
        [{"id": "broken-feed", "name": "Broken", "url": "https://feeds.example/broken.xml"}],
    )
    _base_env(
        monkeypatch,
        tmp_path,
        {
            "PUBLISHER": "telegram",
            "TELEGRAM_BOT_TOKEN": "bot-token",
            "TELEGRAM_CHAT_ID": "chat-1",
            "RSS_MAX_ATTEMPTS": "1",
            "RSS_FAILURE_THRESHOLD": "2",
            "RSS_STALE_HOURS": "12",
        },
    )

    telegram_texts: list[str] = []
    fail_weather = False

    def handle_http(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "feeds.example/broken.xml" in url:
            return httpx.Response(500)
        if "air-quality-api.open-meteo.com" in url:
            return httpx.Response(200, json=_open_meteo_air_quality_json())
        if "api.open-meteo.com" in url:
            if fail_weather:
                return httpx.Response(503)
            return httpx.Response(200, json=_open_meteo_weather_json())
        if "api.telegram.org" in url:
            telegram_texts.append(str(json.loads(request.content)["text"]))
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})
        if "status.openai.com" in url:
            rss = """<?xml version="1.0" encoding="UTF-8"?>
            <rss version="2.0"><channel><title>OpenAI</title>
              <item><guid>inc-done</guid><title>Resolved</title><link>https://status.openai.com/1</link>
                <pubDate>Mon, 15 Jun 2026 00:00:00 GMT</pubDate>
                <description>&lt;p&gt;&lt;strong&gt;Resolved&lt;/strong&gt; - Fixed.&lt;/p&gt;</description></item>
            </channel></rss>"""
            return httpx.Response(200, text=rss, headers={"content-type": "application/rss+xml"})
        pytest.fail(f"Unexpected HTTP request: {url}")

    _patch_network_and_llm(
        monkeypatch,
        handle_http,
        lambda *_a, **_kw: _FakeAnyLLMClient(
            lambda _k, _c: _valid_forecast_json("weather:open-meteo", "allergen:open-meteo")
        ),
    )

    await cli.run("forecast", enforce_window=False, at="2026-06-15T08:00:00+08:00", run_now=True)
    await cli.run("forecast", enforce_window=False, at="2026-06-15T09:00:00+08:00", run_now=True)
    assert any("Weather RSS sources repeatedly failed" in t for t in telegram_texts)

    await cli.run("forecast", enforce_window=False, at="2026-06-15T22:00:00+08:00", run_now=True)
    assert any("Weather RSS sources have not updated" in t for t in telegram_texts)

    fail_weather = True
    with pytest.raises(RuntimeError):
        await cli.run("forecast", enforce_window=False, at="2026-06-15T23:00:00+08:00", run_now=True)
    assert any("Weather briefing task failed" in t for t in telegram_texts)

    (tmp_path / "locations.json").unlink()
    monkeypatch.setenv("SERVICE_STATUS_PROVIDERS", "openai")
    monkeypatch.setenv("SERVICE_STATUS_PUBLISHERS", "telegram")
    await cli.run_service_status()


def test_failed_weather_request_keeps_credentials_out_of_cli_logs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _base_env(monkeypatch, tmp_path, {"OPEN_METEO_API_KEY": "test-weather-key"})
    _write_json(tmp_path / "locations.json", [{"id": "test", "name": "Test", "latitude": 0, "longitude": 0}])
    _patch_network_and_llm(monkeypatch, lambda _: httpx.Response(503), lambda *_a, **_kw: _FakeAnyLLMClient(None))
    monkeypatch.setattr("sys.argv", ["weather-briefing", "run", "forecast", "--run-now"])
    monkeypatch.setattr(logging.getLogger("weather_briefing"), "handlers", [])
    with pytest.raises(SystemExit) as error:
        cli.main()
    assert error.value.code == 1
    logs = capsys.readouterr().err
    assert "Open-Meteo weather forecast failed: HTTP 503" in logs
    assert "test-weather-key" not in logs


@pytest.mark.parametrize(
    ("latitude", "longitude"), [(True, 2), (1, "2"), (10**400, 2)], ids=["boolean", "numeric-string", "out-of-range"]
)
def test_invalid_coordinates_stop_the_cli_before_a_forecast(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    latitude: object,
    longitude: object,
) -> None:
    _base_env(monkeypatch, tmp_path)
    _write_json(tmp_path / "locations.json", [{"id": "test", "latitude": latitude, "longitude": longitude}])
    monkeypatch.setattr(
        "sys.argv", ["weather-briefing", "run", "forecast", "--enforce-window", "--at", "2026-06-15T22:00:00+08:00"]
    )
    monkeypatch.setattr(logging.getLogger("weather_briefing"), "handlers", [])
    with pytest.raises(SystemExit) as error:
        cli.main()
    assert error.value.code == 1
    assert "ConfigurationError" in capsys.readouterr().err


async def test_diagnostic_expiry_during_generation_keeps_response_out_of_logs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _base_env(monkeypatch, tmp_path, {"DEBUG": "true"})
    _write_json(tmp_path / "locations.json", [{"id": "test", "name": "Test", "latitude": 0, "longitude": 0}])
    monkeypatch.setattr(logging.getLogger("weather_briefing"), "handlers", [])
    clock = pendulum.datetime(2026, 6, 15, tz="UTC")
    monkeypatch.setattr(pendulum, "now", lambda *_a, **_kw: clock)
    args = ["weather-briefing", "diagnostics", "rendered-text"]
    monkeypatch.setattr("sys.argv", [*args, "enable", "--for", "15m"])
    cli.main()

    def complete(*_args: object) -> dict[str, object]:
        nonlocal clock
        clock = clock.add(minutes=16)
        return _valid_forecast_json("weather:open-meteo", "allergen:open-meteo")

    def handle_http(request: httpx.Request) -> httpx.Response:
        data = _open_meteo_air_quality_json() if request.url.path == "/v1/air-quality" else _open_meteo_weather_json()
        return httpx.Response(200, json=data)

    _patch_network_and_llm(monkeypatch, handle_http, lambda *_a, **_kw: _FakeAnyLLMClient(complete))
    await cli.run("forecast", enforce_window=False, at="2026-06-15T08:00:00+08:00")
    output = capsys.readouterr()
    assert "Sensitive LLM request diagnostic" in output.err
    assert "Warm and mostly clear today" in output.out
    assert "Warm and mostly clear today" not in output.err


async def test_forecast_uses_local_air_quality_day_after_clock_change(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    key = Ed25519PrivateKey.generate().private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    _base_env(
        monkeypatch,
        tmp_path,
        {
            "BRIEFING_TIMEZONE": "America/New_York",
            "WEATHER_PROVIDERS": "qweather",
            "QWEATHER_PROJECT_ID": "test",
            "QWEATHER_CREDENTIAL_ID": "test",
            "QWEATHER_PRIVATE_KEY": base64.b64encode(key).decode(),
            "QWEATHER_API_HOST": "https://example.invalid",
        },
    )
    _write_json(tmp_path / "locations.json", [{"id": "test", "name": "Test", "latitude": 0, "longitude": 0}])
    monkeypatch.setattr(pendulum, "now", lambda *_a, **_kw: pendulum.datetime(2026, 3, 7, tz="America/New_York"))

    def reply(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/v7/weather/"):
            return httpx.Response(
                200,
                json={
                    "code": "200",
                    "updateTime": "2026-03-07T10:00-05:00",
                    "daily": [
                        {
                            "fxDate": "2026-03-09",
                            "textDay": "Clear",
                            "textNight": "Clear",
                            "tempMin": "1",
                            "tempMax": "8",
                            "windDirDay": "E",
                            "windScaleDay": "1",
                            "humidity": "40",
                            "precip": "0",
                        }
                    ],
                },
            )
        if request.url.path.startswith("/v7/indices/"):
            return httpx.Response(200, json={"code": "200", "daily": []})
        if request.url.path.startswith("/airquality/v1/daily/"):
            return httpx.Response(
                200,
                json={
                    "days": [
                        {
                            "forecastStartTime": "2026-03-09T04:00:00Z",
                            "indexes": [{"code": "US", "aqi": 90}],
                            "pollutants": [{"code": "pm2p5"}],
                        }
                    ]
                },
            )
        pytest.fail("Unexpected network request")

    def summarize(kwargs: dict[str, Any], _call: int) -> dict[str, object]:
        payload = json.loads(kwargs["messages"][-1]["content"].split("\n\nReturn only", 1)[0])
        forecast = _valid_forecast_json("weather:qweather")
        forecast["conclusions"] = [
            {"text": doc["content"], "source_ids": [doc["source_id"]]} for doc in payload["context_documents"]
        ]
        return forecast

    _patch_network_and_llm(monkeypatch, reply, lambda *_a, **_kw: _FakeAnyLLMClient(summarize))
    await cli.run("forecast", enforce_window=False, forecast_date="2026-03-09")
    assert "90" in capsys.readouterr().out


async def test_repeated_local_hour_keeps_distinct_weather_and_air_observations(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _base_env(monkeypatch, tmp_path, {"BRIEFING_TIMEZONE": "America/New_York"})
    _write_json(tmp_path / "locations.json", [{"id": "test", "name": "Test", "latitude": 0, "longitude": 0}])

    def reply(request: httpx.Request) -> httpx.Response:
        is_air = request.url.path == "/v1/air-quality"
        data = _open_meteo_air_quality_json() if is_air else _open_meteo_weather_json()
        current = data["current"]
        assert isinstance(current, dict)
        return httpx.Response(
            200,
            json={
                **data,
                "current": {**current, "time": "2026-11-01T01:15"},
                "timezone": "America/New_York",
                "utc_offset_seconds": -18000 if is_air else -14400,
            },
        )

    def summarize(kwargs: dict[str, Any], _call: int) -> dict[str, object]:
        payload = json.loads(kwargs["messages"][-1]["content"].split("\n\nReturn only", 1)[0])
        result = _valid_forecast_json("weather:open-meteo", "allergen:open-meteo")
        result["conclusions"] = [
            {"text": doc["content"].splitlines()[0], "source_ids": [doc["source_id"]]}
            for doc in payload["context_documents"]
        ]
        return result

    _patch_network_and_llm(monkeypatch, reply, lambda *_a, **_kw: _FakeAnyLLMClient(summarize))
    await cli.run("forecast", enforce_window=False, at="2026-11-01T08:00:00-05:00")
    output = capsys.readouterr().out
    assert "2026-11-01T01:15:00-04:00" in output
    assert output.count("2026-11-01T01:15:00-05:00") == 2
