from __future__ import annotations

import os
from typing import TYPE_CHECKING

import httpx
import pendulum
import pytest

from weather_briefing.config import Settings
from weather_briefing.delivery import DeliveryError, DeliveryProvider
from weather_briefing.llm import LLMError, LLMRequestError
from weather_briefing.models import (
    AirQualitySnapshot,
    AirQualityTimeKind,
    AllergenLevel,
    AllergenSnapshot,
    FeedConfig,
    RenderedMessage,
    ResolvedLocation,
    WeatherContextSnapshot,
)
from weather_briefing.persistence import SQLiteStateStore
from weather_briefing.service import BriefingService
from weather_briefing.sources import RSSSource

if TYPE_CHECKING:
    from pathlib import Path


def _settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, feeds: tuple[FeedConfig, ...] = ()) -> Settings:
    for key in list(os.environ):
        if key.startswith(("BRIEFING_", "RSS_", "LLM_", "DEEPSEEK_", "PUBLISHER", "SERVICE_STATUS_", "WEATHER_")):
            monkeypatch.delenv(key, raising=False)
    loc_file = tmp_path / "locations.json"
    loc_file.write_text('[{"id": "home", "name": "Home", "latitude": 1.35, "longitude": 103.82}]', encoding="utf-8")
    monkeypatch.setenv("BRIEFING_LOCATIONS_FILE", str(loc_file))
    monkeypatch.setenv("RSS_SOURCES_FILE", str(tmp_path / "rss.json"))
    monkeypatch.setenv("BRIEFING_STATE_PATH", str(tmp_path / "state.sqlite3"))
    monkeypatch.setenv("LLM_PROVIDER", "deepseek")
    monkeypatch.setenv("LLM_MODEL", "deepseek-chat")
    monkeypatch.setenv("PUBLISHER", "stdout")
    monkeypatch.setenv("RSS_FAILURE_THRESHOLD", "2")
    monkeypatch.setenv("RSS_STALE_HOURS", "12")
    monkeypatch.setenv("LLM_MAX_ATTEMPTS", "2")
    s = Settings.from_env()
    from dataclasses import replace

    return replace(s, feeds=feeds)


def _forecast_payload(
    source_id: str, *, include_allergen: bool = True, resolved: list[str] | None = None
) -> dict[str, object]:
    advice = [
        {"topic": "clothing", "text": "Light clothes.", "source_ids": [source_id]},
        {"topic": "dehumidification", "text": "Ventilate room.", "source_ids": [source_id]},
        {"topic": "exercise", "text": "Morning jog.", "source_ids": [source_id]},
        {"topic": "mask", "text": "Optional mask.", "source_ids": [source_id]},
    ]
    if include_allergen:
        advice.append({"topic": "allergen", "text": "Low pollen.", "source_ids": ["allergen:open-meteo"]})
    return {
        "headline": "Mild weather",
        "headline_source_ids": [source_id],
        "conclusions": [{"text": "22-28C today.", "source_ids": [source_id]}],
        "active_warnings": [],
        "resolved_warning_ids": resolved or [],
        "disaster_tracking": [],
        "advice": advice,
    }


async def test_briefing_service_discards_stale_observation_validates_advice_and_repairs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    now = pendulum.datetime(2026, 7, 1, 8, 0, tz="Asia/Shanghai")
    settings = _settings(monkeypatch, tmp_path)
    loc = ResolvedLocation("home", "Home", 1.35, 103.82, "SG", None, "Asia/Singapore", False, summary_language="en")

    class _WeatherProv:
        async def fetch(
            self, latitude: float, longitude: float, *, forecast_date: pendulum.Date | None = None
        ) -> WeatherContextSnapshot:
            return WeatherContextSnapshot(
                "weather:open-meteo",
                "Open-Meteo",
                "https://open-meteo.com/",
                now,
                ("Clear 22~28C",),
                # Stale AQ (>2 hours old) must be discarded from current docs
                air_quality=AirQualitySnapshot(
                    "air-quality:stale",
                    "Stale",
                    "https://aq.example",
                    now.subtract(hours=4),
                    AirQualityTimeKind.OBSERVATION,
                    "50",
                    "US",
                    40,
                    10.0,
                    "μg/m³",
                    "Good",
                    "Ok",
                    "en",
                ),
                allergen=AllergenSnapshot(
                    "allergen:open-meteo",
                    "Pollen",
                    "https://om.example",
                    now,
                    (AllergenLevel("Grass", "Low", 5.0),),
                    "Low",
                    "Ok",
                    "en",
                ),
                output_language="en",
            )

    seen_payloads: list[dict[str, object]] = []
    # Attempt 1 cites wrong source for allergen; attempt 2 succeeds with an unknown resolved_warning_id
    base_no_allergen = _forecast_payload("weather:open-meteo", include_allergen=False)
    base_advice = base_no_allergen["advice"]
    assert isinstance(base_advice, list)
    responses = [
        {
            **base_no_allergen,
            "advice": [
                *base_advice,
                {"topic": "allergen", "text": "Low pollen.", "source_ids": ["weather:open-meteo"]},
            ],
        },
        _forecast_payload("weather:open-meteo", include_allergen=True, resolved=["nonexistent-warn"]),
    ]

    class _FakeLLM:
        async def summarize(self, system_prompt: str, payload: dict[str, object]) -> dict[str, object]:
            seen_payloads.append(payload)
            return responses.pop(0)

        async def decide_notification(self, system_prompt: str, payload: dict[str, object]) -> bool:
            return False

        async def translate_service_status(self, title: str, body: str, target_language: str) -> tuple[str, str]:
            return title, body

        async def aclose(self) -> None:
            return None

    published: list[str] = []

    async def send(message: RenderedMessage, *, single_message: bool = False, silent: bool = False) -> None:
        published.append(message.body)

    delivery = DeliveryProvider("plain", send)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200))) as client:
        with SQLiteStateStore(settings.state_path) as store:
            svc = BriefingService(
                settings=settings,
                location=loc,
                state=store,
                rss_source=RSSSource(client, max_attempts=1),
                llm=_FakeLLM(),
                delivery=delivery,
                ops_delivery=delivery,
                weather_context_provider=_WeatherProv(),
            )
            body = await svc.run("forecast", now)
            assert body is not None
            assert len(published) == 1
            assert len(seen_payloads) == 2
            # Stale air quality doc was dropped from current context_documents
            raw_ctx = seen_payloads[0]["context_documents"]
            assert isinstance(raw_ctx, list)
            ctx_ids = [d.get("source_id") for d in raw_ctx if isinstance(d, dict)]
            assert "air-quality:stale" not in ctx_ids
            assert "allergen:open-meteo" in ctx_ids

            # Reject forecast_date in briefing mode
            with pytest.raises(ValueError, match="only supported in forecast mode"):
                await svc.run("briefing", now, forecast_date=pendulum.date(2026, 7, 2))


async def test_briefing_service_alerts_on_rss_failures_and_suppresses_failure_alert_when_channel_unavailable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    now = pendulum.datetime(2026, 7, 1, 8, 0, tz="Asia/Shanghai")
    feeds = (FeedConfig("broken", "Broken", "https://broken.example/rss"),)
    settings = _settings(monkeypatch, tmp_path, feeds=feeds)
    loc = ResolvedLocation("home", "Home", 1.35, 103.82, "SG", None, "Asia/Singapore", False)

    alerts: list[str] = []

    async def send(message: RenderedMessage, *, single_message: bool = False, silent: bool = False) -> None:
        alerts.append(message.body)

    delivery = DeliveryProvider("plain", send)

    class _NoOpLLM:
        async def summarize(self, system_prompt: str, payload: dict[str, object]) -> dict[str, object]:
            msg = "upstream down"
            raise LLMRequestError(msg)

        async def decide_notification(self, system_prompt: str, payload: dict[str, object]) -> bool:
            return False

        async def translate_service_status(self, title: str, body: str, target_language: str) -> tuple[str, str]:
            return title, body

        async def aclose(self) -> None:
            return None

    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(500))) as client:
        with SQLiteStateStore(settings.state_path) as store:
            svc = BriefingService(
                settings=settings,
                location=loc,
                state=store,
                rss_source=RSSSource(client, max_attempts=1),
                llm=_NoOpLLM(),
                delivery=delivery,
                ops_delivery=delivery,
                weather_context_provider=None,
            )
            # Two runs with failing RSS and no content trigger RSS failure alert (threshold=2)
            assert await svc.run("briefing", now) is None
            assert await svc.run("briefing", now.add(hours=1)) is None
            assert any("repeatedly failed" in a for a in alerts)
            # Stale RSS source alert triggers once past stale threshold (12h)
            assert await svc.run("briefing", now.add(hours=14)) is None
            assert any("have not updated" in a for a in alerts)

            # Channel unavailable DeliveryError suppresses redundant failure alert
            alerts.clear()

            async def blocked_send(
                message: RenderedMessage, *, single_message: bool = False, silent: bool = False
            ) -> None:
                err = "blocked"
                raise DeliveryError(err, reason="bot-blocked", channel_unavailable=True)

            blocked_delivery = DeliveryProvider("plain", blocked_send)

            class _SimpleWeather:
                async def fetch(
                    self, latitude: float, longitude: float, *, forecast_date: pendulum.Date | None = None
                ) -> WeatherContextSnapshot:
                    return WeatherContextSnapshot("w1", "W", "https://w", now, ("Sunny",))

            class _OkLLM(_NoOpLLM):
                async def summarize(self, system_prompt: str, payload: dict[str, object]) -> dict[str, object]:
                    return _forecast_payload("w1", include_allergen=False)

            svc2 = BriefingService(
                settings=settings,
                location=loc,
                state=store,
                rss_source=RSSSource(client, max_attempts=1),
                llm=_OkLLM(),
                delivery=blocked_delivery,
                ops_delivery=blocked_delivery,
                weather_context_provider=_SimpleWeather(),
            )
            with pytest.raises(DeliveryError):
                await svc2.run("forecast", now.add(hours=2))
            assert store.task_failure_requires_alert() is True

            # Briefing mode rejects advice
            class _BadBriefingLLM(_NoOpLLM):
                async def summarize(self, system_prompt: str, payload: dict[str, object]) -> dict[str, object]:
                    return _forecast_payload("w1", include_allergen=False)

            svc3 = BriefingService(
                settings=settings,
                location=loc,
                state=store,
                rss_source=RSSSource(client, max_attempts=1),
                llm=_BadBriefingLLM(),
                delivery=delivery,
                ops_delivery=delivery,
                weather_context_provider=_SimpleWeather(),
            )
            with pytest.raises(LLMError, match="validation failed"):
                await svc3.run("briefing", now.add(hours=3))
