from __future__ import annotations

from contextlib import suppress
from typing import TYPE_CHECKING, Any

import httpx

from weather_briefing.models import (
    AirQualitySnapshot,
    AirQualityTimeKind,
    WeatherContextSnapshot,
    normalize_jma_office_code,
)
from weather_briefing.time_utils import parse_datetime_with_default_timezone

from .core import (
    AirQualityError,
    UnsupportedForecastDateError,
    WeatherContextError,
    _fail,
    _http_json,
    _parse_regional_time,
    _safe_provider_error,
    _val_fail,
    health_guidance,
)

if TYPE_CHECKING:
    import pendulum

AQICN_BASE_URL = "https://api.waqi.info"
JMA_FORECAST_BASE_URL = "https://www.jma.go.jp/bosai/forecast/data/forecast"
NEA_BASE_URL = "https://api-open.data.gov.sg"


class AQICNProvider:
    def __init__(self, client: httpx.AsyncClient, *, token: str, base_url: str = AQICN_BASE_URL) -> None:
        self._client, self._token, self._base_url = client, token, base_url.rstrip("/")

    async def fetch(self, latitude: float, longitude: float, timezone: str) -> AirQualitySnapshot:
        try:
            payload = await _http_json(
                self._client,
                f"{self._base_url}/feed/geo:{latitude};{longitude}/",
                "aqicn",
                "air-quality",
                params={"token": self._token},
            )
            if payload.get("status") != "ok":
                msg = "AQICN returned a non-success status"
                raise AirQualityError(msg)  # noqa: TRY301
            data = payload["data"]
            aqi = int(data["aqi"])
            pm25_val = data.get("iaqi", {}).get("pm25", {}).get("v")
            pm25_aqi = round(float(pm25_val)) if pm25_val is not None else None
            city = data["city"]
            city_name, city_url = str(city.get("name", "AQICN")), str(city["url"])
            observed_at = None
            if (
                isinstance(t := data.get("time"), dict)
                and isinstance(tv := t.get("iso") or t.get("s"), str)
                and tv.strip()
            ):
                tz = t.get("tz")
                observed_at = parse_datetime_with_default_timezone(
                    tv, tz.strip() if isinstance(tz, str) and tz.strip() else timezone, context="AQICN observation time"
                )
        except AirQualityError:
            raise
        except (httpx.HTTPError, AttributeError, KeyError, OverflowError, TypeError, ValueError):
            msg = "AQICN request or response validation failed"
            raise AirQualityError(msg) from None
        category, guidance = health_guidance(aqi)
        return AirQualitySnapshot(
            "air-quality:aqicn",
            city_name,
            city_url,
            observed_at,
            AirQualityTimeKind.OBSERVATION,
            str(aqi),
            "US EPA",
            pm25_aqi,
            None,
            None,
            category,
            guidance,
            "en",
        )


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


class JMAJapanForecastProvider:
    def __init__(
        self, client: httpx.AsyncClient, *, base_url: str = JMA_FORECAST_BASE_URL, office_code: str | None
    ) -> None:
        if (normalized := normalize_jma_office_code(office_code)) is None:
            _val_fail("JMA office code must contain six digits")
        self._client, self._base_url, self._office_code = client, base_url.rstrip("/"), normalized

    async def fetch(  # noqa: C901
        self,
        latitude: float,  # noqa: ARG002
        longitude: float,  # noqa: ARG002
        *,
        forecast_date: pendulum.Date | None = None,
    ) -> WeatherContextSnapshot:
        try:
            payload = await _http_json(self._client, f"{self._base_url}/{self._office_code}.json", "jma-jp", "forecast")
            if not isinstance(payload, list) or not payload or not isinstance(report := payload[0], dict):
                _fail("JMA forecast must be a non-empty array")
            if not isinstance(time_series := report.get("timeSeries"), list) or not time_series:
                _fail("JMA forecast contains no time series")
            lines: list[str] = []
            for series in time_series[:2]:
                if (
                    not isinstance(series, dict)
                    or (idx := _jma_index(series, forecast_date)) is None
                    or not isinstance(areas := series.get("areas"), list)
                ):
                    continue
                for area in areas:
                    if not isinstance(area, dict):
                        continue
                    meta = area.get("area")
                    raw_name = meta.get("name") if isinstance(meta, dict) else None
                    name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else "日本"
                    for field, label in (("weathers", f"{name}: "), ("winds", f"{name}の風: ")):
                        if (
                            isinstance(vals := area.get(field), list)
                            and idx < len(vals)
                            and isinstance(vals[idx], str)
                            and vals[idx]
                        ):
                            lines.append(f"{label}{vals[idx]}")
            if not lines:
                _fail(f"JMA forecast contains no usable entries{f' for {forecast_date}' if forecast_date else ''}")
            observed_at = _parse_regional_time(report.get("reportDatetime"), "Asia/Tokyo", "JMA report time")
        except WeatherContextError:
            raise
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
            _fail(f"JMA forecast failed: {_safe_provider_error(exc)}")
        return WeatherContextSnapshot(
            "weather:jma-jp",
            "Japan Meteorological Agency",
            "https://www.jma.go.jp/bosai/forecast/",
            observed_at,
            tuple(lines),
            output_language="ja",
        )


class NEASingaporeNowcastProvider:
    def __init__(self, client: httpx.AsyncClient, *, base_url: str = NEA_BASE_URL, api_key: str | None = None) -> None:
        self._client, self._base_url, self._api_key = client, base_url.rstrip("/"), api_key

    async def fetch(
        self,
        latitude: float,  # noqa: ARG002
        longitude: float,  # noqa: ARG002
        *,
        forecast_date: pendulum.Date | None = None,
    ) -> WeatherContextSnapshot:
        if forecast_date is not None:
            msg = "NEASingaporeNowcastProvider does not support target forecast dates"
            raise UnsupportedForecastDateError(msg)
        try:
            payload = await _http_json(
                self._client,
                f"{self._base_url}/v2/real-time/api/two-hr-forecast",
                "nea-sg",
                "two-hour-nowcast",
                headers={"x-api-key": self._api_key} if self._api_key else None,
            )
            if not isinstance(payload, dict) or not isinstance(data := payload.get("data", payload), dict):
                _fail("NEA response must be an object")
            if not isinstance(items := data.get("items"), list) or not items or not isinstance(item := items[0], dict):
                _fail("NEA response contains no item")
            if not isinstance(forecasts := item.get("forecasts"), list) or not forecasts:
                _fail("NEA nowcast contains no forecasts")
            lines = tuple(
                f"{(a.strip() if isinstance(a := e.get('area'), str) and a.strip() else 'Singapore')}: {e['forecast']}"
                for e in forecasts
                if isinstance(e, dict) and isinstance(e.get("forecast"), str)
            )
            if not lines:
                _fail("NEA nowcast contains no valid forecast entries")
            observed_at = _parse_regional_time(
                item.get("timestamp") or item.get("update_timestamp"), "Asia/Singapore", "NEA update time"
            )
        except WeatherContextError:
            raise
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
            _fail(f"NEA nowcast failed: {_safe_provider_error(exc)}")
        return WeatherContextSnapshot(
            "weather:nea-sg-nowcast",
            "Singapore NEA two-hour nowcast",
            "https://www.nea.gov.sg/corporate-functions/weather",
            observed_at,
            ("Next two hours:\n" + "\n".join(lines),),
            output_language="en",
        )
