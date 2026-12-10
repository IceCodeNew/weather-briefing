from __future__ import annotations

from contextlib import suppress
from typing import Any

import httpx
import pendulum

from weather_briefing.api_client import api_call_extensions
from weather_briefing.i18n import LanguageSupport
from weather_briefing.models import WeatherContextSnapshot, normalize_jma_office_code
from weather_briefing.time_utils import parse_datetime_with_default_timezone

from .base import RegionalWeatherProviderError, _safe_provider_error

JMA_FORECAST_BASE_URL = "https://www.jma.go.jp/bosai/forecast/data/forecast"
NEA_BASE_URL = "https://api-open.data.gov.sg"

JMA_LANGUAGE_SUPPORT = LanguageSupport.fixed("ja")
NEA_LANGUAGE_SUPPORT = LanguageSupport.fixed("en")


def _parse_regional_time(value: object, timezone: str, context: str) -> pendulum.DateTime:
    if not isinstance(value, str) or not value.strip():
        return pendulum.now(timezone)
    return parse_datetime_with_default_timezone(value, timezone, context=context)


class JMAJapanForecastProvider:
    language_support = JMA_LANGUAGE_SUPPORT
    output_language = language_support.default

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        base_url: str = JMA_FORECAST_BASE_URL,
        office_code: str | None,
    ) -> None:
        normalized = normalize_jma_office_code(office_code)
        if normalized is None:
            msg = "JMA office code must contain six digits"
            raise ValueError(msg)
        self._client = client
        self._base_url = base_url.rstrip("/")
        self._office_code = normalized

    async def fetch(self, latitude: float, longitude: float) -> WeatherContextSnapshot:  # noqa: ARG002
        return await self._fetch(None)

    async def fetch_for_date(
        self,
        latitude: float,  # noqa: ARG002
        longitude: float,  # noqa: ARG002
        forecast_date: pendulum.Date,
    ) -> WeatherContextSnapshot:
        return await self._fetch(forecast_date)

    async def _fetch(self, forecast_date: pendulum.Date | None) -> WeatherContextSnapshot:
        try:
            response = await self._client.get(
                f"{self._base_url}/{self._office_code}.json",
                extensions=api_call_extensions("jma-jp", "forecast"),
            )
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, list) or not payload or not isinstance(payload[0], dict):
                msg = "JMA forecast must be a non-empty array"
                raise RegionalWeatherProviderError(msg)  # noqa: TRY301
            report = payload[0]
            time_series = report.get("timeSeries")
            if not isinstance(time_series, list) or not time_series:
                msg = "JMA forecast contains no time series"
                raise RegionalWeatherProviderError(msg)  # noqa: TRY301
            lines = _jma_lines(time_series, forecast_date)
            if not lines:
                target = f" for {forecast_date}" if forecast_date is not None else ""
                msg = f"JMA forecast contains no usable entries{target}"
                raise RegionalWeatherProviderError(msg)  # noqa: TRY301
            observed_at = _parse_regional_time(report.get("reportDatetime"), "Asia/Tokyo", "JMA report time")
        except RegionalWeatherProviderError:
            raise
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
            msg = f"JMA forecast failed: {_safe_provider_error(exc)}"
            raise RegionalWeatherProviderError(msg) from None
        return WeatherContextSnapshot(
            source_id="weather:jma-jp",
            source_name="Japan Meteorological Agency",
            source_url="https://www.jma.go.jp/bosai/forecast/",
            observed_at=observed_at,
            weather_forecast=lines,
            output_language=self.output_language,
        )


def _jma_lines(time_series: list[object], forecast_date: pendulum.Date | None) -> tuple[str, ...]:
    lines: list[str] = []
    for series in time_series[:2]:
        if not isinstance(series, dict) or (idx := _jma_index(series, forecast_date)) is None:
            continue
        if not isinstance(areas := series.get("areas"), list):
            continue
        for area in areas:
            if not isinstance(area, dict):
                continue
            meta = area.get("area")
            raw_name = meta.get("name") if isinstance(meta, dict) else None
            name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else "日本"
            weathers, winds = area.get("weathers"), area.get("winds")
            if isinstance(weathers, list) and idx < len(weathers) and isinstance(weathers[idx], str) and weathers[idx]:
                lines.append(f"{name}: {weathers[idx]}")
            if isinstance(winds, list) and idx < len(winds) and isinstance(winds[idx], str) and winds[idx]:
                lines.append(f"{name}の風: {winds[idx]}")
    return tuple(lines)


def _jma_index(series: dict[Any, Any], forecast_date: pendulum.Date | None) -> int | None:
    if forecast_date is None:
        return 0
    if not isinstance(defines := series.get("timeDefines"), list):
        return None
    for idx, value in enumerate(defines):
        if isinstance(value, str):
            with suppress(ValueError):
                dt = parse_datetime_with_default_timezone(value, "Asia/Tokyo", context="JMA forecast time")
                if dt.in_timezone("Asia/Tokyo").date() == forecast_date:
                    return idx
    return None


class NEASingaporeNowcastProvider:
    language_support = NEA_LANGUAGE_SUPPORT
    output_language = language_support.default

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        base_url: str = NEA_BASE_URL,
        api_key: str | None = None,
    ) -> None:
        self._client = client
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key

    async def fetch(self, latitude: float, longitude: float) -> WeatherContextSnapshot:  # noqa: ARG002
        headers = {"x-api-key": self._api_key} if self._api_key else {}
        try:
            response = await self._client.get(
                f"{self._base_url}/v2/real-time/api/two-hr-forecast",
                headers=headers,
                extensions=api_call_extensions("nea-sg", "two-hour-nowcast"),
            )
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict) or not isinstance(data := payload.get("data", payload), dict):
                msg = "NEA response must be an object"
                raise RegionalWeatherProviderError(msg)  # noqa: TRY301
            items = data.get("items")
            if not isinstance(items, list) or not items or not isinstance(items[0], dict):
                msg = "NEA response contains no item"
                raise RegionalWeatherProviderError(msg)  # noqa: TRY301
            item = items[0]
            forecasts = item.get("forecasts")
            if not isinstance(forecasts, list) or not forecasts:
                msg = "NEA nowcast contains no forecasts"
                raise RegionalWeatherProviderError(msg)  # noqa: TRY301
            lines = tuple(
                f"{(a.strip() if isinstance(a := e.get('area'), str) and a.strip() else 'Singapore')}: {e['forecast']}"
                for e in forecasts
                if isinstance(e, dict) and isinstance(e.get("forecast"), str)
            )
            if not lines:
                msg = "NEA nowcast contains no valid forecast entries"
                raise RegionalWeatherProviderError(msg)  # noqa: TRY301
            observed_at = _parse_regional_time(
                item.get("timestamp") or item.get("update_timestamp"),
                "Asia/Singapore",
                "NEA update time",
            )
        except RegionalWeatherProviderError:
            raise
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
            msg = f"NEA nowcast failed: {_safe_provider_error(exc)}"
            raise RegionalWeatherProviderError(msg) from None
        return WeatherContextSnapshot(
            source_id="weather:nea-sg-nowcast",
            source_name="Singapore NEA two-hour nowcast",
            source_url="https://www.nea.gov.sg/corporate-functions/weather",
            observed_at=observed_at,
            weather_forecast=("Next two hours:\n" + "\n".join(lines),),
            output_language=self.output_language,
        )
