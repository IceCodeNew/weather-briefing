from __future__ import annotations

import logging
from contextlib import suppress
from typing import TYPE_CHECKING

import httpx

from weather_briefing.api_client import api_call_extensions
from weather_briefing.i18n import LanguageSupport
from weather_briefing.models import (
    AirQualitySnapshot,
    AirQualityTimeKind,
    AllergenLevel,
    AllergenSnapshot,
    WeatherContextSnapshot,
)
from weather_briefing.time_utils import parse_datetime_with_default_timezone

from .base import WeatherContextError, _float_value, _is_string_keyed_dict, _safe_provider_error
from .supplements import POLLEN_TYPES, allergen_guidance, health_guidance

if TYPE_CHECKING:
    import pendulum

OPEN_METEO_AIR_QUALITY_BASE_URL = "https://air-quality-api.open-meteo.com"
OPEN_METEO_WEATHER_BASE_URL = "https://api.open-meteo.com"

_LOGGER = logging.getLogger("weather_briefing.weather_context")
OPEN_METEO_LANGUAGE_SUPPORT = LanguageSupport.fixed("en")
_DAILY_FIELDS = (
    "weather_code",
    "temperature_2m_max",
    "temperature_2m_min",
    "apparent_temperature_max",
    "apparent_temperature_min",
    "precipitation_sum",
    "precipitation_probability_max",
    "wind_speed_10m_max",
    "wind_gusts_10m_max",
    "wind_direction_10m_dominant",
    "uv_index_max",
)
_WMO_CODES: dict[int, str] = {
    0: "Clear sky",
    1: "Mainly clear",
    2: "Partly cloudy",
    3: "Overcast",
    45: "Fog",
    48: "Depositing rime fog",
    51: "Light drizzle",
    53: "Moderate drizzle",
    55: "Dense drizzle",
    56: "Light freezing drizzle",
    57: "Dense freezing drizzle",
    61: "Slight rain",
    63: "Moderate rain",
    65: "Heavy rain",
    66: "Light freezing rain",
    67: "Heavy freezing rain",
    71: "Slight snowfall",
    73: "Moderate snowfall",
    75: "Heavy snowfall",
    77: "Snow grains",
    80: "Slight rain showers",
    81: "Moderate rain showers",
    82: "Violent rain showers",
    85: "Slight snow showers",
    86: "Heavy snow showers",
    95: "Thunderstorm",
    96: "Thunderstorm with slight hail",
    99: "Thunderstorm with heavy hail",
}


class _OpenMeteoResponseError(ValueError):
    pass


def _series(mapping: dict[str, object], field: str) -> list[object]:
    if field not in mapping:
        msg = f"daily forecast missing required field: {field}"
        raise _OpenMeteoResponseError(msg)
    values = mapping[field]
    if not isinstance(values, list):
        msg = f"daily forecast field must be an array: {field}"
        raise _OpenMeteoResponseError(msg)
    return values


def _value_at(mapping: dict[str, object], field: str, index: int) -> object:
    values = _series(mapping, field)
    if index >= len(values):
        msg = f"daily forecast field has no value at index {index}: {field}"
        raise _OpenMeteoResponseError(msg)
    return values[index]


def _weather_description(value: object) -> str:
    if type(value) is int:
        if value in _WMO_CODES:
            return _WMO_CODES[value]
        _LOGGER.warning("Unknown Open-Meteo weather code code=%d", value)
    else:
        _LOGGER.warning("Invalid Open-Meteo weather code value_type=%s", type(value).__name__)
    return "Unrecognized weather condition"


def _format_day(daily: dict[str, object], i: int) -> str:
    return (
        f"{_value_at(daily, 'time', i)}: {_weather_description(_value_at(daily, 'weather_code', i))}, "
        f"{_value_at(daily, 'temperature_2m_min', i)}~{_value_at(daily, 'temperature_2m_max', i)} °C, "
        f"feels like {_value_at(daily, 'apparent_temperature_min', i)}~"
        f"{_value_at(daily, 'apparent_temperature_max', i)} °C, "
        f"expected precipitation {_value_at(daily, 'precipitation_sum', i)} mm, "
        f"maximum precipitation probability {_value_at(daily, 'precipitation_probability_max', i)}%, "
        f"maximum wind speed {_value_at(daily, 'wind_speed_10m_max', i)} km/h, "
        f"maximum gust {_value_at(daily, 'wind_gusts_10m_max', i)} km/h, "
        f"dominant wind direction {_value_at(daily, 'wind_direction_10m_dominant', i)}°, "
        f"maximum UV index {_value_at(daily, 'uv_index_max', i)}"
    )


def _daily_peaks(hourly: dict[str, object]) -> tuple[dict[str, object], dict[str, object]]:
    times, aqi_s, pm25_aqi_s, pm25_s = (_series(hourly, f) for f in ("time", "us_aqi", "us_aqi_pm2_5", "pm2_5"))
    aq_rows: list[tuple[float, int, float, float]] = []
    for i in range(min(len(times), len(aqi_s), len(pm25_aqi_s), len(pm25_s))):
        with suppress(TypeError, ValueError):
            aq_rows.append((_float_value(aqi_s[i]), i, _float_value(pm25_aqi_s[i]), _float_value(pm25_s[i])))
    aq: dict[str, object] = {}
    if aq_rows:
        aqi, idx, pm25_aqi, pm25 = max(aq_rows, key=lambda r: r[0])
        aq = {"time": times[idx], "us_aqi": aqi, "us_aqi_pm2_5": pm25_aqi, "pm2_5": pm25}
    allergen: dict[str, object] = {}
    for key, _ in POLLEN_TYPES:
        vals = hourly.get(f"{key}_pollen")
        if not isinstance(vals, list):
            continue
        peaks = []
        for i in range(min(len(times), len(vals))):
            with suppress(TypeError, ValueError):
                peaks.append(_float_value(vals[i]))
        if peaks:
            allergen[f"{key}_pollen"] = max(peaks)
    return aq, allergen


def _parse_air_quality(
    current: dict[str, object],
    payload: dict[str, object],
    time_kind: AirQualityTimeKind,
) -> AirQualitySnapshot | None:
    try:
        aqi = round(_float_value(current["us_aqi"]))
        category, guidance = health_guidance(aqi)
        return AirQualitySnapshot(
            source_id="air-quality:open-meteo",
            source_name="Open-Meteo",
            source_url="https://open-meteo.com/en/docs/air-quality-api",
            effective_at=parse_datetime_with_default_timezone(
                str(current["time"]),
                str(payload["timezone"]),
                context="Open-Meteo air-quality update time",
            ),
            time_kind=time_kind,
            aqi=aqi,
            aqi_display=str(aqi),
            aqi_standard="U.S. AQI",
            pm25_aqi=round(_float_value(current["us_aqi_pm2_5"])),
            pm25_concentration=_float_value(current["pm2_5"]),
            pm25_unit="μg/m³",
            category=category,
            health_guidance=guidance,
            output_language="en",
        )
    except (KeyError, TypeError, ValueError) as exc:
        _LOGGER.warning(
            "Weather API optional call failed provider=open-meteo operation=air-quality reason=%s", type(exc).__name__
        )
        return None


def _parse_allergen(current: dict[str, object], payload: dict[str, object]) -> AllergenSnapshot | None:
    levels: list[AllergenLevel] = []
    for key, display in POLLEN_TYPES:
        raw = current.get(f"{key}_pollen")
        if raw is None:
            continue
        with suppress(TypeError, ValueError):
            conc = _float_value(raw)
            category, _ = allergen_guidance(conc)
            levels.append(AllergenLevel(name=display, category=category, concentration=conc))
    if not levels:
        return None
    overall_cat, overall_guide = allergen_guidance(max(lv.concentration for lv in levels))
    observed_at = None
    tz, tv = payload.get("timezone"), current.get("time")
    if tv is not None and isinstance(tz, str):
        with suppress(TypeError, ValueError):
            observed_at = parse_datetime_with_default_timezone(str(tv), tz, context="Open-Meteo allergen update time")
    return AllergenSnapshot(
        source_id="allergen:open-meteo",
        source_name="Open-Meteo / CAMS ENSEMBLE pollen allergens",
        source_url="https://open-meteo.com/en/docs/air-quality-api",
        observed_at=observed_at,
        levels=tuple(levels),
        overall_category=overall_cat,
        health_guidance=overall_guide,
        output_language="en",
    )


class OpenMeteoProvider:
    language_support = OPEN_METEO_LANGUAGE_SUPPORT
    output_language = language_support.default

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        weather_base_url: str = OPEN_METEO_WEATHER_BASE_URL,
        air_quality_base_url: str = OPEN_METEO_AIR_QUALITY_BASE_URL,
        api_key: str | None = None,
    ) -> None:
        self._client = client
        self._weather_base_url = weather_base_url.rstrip("/")
        self._air_quality_base_url = air_quality_base_url.rstrip("/")
        self._api_key = api_key

    async def fetch(
        self,
        latitude: float,
        longitude: float,
        *,
        forecast_date: pendulum.Date | None = None,
    ) -> WeatherContextSnapshot:
        params: dict[str, str | int | float] = {
            "latitude": latitude,
            "longitude": longitude,
            "daily": ",".join(_DAILY_FIELDS),
            "current": "relative_humidity_2m",
            "timezone": "auto",
        }
        if forecast_date is None:
            params["forecast_days"] = 2
        else:
            params["start_date"] = params["end_date"] = str(forecast_date)
        if self._api_key:
            params["apikey"] = self._api_key
        try:
            response = await self._client.get(
                f"{self._weather_base_url}/v1/forecast",
                params=params,
                extensions=api_call_extensions("open-meteo", "weather-forecast"),
            )
            response.raise_for_status()
            payload = response.json()
            daily = payload["daily"]
            if not _is_string_keyed_dict(daily):
                msg = "daily forecast must be an object"
                raise _OpenMeteoResponseError(msg)  # noqa: TRY301
            times = _series(daily, "time")
            count = min(2, len(times)) if forecast_date is None else len(times)
            forecast = tuple(_format_day(daily, i) for i in range(count))
            if not forecast:
                msg = "Open-Meteo returned no daily forecast"
                raise WeatherContextError(msg)  # noqa: TRY301
            observed_at = parse_datetime_with_default_timezone(
                str(payload["current"]["time"]),
                str(payload["timezone"]),
                context="Open-Meteo weather update time",
            )
        except WeatherContextError:
            raise
        except _OpenMeteoResponseError as exc:
            msg = f"Open-Meteo weather forecast parsing failed: {exc}"
            raise WeatherContextError(msg) from None
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
            msg = f"Open-Meteo weather forecast failed: {_safe_provider_error(exc)}"
            raise WeatherContextError(msg) from None
        air_quality, allergen = await self._fetch_air_quality(latitude, longitude, forecast_date)
        return WeatherContextSnapshot(
            source_id="weather:open-meteo",
            source_name="Open-Meteo",
            source_url="https://open-meteo.com/",
            observed_at=observed_at,
            weather_forecast=forecast,
            air_quality=air_quality,
            allergen=allergen,
            output_language="en",
        )

    async def fetch_for_date(
        self,
        latitude: float,
        longitude: float,
        forecast_date: pendulum.Date,
    ) -> WeatherContextSnapshot:
        return await self.fetch(latitude, longitude, forecast_date=forecast_date)

    async def _fetch_air_quality(
        self,
        latitude: float,
        longitude: float,
        forecast_date: pendulum.Date | None,
    ) -> tuple[AirQualitySnapshot | None, AllergenSnapshot | None]:
        variables = ",".join(("us_aqi", "us_aqi_pm2_5", "pm2_5", *(f"{k}_pollen" for k, _ in POLLEN_TYPES)))
        params: dict[str, str | int | float] = {"latitude": latitude, "longitude": longitude, "timezone": "auto"}
        if forecast_date is None:
            params["current"] = variables
        else:
            params["hourly"] = variables
            params["start_date"] = params["end_date"] = str(forecast_date)
        if self._api_key:
            params["apikey"] = self._api_key
        try:
            response = await self._client.get(
                f"{self._air_quality_base_url}/v1/air-quality",
                params=params,
                extensions=api_call_extensions("open-meteo", "air-quality"),
            )
            response.raise_for_status()
            payload = response.json()
            if not _is_string_keyed_dict(payload):
                msg = "air-quality response must be an object"
                raise _OpenMeteoResponseError(msg)
            if forecast_date is None:
                aq_vals = payload["current"]
                if not _is_string_keyed_dict(aq_vals):
                    msg = "current air quality must be an object"
                    raise _OpenMeteoResponseError(msg)
                allergen_vals = aq_vals
            else:
                hourly = payload["hourly"]
                if not _is_string_keyed_dict(hourly):
                    msg = "hourly air quality must be an object"
                    raise _OpenMeteoResponseError(msg)
                aq_vals, allergen_vals = _daily_peaks(hourly)
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
            reason = str(exc) if isinstance(exc, _OpenMeteoResponseError) else _safe_provider_error(exc)
            _LOGGER.warning(
                "Weather API optional call failed provider=open-meteo operation=air-quality reason=%s", reason
            )
            return None, None
        time_kind = AirQualityTimeKind.FORECAST if forecast_date is not None else AirQualityTimeKind.OBSERVATION
        return _parse_air_quality(aq_vals, payload, time_kind), _parse_allergen(allergen_vals, payload)
